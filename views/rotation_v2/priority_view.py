"""Ephemeral caller-only Components V2 editor for a rotation v2 slot's priority member pool."""

import logging
from collections.abc import Mapping, Sequence
from uuid import UUID

import discord

from data.rotation_v2.types import RotationRecord, RotationSlotRecord, RotationTeamRecord
from services.rotation_v2.common import RotationRef, SlotRef
from services.rotation_v2.constants import MAX_SLOT_PRIORITIES
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.slots import UpdateSlotPrioritiesResult, set_slot_priorities
from utils.constants import GENERIC_ERROR
from utils.discord_text import escape_discord_text
from utils.interactions import send_ephemeral_notice
from utils.text import normalize_single_line
from utils.user import is_bot_or_system_user, lookup_guild_member, resolve_display_names
from utils.validation import is_strict_int
from views.components import edit_view_from_interaction, safe_edit_layout_view
from views.context import ViewContext, ViewContextMixin
from views.formatting import format_user_profile_link, sanitize_db_error_message
from views.interaction_auth import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    defer_and_authorize_caller_interaction,
)
from views.rotation_v2.common import (
    GuardedRotationViewMixin,
    edit_view_or_send_fallback_confirmation,
    resolve_rotation_actor,
    safe_edit_view_from_interaction,
)
from views.rotation_v2.formatting.common import (
    ROTATION_NO_LONGER_EXISTS_ERROR,
    ROTATION_VIEW_TIMEOUT_SECONDS,
)
from views.rotation_v2.formatting.errors import format_rotation_v2_error_message

logger = logging.getLogger(__name__)

_PRIORITY_EDITOR_HINT = f"Select up to {MAX_SLOT_PRIORITIES} roster members below to set this slot's priority pool."
_PRIORITY_EDITOR_TIMEOUT_NOTE = "This priority editor timed out. Run `/rotation slot priority` again to continue."


class _InvalidPrioritySelectionError(ValueError):
    """Raised when a `UserSelect` submission contains a bot, system account, or invalid ID."""


def _normalize_priority_user_ids(*, user_ids: Sequence[int]) -> tuple[int, ...]:
    """Deduplicates and validates positive integer user IDs up to the slot priority pool cap."""
    deduped = tuple(dict.fromkeys(user_ids))
    for user_id in deduped:
        if not is_strict_int(user_id) or user_id <= 0:
            raise ValueError("priority_user_ids must contain positive integer Discord user IDs")
    if len(deduped) > MAX_SLOT_PRIORITIES:
        raise ValueError(f"priority_user_ids cannot exceed {MAX_SLOT_PRIORITIES} members")
    return deduped


def _build_default_priority_values(*, user_ids: Sequence[int]) -> list[discord.SelectDefaultValue]:
    """Builds `SelectDefaultValue` entries so Discord's user selector opens pre-populated."""
    return [discord.SelectDefaultValue(id=uid, type=discord.SelectDefaultValueType.user) for uid in user_ids]


async def _resolve_selected_user_ids(
    *,
    values: Sequence[object],
    guild: discord.Guild | None,
) -> tuple[tuple[int, ...], dict[str, str]]:
    """Resolves `UserSelect` values to deduplicated user IDs and display names, rejecting bots and non-members."""
    selected_ids: list[int] = []
    seen_ids: set[int] = set()
    extracted_names: dict[str, str] = {}

    for item in values:
        # Handle raw integer or ASCII numeric string IDs first (discord.py falls back to strings if unresolved).
        raw_numeric_id: int | None
        if is_strict_int(item):
            if item <= 0:
                raise ValueError("UserSelect integer ID must be positive")
            raw_numeric_id = item
        elif isinstance(item, str) and item.isascii() and item.isdigit():
            raw_numeric_id = int(item)
            if raw_numeric_id <= 0:
                raise ValueError("UserSelect string ID must be positive")
        else:
            raw_numeric_id = None

        if raw_numeric_id is not None:
            user_id = raw_numeric_id
            resolved_item: object = item
            # Skip repeated guild lookups when the same user ID appears more than once in the payload.
            if user_id not in seen_ids:
                member = await lookup_guild_member(guild=guild, user_id=user_id)
                if member is None:
                    raise _InvalidPrioritySelectionError(f"<@{user_id}> is no longer a member of this server.")
                if is_bot_or_system_user(member):
                    raise _InvalidPrioritySelectionError(
                        "Bots and system accounts cannot be added to a slot priority list."
                    )
                resolved_item = member
        else:
            # Resolved Discord member/user objects carry bot and system flags directly.
            if is_bot_or_system_user(item):
                raise _InvalidPrioritySelectionError(
                    "Bots and system accounts cannot be added to a slot priority list."
                )
            raw_id = getattr(item, "id", None)
            if not is_strict_int(raw_id) or raw_id <= 0:
                raise TypeError(f"Unsupported UserSelect value: {type(item).__name__}")
            user_id = raw_id
            resolved_item = item

        if user_id not in seen_ids:
            seen_ids.add(user_id)
            selected_ids.append(user_id)

        raw_name = (
            getattr(resolved_item, "display_name", None)
            or getattr(resolved_item, "global_name", None)
            or getattr(resolved_item, "name", None)
        )
        normalized_name = normalize_single_line(text=raw_name) if isinstance(raw_name, str) else None
        if normalized_name is not None:
            extracted_names[str(user_id)] = normalized_name

    return tuple(selected_ids), extracted_names


def _format_priority_updated_note(*, result: UpdateSlotPrioritiesResult) -> str:
    """Formats the inline editor status line after persisting a priority pool update."""
    # Compare as sets because Discord's UserSelect does not guarantee preserving existing insertion order.
    if set(result.priority_user_ids) == set(result.previous_priority_user_ids):
        return "No changes were made."
    if not result.priority_user_ids:
        return "Cleared priority members for this slot."
    return f"Updated priority members for this slot ({len(result.priority_user_ids)}/{MAX_SLOT_PRIORITIES})."


class _SlotPriorityUserSelect(discord.ui.UserSelect["SlotPriorityEditorView"]):
    """Multi-user selector (0 to 25) pre-populated with a slot's saved priority members."""

    def __init__(self, *, priority_user_ids: Sequence[int]) -> None:
        super().__init__(
            placeholder="Select priority members (deselect all to clear)...",
            min_values=0,
            max_values=MAX_SLOT_PRIORITIES,
            default_values=_build_default_priority_values(user_ids=priority_user_ids),
        )

    def sync_selected(self, *, user_ids: Sequence[int]) -> None:
        self.default_values = _build_default_priority_values(user_ids=user_ids)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        await view.apply_selected_values(interaction=interaction, selected_values=tuple(self.values))


class _ClearSlotPrioritiesButton(discord.ui.Button["SlotPriorityEditorView"]):
    def __init__(self, *, disabled: bool) -> None:
        super().__init__(
            label="Clear Priority List",
            style=discord.ButtonStyle.secondary,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        await view.clear_priorities(interaction=interaction)


class _DoneSlotPrioritiesButton(discord.ui.Button["SlotPriorityEditorView"]):
    def __init__(self) -> None:
        super().__init__(label="Done", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        await view.close_editor(interaction=interaction)


class SlotPriorityEditorView(GuardedRotationViewMixin, ViewContextMixin, discord.ui.LayoutView):
    """Ephemeral caller-only Components V2 editor for configuring a slot's priority member pool."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        rotation: RotationRecord,
        team: RotationTeamRecord,
        slot: RotationSlotRecord,
        priority_user_ids: Sequence[int] | None = None,
        display_names: Mapping[str, str] | None = None,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        timeout: float = ROTATION_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        resolved_ids = _normalize_priority_user_ids(
            user_ids=slot.priority_user_ids if priority_user_ids is None else priority_user_ids,
        )
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.rotation = rotation
        self.rotation_id: UUID = rotation.id
        self.team = team
        self.team_id: UUID = team.id
        self.slot = slot
        self.slot_id: UUID = slot.id
        self.priority_user_ids: tuple[int, ...] = resolved_ids
        self.display_names: dict[str, str] = dict(display_names) if display_names is not None else {}
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self._init_guard_state()

        self.user_select = _SlotPriorityUserSelect(priority_user_ids=resolved_ids)
        self.clear_button = _ClearSlotPrioritiesButton(disabled=(len(resolved_ids) == 0))
        self.done_button = _DoneSlotPrioritiesButton()

        self.container: discord.ui.Container
        self.render_layout()

    def _mount_container(self, *, container: discord.ui.Container) -> None:
        self.container = container
        self.clear_items()
        self.add_item(self.container)

    def _format_header_text(
        self,
        *,
        title_suffix: str | None = None,
        note: str | None = None,
        include_hint: bool = True,
    ) -> str:
        escaped_slot = escape_discord_text(text=self.slot.name, escape_brackets=True)
        escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
        escaped_alias = escape_discord_text(text=self.rotation.alias, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.name, escape_brackets=True)
        base_heading = f"## Priority Members - {escaped_slot}"
        heading = f"{base_heading} {title_suffix}" if title_suffix else base_heading
        context_line = f"-# [{escaped_alias}] {escaped_rotation} | Team: **{escaped_team}**"

        lines = [heading, context_line]
        if note:
            lines.append(note)
        if include_hint:
            lines.append(f"\n{_PRIORITY_EDITOR_HINT}" if note else _PRIORITY_EDITOR_HINT)
        return "\n".join(lines)

    def _format_priority_members_block(self) -> str:
        count = len(self.priority_user_ids)
        section_header = f"**Current Priority Members ({count}/{MAX_SLOT_PRIORITIES})**"
        if not self.priority_user_ids:
            return f"{section_header}\n*No priority members set.*"

        rows = [
            f"• {
                format_user_profile_link(
                    user_id=uid,
                    display_name=self.display_names.get(str(uid)),
                )
            }"
            for uid in self.priority_user_ids
        ]
        return f"{section_header}\n" + "\n".join(rows)

    def _finish_terminal(self) -> None:
        # Stop listening and clear pending timeout flags so late timers cannot overwrite closed/unavailable state.
        self._mark_resolved()
        self.disable_all()
        self.stop()

    async def _snap_back_with_notice(self, *, interaction: discord.Interaction, message: str) -> None:
        # Reset default_values back to saved priority_user_ids so rejected picks snap back in Discord's UI.
        self.sync_from_state(note=None)
        await safe_edit_view_from_interaction(
            interaction=interaction,
            view=self,
            context_label="slot priority editor",
        )
        await send_ephemeral_notice(interaction=interaction, message=message)

    async def _close_permission_denied(
        self,
        *,
        interaction: discord.Interaction,
        message: str,
    ) -> None:
        self.user_select.sync_selected(user_ids=self.priority_user_ids)
        self._finish_terminal()
        self.render_layout(
            title_suffix="(Closed)",
            note=message,
            include_hint=False,
        )
        await safe_edit_view_from_interaction(
            interaction=interaction,
            view=self,
            context_label="slot priority editor",
        )
        await send_ephemeral_notice(interaction=interaction, message=message)

    async def _handle_update_error(
        self,
        *,
        interaction: discord.Interaction,
        error: RotationV2ServiceError,
    ) -> None:
        if error.code in (
            RotationV2ErrorCode.ROTATION_NOT_FOUND,
            RotationV2ErrorCode.TEAM_NOT_FOUND,
            RotationV2ErrorCode.SLOT_NOT_FOUND,
        ):
            self.user_select.sync_selected(user_ids=self.priority_user_ids)
            self._finish_terminal()
            escaped_slot = escape_discord_text(text=self.slot.name, escape_brackets=True)
            escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
            if error.code is RotationV2ErrorCode.ROTATION_NOT_FOUND:
                unavailable_message = ROTATION_NO_LONGER_EXISTS_ERROR
            elif error.code is RotationV2ErrorCode.TEAM_NOT_FOUND:
                unavailable_message = f"Team **{escaped_team}** no longer exists in this rotation."
            else:
                unavailable_message = (
                    f"Slot **{escaped_slot}** in team **{escaped_team}** no longer exists in this rotation."
                )
            self.render_unavailable_layout(message=unavailable_message)
            await safe_edit_view_from_interaction(
                interaction=interaction,
                view=self,
                context_label="slot priority editor",
            )
            await send_ephemeral_notice(interaction=interaction, message=unavailable_message)
            return

        formatted_message = format_rotation_v2_error_message(error=error)
        if error.code is RotationV2ErrorCode.PERMISSION_DENIED:
            await self._close_permission_denied(interaction=interaction, message=formatted_message)
            return

        await self._snap_back_with_notice(interaction=interaction, message=formatted_message)

    async def _persist_priority_pool(
        self,
        *,
        interaction: discord.Interaction,
        user_ids: tuple[int, ...],
        pending_names: Mapping[str, str],
    ) -> None:
        ctx = self.sync_guild_context(interaction=interaction)
        try:
            actor = await resolve_rotation_actor(server_id=ctx.guild_id, user=interaction.user)
            result = await set_slot_priorities(
                server_id=ctx.guild_id,
                actor=actor,
                rotation=RotationRef.by_id(self.rotation_id),
                slot=SlotRef.by_id(self.slot_id),
                user_ids=user_ids,
                now_utc=ctx.curr_time,
            )
        except RotationV2ServiceError as err:
            await self._handle_update_error(interaction=interaction, error=err)
            return
        except Exception as err:
            logger.exception(
                "Failed to update priorities for slot %s in rotation %s (server %s)",
                self.slot_id,
                self.rotation_id,
                ctx.guild_id,
            )
            await self._snap_back_with_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        self.rotation = result.rotation
        self.team = result.team
        self.slot = result.slot
        self.priority_user_ids = result.priority_user_ids

        # Cache selector display names only after persistence succeeds, then fill any missing names.
        for uid in result.priority_user_ids:
            uid_key = str(uid)
            if uid_key in pending_names and uid_key not in self.display_names:
                self.display_names[uid_key] = pending_names[uid_key]
        if result.priority_user_ids:
            try:
                resolved_names = await resolve_display_names(
                    guild=ctx.guild,
                    bot=ctx.bot,
                    user_ids=result.priority_user_ids,
                    existing=self.display_names,
                )
            except Exception:
                logger.warning(
                    "Failed to resolve display names after updating priorities for slot %s",
                    self.slot_id,
                    exc_info=True,
                )
            else:
                self.display_names.update(resolved_names)

        note = _format_priority_updated_note(result=result)
        self.sync_from_state(note=note)
        await edit_view_or_send_fallback_confirmation(
            interaction=interaction,
            view=self,
            context_label="slot priority editor",
            confirmation=note,
            changed=result.changed,
        )

    async def _run_priority_update(
        self,
        *,
        interaction: discord.Interaction,
        selected_values: Sequence[object],
    ) -> None:
        if self._resolved or self._is_busy:
            return

        self._is_busy = True
        try:
            guild = interaction.guild if interaction.guild is not None else self.guild
            try:
                user_ids, pending_names = await _resolve_selected_user_ids(values=selected_values, guild=guild)
            except _InvalidPrioritySelectionError as err:
                await self._snap_back_with_notice(interaction=interaction, message=str(err))
                return
            except Exception:
                # Log malformed or unexpected UserSelect payload failures and snap the UI back safely.
                logger.warning(
                    "Failed to resolve UserSelect values for slot %s in rotation %s",
                    self.slot_id,
                    self.rotation_id,
                    exc_info=True,
                )
                await self._snap_back_with_notice(interaction=interaction, message=GENERIC_ERROR)
                return

            await self._persist_priority_pool(
                interaction=interaction,
                user_ids=user_ids,
                pending_names=pending_names,
            )
        finally:
            await self._finish_busy_guard()

    async def _apply_timeout(self) -> None:
        if self._resolved:
            return
        self._finish_terminal()
        self.render_layout(
            title_suffix="(Timed Out)",
            note=_PRIORITY_EDITOR_TIMEOUT_NOTE,
            include_hint=False,
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="slot priority editor",
        )

    def render_layout(
        self,
        *,
        title_suffix: str | None = None,
        note: str | None = None,
        include_hint: bool = True,
    ) -> None:
        """Builds the Components V2 priority editor container and mounts it on this LayoutView."""
        header_text = self._format_header_text(
            title_suffix=title_suffix,
            note=note,
            include_hint=include_hint,
        )
        members_block = self._format_priority_members_block()
        container = discord.ui.Container(
            discord.ui.TextDisplay(header_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(members_block),
            discord.ui.ActionRow(self.user_select),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.clear_button, self.done_button),
            accent_color=self.embed_color,
        )
        self._mount_container(container=container)

    def render_unavailable_layout(self, *, message: str) -> None:
        """Renders the terminal unavailable state when the rotation, team, or slot was deleted."""
        container = discord.ui.Container(
            discord.ui.TextDisplay(f"## Slot Unavailable\n{message}"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.clear_button, self.done_button),
            accent_color=self.embed_color,
        )
        self._mount_container(container=container)

    def sync_from_state(
        self,
        *,
        note: str | None = None,
        rebuild: bool = True,
    ) -> None:
        """Synchronizes select defaults, Clear button state, and rendered layout with saved state."""
        self.user_select.sync_selected(user_ids=self.priority_user_ids)
        if not self._resolved:
            self.clear_button.disabled = len(self.priority_user_ids) == 0
        if rebuild:
            self.render_layout(note=note)

    async def apply_selected_values(
        self,
        *,
        interaction: discord.Interaction,
        selected_values: Sequence[object],
    ) -> None:
        """Extracts user IDs from the UserSelect payload, validates them, and persists the pool."""
        await self._run_priority_update(interaction=interaction, selected_values=selected_values)

    async def clear_priorities(self, *, interaction: discord.Interaction) -> None:
        """Clears the slot's saved priority pool when the Clear Priority List button is clicked."""
        await self._run_priority_update(interaction=interaction, selected_values=())

    async def close_editor(self, *, interaction: discord.Interaction) -> None:
        """Closes the priority editor cleanly when the Done button is clicked."""
        if self._resolved or self._is_busy:
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return

        self._finish_terminal()
        self.render_layout(
            title_suffix="(Closed)",
            note="Finished editing slot priority members.",
            include_hint=False,
        )
        await edit_view_from_interaction(interaction=interaction, view=self)

    def disable_all(self) -> None:
        """Disables every interactive control on the priority editor."""
        self.user_select.disabled = True
        self.clear_button.disabled = True
        self.done_button.disabled = True

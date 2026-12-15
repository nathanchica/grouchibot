import logging
from collections.abc import Mapping, Sequence
from typing import Final, Self
from uuid import UUID

import discord

from data.rotation.constants import MAX_SLOT_PRIORITIES
from data.rotation.models import Rotation, RotationSlot, RotationTeam
from services.context import resolve_user_target_id
from services.errors import AdminPermissionError
from services.rotation.errors import RotationError, RotationErrorCode
from services.rotation.slots import update_slot_priorities
from services.rotation.types import RotationId, RotationRef, SlotPriorityEditorData, UpdateSlotPrioritiesOutcome
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from utils.text import escape_discord_text, normalize_single_line
from utils.user import is_bot_or_system_user
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    defer_and_authorize_caller_interaction,
    edit_view_from_interaction,
    safe_edit_layout_view,
    sanitize_db_error_message,
)
from views.party.formatting import format_party_profile_link
from views.rotation.formatting.common import (
    ROTATION_NO_LONGER_EXISTS_ERROR,
    ROTATION_VIEW_TIMEOUT_SECONDS,
)
from views.rotation.formatting.errors import format_rotation_error_message

logger = logging.getLogger(__name__)

_PRIORITY_EDITOR_HINT: Final[str] = (
    f"Select up to {MAX_SLOT_PRIORITIES} permanent roster members below to set this slot's priority pool."
)
_PRIORITY_EDITOR_TIMEOUT_NOTE: Final[str] = (
    "This priority editor timed out. Run `/rotation slot priority` again to continue."
)


def _normalize_priority_user_ids(*, user_ids: Sequence[int]) -> tuple[int, ...]:
    """Deduplicates and validates positive integer user IDs up to the slot priority pool cap."""
    deduped = tuple(dict.fromkeys(user_ids))
    for user_id in deduped:
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            raise ValueError("priority_user_ids must contain positive integer Discord user IDs")
    if len(deduped) > MAX_SLOT_PRIORITIES:
        raise ValueError(f"priority_user_ids cannot exceed {MAX_SLOT_PRIORITIES} members")
    return deduped


def _build_default_priority_values(*, user_ids: Sequence[int]) -> list[discord.SelectDefaultValue]:
    """Builds `SelectDefaultValue` entries so Discord's user selector opens pre-populated."""
    # Construct user defaults directly from IDs so uncached guild members still appear pre-selected.
    return [discord.SelectDefaultValue(id=uid, type=discord.SelectDefaultValueType.user) for uid in user_ids]


def _extract_selected_user_ids(*, values: Sequence[object]) -> tuple[tuple[int, ...], dict[str, str]]:
    """Extracts deduplicated user IDs and display names from UserSelect values, rejecting bots."""
    selected_ids: list[int] = []
    seen_ids: set[int] = set()
    extracted_names: dict[str, str] = {}

    for item in values:
        # Reject bots or official system accounts upfront before calling the backend service.
        if not isinstance(item, int) and is_bot_or_system_user(item):
            raise RotationError.bot_target(user=item, action="slot_priority")

        user_id = (
            int(item) if isinstance(item, str) and item.isdigit() else resolve_user_target_id(target=item)  # type: ignore[arg-type]
        )

        if user_id not in seen_ids:
            seen_ids.add(user_id)
            selected_ids.append(user_id)

        raw_name = (
            getattr(item, "display_name", None) or getattr(item, "global_name", None) or getattr(item, "name", None)
        )
        normalized_name = normalize_single_line(text=raw_name) if isinstance(raw_name, str) else None
        if normalized_name is not None:
            extracted_names[str(user_id)] = normalized_name

    return tuple(selected_ids), extracted_names


def _format_priority_updated_note(*, outcome: UpdateSlotPrioritiesOutcome) -> str:
    """Formats the inline editor status line after persisting a priority pool update."""
    # Compare as sets because Discord's UserSelect does not guarantee preserving existing insertion order.
    if set(outcome.priority_user_ids) == set(outcome.previous_priority_user_ids):
        return "No changes were made."
    if not outcome.priority_user_ids:
        return "Cleared priority members for this slot."
    return f"Updated priority members for this slot ({len(outcome.priority_user_ids)}/{MAX_SLOT_PRIORITIES})."


class _SlotPriorityUserSelect(discord.ui.UserSelect["SlotPriorityEditorView"]):
    """Multi-user selector (0 to 25) pre-populated with a slot's saved priority members."""

    def __init__(self, *, priority_user_ids: Sequence[int]) -> None:
        super().__init__(
            placeholder="Select priority members (clear all to empty)...",
            min_values=0,
            max_values=MAX_SLOT_PRIORITIES,
            default_values=_build_default_priority_values(user_ids=priority_user_ids),
        )

    def sync_selected(self, *, user_ids: Sequence[int]) -> None:
        """Synchronizes default selections with the slot's persisted priority member IDs."""
        self.default_values = _build_default_priority_values(user_ids=user_ids)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        view._capture_message(interaction=interaction)

        # Defer immediately after verifying only the original command caller interacted with this card.
        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        await view.apply_selected_values(interaction=interaction, selected_values=tuple(self.values))


class _ClearSlotPrioritiesButton(discord.ui.Button["SlotPriorityEditorView"]):
    """One-click button that clears every priority member from the slot."""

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
    """Button that closes the priority editor and disables its controls."""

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


class SlotPriorityEditorView(ViewContextMixin, discord.ui.LayoutView):
    """Ephemeral caller-only Components V2 editor for configuring a slot's priority member pool."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        rotation: Rotation,
        team: RotationTeam,
        slot: RotationSlot,
        priority_user_ids: Sequence[int] | None = None,
        display_names: Mapping[str, str] | None = None,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        timeout: float = ROTATION_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        if rotation.id is None:
            raise ValueError("rotation.id is required for SlotPriorityEditorView")
        if team.id is None:
            raise ValueError("team.id is required for SlotPriorityEditorView")
        if slot.id is None:
            raise ValueError("slot.id is required for SlotPriorityEditorView")

        resolved_ids = _normalize_priority_user_ids(
            user_ids=slot.priority_user_ids if priority_user_ids is None else priority_user_ids,
        )
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.rotation = rotation
        self.rotation_id: RotationId = rotation.id
        self.team = team
        self.team_id: UUID = team.id
        self.slot = slot
        self.slot_id: UUID = slot.id
        self.priority_user_ids: tuple[int, ...] = resolved_ids
        self.display_names: dict[str, str] = dict(display_names) if display_names is not None else {}
        self.is_ephemeral = is_ephemeral
        self.interaction: discord.Interaction | None = interaction
        self.message: discord.Message | None = None
        self._is_busy = False
        self._terminal = False
        self._timeout_pending = False

        self.user_select = _SlotPriorityUserSelect(priority_user_ids=resolved_ids)
        self.clear_button = _ClearSlotPrioritiesButton(disabled=(len(resolved_ids) == 0))
        self.done_button = _DoneSlotPrioritiesButton()

        self.container: discord.ui.Container
        self.render_layout()

    @classmethod
    def from_editor_data(
        cls,
        *,
        view_ctx: ViewContext,
        data: SlotPriorityEditorData,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        timeout: float = ROTATION_VIEW_TIMEOUT_SECONDS,
    ) -> Self:
        """Builds a `SlotPriorityEditorView` directly from `load_slot_priority_editor` output."""
        return cls(
            view_ctx=view_ctx,
            rotation=data.rotation,
            team=data.team,
            slot=data.slot,
            priority_user_ids=data.priority_user_ids,
            display_names=data.display_names,
            is_ephemeral=is_ephemeral,
            interaction=interaction,
            timeout=timeout,
        )

    def _capture_message(self, *, interaction: discord.Interaction) -> None:
        # Store the message reference on non-ephemeral surfaces so timeout handling can disable buttons later.
        if not self.is_ephemeral and self.message is None and interaction.message is not None:
            self.message = interaction.message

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
        escaped_alias = escape_discord_text(text=self.rotation.party.alias, escape_brackets=True)
        escaped_rotation = escape_discord_text(text=self.rotation.party.name, escape_brackets=True)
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
            return f"{section_header}\n*No priority members configured.*"

        rows = [
            f"• {
                format_party_profile_link(
                    user_id=uid,
                    display_name=self.display_names.get(str(uid)),
                )
            }"
            for uid in self.priority_user_ids
        ]
        return f"{section_header}\n" + "\n".join(rows)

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
        if not self._terminal:
            self.clear_button.disabled = len(self.priority_user_ids) == 0
        if rebuild:
            self.render_layout(note=note)

    def _finish_terminal(self) -> None:
        # Stop listening and clear pending timeout flags so late timers cannot overwrite closed/unavailable state.
        self._terminal = True
        self._timeout_pending = False
        self.disable_all()
        self.stop()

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

    async def _run_priority_update(
        self,
        *,
        interaction: discord.Interaction,
        selected_values: Sequence[object],
    ) -> None:
        """Guards against concurrent edits or timeouts while applying a priority pool change."""
        if self._terminal or self._is_busy:
            return

        self._is_busy = True
        try:
            try:
                user_ids, pending_names = _extract_selected_user_ids(values=selected_values)
            except RotationError as err:
                # Bot or system user selected: snap the selector back to saved state and warn ephemerally.
                await self._handle_update_error(interaction=interaction, error=err)
                return

            await self._persist_priority_pool(
                interaction=interaction,
                user_ids=user_ids,
                pending_names=pending_names,
            )
        finally:
            self._is_busy = False
            if self._timeout_pending and not self._terminal:
                await self._apply_timeout()

    async def _persist_priority_pool(
        self,
        *,
        interaction: discord.Interaction,
        user_ids: tuple[int, ...],
        pending_names: Mapping[str, str],
    ) -> None:
        ctx = self.sync_guild_context(interaction=interaction)
        merged_existing_names = {**self.display_names, **pending_names}
        try:
            outcome = await update_slot_priorities(
                ctx=ctx,
                actor=interaction.user,
                rotation=RotationRef.by_id(self.rotation_id),
                slot_id=self.slot_id,
                user_ids=user_ids,
                existing_display_names=merged_existing_names,
            )
        except AdminPermissionError:
            await self._close_permission_denied(
                interaction=interaction,
                message=ADMIN_PERMISSION_ERROR,
            )
            return
        except RotationError as err:
            await self._handle_update_error(interaction=interaction, error=err)
            return
        except Exception as err:
            logger.exception(
                "Failed to update priorities for slot %s in rotation %s (server %s)",
                self.slot_id,
                self.rotation_id,
                ctx.guild_id,
            )
            # Snap Discord's selector UI back to saved priorities so failed submissions do not appear persisted.
            self.sync_from_state(note=None)
            await edit_view_from_interaction(interaction=interaction, view=self)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        self.rotation = outcome.rotation
        self.team = outcome.team
        self.slot = outcome.slot
        self.priority_user_ids = outcome.priority_user_ids

        # Only cache display names from the selector once persistence succeeds, letting service names win.
        for uid in outcome.priority_user_ids:
            uid_key = str(uid)
            if uid_key in pending_names and uid_key not in outcome.display_names:
                self.display_names[uid_key] = pending_names[uid_key]
        self.display_names.update(outcome.display_names)

        self.sync_from_state(note=_format_priority_updated_note(outcome=outcome))
        await edit_view_from_interaction(interaction=interaction, view=self)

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
        await edit_view_from_interaction(interaction=interaction, view=self)
        await send_ephemeral_notice(interaction=interaction, message=message)

    async def _handle_update_error(
        self,
        *,
        interaction: discord.Interaction,
        error: RotationError,
    ) -> None:
        if error.code in (
            RotationErrorCode.ROTATION_NOT_FOUND,
            RotationErrorCode.TEAM_NOT_FOUND,
            RotationErrorCode.SLOT_NOT_FOUND,
        ):
            self.user_select.sync_selected(user_ids=self.priority_user_ids)
            self._finish_terminal()
            escaped_slot = escape_discord_text(text=self.slot.name, escape_brackets=True)
            escaped_team = escape_discord_text(text=self.team.name, escape_brackets=True)
            if error.code is RotationErrorCode.ROTATION_NOT_FOUND:
                unavailable_message = ROTATION_NO_LONGER_EXISTS_ERROR
            elif error.code is RotationErrorCode.TEAM_NOT_FOUND:
                unavailable_message = f"Team **{escaped_team}** no longer exists in this rotation."
            else:
                # Render known slot and team names instead of the raw UUID captured by SlotRef.by_id.
                unavailable_message = (
                    f"Slot **{escaped_slot}** in team **{escaped_team}** no longer exists in this rotation."
                )
            self.render_unavailable_layout(message=unavailable_message)
            await edit_view_from_interaction(interaction=interaction, view=self)
            await send_ephemeral_notice(interaction=interaction, message=unavailable_message)
            return

        formatted_message = format_rotation_error_message(error=error)
        if error.code is RotationErrorCode.PERMISSION_DENIED:
            await self._close_permission_denied(interaction=interaction, message=formatted_message)
            return

        # Reset default_values back to saved priority_user_ids so rejected picks snap back in Discord's UI.
        self.sync_from_state(note=None)
        await edit_view_from_interaction(interaction=interaction, view=self)
        await send_ephemeral_notice(interaction=interaction, message=formatted_message)

    async def close_editor(self, *, interaction: discord.Interaction) -> None:
        """Closes the priority editor cleanly when the Done button is clicked."""
        if self._terminal or self._is_busy:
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

    async def _apply_timeout(self) -> None:
        if self._terminal:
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

    async def on_timeout(self) -> None:
        """Disables controls and edits the editor prompt to indicate the session timed out."""
        if self._terminal:
            return
        # Wait until an in-flight priority update finishes so timeout does not race a concurrent DB save.
        if self._is_busy:
            self._timeout_pending = True
            return
        await self._apply_timeout()

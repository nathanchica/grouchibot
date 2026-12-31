"""Persistent DynamicItem controls and Components V2 cards for rotation v2 check-ins, fills, and sticky boards."""

import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Final, Self, override
from uuid import UUID

import discord

from data.rotation_v2.types import RotationFillRequestRecord, RotationRecord
from services.rotation_v2.checkins import (
    OpenedCheckin,
    confirm_checkin,
    decline_checkin,
)
from services.rotation_v2.claims import ClaimSlotResult, get_claimable_gap_options_for_user
from services.rotation_v2.common import RotationRef
from services.rotation_v2.cover import (
    DropCoverContext,
    DropCoverResult,
    drop_cover,
    keep_cover,
    prepare_drop_cover,
)
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.sticky import ClaimableGapDescriptor
from utils.constants import GENERIC_ERROR
from utils.interactions import DeferredNoticeMode, edit_ephemeral_deferred_error, send_ephemeral_notice
from views.components import build_user_allowed_mentions, edit_view_from_interaction, safe_edit_layout_view
from views.context import ViewContext, ViewContextMixin
from views.formatting import sanitize_db_error_message
from views.interaction_auth import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    defer_and_authorize_caller_interaction,
    defer_and_authorize_guild_user_interaction,
)
from views.rotation_v2.claim_view import RotationClaimView
from views.rotation_v2.common import (
    GuardedRotationViewMixin,
    build_interaction_membership_snapshot,
    edit_view_or_send_fallback_confirmation,
    get_rotation_v2_view_runtime,
    invoke_optional_view_callback,
    resolve_rotation_actor,
    resolve_rotation_embed_color,
    resolve_rotation_v2_dispatcher,
    safe_edit_view_from_interaction,
)
from views.rotation_v2.formatting.common import ROTATION_DELETE_TIMEOUT_SECONDS, ROTATION_EMBED_COLOR
from views.rotation_v2.formatting.errors import format_rotation_v2_error_message
from views.rotation_v2.formatting.shifts import (
    format_checkin_confirmed_card,
    format_checkin_declined_card,
    format_checkin_prompt_card,
    format_claim_completed_card,
    format_cover_drop_confirm_text,
    format_cover_dropped_card,
    format_cover_kept_card,
    format_fill_request_card,
    format_sticky_board_card,
)

logger = logging.getLogger(__name__)


def _parse_multi_team_flag(raw: str | None) -> bool:
    return raw == "1"


def _format_multi_team_flag(has_multiple_teams: bool) -> str:
    return "1" if has_multiple_teams else "0"


async def _edit_resolved_source_message(
    *,
    interaction: discord.Interaction,
    card_text: str,
    context_label: str,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> None:
    resolved_view = StaticShiftCardView(card_text=card_text, embed_color=embed_color)
    await edit_view_or_send_fallback_confirmation(
        interaction=interaction,
        view=resolved_view,
        context_label=context_label,
        confirmation=card_text,
    )


async def _handle_shift_button_error(
    *,
    interaction: discord.Interaction,
    error: Exception,
    context_label: str,
    deferred_mode: DeferredNoticeMode,
) -> None:
    if isinstance(error, RotationV2ServiceError):
        message = format_rotation_v2_error_message(error=error)
    else:
        logger.exception("Failed handling %s", context_label)
        message = sanitize_db_error_message(err=error, fallback=GENERIC_ERROR)

    if deferred_mode is DeferredNoticeMode.EPHEMERAL_THINKING:
        await edit_ephemeral_deferred_error(interaction=interaction, message=message)
    else:
        await send_ephemeral_notice(interaction=interaction, message=message)


async def _send_deferred_ephemeral_shift_view[ViewT: discord.ui.LayoutView](
    *,
    interaction: discord.Interaction,
    build_view: Callable[[], ViewT],
    context_label: str,
) -> tuple[ViewT, discord.InteractionMessage] | None:
    """Builds a LayoutView and replaces an `EPHEMERAL_THINKING` response, handling normal failures."""
    view: ViewT | None = None
    # Replace the deferred thinking response; route normal failures through the error helper
    # while letting cancellations propagate after stopping the view.
    try:
        view = build_view()
        sent = await interaction.edit_original_response(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except Exception as err:
        if view is not None:
            view.stop()
        await _handle_shift_button_error(
            interaction=interaction,
            error=err,
            context_label=context_label,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        )
        return None
    except BaseException:
        if view is not None:
            view.stop()
        raise
    return view, sent


async def _open_claim_prompt(
    *,
    interaction: discord.Interaction,
    rotation_id: UUID,
    has_multiple_teams: bool,
    empty_message: str,
    context_label: str,
    fill_request_id: UUID | None = None,
) -> None:
    if not await defer_and_authorize_guild_user_interaction(
        interaction=interaction,
        deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
    ):
        return
    guild = interaction.guild
    if guild is None:
        return

    try:
        options = await get_claimable_gap_options_for_user(
            server_id=guild.id,
            rotation=RotationRef.by_id(rotation_id),
            user_id=interaction.user.id,
        )
    except Exception as err:
        await _handle_shift_button_error(
            interaction=interaction,
            error=err,
            context_label=context_label,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        )
        return

    if fill_request_id is not None:
        options = tuple(opt for opt in options if opt.gap.fill_request_id == fill_request_id)
    if not options:
        await edit_ephemeral_deferred_error(
            interaction=interaction,
            message=empty_message,
        )
        return

    embed_color = await resolve_rotation_embed_color(server_id=guild.id)
    rendered = await _send_deferred_ephemeral_shift_view(
        interaction=interaction,
        build_view=lambda: RotationClaimView(
            view_ctx=ViewContext.from_interaction(interaction=interaction, embed_color=embed_color),
            rotation_id=rotation_id,
            options=options,
            has_multiple_teams=has_multiple_teams,
            interaction=interaction,
        ),
        context_label=context_label,
    )
    if rendered is not None:
        claim_view, sent = rendered
        claim_view.message = sent


class _ConfirmDropCoverButton(discord.ui.Button["CoverDropConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Confirm Drop", style=discord.ButtonStyle.danger)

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

        await view.confirm_drop(interaction=interaction)


class _CancelDropCoverButton(discord.ui.Button["CoverDropConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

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

        await view.cancel_drop(interaction=interaction)


def _build_dynamic_action_row(
    *buttons: discord.ui.DynamicItem[discord.ui.Button[Any]],
) -> discord.ui.ActionRow[discord.ui.LayoutView]:
    # DynamicItem stubs inherit Item[View | LayoutView], so construct the row untyped before adding items.
    row: discord.ui.ActionRow[Any] = discord.ui.ActionRow()
    for button in buttons:
        row.add_item(button)
    return row


def build_checkin_prompt_view(
    *,
    rotation: RotationRecord,
    opened: OpenedCheckin,
    has_multiple_teams: bool = False,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> tuple[discord.ui.LayoutView, discord.AllowedMentions]:
    """Builds a persistent check-in prompt LayoutView and its assigned-player `AllowedMentions`."""
    view = CheckinPromptView(
        rotation=rotation,
        opened=opened,
        has_multiple_teams=has_multiple_teams,
        embed_color=embed_color,
    )
    return view, view.allowed_mentions


def build_checkin_resolved_view(
    *,
    card_text: str,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> discord.ui.LayoutView:
    """Builds a non-pinging resolved check-in card."""
    return StaticShiftCardView(card_text=card_text, embed_color=embed_color)


def build_fill_resolved_view(
    *,
    card_text: str,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> discord.ui.LayoutView:
    """Builds a non-pinging resolved cover or fill card."""
    return StaticShiftCardView(card_text=card_text, embed_color=embed_color)


def build_claim_completed_view(
    *,
    result: ClaimSlotResult,
    has_multiple_teams: bool = False,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> discord.ui.LayoutView:
    """Builds a non-pinging public claim completion card."""
    return StaticShiftCardView(
        card_text=format_claim_completed_card(
            result=result,
            has_multiple_teams=has_multiple_teams,
        ),
        embed_color=embed_color,
    )


def build_fill_request_prompt_view(
    *,
    rotation: RotationRecord,
    fill_request: RotationFillRequestRecord,
    slot_name: str,
    team_name: str,
    ping_user_ids: Sequence[int],
    remaining_candidate_count: int = 0,
    has_multiple_teams: bool = False,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> tuple[discord.ui.LayoutView, discord.AllowedMentions]:
    """Builds a persistent Needs Cover or OPEN gap fill card and its candidate `AllowedMentions`."""
    view = FillRequestPromptView(
        rotation=rotation,
        fill_request=fill_request,
        slot_name=slot_name,
        team_name=team_name,
        ping_user_ids=ping_user_ids,
        remaining_candidate_count=remaining_candidate_count,
        has_multiple_teams=has_multiple_teams,
        embed_color=embed_color,
    )
    return view, view.allowed_mentions


def build_sticky_board_view(
    *,
    rotation: RotationRecord,
    claimable_gaps: Sequence[ClaimableGapDescriptor],
    has_multiple_teams: bool = False,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> discord.ui.LayoutView:
    """Builds the channel sticky claim board LayoutView with a persistent Claim button when gaps exist."""
    return StickyBoardView(
        rotation=rotation,
        claimable_gaps=claimable_gaps,
        has_multiple_teams=has_multiple_teams,
        embed_color=embed_color,
    )


class CheckinConfirmButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"^rot2:ci:confirm:(?P<id>[0-9a-f]{32})(?::(?P<mt>[01]))?$",
):
    """Persistent Confirm button for a 2-stage rotation v2 shift check-in prompt."""

    def __init__(self, *, checkin_id: UUID, has_multiple_teams: bool = False) -> None:
        mt_flag = _format_multi_team_flag(has_multiple_teams)
        super().__init__(
            discord.ui.Button(
                label="Confirm",
                style=discord.ButtonStyle.success,
                custom_id=f"rot2:ci:confirm:{checkin_id.hex}:{mt_flag}",
            )
        )
        self.checkin_id = checkin_id
        self.has_multiple_teams = has_multiple_teams

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> Self:
        return cls(
            checkin_id=UUID(hex=match.group("id")),
            has_multiple_teams=_parse_multi_team_flag(match.group("mt")),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await defer_and_authorize_guild_user_interaction(
            interaction=interaction,
            deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
        ):
            return
        guild = interaction.guild
        if guild is None:
            return

        runtime = get_rotation_v2_view_runtime()
        try:
            actor = await resolve_rotation_actor(server_id=guild.id, user=interaction.user)
            result = await confirm_checkin(
                server_id=guild.id,
                actor=actor,
                checkin_id=self.checkin_id,
                dispatcher=runtime.dispatcher,
            )
        except Exception as err:
            await _handle_shift_button_error(
                interaction=interaction,
                error=err,
                context_label=f"check-in confirm {self.checkin_id}",
                deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
            )
            return

        embed_color = await resolve_rotation_embed_color(server_id=guild.id)
        await _edit_resolved_source_message(
            interaction=interaction,
            card_text=format_checkin_confirmed_card(
                result=result,
                has_multiple_teams=self.has_multiple_teams,
            ),
            context_label=f"check-in confirm {self.checkin_id}",
            embed_color=embed_color,
        )
        await invoke_optional_view_callback(
            callback=runtime.on_checkin_confirmed,
            interaction=interaction,
            result=result,
            label="check-in confirmed",
        )


class CheckinDeclineButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"^rot2:ci:decline:(?P<id>[0-9a-f]{32})(?::(?P<mt>[01]))?$",
):
    """Persistent Can't Make It button for a 2-stage rotation v2 shift check-in prompt."""

    def __init__(self, *, checkin_id: UUID, has_multiple_teams: bool = False) -> None:
        mt_flag = _format_multi_team_flag(has_multiple_teams)
        super().__init__(
            discord.ui.Button(
                label="Can't Make It",
                style=discord.ButtonStyle.danger,
                custom_id=f"rot2:ci:decline:{checkin_id.hex}:{mt_flag}",
            )
        )
        self.checkin_id = checkin_id
        self.has_multiple_teams = has_multiple_teams

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> Self:
        return cls(
            checkin_id=UUID(hex=match.group("id")),
            has_multiple_teams=_parse_multi_team_flag(match.group("mt")),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await defer_and_authorize_guild_user_interaction(
            interaction=interaction,
            deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
        ):
            return
        guild = interaction.guild
        if guild is None:
            return

        runtime = get_rotation_v2_view_runtime()
        try:
            actor = await resolve_rotation_actor(server_id=guild.id, user=interaction.user)
            result = await decline_checkin(
                server_id=guild.id,
                actor=actor,
                checkin_id=self.checkin_id,
                membership=build_interaction_membership_snapshot(
                    guild=guild,
                    server_id=guild.id,
                    user=interaction.user,
                ),
                dispatcher=runtime.dispatcher,
            )
        except Exception as err:
            await _handle_shift_button_error(
                interaction=interaction,
                error=err,
                context_label=f"check-in decline {self.checkin_id}",
                deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
            )
            return

        embed_color = await resolve_rotation_embed_color(server_id=guild.id)
        await _edit_resolved_source_message(
            interaction=interaction,
            card_text=format_checkin_declined_card(
                result=result,
                has_multiple_teams=self.has_multiple_teams,
            ),
            context_label=f"check-in decline {self.checkin_id}",
            embed_color=embed_color,
        )
        await invoke_optional_view_callback(
            callback=runtime.on_checkin_declined,
            interaction=interaction,
            result=result,
            label="check-in declined",
        )


class FillKeepButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"^rot2:fill:keep:(?P<id>[0-9a-f]{32})(?::(?P<mt>[01]))?$",
):
    """Persistent Keep button letting the active holder cancel their `Needs Cover` search."""

    def __init__(self, *, fill_request_id: UUID, has_multiple_teams: bool = False) -> None:
        mt_flag = _format_multi_team_flag(has_multiple_teams)
        super().__init__(
            discord.ui.Button(
                label="Keep",
                style=discord.ButtonStyle.primary,
                custom_id=f"rot2:fill:keep:{fill_request_id.hex}:{mt_flag}",
            )
        )
        self.fill_request_id = fill_request_id
        self.has_multiple_teams = has_multiple_teams

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> Self:
        return cls(
            fill_request_id=UUID(hex=match.group("id")),
            has_multiple_teams=_parse_multi_team_flag(match.group("mt")),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await defer_and_authorize_guild_user_interaction(
            interaction=interaction,
            deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
        ):
            return
        guild = interaction.guild
        if guild is None:
            return

        runtime = get_rotation_v2_view_runtime()
        try:
            actor = await resolve_rotation_actor(server_id=guild.id, user=interaction.user)
            result = await keep_cover(
                server_id=guild.id,
                actor=actor,
                fill_request_id=self.fill_request_id,
                dispatcher=runtime.dispatcher,
            )
        except Exception as err:
            await _handle_shift_button_error(
                interaction=interaction,
                error=err,
                context_label=f"cover keep {self.fill_request_id}",
                deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
            )
            return

        embed_color = await resolve_rotation_embed_color(server_id=guild.id)
        await _edit_resolved_source_message(
            interaction=interaction,
            card_text=format_cover_kept_card(
                result=result,
                has_multiple_teams=self.has_multiple_teams,
            ),
            context_label=f"cover keep {self.fill_request_id}",
            embed_color=embed_color,
        )
        await invoke_optional_view_callback(
            callback=runtime.on_cover_kept,
            interaction=interaction,
            result=result,
            label="cover kept",
        )


class CoverDropConfirmView(GuardedRotationViewMixin, ViewContextMixin, discord.ui.LayoutView):
    """Ephemeral caller-only confirmation prompt opened before dropping a `Needs Cover` shift."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        context: DropCoverContext,
        source_message: discord.Message | None = None,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_dropped: Callable[[discord.Interaction, DropCoverResult], Awaitable[None]] | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        timeout: float = ROTATION_DELETE_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.context = context
        self.source_message = source_message
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.on_dropped = on_dropped
        self.dispatcher = dispatcher
        self._init_guard_state()

        self.confirm_button = _ConfirmDropCoverButton()
        self.cancel_button = _CancelDropCoverButton()
        self.container: discord.ui.Container
        self.render_prompt_layout()

    def _mount_text_layout(self, *, content: str, include_controls: bool = True) -> None:
        items: list[discord.ui.Item] = [discord.ui.TextDisplay(content)]
        if include_controls:
            items.append(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
            items.append(discord.ui.ActionRow(self.confirm_button, self.cancel_button))
        self.container = discord.ui.Container(*items, accent_color=self.embed_color)
        self.clear_items()
        self.add_item(self.container)

    def _finish_with_content(self, *, content: str) -> None:
        self._mark_resolved()
        self.disable_all()
        self.stop()
        self._mount_text_layout(content=content, include_controls=False)

    async def _edit_source_fill_card(self, *, card_text: str) -> None:
        if self.source_message is None:
            return
        resolved_view = build_fill_resolved_view(card_text=card_text, embed_color=self.embed_color)
        try:
            await self.source_message.edit(
                view=resolved_view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.NotFound, discord.HTTPException):
            logger.debug(
                "Could not update source fill card %s after cover drop",
                getattr(self.source_message, "id", None),
            )

    def _shift_remains_active_message(self) -> str:
        if self.author_id == self.context.fill_request.holder_user_id:
            return "Your shift is still active."
        return "The shift is still active."

    async def _apply_timeout(self) -> None:
        if self._resolved:
            return
        self._mark_resolved()
        self.disable_all()
        self._mount_text_layout(
            content=f"## Drop Timed Out\n{self._shift_remains_active_message()}",
            include_controls=False,
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="cover drop confirmation",
        )

    def render_prompt_layout(self) -> None:
        """Builds and mounts the Drop confirmation prompt."""
        team_name = self.context.team_name if self.context.has_multiple_teams else None
        prompt = format_cover_drop_confirm_text(
            fill_request=self.context.fill_request,
            slot_name=self.context.slot.name,
            team_name=team_name,
        )
        self._mount_text_layout(content=f"## Confirm Drop\n{prompt}")

    def disable_all(self) -> None:
        """Disables both confirmation buttons."""
        self.confirm_button.disabled = True
        self.cancel_button.disabled = True

    async def confirm_drop(self, *, interaction: discord.Interaction) -> None:
        """Drops the active `Needs Cover` shift, updates both cards, and notifies runtime hooks."""
        if self._resolved or self._is_busy:
            return

        self._is_busy = True
        try:
            ctx = self.sync_guild_context(interaction=interaction)
            try:
                actor = await resolve_rotation_actor(server_id=ctx.guild_id, user=interaction.user)
                result = await drop_cover(
                    server_id=ctx.guild_id,
                    actor=actor,
                    fill_request_id=self.context.fill_request.id,
                    now_utc=ctx.curr_time,
                    membership=build_interaction_membership_snapshot(
                        guild=ctx.guild,
                        server_id=ctx.guild_id,
                        user=interaction.user,
                    ),
                    dispatcher=resolve_rotation_v2_dispatcher(dispatcher=self.dispatcher),
                )
            except RotationV2ServiceError as err:
                formatted = format_rotation_v2_error_message(error=err)
                self._finish_with_content(content=f"## Drop Unavailable\n{formatted}")
                await safe_edit_view_from_interaction(
                    interaction=interaction,
                    view=self,
                    context_label="cover drop confirmation",
                )
                return
            except Exception as err:
                logger.exception(
                    "Failed dropping cover request %s in server %s",
                    self.context.fill_request.id,
                    ctx.guild_id,
                )
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                )
                return

            dropped_card = format_cover_dropped_card(
                result=result,
                dropped_by_user_id=interaction.user.id,
                has_multiple_teams=self.context.has_multiple_teams,
            )
            self._finish_with_content(content=dropped_card)
            await edit_view_or_send_fallback_confirmation(
                interaction=interaction,
                view=self,
                context_label="cover drop confirmation",
                confirmation=dropped_card,
            )
            await self._edit_source_fill_card(card_text=dropped_card)
            callback = (
                self.on_dropped if self.on_dropped is not None else get_rotation_v2_view_runtime().on_cover_dropped
            )
            await invoke_optional_view_callback(
                callback=callback,
                interaction=interaction,
                result=result,
                label="cover dropped",
            )
        finally:
            await self._finish_busy_guard()

    async def cancel_drop(self, *, interaction: discord.Interaction) -> None:
        """Cancels the drop confirmation without releasing the shift."""
        if self._resolved or self._is_busy:
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return
        self._finish_with_content(content=f"## Drop Cancelled\n{self._shift_remains_active_message()}")
        await edit_view_from_interaction(interaction=interaction, view=self)


class FillDropButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"^rot2:fill:drop:(?P<id>[0-9a-f]{32})(?::[01])?$",
):
    """Persistent Drop button opening an ephemeral confirmation prompt for authorized users."""

    def __init__(self, *, fill_request_id: UUID) -> None:
        super().__init__(
            discord.ui.Button(
                label="Drop",
                style=discord.ButtonStyle.danger,
                custom_id=f"rot2:fill:drop:{fill_request_id.hex}",
            )
        )
        self.fill_request_id = fill_request_id

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> Self:
        return cls(fill_request_id=UUID(hex=match.group("id")))

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await defer_and_authorize_guild_user_interaction(
            interaction=interaction,
            deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
        ):
            return
        guild = interaction.guild
        if guild is None:
            return

        try:
            actor = await resolve_rotation_actor(server_id=guild.id, user=interaction.user)
            drop_ctx = await prepare_drop_cover(
                server_id=guild.id,
                actor=actor,
                fill_request_id=self.fill_request_id,
            )
        except Exception as err:
            await _handle_shift_button_error(
                interaction=interaction,
                error=err,
                context_label=f"cover drop prepare {self.fill_request_id}",
                deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
            )
            return

        embed_color = await resolve_rotation_embed_color(server_id=guild.id)
        rendered = await _send_deferred_ephemeral_shift_view(
            interaction=interaction,
            build_view=lambda: CoverDropConfirmView(
                view_ctx=ViewContext.from_interaction(interaction=interaction, embed_color=embed_color),
                context=drop_ctx,
                source_message=interaction.message,
                interaction=interaction,
            ),
            context_label=f"cover drop confirm {self.fill_request_id}",
        )
        if rendered is not None:
            confirm_view, sent = rendered
            confirm_view.message = sent


class FillClaimButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"^rot2:fill:claim:(?P<rot>[0-9a-f]{32}):(?P<fill>[0-9a-f]{32})(?::(?P<mt>[01]))?$",
):
    """Persistent Claim button attached to an individual fill or `Needs Cover` card."""

    def __init__(
        self,
        *,
        rotation_id: UUID,
        fill_request_id: UUID,
        has_multiple_teams: bool = False,
    ) -> None:
        mt_flag = _format_multi_team_flag(has_multiple_teams)
        super().__init__(
            discord.ui.Button(
                label="Claim",
                style=discord.ButtonStyle.success,
                custom_id=f"rot2:fill:claim:{rotation_id.hex}:{fill_request_id.hex}:{mt_flag}",
            )
        )
        self.rotation_id = rotation_id
        self.fill_request_id = fill_request_id
        self.has_multiple_teams = has_multiple_teams

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> Self:
        return cls(
            rotation_id=UUID(hex=match.group("rot")),
            fill_request_id=UUID(hex=match.group("fill")),
            has_multiple_teams=_parse_multi_team_flag(match.group("mt")),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await _open_claim_prompt(
            interaction=interaction,
            rotation_id=self.rotation_id,
            has_multiple_teams=self.has_multiple_teams,
            empty_message="You can't claim that opening right now.",
            context_label=f"fill claim options {self.fill_request_id}",
            fill_request_id=self.fill_request_id,
        )


class StickyClaimButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"^rot2:sticky:claim:(?P<rot>[0-9a-f]{32})(?::(?P<mt>[01]))?$",
):
    """Persistent Claim button attached to a rotation channel's sticky claim board."""

    def __init__(self, *, rotation_id: UUID, has_multiple_teams: bool = False) -> None:
        mt_flag = _format_multi_team_flag(has_multiple_teams)
        super().__init__(
            discord.ui.Button(
                label="Claim",
                style=discord.ButtonStyle.success,
                custom_id=f"rot2:sticky:claim:{rotation_id.hex}:{mt_flag}",
            )
        )
        self.rotation_id = rotation_id
        self.has_multiple_teams = has_multiple_teams

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> Self:
        return cls(
            rotation_id=UUID(hex=match.group("rot")),
            has_multiple_teams=_parse_multi_team_flag(match.group("mt")),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await _open_claim_prompt(
            interaction=interaction,
            rotation_id=self.rotation_id,
            has_multiple_teams=self.has_multiple_teams,
            empty_message="There are no active or imminent openings you can claim right now.",
            context_label=f"sticky claim options {self.rotation_id}",
        )


class StaticShiftCardView(discord.ui.LayoutView):
    """Static non-pinging Components V2 card for resolved check-in, cover, fill, and claim messages."""

    def __init__(
        self,
        *,
        card_text: str,
        embed_color: int = ROTATION_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.embed_color = embed_color
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(card_text),
            accent_color=self.embed_color,
        )
        self.add_item(self.container)


class CheckinPromptView(discord.ui.LayoutView):
    """Persistent 2-stage shift check-in card with Confirm and Can't Make It buttons."""

    def __init__(
        self,
        *,
        rotation: RotationRecord,
        opened: OpenedCheckin,
        has_multiple_teams: bool = False,
        embed_color: int = ROTATION_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.rotation = rotation
        self.opened = opened
        self.has_multiple_teams = has_multiple_teams
        self.embed_color = embed_color

        card_text = format_checkin_prompt_card(
            rotation=rotation,
            opened=opened,
            has_multiple_teams=has_multiple_teams,
        )
        self.allowed_mentions = build_user_allowed_mentions(user_ids=(opened.checkin.user_id,))
        self.confirm_button = CheckinConfirmButton(
            checkin_id=opened.checkin.id,
            has_multiple_teams=has_multiple_teams,
        )
        self.decline_button = CheckinDeclineButton(
            checkin_id=opened.checkin.id,
            has_multiple_teams=has_multiple_teams,
        )
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(card_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            _build_dynamic_action_row(self.confirm_button, self.decline_button),
            accent_color=self.embed_color,
        )
        self.add_item(self.container)


class FillRequestPromptView(discord.ui.LayoutView):
    """Persistent fill/cover card mounting Claim (always) plus Keep/Drop for holder-backed cover."""

    def __init__(
        self,
        *,
        rotation: RotationRecord,
        fill_request: RotationFillRequestRecord,
        slot_name: str,
        team_name: str,
        ping_user_ids: Sequence[int],
        remaining_candidate_count: int = 0,
        has_multiple_teams: bool = False,
        embed_color: int = ROTATION_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.rotation = rotation
        self.fill_request = fill_request
        self.has_multiple_teams = has_multiple_teams
        self.embed_color = embed_color

        content = format_fill_request_card(
            rotation=rotation,
            fill_request=fill_request,
            slot_name=slot_name,
            team_name=team_name,
            ping_user_ids=ping_user_ids,
            remaining_candidate_count=remaining_candidate_count,
            has_multiple_teams=has_multiple_teams,
        )
        self.allowed_mentions = (
            build_user_allowed_mentions(user_ids=content.mention_user_ids)
            if content.mention_user_ids
            else discord.AllowedMentions.none()
        )

        self.claim_button = FillClaimButton(
            rotation_id=rotation.id,
            fill_request_id=fill_request.id,
            has_multiple_teams=has_multiple_teams,
        )
        buttons: list[discord.ui.DynamicItem[discord.ui.Button[Any]]] = [self.claim_button]
        self.keep_button: FillKeepButton | None = None
        self.drop_button: FillDropButton | None = None
        # Only holder-backed Needs Cover searches expose Keep and Drop controls.
        if fill_request.holder_user_id is not None:
            self.keep_button = FillKeepButton(
                fill_request_id=fill_request.id,
                has_multiple_teams=has_multiple_teams,
            )
            self.drop_button = FillDropButton(fill_request_id=fill_request.id)
            buttons.extend((self.keep_button, self.drop_button))

        self.container = discord.ui.Container(
            discord.ui.TextDisplay(content.text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            _build_dynamic_action_row(*buttons),
            accent_color=self.embed_color,
        )
        self.add_item(self.container)


class StickyBoardView(discord.ui.LayoutView):
    """Channel sticky claim board displaying up to 25 active/imminent openings."""

    def __init__(
        self,
        *,
        rotation: RotationRecord,
        claimable_gaps: Sequence[ClaimableGapDescriptor],
        has_multiple_teams: bool = False,
        embed_color: int = ROTATION_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.rotation = rotation
        self.claimable_gaps = tuple(claimable_gaps)
        self.has_multiple_teams = has_multiple_teams
        self.embed_color = embed_color

        card_text = format_sticky_board_card(
            rotation=rotation,
            claimable_gaps=self.claimable_gaps,
            has_multiple_teams=has_multiple_teams,
        )
        items: list[discord.ui.Item] = [discord.ui.TextDisplay(card_text)]
        self.claim_button: StickyClaimButton | None = None
        if self.claimable_gaps:
            self.claim_button = StickyClaimButton(
                rotation_id=rotation.id,
                has_multiple_teams=has_multiple_teams,
            )
            items.append(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
            items.append(_build_dynamic_action_row(self.claim_button))

        self.container = discord.ui.Container(*items, accent_color=self.embed_color)
        self.add_item(self.container)


ROTATION_V2_DYNAMIC_ITEMS: Final[tuple[type[discord.ui.DynamicItem[Any]], ...]] = (
    CheckinConfirmButton,
    CheckinDeclineButton,
    FillKeepButton,
    FillDropButton,
    FillClaimButton,
    StickyClaimButton,
)

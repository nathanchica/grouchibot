"""Ephemeral caller-only interactive flow for claiming OPEN or Needs Cover rotation v2 gaps."""

import logging
from collections.abc import Awaitable, Callable, Sequence
from uuid import UUID

import discord

from services.rotation_v2.claims import ClaimableGapOption, ClaimSlotResult, claim_slot_gap
from services.rotation_v2.common import RotationRef, SlotRef
from services.rotation_v2.constants import MAX_SHIFT_BLOCKS, MAX_STICKY_DISPLAY_GAPS
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.shift_helpers import parse_claim_duration_blocks
from utils.constants import GENERIC_ERROR
from utils.interactions import DeferredNoticeMode, send_deferred_ephemeral_notice, send_ephemeral_notice
from utils.validation import is_strict_int
from views.components import edit_view_from_interaction, safe_edit_layout_view
from views.context import ViewContext, ViewContextMixin
from views.formatting import sanitize_db_error_message
from views.interaction_auth import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    defer_and_authorize_caller_interaction,
    precheck_interaction_guild_caller,
)
from views.rotation_v2.common import (
    GuardedRotationViewMixin,
    build_interaction_membership_snapshot,
    edit_view_or_send_fallback_confirmation,
    get_rotation_v2_view_runtime,
    invoke_optional_view_callback,
    resolve_rotation_actor,
    resolve_rotation_v2_dispatcher,
    safe_edit_view_from_interaction,
)
from views.rotation_v2.formatting.common import (
    ROTATION_MODAL_TIMEOUT_SECONDS,
    ROTATION_VIEW_TIMEOUT_SECONDS,
    format_rotation_block_duration,
    format_rotation_slot_label,
    format_rotation_time_range,
)
from views.rotation_v2.formatting.errors import format_rotation_v2_error_message
from views.rotation_v2.formatting.shifts import format_claim_completed_card, format_claim_gap_option_text

logger = logging.getLogger(__name__)

_CURATED_CLAIM_BLOCK_STEPS: tuple[int, ...] = (
    1,
    2,
    3,
    4,
    5,
    6,
    7,
    8,
    9,
    10,
    12,
    14,
    16,
    18,
    20,
    22,
    24,
    26,
    28,
    30,
    32,
    34,
)
_MAX_SELECT_OPTIONS = 25
_ROTATION_TERMINAL_CLAIM_ERROR_CODES: frozenset[RotationV2ErrorCode] = frozenset(
    {
        RotationV2ErrorCode.ROTATION_NOT_FOUND,
        RotationV2ErrorCode.ROTATION_NOT_RUNNING,
    }
)
_GAP_TERMINAL_CLAIM_ERROR_CODES: frozenset[RotationV2ErrorCode] = frozenset(
    {
        RotationV2ErrorCode.CLAIM_ALREADY_HOLDER,
        RotationV2ErrorCode.CLAIM_GAP_UNAVAILABLE,
        RotationV2ErrorCode.CLAIM_WINDOW_NOT_IMMINENT,
        RotationV2ErrorCode.FILL_REQUEST_NOT_FOUND,
        RotationV2ErrorCode.SLOT_NOT_FOUND,
    }
)


def _build_gap_select_options(
    *,
    options: Sequence[ClaimableGapOption],
    selected_index: int,
    has_multiple_teams: bool,
) -> list[discord.SelectOption]:
    select_options: list[discord.SelectOption] = []
    for idx, opt in enumerate(options):
        label, description = format_claim_gap_option_text(
            option=opt,
            has_multiple_teams=has_multiple_teams,
        )
        select_options.append(
            discord.SelectOption(
                label=label,
                value=str(idx),
                description=description,
                default=(idx == selected_index),
            )
        )
    return select_options


class _ClaimGapSelect(discord.ui.Select["RotationClaimView"]):
    def __init__(
        self,
        *,
        options: Sequence[ClaimableGapOption],
        selected_index: int,
        has_multiple_teams: bool,
    ) -> None:
        super().__init__(
            placeholder="Select an open slot...",
            min_values=1,
            max_values=1,
            options=_build_gap_select_options(
                options=options,
                selected_index=selected_index,
                has_multiple_teams=has_multiple_teams,
            ),
        )

    def sync_options(
        self,
        *,
        options: Sequence[ClaimableGapOption],
        selected_index: int,
        has_multiple_teams: bool,
    ) -> None:
        self.options = _build_gap_select_options(
            options=options,
            selected_index=selected_index,
            has_multiple_teams=has_multiple_teams,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None or not self.values:
            return
        view._capture_message(interaction=interaction)

        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        if view.is_resolved or view.is_busy or view.is_finished():
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return

        try:
            idx = int(self.values[0])
        except ValueError:
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return
        view.select_gap(index=idx)
        await edit_view_from_interaction(interaction=interaction, view=view)


class _ClaimDurationSelect(discord.ui.Select["RotationClaimView"]):
    def __init__(self, *, max_blocks: int, selected_blocks: int) -> None:
        super().__init__(
            placeholder="How long can you cover?",
            min_values=1,
            max_values=1,
            options=build_claim_duration_options(max_blocks=max_blocks, selected_blocks=selected_blocks),
        )

    def sync_options(self, *, max_blocks: int, selected_blocks: int) -> None:
        self.options = build_claim_duration_options(max_blocks=max_blocks, selected_blocks=selected_blocks)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None or not self.values:
            return
        view._capture_message(interaction=interaction)

        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        if view.is_resolved or view.is_busy or view.is_finished():
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return

        try:
            blocks = int(self.values[0])
        except ValueError:
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return
        view.select_duration(block_count=blocks)
        await edit_view_from_interaction(interaction=interaction, view=view)


class _ClaimConfirmButton(discord.ui.Button["RotationClaimView"]):
    def __init__(self) -> None:
        super().__init__(label="Claim", style=discord.ButtonStyle.success)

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

        await view.execute_claim(interaction=interaction, block_count=view.selected_blocks)


class _ClaimCustomDurationButton(discord.ui.Button["RotationClaimView"]):
    def __init__(self) -> None:
        super().__init__(label="Custom Duration", style=discord.ButtonStyle.secondary)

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

        if view.is_resolved or view.is_finished():
            await send_ephemeral_notice(
                interaction=interaction,
                message="This claim prompt has already closed or expired.",
            )
            return
        if view.is_busy:
            await send_ephemeral_notice(
                interaction=interaction,
                message="A claim is already in progress. Wait for it to finish.",
            )
            return

        # Open the modal directly with zero DB calls.
        modal = ClaimCustomDurationModal(claim_view=view, author_id=view.author_id)
        await interaction.response.send_modal(modal)


class _ClaimCancelButton(discord.ui.Button["RotationClaimView"]):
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

        await view.cancel_claim(interaction=interaction)


def build_claim_duration_options(*, max_blocks: int, selected_blocks: int) -> list[discord.SelectOption]:
    """Builds 1..25 sorted duration `SelectOption` entries covering `1..max_blocks`."""
    if not is_strict_int(max_blocks) or not (1 <= max_blocks <= MAX_SHIFT_BLOCKS):
        raise ValueError(f"max_blocks must be between 1 and {MAX_SHIFT_BLOCKS}")

    if max_blocks <= _MAX_SELECT_OPTIONS:
        block_values = list(range(1, max_blocks + 1))
    else:
        values_set = {step for step in _CURATED_CLAIM_BLOCK_STEPS if step < max_blocks}
        values_set.add(max_blocks)
        if is_strict_int(selected_blocks) and 1 <= selected_blocks <= max_blocks:
            values_set.add(selected_blocks)
        block_values = sorted(values_set)[:_MAX_SELECT_OPTIONS]

    options: list[discord.SelectOption] = []
    for block_count in block_values:
        duration_label = format_rotation_block_duration(block_count=block_count)
        label = f"{duration_label} (Full opening)" if block_count == max_blocks and max_blocks > 1 else duration_label
        options.append(
            discord.SelectOption(
                label=label,
                value=str(block_count),
                default=(block_count == selected_blocks),
            )
        )
    return options


class ClaimCustomDurationModal(discord.ui.Modal):
    """Zero-DB modal letting a player type an exact claim duration (e.g. `1h 30m`)."""

    def __init__(
        self,
        *,
        claim_view: "RotationClaimView",
        author_id: int,
        timeout: float = ROTATION_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(title="Custom Claim Duration", timeout=timeout)
        self.claim_view = claim_view
        self.author_id = author_id
        self.duration_input = discord.ui.TextInput(
            placeholder="e.g. 30m, 1h, 2h 30m",
            required=True,
            max_length=32,
        )
        self.duration_label = discord.ui.Label(
            text="Duration",
            description="At least 30m. Rounded down to full 30m blocks.",
            component=self.duration_input,
        )
        self.add_item(self.duration_label)

    async def on_submit(self, interaction: discord.Interaction, /) -> None:
        if not await precheck_interaction_guild_caller(
            interaction=interaction,
            author_id=self.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
        ):
            return

        try:
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
        except discord.HTTPException:
            logger.exception(
                "Failed to defer custom claim duration modal in server %s",
                getattr(interaction.guild, "id", None),
            )
            return
        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=self.author_id,
            caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
            deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
        ):
            return

        if self.claim_view.is_resolved:
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=(
                    "This claim prompt has expired or already finished. "
                    "Click **Claim** on the board or fill card to try again."
                ),
                deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
            )
            return
        if self.claim_view.is_busy:
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message="A claim is already in progress. Wait for it to finish.",
                deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
            )
            return

        try:
            blocks = parse_claim_duration_blocks(raw_duration=self.duration_input.value)
        except RotationV2ServiceError as err:
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_v2_error_message(error=err),
                deferred_mode=DeferredNoticeMode.MESSAGE_UPDATE,
            )
            return

        await self.claim_view.execute_claim(interaction=interaction, block_count=blocks)


class RotationClaimView(GuardedRotationViewMixin, ViewContextMixin, discord.ui.LayoutView):
    """Ephemeral caller-only view for choosing an open gap and duration before claiming."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        rotation_id: UUID,
        options: Sequence[ClaimableGapOption],
        has_multiple_teams: bool = False,
        initial_option_index: int = 0,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_claimed: Callable[[discord.Interaction, ClaimSlotResult], Awaitable[None]] | None = None,
        dispatcher: RotationEffectDispatcher | None = None,
        timeout: float = ROTATION_VIEW_TIMEOUT_SECONDS,
    ) -> None:
        capped_options = tuple(options)[:MAX_STICKY_DISPLAY_GAPS]
        if not capped_options:
            raise ValueError("options must contain at least one claimable gap")
        if not is_strict_int(initial_option_index) or not (0 <= initial_option_index < len(capped_options)):
            raise ValueError("initial_option_index is out of range")

        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.rotation_id = rotation_id
        self.options: tuple[ClaimableGapOption, ...] = capped_options
        self.has_multiple_teams = has_multiple_teams
        self.selected_index = initial_option_index
        self.selected_blocks = capped_options[initial_option_index].max_claimable_blocks
        self.is_ephemeral = is_ephemeral
        self.interaction = interaction
        self.on_claimed = on_claimed
        self.dispatcher = dispatcher
        self._init_guard_state()

        self.gap_select: _ClaimGapSelect | None = (
            _ClaimGapSelect(
                options=self.options,
                selected_index=self.selected_index,
                has_multiple_teams=self.has_multiple_teams,
            )
            if len(self.options) > 1
            else None
        )
        self.duration_select = _ClaimDurationSelect(
            max_blocks=self.selected_option.max_claimable_blocks,
            selected_blocks=self.selected_blocks,
        )
        self.claim_button = _ClaimConfirmButton()
        self.custom_duration_button = _ClaimCustomDurationButton()
        self.cancel_button = _ClaimCancelButton()
        self.container: discord.ui.Container
        self.render_layout()

    def _finish_with_content(self, *, content: str) -> None:
        self._mark_resolved()
        self.disable_all()
        self.stop()
        self._mount_content(content=content, include_controls=False)

    def _mount_content(self, *, content: str, include_controls: bool) -> None:
        items: list[discord.ui.Item] = [discord.ui.TextDisplay(content)]
        if include_controls:
            if self.gap_select is not None:
                items.append(discord.ui.ActionRow(self.gap_select))
            items.append(discord.ui.ActionRow(self.duration_select))
            items.append(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
            items.append(
                discord.ui.ActionRow(
                    self.claim_button,
                    self.custom_duration_button,
                    self.cancel_button,
                )
            )
        self.container = discord.ui.Container(*items, accent_color=self.embed_color)
        self.clear_items()
        self.add_item(self.container)

    def _sync_selects(self) -> None:
        if self.gap_select is not None:
            self.gap_select.sync_options(
                options=self.options,
                selected_index=self.selected_index,
                has_multiple_teams=self.has_multiple_teams,
            )
        self.duration_select.sync_options(
            max_blocks=self.selected_option.max_claimable_blocks,
            selected_blocks=self.selected_blocks,
        )

    async def _apply_timeout(self) -> None:
        if self._resolved:
            return
        self._mark_resolved()
        self.disable_all()
        self._mount_content(
            content=(
                "## Claim Timed Out\nThis claim prompt expired. Click **Claim** on the board or fill card to try again."
            ),
            include_controls=False,
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="rotation claim prompt",
        )

    @property
    def selected_option(self) -> ClaimableGapOption:
        """Returns the currently selected `ClaimableGapOption`."""
        return self.options[self.selected_index]

    @property
    def is_resolved(self) -> bool:
        """Returns True once this claim prompt completed, cancelled, timed out, or closed."""
        return self._resolved

    @property
    def is_busy(self) -> bool:
        """Returns True while a claim request from this prompt is currently in flight."""
        return self._is_busy

    def select_gap(self, *, index: int) -> None:
        """Selects a different claimable gap and resets the duration to its full length."""
        if self._resolved or self._is_busy or not (0 <= index < len(self.options)):
            return
        self.selected_index = index
        self.selected_blocks = self.options[index].max_claimable_blocks
        self._sync_selects()
        self.render_layout()

    def select_duration(self, *, block_count: int) -> None:
        """Updates the selected block duration within the active gap's maximum ceiling."""
        max_blocks = self.selected_option.max_claimable_blocks
        if self._resolved or self._is_busy or not (1 <= block_count <= max_blocks):
            return
        self.selected_blocks = block_count
        self._sync_selects()
        self.render_layout()

    def render_layout(self) -> None:
        """Builds and mounts the claim selection prompt for the currently chosen gap and duration."""
        option = self.selected_option
        gap = option.gap
        slot_label = format_rotation_slot_label(
            slot_name=gap.slot_name,
            team_name=gap.team_name if self.has_multiple_teams else None,
        )
        window = format_rotation_time_range(start_utc=gap.gap_start_utc, end_utc=gap.gap_end_utc)
        max_label = format_rotation_block_duration(block_count=option.max_claimable_blocks)
        selected_label = format_rotation_block_duration(block_count=self.selected_blocks)
        badge = "`[Needs Cover]`" if gap.is_needs_cover else "`OPEN`"
        content = (
            f"## Claim Slot - {slot_label}\n"
            f"Status: {badge} • Window: {window}\n"
            f"Selected duration: **{selected_label}** (max **{max_label}**)\n"
            "-# Claims lock only the blocks you select and bypass saved availability or opt-outs."
        )
        self._mount_content(content=content, include_controls=True)

    async def execute_claim(
        self,
        *,
        interaction: discord.Interaction,
        block_count: int,
    ) -> None:
        """Submits the selected claim to `claim_slot_gap` and handles recoverable vs terminal errors."""
        if self._resolved or self._is_busy:
            return

        self._is_busy = True
        try:
            ctx = self.sync_guild_context(interaction=interaction)
            gap = self.selected_option.gap
            try:
                actor = await resolve_rotation_actor(server_id=ctx.guild_id, user=interaction.user)
                result = await claim_slot_gap(
                    server_id=ctx.guild_id,
                    actor=actor,
                    rotation=RotationRef.by_id(self.rotation_id),
                    block_count=block_count,
                    slot=SlotRef.by_id(gap.slot_id),
                    fill_request_id=gap.fill_request_id,
                    gap_start_utc=gap.gap_start_utc,
                    now_utc=ctx.curr_time,
                    membership=build_interaction_membership_snapshot(
                        guild=ctx.guild,
                        server_id=ctx.guild_id,
                        user=interaction.user,
                    ),
                    dispatcher=resolve_rotation_v2_dispatcher(dispatcher=self.dispatcher),
                )
            except RotationV2ServiceError as err:
                is_terminal = err.code in _ROTATION_TERMINAL_CLAIM_ERROR_CODES or (
                    err.code in _GAP_TERMINAL_CLAIM_ERROR_CODES and len(self.options) == 1
                )
                if is_terminal:
                    self._finish_with_content(
                        content=f"## Opening Unavailable\n{format_rotation_v2_error_message(error=err)}"
                    )
                    await safe_edit_view_from_interaction(
                        interaction=interaction,
                        view=self,
                        context_label="rotation claim prompt",
                    )
                    return
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=format_rotation_v2_error_message(error=err),
                )
                return
            except Exception as err:
                logger.exception(
                    "Failed to claim slot %s in rotation %s (server %s)",
                    gap.slot_id,
                    self.rotation_id,
                    ctx.guild_id,
                )
                await send_ephemeral_notice(
                    interaction=interaction,
                    message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
                )
                return

            completed_card = format_claim_completed_card(
                result=result,
                has_multiple_teams=self.has_multiple_teams,
            )
            self._finish_with_content(content=completed_card)
            await edit_view_or_send_fallback_confirmation(
                interaction=interaction,
                view=self,
                context_label="rotation claim prompt",
                confirmation=completed_card,
            )
            callback = (
                self.on_claimed if self.on_claimed is not None else get_rotation_v2_view_runtime().on_slot_claimed
            )
            await invoke_optional_view_callback(
                callback=callback,
                interaction=interaction,
                result=result,
                label="slot claimed",
            )
        finally:
            await self._finish_busy_guard()

    async def cancel_claim(self, *, interaction: discord.Interaction) -> None:
        """Cancels the claim prompt cleanly."""
        if self._resolved or self._is_busy:
            if interaction.response.is_done() is not True:
                await interaction.response.defer()
            return
        self._finish_with_content(content="## Claim Cancelled\nNo slot was claimed.")
        await edit_view_from_interaction(interaction=interaction, view=self)

    def disable_all(self) -> None:
        """Disables all interactive controls on the claim prompt."""
        if self.gap_select is not None:
            self.gap_select.disabled = True
        self.duration_select.disabled = True
        self.claim_button.disabled = True
        self.custom_duration_button.disabled = True
        self.cancel_button.disabled = True

"""Static Components V2 LayoutViews for `/rotation slot assign`, `unassign`, and `swap`."""

import discord

from services.rotation.types import (
    AssignRotationSlotOutcome,
    SwapRotationSlotsOutcome,
    UnassignRotationSlotOutcome,
)
from views.common import build_user_allowed_mentions
from views.rotation.formatting.common import ROTATION_EMBED_COLOR
from views.rotation.formatting.overrides import (
    build_rotation_slots_swapped_sections,
    format_rotation_slot_assigned_card,
    format_rotation_slot_unassigned_card,
)


class RotationSlotAssignedView(discord.ui.LayoutView):
    """Static public announcement card shown when a running rotation slot is manually assigned."""

    def __init__(
        self,
        *,
        outcome: AssignRotationSlotOutcome,
        embed_color: int = ROTATION_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.outcome = outcome
        self.embed_color = embed_color

        card_text = format_rotation_slot_assigned_card(outcome=outcome)
        # Only ping the assigned player when the shift starts immediately or within the 15m check-in lead window.
        if outcome.should_ping_target and f"<@{outcome.target_user_id}>" in card_text:
            self.allowed_mentions = build_user_allowed_mentions(user_ids=(outcome.target_user_id,))
        else:
            self.allowed_mentions = discord.AllowedMentions.none()

        self.container = discord.ui.Container(
            discord.ui.TextDisplay(card_text),
            accent_color=self.embed_color,
        )
        self.add_item(self.container)


class RotationSlotUnassignedView(discord.ui.LayoutView):
    """Static non-pinging public announcement card shown when a running rotation slot is unassigned."""

    def __init__(
        self,
        *,
        outcome: UnassignRotationSlotOutcome,
        embed_color: int = ROTATION_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.outcome = outcome
        self.embed_color = embed_color

        card_text = format_rotation_slot_unassigned_card(outcome=outcome)
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(card_text),
            accent_color=self.embed_color,
        )
        self.add_item(self.container)


class RotationSlotsSwappedView(discord.ui.LayoutView):
    """Static public announcement card shown when two running rotation slots are swapped or moved."""

    def __init__(
        self,
        *,
        outcome: SwapRotationSlotsOutcome,
        embed_color: int = ROTATION_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.outcome = outcome
        self.embed_color = embed_color

        sections = build_rotation_slots_swapped_sections(outcome=outcome)
        # Allow pings strictly for the actively swapped holders rendered in the summary, never displaced users.
        surviving_mentions = tuple(
            uid for uid in dict.fromkeys(outcome.mention_user_ids) if f"<@{uid}>" in sections.summary_text
        )
        self.allowed_mentions = build_user_allowed_mentions(user_ids=surviving_mentions)

        container_items: list[discord.ui.Item] = [discord.ui.TextDisplay(sections.summary_text)]
        if sections.displaced_text:
            container_items.extend(
                (
                    discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                    discord.ui.TextDisplay(sections.displaced_text),
                )
            )

        self.container = discord.ui.Container(
            *container_items,
            accent_color=self.embed_color,
        )
        self.add_item(self.container)


def build_rotation_slot_assigned_view(
    *,
    outcome: AssignRotationSlotOutcome,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> tuple[discord.ui.LayoutView, discord.AllowedMentions]:
    """Builds the public `/rotation slot assign` LayoutView and its conditional target `AllowedMentions`."""
    view = RotationSlotAssignedView(outcome=outcome, embed_color=embed_color)
    return view, view.allowed_mentions


def build_rotation_slot_unassigned_view(
    *,
    outcome: UnassignRotationSlotOutcome,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> discord.ui.LayoutView:
    """Builds the non-pinging public `/rotation slot unassign` LayoutView."""
    return RotationSlotUnassignedView(outcome=outcome, embed_color=embed_color)


def build_rotation_slots_swapped_view(
    *,
    outcome: SwapRotationSlotsOutcome,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> tuple[discord.ui.LayoutView, discord.AllowedMentions]:
    """Builds the public `/rotation slot swap` LayoutView and its active-holder-only `AllowedMentions`."""
    view = RotationSlotsSwappedView(outcome=outcome, embed_color=embed_color)
    return view, view.allowed_mentions

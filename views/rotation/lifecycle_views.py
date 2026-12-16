"""Static Components V2 LayoutViews for `/rotation start` and `/rotation stop` announcements."""

from collections.abc import Sequence

import discord

from services.rotation.types import StartRotationOutcome, StopRotationOutcome
from views.rotation.formatting.common import (
    MAX_DISCORD_ALLOWED_USER_MENTIONS,
    ROTATION_EMBED_COLOR,
)
from views.rotation.formatting.lifecycle import (
    build_rotation_started_sections,
    format_rotation_stopped_card,
)


class RotationStartedView(discord.ui.LayoutView):
    """Static public announcement card shown when a rotation starts."""

    def __init__(
        self,
        *,
        outcome: StartRotationOutcome,
        embed_color: int = ROTATION_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.outcome = outcome
        self.embed_color = embed_color

        # Build budgeted sections first so allowed_mentions matches only rendered holder pings.
        sections = build_rotation_started_sections(outcome=outcome)
        self.allowed_mentions = _build_start_allowed_mentions(mention_user_ids=sections.mention_user_ids)

        container_items: list[discord.ui.Item] = [
            discord.ui.TextDisplay(sections.header_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(sections.assignments_text),
        ]
        if sections.warnings_text is not None:
            container_items.extend(
                (
                    discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                    discord.ui.TextDisplay(sections.warnings_text),
                )
            )

        self.container = discord.ui.Container(
            *container_items,
            accent_color=self.embed_color,
        )
        self.add_item(self.container)


class RotationStoppedView(discord.ui.LayoutView):
    """Static non-pinging public confirmation card shown when a rotation stops."""

    def __init__(
        self,
        *,
        outcome: StopRotationOutcome,
        embed_color: int = ROTATION_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.outcome = outcome
        self.embed_color = embed_color
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(format_rotation_stopped_card(outcome=outcome)),
            accent_color=self.embed_color,
        )
        self.add_item(self.container)


def _build_start_allowed_mentions(*, mention_user_ids: Sequence[int]) -> discord.AllowedMentions:
    """Builds a user-only `AllowedMentions` allowlist capped at Discord's 100-user maximum."""
    deduped = tuple(dict.fromkeys(mention_user_ids))[:MAX_DISCORD_ALLOWED_USER_MENTIONS]
    if not deduped:
        return discord.AllowedMentions.none()
    return discord.AllowedMentions(
        users=[discord.Object(id=uid) for uid in deduped],
        roles=False,
        everyone=False,
        replied_user=False,
    )


def build_rotation_started_view(
    *,
    outcome: StartRotationOutcome,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> tuple[discord.ui.LayoutView, discord.AllowedMentions]:
    """Builds the public `/rotation start` LayoutView and its explicit holder `AllowedMentions`."""
    view = RotationStartedView(outcome=outcome, embed_color=embed_color)
    return view, view.allowed_mentions


def build_rotation_stopped_view(
    *,
    outcome: StopRotationOutcome,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> discord.ui.LayoutView:
    """Builds the non-pinging public `/rotation stop` LayoutView."""
    return RotationStoppedView(outcome=outcome, embed_color=embed_color)

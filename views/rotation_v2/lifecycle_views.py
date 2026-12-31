"""Static Components V2 LayoutViews for rotation v2 start and stop announcements."""

import discord

from services.rotation_v2.lifecycle import StartRotationResult, StopRotationResult
from views.components import build_user_allowed_mentions
from views.rotation_v2.formatting.common import ROTATION_EMBED_COLOR
from views.rotation_v2.formatting.lifecycle import (
    build_rotation_started_sections,
    format_rotation_stopped_card,
)


def build_rotation_started_view(
    *,
    result: StartRotationResult,
    has_multiple_teams: bool | None = None,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> tuple[discord.ui.LayoutView, discord.AllowedMentions]:
    """Builds the public `/rotation start` LayoutView and its explicit holder `AllowedMentions`."""
    view = RotationStartedView(
        result=result,
        has_multiple_teams=has_multiple_teams,
        embed_color=embed_color,
    )
    return view, view.allowed_mentions


def build_rotation_stopped_view(
    *,
    result: StopRotationResult,
    embed_color: int = ROTATION_EMBED_COLOR,
) -> discord.ui.LayoutView:
    """Builds the non-pinging public `/rotation stop` LayoutView."""
    return RotationStoppedView(result=result, embed_color=embed_color)


class RotationStartedView(discord.ui.LayoutView):
    """Static public announcement card shown when a rotation v2 schedule starts."""

    def __init__(
        self,
        *,
        result: StartRotationResult,
        has_multiple_teams: bool | None = None,
        embed_color: int = ROTATION_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.result = result
        self.embed_color = embed_color

        # Build budgeted sections first so allowed_mentions matches only rendered holder pings.
        sections = build_rotation_started_sections(
            result=result,
            has_multiple_teams=has_multiple_teams,
        )
        self.allowed_mentions = build_user_allowed_mentions(user_ids=sections.mention_user_ids)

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
    """Static non-pinging public confirmation card shown when a rotation v2 schedule stops."""

    def __init__(
        self,
        *,
        result: StopRotationResult,
        embed_color: int = ROTATION_EMBED_COLOR,
    ) -> None:
        super().__init__(timeout=None)
        self.result = result
        self.embed_color = embed_color
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(format_rotation_stopped_card(result=result)),
            accent_color=self.embed_color,
        )
        self.add_item(self.container)

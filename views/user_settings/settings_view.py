import discord

from domain.server_config.constants import DEFAULT_EMBED_COLOR
from services.user_settings.types import UserSettingsSnapshot
from views.user_settings.formatting import format_timezone_setting_display


class UserSettingsView(discord.ui.LayoutView):
    """Read-only ephemeral settings card displaying personal settings and slash edit hints."""

    def __init__(
        self,
        *,
        snapshot: UserSettingsSnapshot,
        embed_color: int = DEFAULT_EMBED_COLOR.hex_value,
    ) -> None:
        super().__init__(timeout=None)
        self.snapshot = snapshot
        self.embed_color = embed_color
        self.container = self._build_container()
        self.add_item(self.container)

    def _build_container(self) -> discord.ui.Container:
        header_text = "## Your Settings\nThese personal preferences apply across all servers."
        timezone_display = format_timezone_setting_display(timezone_info=self.snapshot.timezone_info)
        if self.snapshot.timezone_info is None:
            timezone_hint = "-# Use `/settings timezone <timezone>` to set your timezone."
        else:
            timezone_hint = "-# Use `/settings timezone <timezone>` to edit, or `/settings timezone clear` to unset."
        return discord.ui.Container(
            discord.ui.TextDisplay(header_text),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.TextDisplay(f"**Timezone**\n{timezone_display}\n{timezone_hint}"),
            accent_color=self.embed_color,
        )

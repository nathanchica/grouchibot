import logging
import time

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db import DEFAULT_EMBED_COLOR, modify_user_fame

logger = logging.getLogger(__name__)

FAME_EMBED_COLOR = DEFAULT_EMBED_COLOR.hex_value
FAME_ACTION_BUTTON_TIMEOUT = 300.0
FAME_ACTION_PROMPT = "-# Join in:"
GENERIC_FAME_ERROR = "Something went wrong. Please try again later."
MAX_FAME_MESSAGE_LENGTH = 140

_SUPPORTED_ACTIONS = {"raise", "drop"}
_BUTTON_CONFIG: dict[str, tuple[str, discord.ButtonStyle]] = {
    "raise": ("Give fame", discord.ButtonStyle.success),
}


def format_action_headline(
    *,
    actor: discord.User | discord.Member,
    target: discord.Member,
    action_past: str,
) -> str:
    """Formats the shared fame action headline used in embeds and layout cards."""
    return f"{actor.mention} has {action_past} {target.mention}'s level of fame!"


def format_action_message(message: str) -> str:
    """Formats an optional user fame message as a quoted heading."""
    lines = message.splitlines()
    if not lines:
        return ""
    if len(lines) == 1:
        return f'### "{lines[0]}"'
    formatted = [f'### "{lines[0]}']
    formatted.extend(f"### {line}" for line in lines[1:-1])
    formatted.append(f'### {lines[-1]}"')
    return "\n".join(formatted)


class FameActionView(discord.ui.LayoutView):
    """Components V2 card for raise/drop fame actions, with an optional Give fame button on raise."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase,
        actor: discord.User | discord.Member,
        target: discord.Member,
        action: str,
        action_past: str,
        delta: int,
        message: str | None = None,
        embed_color: int = FAME_EMBED_COLOR,
        timeout: float = FAME_ACTION_BUTTON_TIMEOUT,
    ):
        if action not in _SUPPORTED_ACTIONS:
            raise ValueError(f"Unsupported fame button action: {action!r}")

        button_spec = _BUTTON_CONFIG.get(action)
        super().__init__(timeout=timeout if button_spec is not None else None)
        self.db = db
        self.target_id = target.id
        self.action = action
        self.delta = delta
        self._deadline = time.monotonic() + timeout
        self.message: discord.Message | discord.WebhookMessage | None = None

        self.action_button: discord.ui.Button | None = None
        self.prompt_display: discord.ui.TextDisplay | None = None
        if button_spec is not None:
            label, style = button_spec
            self.action_button = discord.ui.Button(label=label, style=style)
            self.action_button.callback = self._on_action_button_click
            self.prompt_display = discord.ui.TextDisplay(FAME_ACTION_PROMPT)

        self.text_display = discord.ui.TextDisplay(
            format_action_headline(actor=actor, target=target, action_past=action_past)
        )
        normalized_message = message.strip() if message is not None else None
        self.message_display: discord.ui.TextDisplay | None = (
            discord.ui.TextDisplay(format_action_message(normalized_message)) if normalized_message else None
        )
        section_items: list[discord.ui.TextDisplay] = [self.text_display]
        if self.message_display is not None:
            section_items.append(self.message_display)

        self.thumbnail = discord.ui.Thumbnail(target.display_avatar.url)
        self.header_section = discord.ui.Section(
            *section_items,
            accessory=self.thumbnail,
        )

        container_items: list[discord.ui.Item] = [self.header_section]
        if self.prompt_display is not None and self.action_button is not None:
            container_items.extend(
                [
                    discord.ui.Separator(visible=False, spacing=discord.SeparatorSpacing.small),
                    self.prompt_display,
                    discord.ui.ActionRow(self.action_button),
                ]
            )

        self.container = discord.ui.Container(
            *container_items,
            accent_color=embed_color,
        )
        self.add_item(self.container)

    async def _disable_button_on_message(self) -> None:
        """Disables the action button and updates the original message if available."""
        if self.action_button is None:
            return
        self.action_button.disabled = True
        if self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except discord.NotFound:
            logger.debug("Fame message %s was deleted before button timeout edit", getattr(self.message, "id", None))
        except discord.HTTPException as err:
            logger.warning("Failed to disable expired fame button (status=%s)", err.status)

    async def on_timeout(self) -> None:
        """Disables the button once the 5-minute window elapses."""
        await self._disable_button_on_message()

    async def _on_action_button_click(self, interaction: discord.Interaction) -> None:
        """Handles another user clicking the button to raise or drop the target's fame."""
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            self.stop()
            await interaction.response.send_message(
                "This fame button has expired.",
                ephemeral=True,
            )
            if not self.action_button.disabled:
                await self._disable_button_on_message()
            return

        # Keep the timeout pinned to the original 5-minute message deadline instead of resetting on each click.
        self.timeout = remaining

        if not interaction.guild:
            await interaction.response.send_message(
                "This button can only be used within a server.",
                ephemeral=True,
            )
            return

        if interaction.user.id == self.target_id:
            await interaction.response.send_message(
                f"You cannot {self.action} your own fame!",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            result = await modify_user_fame(
                db=self.db,
                server_id=str(interaction.guild.id),
                giver_id=str(interaction.user.id),
                receiver_id=str(self.target_id),
                amount=self.delta,
            )
        except Exception:
            logger.exception("Failed to %s fame for user %s via button", self.action, self.target_id)
            await interaction.followup.send(GENERIC_FAME_ERROR, ephemeral=True)
            return

        await interaction.followup.send(result.message, ephemeral=True)

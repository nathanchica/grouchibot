import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Self, override

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db import DEFAULT_EMBED_COLOR, FameSource, TimeoutLookupError, fetch_active_timeout, modify_user_fame
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from utils.text import escape_discord_text, normalize_single_line
from utils.timeouts import format_timeout_notice

logger = logging.getLogger(__name__)

FAME_EMBED_COLOR = DEFAULT_EMBED_COLOR.hex_value
FAME_ACTION_BUTTON_TTL = timedelta(hours=24)
FAME_ACTION_PROMPT = "-# Join in:"
GENERIC_FAME_ERROR = GENERIC_ERROR
MAX_FAME_MESSAGE_LENGTH = 140

_SUPPORTED_ACTIONS = {"raise", "drop"}
_BUTTON_CONFIG: dict[str, tuple[str, discord.ButtonStyle, int, FameSource]] = {
    "raise": ("Give fame", discord.ButtonStyle.success, 1, FameSource.GIVE_FAME_BUTTON),
}


def _get_message_created_at(message: object) -> datetime | None:
    """Returns the UTC creation timestamp of a Discord message."""
    created_at = getattr(message, "created_at", None)
    if isinstance(created_at, datetime):
        return created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=UTC)
    message_id = getattr(message, "id", None)
    if isinstance(message_id, int) and not isinstance(message_id, bool):
        return discord.utils.snowflake_time(message_id)
    return None


def format_action_headline(
    *,
    actor: discord.User | discord.Member,
    target: discord.Member,
    action_past: str,
) -> str:
    """Formats the shared fame action headline used in embeds and layout cards."""
    return f"{actor.mention} has {action_past} {target.mention}'s level of fame!"


def format_action_message(message: str) -> str:
    """Formats an optional user fame message as an escaped single-line quoted heading."""
    normalized = normalize_single_line(text=message)
    if not normalized:
        return ""
    escaped = escape_discord_text(text=normalized)
    return f'### "{escaped}"'


class GiveFameButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"fame:(?P<action>raise):(?P<target_id>[0-9]+):(?P<actor_id>[0-9]+)",
):
    """Persistent button allowing other users to join in on a fame raise card once within 24 hours."""

    def __init__(
        self,
        *,
        target_id: int,
        actor_id: int,
        action: str = "raise",
        db: AsyncIOMotorDatabase | None = None,
        disabled: bool = False,
        ttl: timedelta = FAME_ACTION_BUTTON_TTL,
    ):
        button_spec = _BUTTON_CONFIG.get(action)
        if button_spec is None:
            raise ValueError(f"Unsupported fame button action: {action!r}")

        label, style, delta, source = button_spec
        super().__init__(
            discord.ui.Button(
                label=label,
                style=style,
                custom_id=f"fame:{action}:{target_id}:{actor_id}",
                disabled=disabled,
            )
        )
        self.db = db
        self.target_id = target_id
        self.actor_id = actor_id
        self.action = action
        self.delta = delta
        self.source = source
        self.ttl = ttl

    @property
    def label(self) -> str | None:
        return self.item.label

    @property
    def style(self) -> discord.ButtonStyle:
        return self.item.style

    @property
    def disabled(self) -> bool:
        return self.item.disabled

    @disabled.setter
    def disabled(self, value: bool) -> None:
        self.item.disabled = value

    @classmethod
    @override
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match: re.Match[str],
    ) -> Self:
        """Reconstructs a GiveFameButton instance from a persisted Discord component interaction."""
        action = match.group("action")
        target_id = int(match.group("target_id"))
        actor_id = int(match.group("actor_id"))
        disabled = bool(getattr(item, "disabled", False))
        db = getattr(interaction.client, "db", None)
        return cls(
            db=db,
            target_id=target_id,
            actor_id=actor_id,
            action=action,
            disabled=disabled,
        )

    async def _handle_expired_click(self, interaction: discord.Interaction) -> None:
        """Replies ephemerally that the button expired and disables it on the card."""
        self.disabled = True
        await interaction.response.send_message(
            "This fame button has expired.",
            ephemeral=True,
        )
        if self.view is not None and interaction.message is not None:
            try:
                await interaction.message.edit(view=self.view)
            except discord.NotFound:
                logger.debug(
                    "Fame message %s was deleted before expired button edit",
                    getattr(interaction.message, "id", None),
                )
            except discord.HTTPException as err:
                logger.warning("Failed to disable expired fame button (status=%s)", err.status)

    async def callback(self, interaction: discord.Interaction) -> None:
        """Handles a user clicking the button to give fame once within the 24-hour window."""
        if not interaction.guild:
            await interaction.response.send_message(
                "This button can only be used within a server.",
                ephemeral=True,
            )
            return

        if interaction.message is None:
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_FAME_ERROR)
            return

        db = self.db if self.db is not None else getattr(interaction.client, "db", None)
        try:
            timeout = await fetch_active_timeout(
                db=db,
                guild_id=interaction.guild.id,
                user_id=interaction.user.id,
            )
        except TimeoutLookupError:
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_FAME_ERROR)
            return
        if timeout is not None:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_timeout_notice(expires_at=timeout.expires_at),
            )
            return

        created_at = _get_message_created_at(interaction.message)
        if created_at is not None and datetime.now(UTC) - created_at >= self.ttl:
            await self._handle_expired_click(interaction)
            return

        if interaction.user.id == self.target_id:
            await interaction.response.send_message(
                f"You cannot {self.action} your own fame!",
                ephemeral=True,
            )
            return

        if interaction.user.id == self.actor_id:
            await interaction.response.send_message(
                "You already gave fame when running this command!",
                ephemeral=True,
            )
            return

        if db is None:
            logger.error("Database unavailable when handling %s button click", self.custom_id)
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_FAME_ERROR)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            result = await modify_user_fame(
                db=db,
                server_id=str(interaction.guild.id),
                giver_id=str(interaction.user.id),
                receiver_id=str(self.target_id),
                amount=self.delta,
                source=self.source,
                source_id=str(interaction.message.id),
            )
        except Exception:
            logger.exception("Failed to %s fame for user %s via button", self.action, self.target_id)
            await interaction.followup.send(GENERIC_FAME_ERROR, ephemeral=True)
            return

        await interaction.followup.send(result.message, ephemeral=True)


class FameActionView(discord.ui.LayoutView):
    """Components V2 card for raise/drop fame actions, with a persistent 24h Give fame button on raise."""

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
        button_ttl: timedelta = FAME_ACTION_BUTTON_TTL,
    ):
        if action not in _SUPPORTED_ACTIONS:
            raise ValueError(f"Unsupported fame button action: {action!r}")

        button_spec = _BUTTON_CONFIG.get(action)
        super().__init__(timeout=None)
        self.db = db
        self.target_id = target.id
        self.actor_id = actor.id
        self.action = action
        self.delta = delta
        self.message: discord.Message | discord.WebhookMessage | None = None

        self.action_button: GiveFameButton | None = None
        self.prompt_display: discord.ui.TextDisplay | None = None
        if button_spec is not None:
            self.action_button = GiveFameButton(
                db=db,
                target_id=target.id,
                actor_id=actor.id,
                action=action,
                ttl=button_ttl,
            )
            self.prompt_display = discord.ui.TextDisplay(FAME_ACTION_PROMPT)

        self.text_display = discord.ui.TextDisplay(
            format_action_headline(actor=actor, target=target, action_past=action_past)
        )
        normalized_message = normalize_single_line(text=message) if message is not None else None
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

import logging
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Self, override

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db import (
    DEFAULT_EMBED_COLOR,
    DuplicateFameActionError,
    FameError,
    FameSource,
    SelfFameError,
    TimeoutLookupError,
    fetch_active_timeout,
    get_fame_card,
    modify_users_fame,
)
from db.models import validate_fame_card_id
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from utils.text import escape_discord_text, format_english_list, normalize_single_line
from utils.timeouts import format_timeout_notice

logger = logging.getLogger(__name__)

FAME_EMBED_COLOR = DEFAULT_EMBED_COLOR.hex_value
FAME_ACTION_BUTTON_TTL = timedelta(hours=24)
FAME_ACTION_PROMPT = "-# Join in:"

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


def format_target_mentions(*, targets: Sequence[discord.Member | discord.User]) -> str:
    """Formats one or more target user mentions as a natural English list."""
    if not targets:
        raise ValueError("targets must contain at least one target")
    return format_english_list(items=[target.mention for target in targets])


def format_action_headline(
    *,
    actor: discord.User | discord.Member,
    targets: Sequence[discord.Member | discord.User],
    action_past: str,
) -> str:
    """Formats the shared fame action headline used in embeds and layout cards."""
    targets_text = format_target_mentions(targets=targets)
    return f"{actor.mention} has {action_past} {targets_text}'s level of fame!"


def format_action_prompt(
    *,
    actor: discord.User | discord.Member,
    include_actor: bool = False,
) -> str:
    """Formats the join-in prompt displayed above the Give fame button."""
    if include_actor:
        return f"-# Join in (includes {actor.mention}):"
    return FAME_ACTION_PROMPT


def format_action_message(message: str) -> str:
    """Formats an optional user fame message as an escaped single-line quoted heading."""
    normalized = normalize_single_line(text=message)
    if not normalized:
        return ""
    escaped = escape_discord_text(text=normalized)
    return f'### "{escaped}"'


def format_give_fame_success_message(
    *,
    target_ids: Sequence[str | int],
    action_past: str = "raised",
) -> str:
    """Formats the confirmation message shown after giving fame via a fame card button."""
    unique_target_ids = list(dict.fromkeys(str(target_id) for target_id in target_ids))
    if not unique_target_ids:
        raise ValueError("target_ids must contain at least one target user ID")
    targets_text = format_english_list(items=[f"<@{target_id}>" for target_id in unique_target_ids])
    return f"You have {action_past} {targets_text}'s level of fame."


def format_fame_error_message(*, error: FameError) -> str:
    """Formats a user-facing error message for expected fame domain rule rejections."""
    if isinstance(error, SelfFameError):
        return f"You cannot {error.action} your own fame!"
    if isinstance(error, DuplicateFameActionError):
        if error.source == FameSource.GIVE_FAME_BUTTON:
            if len(error.target_ids) == 1:
                return f"You have already used this button to give fame to <@{error.target_ids[0]}>!"
            return "You have already used this button to give fame!"
        if len(error.target_ids) == 1:
            return f"You have already performed this fame action for <@{error.target_ids[0]}>!"
        return "You have already performed this fame action!"
    raise TypeError(f"Unsupported fame error type: {type(error).__name__}")


class GiveFameButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"fame:(?P<card_id>[0-9a-f]{32})",
):
    """Persistent UUID-backed button allowing others to join in on a fame card within 24 hours."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase | None,
        card_id: str,
        actor_id: int | None = None,
        target_ids: Sequence[int] | None = None,
        action: str = "raise",
        disabled: bool = False,
        ttl: timedelta = FAME_ACTION_BUTTON_TTL,
    ):
        button_spec = _BUTTON_CONFIG.get(action)
        if button_spec is None:
            raise ValueError(f"Unsupported fame button action: {action!r}")

        normalized_card_id = validate_fame_card_id(card_id)
        normalized_targets: tuple[int, ...] | None = None
        if target_ids is not None:
            normalized_targets = tuple(dict.fromkeys(int(target_id) for target_id in target_ids))
            if not normalized_targets:
                raise ValueError("target_ids must contain at least one target ID")

        label, style, delta, source = button_spec
        super().__init__(
            discord.ui.Button(
                label=label,
                style=style,
                custom_id=f"fame:{normalized_card_id}",
                disabled=disabled,
            )
        )
        self.db = db
        self.card_id = normalized_card_id
        # Metadata for inspection on freshly built views; clicks always validate against get_fame_card().
        self.actor_id = int(actor_id) if actor_id is not None else None
        self.target_ids = normalized_targets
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
        card_id = match.group("card_id")
        disabled = bool(getattr(item, "disabled", False))
        db = getattr(interaction.client, "db", None)
        return cls(
            db=db,
            card_id=card_id,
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

    async def _resolve_card_context(
        self,
        *,
        interaction: discord.Interaction,
        guild_id: int,
    ) -> tuple[int, tuple[int, ...], str] | None:
        """Loads and validates `(actor_id, target_ids, action)` from the persisted FameCard."""
        if self.db is None:
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return None

        try:
            card = await get_fame_card(db=self.db, card_id=self.card_id)
        except Exception:
            logger.exception("Failed to load fame card %s", self.card_id)
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return None

        if card is None:
            await self._handle_expired_click(interaction)
            return None

        if card.server_id != str(guild_id):
            logger.warning(
                "Fame card %s server mismatch (expected=%s, got=%s)",
                self.card_id,
                card.server_id,
                guild_id,
            )
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return None

        if card.action not in _BUTTON_CONFIG:
            logger.warning("Unsupported action %r on fame card %s", card.action, self.card_id)
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return None

        return int(card.actor_id), tuple(int(target_id) for target_id in card.target_ids), card.action

    async def callback(self, interaction: discord.Interaction) -> None:
        """Handles a user clicking the button to give fame once within the 24-hour window."""
        if not interaction.guild:
            await interaction.response.send_message(
                "This button can only be used within a server.",
                ephemeral=True,
            )
            return

        if interaction.message is None:
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return

        try:
            timeout = await fetch_active_timeout(
                db=self.db,
                guild_id=interaction.guild.id,
                user_id=interaction.user.id,
            )
        except TimeoutLookupError:
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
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

        card_context = await self._resolve_card_context(
            interaction=interaction,
            guild_id=interaction.guild.id,
        )
        if card_context is None:
            return
        actor_id, target_ids, action = card_context

        if interaction.user.id == actor_id:
            await interaction.response.send_message(
                "You already gave fame when running this command!",
                ephemeral=True,
            )
            return

        eligible_target_ids = [str(target_id) for target_id in target_ids if target_id != interaction.user.id]
        if not eligible_target_ids:
            await interaction.response.send_message(
                f"You cannot {action} your own fame!",
                ephemeral=True,
            )
            return

        _, _, delta, source = _BUTTON_CONFIG[action]
        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            await modify_users_fame(
                db=self.db,
                server_id=str(interaction.guild.id),
                giver_id=str(interaction.user.id),
                receiver_ids=eligible_target_ids,
                amount=delta,
                source=source,
                source_id=str(interaction.message.id),
            )
        except FameError as err:
            await interaction.followup.send(format_fame_error_message(error=err), ephemeral=True)
            return
        except Exception:
            logger.exception("Failed to %s fame for targets %s via button", action, eligible_target_ids)
            await interaction.followup.send(GENERIC_ERROR, ephemeral=True)
            return

        action_past = "raised" if delta >= 0 else "dropped"
        await interaction.followup.send(
            format_give_fame_success_message(
                target_ids=eligible_target_ids,
                action_past=action_past,
            ),
            ephemeral=True,
        )


class FameActionView(discord.ui.LayoutView):
    """Components V2 card for raise/drop fame actions, with a persistent 24h Give fame button on raise."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase,
        actor: discord.User | discord.Member,
        targets: Sequence[discord.Member],
        action: str,
        action_past: str,
        delta: int,
        include_actor: bool = False,
        card_id: str | None = None,
        avatar_filename: str | None = None,
        message: str | None = None,
        embed_color: int = FAME_EMBED_COLOR,
        button_ttl: timedelta = FAME_ACTION_BUTTON_TTL,
    ):
        if action not in _SUPPORTED_ACTIONS:
            raise ValueError(f"Unsupported fame button action: {action!r}")

        unique_targets_by_id: dict[int, discord.Member] = {}
        for target in targets:
            unique_targets_by_id.setdefault(target.id, target)
        unique_targets = tuple(unique_targets_by_id.values())
        if not unique_targets:
            raise ValueError("targets must contain at least one target")

        normalized_card_id = validate_fame_card_id(card_id) if card_id is not None else None
        normalized_avatar_filename = (
            avatar_filename.strip() if isinstance(avatar_filename, str) and avatar_filename.strip() else None
        )

        button_spec = _BUTTON_CONFIG.get(action)
        super().__init__(timeout=None)
        self.db = db
        self.actor_id = actor.id
        self.target_ids = tuple(target.id for target in unique_targets)
        self.include_actor = include_actor
        self.card_id = normalized_card_id
        self.action = action
        self.delta = delta
        self.message: discord.Message | discord.WebhookMessage | None = None

        self.action_button: GiveFameButton | None = None
        self.prompt_display: discord.ui.TextDisplay | None = None
        if button_spec is not None and normalized_card_id is not None:
            button_target_ids = tuple(
                dict.fromkeys(([actor.id] if include_actor else []) + [target.id for target in unique_targets])
            )
            self.action_button = GiveFameButton(
                db=db,
                card_id=normalized_card_id,
                actor_id=actor.id,
                target_ids=button_target_ids,
                action=action,
                ttl=button_ttl,
            )
            self.prompt_display = discord.ui.TextDisplay(format_action_prompt(actor=actor, include_actor=include_actor))

        self.text_display = discord.ui.TextDisplay(
            format_action_headline(actor=actor, targets=unique_targets, action_past=action_past)
        )
        normalized_message = normalize_single_line(text=message) if message is not None else None
        self.message_display: discord.ui.TextDisplay | None = (
            discord.ui.TextDisplay(format_action_message(normalized_message)) if normalized_message else None
        )
        text_items: list[discord.ui.TextDisplay] = [self.text_display]
        if self.message_display is not None:
            text_items.append(self.message_display)

        is_single_user_card = len(unique_targets) == 1 and not include_actor
        self.thumbnail: discord.ui.Thumbnail | None = None
        self.header_section: discord.ui.Section | None = None
        self.media_gallery: discord.ui.MediaGallery | None = None
        container_items: list[discord.ui.Item] = []

        if is_single_user_card:
            self.thumbnail = discord.ui.Thumbnail(unique_targets[0].display_avatar.url)
            self.header_section = discord.ui.Section(
                *text_items,
                accessory=self.thumbnail,
            )
            container_items.append(self.header_section)
        else:
            container_items.extend(text_items)
            if normalized_avatar_filename is not None:
                self.media_gallery = discord.ui.MediaGallery(
                    discord.MediaGalleryItem(media=f"attachment://{normalized_avatar_filename}")
                )
                container_items.append(self.media_gallery)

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

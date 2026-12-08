import logging
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Final, Self, override

import discord
from motor.motor_asyncio import AsyncIOMotorDatabase

from db.constants import DEFAULT_FAME_CARD_TTL
from db.validators import validate_fame_card_id
from services.context import GuildContext
from services.fame.actions import (
    FAME_BUTTON_ACTION_SPECS,
    execute_give_fame_button_click,
    prepare_give_fame_button_click,
)
from services.fame.common import FameActionSpec
from services.fame.errors import FameError
from utils.constants import GENERIC_ERROR
from utils.experimentation import FeatureFlag, is_feature_enabled
from utils.interactions import send_ephemeral_notice
from utils.text import normalize_single_line
from views.common import format_user_restriction_notice
from views.fame.formatting import (
    FAME_EMBED_COLOR,
    format_action_headline,
    format_action_message,
    format_action_prompt,
    format_fame_error_message,
    format_give_fame_success_message,
)

logger = logging.getLogger(__name__)

FAME_ACTION_BUTTON_TTL: Final[timedelta] = DEFAULT_FAME_CARD_TTL

_SUPPORTED_ACTIONS: Final[frozenset[str]] = frozenset({"raise", "drop"})
_BUTTON_UI_CONFIG: Final[dict[str, tuple[str, discord.ButtonStyle]]] = {
    "raise": ("Give fame", discord.ButtonStyle.success),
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
        ui_spec = _BUTTON_UI_CONFIG.get(action)
        action_spec = FAME_BUTTON_ACTION_SPECS.get(action)
        if ui_spec is None or action_spec is None:
            raise ValueError(f"Unsupported fame button action: {action!r}")

        normalized_card_id = validate_fame_card_id(card_id)
        normalized_targets: tuple[int, ...] | None = None
        if target_ids is not None:
            normalized_targets = tuple(dict.fromkeys(int(target_id) for target_id in target_ids))
            if not normalized_targets:
                raise ValueError("target_ids must contain at least one target ID")

        label, style = ui_spec
        delta, source = action_spec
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
        if db is None and not is_feature_enabled(FeatureFlag.USE_POSTGRES):
            raise RuntimeError("Database handle is unavailable")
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

        ctx = GuildContext.from_interaction(db=self.db, interaction=interaction)
        prep = await prepare_give_fame_button_click(
            ctx=ctx,
            card_id=self.card_id,
            user=interaction.user,
            message_id=interaction.message.id,
            message_created_at=_get_message_created_at(interaction.message),
            ttl=self.ttl,
        )
        if prep.status == "error":
            await send_ephemeral_notice(interaction=interaction, message=GENERIC_ERROR)
            return
        if prep.status == "restricted" and prep.restriction is not None:
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_user_restriction_notice(restriction=prep.restriction),
            )
            return
        if prep.status == "expired":
            await self._handle_expired_click(interaction)
            return
        if prep.status == "rejected" or prep.context is None:
            message = format_fame_error_message(error=prep.error) if prep.error is not None else GENERIC_ERROR
            await interaction.response.send_message(message, ephemeral=True)
            return

        click = prep.context
        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            result = await execute_give_fame_button_click(db=self.db, click=click)
        except FameError as err:
            await interaction.followup.send(format_fame_error_message(error=err), ephemeral=True)
            return
        except Exception:
            logger.exception("Failed to %s fame for targets %s via button", click.action, click.eligible_target_ids)
            await interaction.followup.send(GENERIC_ERROR, ephemeral=True)
            return

        await interaction.followup.send(
            format_give_fame_success_message(
                target_ids=result.eligible_target_ids,
                action_past=result.action_past,
            ),
            ephemeral=True,
        )


class FameActionView(discord.ui.LayoutView):
    """Components V2 card for raise/drop fame actions, with a persistent 24h Give fame button on raise."""

    def __init__(
        self,
        *,
        db: AsyncIOMotorDatabase | None,
        actor: discord.User | discord.Member,
        targets: Sequence[discord.Member],
        spec: FameActionSpec,
        include_actor: bool = False,
        card_id: str | None = None,
        avatar_filename: str | None = None,
        message: str | None = None,
        embed_color: int = FAME_EMBED_COLOR,
        button_ttl: timedelta = FAME_ACTION_BUTTON_TTL,
    ):
        if spec.action not in _SUPPORTED_ACTIONS:
            raise ValueError(f"Unsupported fame button action: {spec.action!r}")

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

        ui_spec = _BUTTON_UI_CONFIG.get(spec.action)
        super().__init__(timeout=None)
        self.db = db
        self.actor_id = actor.id
        self.target_ids = tuple(target.id for target in unique_targets)
        self.include_actor = include_actor
        self.card_id = normalized_card_id
        self.spec = spec
        self.action = spec.action
        self.delta = spec.delta
        self.message: discord.Message | discord.WebhookMessage | None = None

        self.action_button: GiveFameButton | None = None
        self.prompt_display: discord.ui.TextDisplay | None = None
        if ui_spec is not None and spec.include_join_in_button and normalized_card_id is not None:
            button_target_ids = tuple(
                dict.fromkeys(([actor.id] if include_actor else []) + [target.id for target in unique_targets])
            )
            self.action_button = GiveFameButton(
                db=db,
                card_id=normalized_card_id,
                actor_id=actor.id,
                target_ids=button_target_ids,
                action=spec.action,
                ttl=button_ttl,
            )
            self.prompt_display = discord.ui.TextDisplay(format_action_prompt(actor=actor, include_actor=include_actor))

        self.text_display = discord.ui.TextDisplay(
            format_action_headline(actor=actor, targets=unique_targets, action_past=spec.action_past)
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

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final, Self, assert_never

import discord
from discord.ext import commands
from pydantic import ValidationError

from data.metrics.constants import MetricName
from data.server_config.constants import DEFAULT_EMBED_COLOR
from data.server_config.models import ServerConfig
from services.common import (
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    BlockedRoleRestriction,
    TimeoutRestriction,
    UserRestriction,
    authorize_server_admin,
    check_user_restriction,
    check_user_timeout_only,
)
from services.context import GuildContext
from services.errors import (
    AdminPermissionError,
    DatabaseUnavailableError,
    RestrictionVerificationError,
    is_database_error,
)
from services.metrics import resolve_metric_user_type, to_metric_actor_type
from utils.constants import (
    ADMIN_PERMISSION_ERROR,
    BOT_ACCESS_DENIED_ERROR,
    GENERIC_ERROR,
    GUILD_ONLY_ERROR,
    SERVER_CONFIG_LOAD_ERROR,
)
from utils.duration import (
    DEFAULT_MAX_DURATION_SECONDS,
    DEFAULT_MIN_DURATION_SECONDS,
    DurationErrorCode,
    DurationErrorContext,
)
from utils.interactions import DeferredNoticeMode, send_deferred_ephemeral_notice
from utils.metrics import (
    get_target_metric_metadata,
    increment_metric,
    record_actor_activity,
    set_target_metric_metadata,
)
from utils.text import (
    format_bounded_discord_text,
    format_code_preview,
    format_discord_timestamp,
    normalize_single_line,
)
from utils.validation import is_strict_int

logger = logging.getLogger(__name__)

_UI_METRIC_RECORDED_KEY: Final[str] = "_grouchibot_ui_metric_recorded"

CALLER_ONLY_CONTROL_ERROR: Final[str] = "Only the admin who ran this command can use these controls."
CALLER_ONLY_USER_CONTROL_ERROR: Final[str] = "Only the user who ran this command can use these controls."
CALLER_ONLY_APPLICANT_CONTROL_ERROR: Final[str] = "Only the applicant can use these controls."
MAX_USER_DISPLAY_NAME_LENGTH: Final[int] = 16
DISCORD_SELECT_OPTION_TEXT_MAX_LENGTH: Final[int] = 100
MAX_DISCORD_SELECT_OPTIONS: Final[int] = 25
MAX_DISCORD_ALLOWED_USER_MENTIONS: Final[int] = 100


@dataclass(frozen=True, slots=True)
class ViewContext:
    """Immutable execution and theming context passed into caller-owned interactive views."""

    author_id: int
    embed_color: int = DEFAULT_EMBED_COLOR.hex_value
    guild: discord.Guild | None = None
    bot: discord.Client | None = None

    def __post_init__(self) -> None:
        # Guard against booleans (subclass of int) and non-int values passed from untyped callers.
        if not is_strict_int(self.author_id):
            raise TypeError("author_id must be an int")

    @classmethod
    def from_interaction(
        cls,
        *,
        interaction: discord.Interaction,
        embed_color: int = DEFAULT_EMBED_COLOR.hex_value,
        bot: discord.Client | None = None,
    ) -> Self:
        """Builds a ViewContext from a Discord Interaction."""
        resolved_bot = bot if bot is not None else getattr(interaction, "client", None)
        return cls(
            author_id=interaction.user.id,
            embed_color=embed_color,
            guild=getattr(interaction, "guild", None),
            bot=resolved_bot,
        )

    @classmethod
    def from_command(
        cls,
        *,
        context: commands.Context,
        bot: discord.Client | None = None,
        embed_color: int = DEFAULT_EMBED_COLOR.hex_value,
    ) -> Self:
        """Builds a ViewContext from a prefix/mention command Context."""
        resolved_bot = bot if bot is not None else getattr(context, "bot", None)
        return cls(
            author_id=context.author.id,
            embed_color=embed_color,
            guild=getattr(context, "guild", None),
            bot=resolved_bot,
        )

    def with_interaction(self, *, interaction: discord.Interaction) -> Self:
        """Returns a ViewContext preferring `interaction.guild` and backfilling `bot` when unset."""
        interaction_guild = getattr(interaction, "guild", None)
        guild = interaction_guild if interaction_guild is not None else self.guild
        bot = self.bot if self.bot is not None else getattr(interaction, "client", None)
        if guild is self.guild and bot is self.bot:
            return self
        return replace(self, guild=guild, bot=bot)

    def to_guild_context(
        self,
        *,
        interaction: discord.Interaction | None = None,
        curr_time: datetime | None = None,
    ) -> GuildContext:
        """Builds a GuildContext, preferring `interaction.guild` and backfilling `bot` when unset."""
        refreshed = self.with_interaction(interaction=interaction) if interaction is not None else self
        if refreshed.guild is None:
            raise ValueError("guild is required to build GuildContext")
        return GuildContext.from_guild(
            guild=refreshed.guild,
            bot=refreshed.bot,
            curr_time=curr_time,
        )


class ViewContextMixin:
    """Provides context attribute shortcuts and interaction sync backed by `self.view_ctx`."""

    view_ctx: ViewContext

    def sync_guild_context(
        self,
        *,
        interaction: discord.Interaction,
        curr_time: datetime | None = None,
    ) -> GuildContext:
        """Updates `self.view_ctx` from `interaction` and returns the resulting `GuildContext`."""
        self.view_ctx = self.view_ctx.with_interaction(interaction=interaction)
        return self.view_ctx.to_guild_context(curr_time=curr_time)

    @property
    def author_id(self) -> int:
        """Returns the view owner's Discord user ID from `view_ctx`."""
        return self.view_ctx.author_id

    @property
    def embed_color(self) -> int:
        """Returns the server's embed accent color from `view_ctx`."""
        return self.view_ctx.embed_color

    @property
    def guild(self) -> discord.Guild | None:
        """Returns the cached Discord Guild from `view_ctx`, if available."""
        return self.view_ctx.guild

    @property
    def bot(self) -> discord.Client | None:
        """Returns the Discord Client/Bot from `view_ctx`, if available."""
        return self.view_ctx.bot


def format_timeout_notice(*, expires_at: datetime) -> str:
    """Formats the user-facing message shown when a timed-out user attempts an action."""
    return f"You are timed out from using bot commands until {format_discord_timestamp(timestamp=expires_at)}."


def format_user_restriction_notice(*, restriction: UserRestriction) -> str:
    """Formats the user-facing message shown when a restricted user attempts an action."""
    match restriction:
        case BlockedRoleRestriction():
            return BOT_ACCESS_DENIED_ERROR
        case TimeoutRestriction(expires_at=expires_at):
            return format_timeout_notice(expires_at=expires_at)
        case _ as unreachable:
            assert_never(unreachable)


def _format_duration_bound(*, seconds: int) -> str:
    """Formats a positive whole-second duration bound using its largest exact unit."""
    units = (
        (365 * 24 * 60 * 60, "year", "years"),
        (24 * 60 * 60, "day", "days"),
        (60 * 60, "hour", "hours"),
        (60, "minute", "minutes"),
    )
    for unit_seconds, singular, plural in units:
        if seconds % unit_seconds == 0:
            count = seconds // unit_seconds
            unit_label = singular if count == 1 else plural
            return f"{count} {unit_label}"
    unit_label = "second" if seconds == 1 else "seconds"
    return f"{seconds} {unit_label}"


def format_duration_error(
    *,
    code: DurationErrorCode,
    context: DurationErrorContext | None = None,
    label: str,
    examples: str,
) -> str:
    """Formats a user-facing validation error for invalid duration strings."""
    raw_value = context.raw_value if context is not None else None
    min_seconds = (
        context.min_seconds if context is not None and context.min_seconds is not None else DEFAULT_MIN_DURATION_SECONDS
    )
    max_seconds = (
        context.max_seconds if context is not None and context.max_seconds is not None else DEFAULT_MAX_DURATION_SECONDS
    )
    match code:
        case DurationErrorCode.MISSING:
            return f"Enter a {label.lower()} duration (e.g. {examples})."
        case DurationErrorCode.MISSING_UNIT:
            safe_preview = format_code_preview(text=raw_value or "")
            return f"Please include a time unit with `{safe_preview}` (e.g. {examples})."
        case DurationErrorCode.UNPARSEABLE:
            safe_preview = format_code_preview(text=raw_value or "")
            return f"Could not understand duration `{safe_preview}`. Try something like {examples}."
        case DurationErrorCode.NON_POSITIVE:
            return f"{label} duration must be greater than zero."
        case DurationErrorCode.TOO_SHORT:
            return f"{label} duration must be at least {_format_duration_bound(seconds=min_seconds)}."
        case DurationErrorCode.TOO_LONG:
            return f"{label} duration cannot exceed {_format_duration_bound(seconds=max_seconds)}."
        case _:
            assert_never(code)


def format_validation_error_messages[ErrT](
    *,
    errors: Sequence[ErrT],
    format_error: Callable[[ErrT], str],
    error_label: str = "error",
) -> str:
    """Formats one or more validation errors into a single or bulleted user-facing message."""
    if not errors:
        raise ValueError(f"errors must contain at least one {error_label}")
    if len(errors) == 1:
        return format_error(errors[0])
    lines = [f"• {format_error(err)}" for err in errors]
    return "Please fix the following issues:\n" + "\n".join(lines)


async def send_modal_validation_error_notice[ErrT](
    *,
    interaction: discord.Interaction,
    modal_name: str,
    error: ValidationError,
    map_error: Callable[[ValidationError], tuple[ErrT, ...] | None],
    format_errors: Callable[[Sequence[ErrT]], str],
    deferred_mode: DeferredNoticeMode,
) -> None:
    """Sends a formatted ephemeral notice for mapped modal `ValidationError`s, or logs and falls back."""
    mapped_errors = map_error(error)
    if mapped_errors:
        await send_deferred_ephemeral_notice(
            interaction=interaction,
            message=format_errors(mapped_errors),
            deferred_mode=deferred_mode,
        )
        return
    # Log unmapped validation failures as errors because they indicate a programmer bug, not user input.
    logger.error(
        "Unexpected validation error submitting modal %s in server %s",
        modal_name,
        getattr(interaction.guild, "id", None),
        exc_info=error,
    )
    await send_deferred_ephemeral_notice(
        interaction=interaction,
        message=GENERIC_ERROR,
        deferred_mode=deferred_mode,
    )


def sanitize_db_error_message(*, err: BaseException, fallback: str) -> str:
    """Returns GENERIC_ERROR for database/connectivity errors, or `fallback` otherwise."""
    return GENERIC_ERROR if is_database_error(exc=err) else fallback


async def precheck_interaction_guild_caller(
    *,
    interaction: discord.Interaction,
    author_id: int | None = None,
    caller_error: str = CALLER_ONLY_CONTROL_ERROR,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
) -> bool:
    """Synchronously verifies guild presence and optional caller identity before any async defer or lookup."""
    if interaction.guild is None:
        await send_deferred_ephemeral_notice(
            interaction=interaction,
            message=GUILD_ONLY_ERROR,
            deferred_mode=deferred_mode,
        )
        return False

    if author_id is not None and interaction.user.id != author_id:
        increment_metric(
            server_id=interaction.guild.id,
            metric_key=MetricName.UI_INTERACTION_CALLER_DENIED,
            user_type=resolve_metric_user_type(guild_id=interaction.guild.id, user=interaction.user),
        )
        await send_deferred_ephemeral_notice(
            interaction=interaction,
            message=caller_error,
            deferred_mode=deferred_mode,
        )
        return False

    return True


async def _authorize_not_restricted(
    *,
    interaction: discord.Interaction,
    guild_id: int,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
    timeout_only: bool = False,
) -> bool:
    try:
        # Undeferred checks omit timeout= so the service uses its fast default; deferred paths allow cold starts.
        if timeout_only:
            if deferred_mode is DeferredNoticeMode.NONE:
                restriction: UserRestriction | None = await check_user_timeout_only(
                    guild_id=guild_id,
                    user=interaction.user,
                )
            else:
                restriction = await check_user_timeout_only(
                    guild_id=guild_id,
                    user=interaction.user,
                    timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
                )
        elif deferred_mode is DeferredNoticeMode.NONE:
            restriction = await check_user_restriction(
                guild_id=guild_id,
                user=interaction.user,
                guild=interaction.guild,
            )
        else:
            restriction = await check_user_restriction(
                guild_id=guild_id,
                user=interaction.user,
                guild=interaction.guild,
                timeout=COLD_START_RESTRICTION_LOOKUP_SECONDS,
            )
    except (DatabaseUnavailableError, RestrictionVerificationError):
        await send_deferred_ephemeral_notice(
            interaction=interaction,
            message=GENERIC_ERROR,
            deferred_mode=deferred_mode,
        )
        return False
    if restriction is not None:
        increment_metric(
            server_id=guild_id,
            metric_key=MetricName.UI_INTERACTION_RESTRICTED,
            user_type=resolve_metric_user_type(guild_id=guild_id, user=getattr(interaction, "user", None)),
        )
        await send_deferred_ephemeral_notice(
            interaction=interaction,
            message=format_user_restriction_notice(restriction=restriction),
            deferred_mode=deferred_mode,
        )
        return False

    return True


def _record_authorized_ui_interaction(
    *,
    interaction: discord.Interaction,
    guild_id: int,
    config: ServerConfig | None = None,
) -> None:
    if get_target_metric_metadata(target=interaction, key=_UI_METRIC_RECORDED_KEY) is True:
        return
    interaction_type = getattr(interaction, "type", None)
    if interaction_type not in (discord.InteractionType.component, discord.InteractionType.modal_submit):
        return
    set_target_metric_metadata(target=interaction, key=_UI_METRIC_RECORDED_KEY, value=True)
    user = getattr(interaction, "user", None)
    user_type = resolve_metric_user_type(guild_id=guild_id, user=user, config=config)
    metric_key = (
        MetricName.UI_COMPONENT_INVOKED
        if interaction_type is discord.InteractionType.component
        else MetricName.UI_MODAL_SUBMITTED
    )
    increment_metric(
        server_id=guild_id,
        metric_key=metric_key,
        user_type=user_type,
    )
    if user is None or getattr(user, "bot", False) is True:
        return
    user_id = getattr(user, "id", None)
    if isinstance(user_id, int) and not isinstance(user_id, bool) and user_id > 0:
        record_actor_activity(
            server_id=guild_id,
            user_id=user_id,
            user_type=to_metric_actor_type(user_type=user_type),
        )


async def _defer_interaction_for_mode(
    *,
    interaction: discord.Interaction,
    deferred_mode: DeferredNoticeMode,
) -> DeferredNoticeMode:
    """Defers `interaction` according to `deferred_mode`."""
    if deferred_mode is DeferredNoticeMode.NONE:
        return DeferredNoticeMode.NONE
    if deferred_mode is DeferredNoticeMode.MESSAGE_UPDATE:
        await interaction.response.defer()
    elif deferred_mode is DeferredNoticeMode.EPHEMERAL_THINKING:
        await interaction.response.defer(ephemeral=True, thinking=True)
    elif deferred_mode is DeferredNoticeMode.PUBLIC_THINKING:
        await interaction.response.defer(thinking=True)
    else:
        assert_never(deferred_mode)
    return deferred_mode


async def _precheck_and_defer(
    *,
    interaction: discord.Interaction,
    deferred_mode: DeferredNoticeMode,
    author_id: int | None = None,
    caller_error: str = CALLER_ONLY_CONTROL_ERROR,
) -> DeferredNoticeMode | None:
    """Verifies guild/caller synchronously, then defers `interaction` for `deferred_mode`."""
    is_done = getattr(interaction.response, "is_done", None)
    already_done = callable(is_done) and is_done() is True
    precheck_mode = deferred_mode if already_done else DeferredNoticeMode.NONE
    if not await precheck_interaction_guild_caller(
        interaction=interaction,
        author_id=author_id,
        caller_error=caller_error,
        deferred_mode=precheck_mode,
    ):
        return None
    if already_done:
        return deferred_mode
    return await _defer_interaction_for_mode(interaction=interaction, deferred_mode=deferred_mode)


async def authorize_guild_user_interaction(
    *,
    interaction: discord.Interaction,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
) -> bool:
    """Verifies guild presence and restriction status for shared interactive controls and modals."""
    if not await precheck_interaction_guild_caller(
        interaction=interaction,
        deferred_mode=deferred_mode,
    ):
        return False
    assert interaction.guild is not None

    if not await _authorize_not_restricted(
        interaction=interaction,
        guild_id=interaction.guild.id,
        deferred_mode=deferred_mode,
    ):
        return False
    _record_authorized_ui_interaction(interaction=interaction, guild_id=interaction.guild.id)
    return True


async def defer_and_authorize_guild_user_interaction(
    *,
    interaction: discord.Interaction,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.MESSAGE_UPDATE,
) -> bool:
    """Defers `interaction` for `deferred_mode` after guild precheck, then checks restriction status."""
    active_mode = await _precheck_and_defer(
        interaction=interaction,
        deferred_mode=deferred_mode,
    )
    if active_mode is None:
        return False
    return await authorize_guild_user_interaction(
        interaction=interaction,
        deferred_mode=active_mode,
    )


async def authorize_applicant_interaction(
    *,
    interaction: discord.Interaction,
    applicant_user_id: int | None = None,
    caller_error: str = CALLER_ONLY_APPLICANT_CONTROL_ERROR,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
) -> bool:
    """Verifies guild, optional applicant identity, and active timeout only (bypassing server blocked roles)."""
    if not await precheck_interaction_guild_caller(
        interaction=interaction,
        author_id=applicant_user_id,
        caller_error=caller_error,
        deferred_mode=deferred_mode,
    ):
        return False
    assert interaction.guild is not None

    if not await _authorize_not_restricted(
        interaction=interaction,
        guild_id=interaction.guild.id,
        deferred_mode=deferred_mode,
        timeout_only=True,
    ):
        return False
    _record_authorized_ui_interaction(interaction=interaction, guild_id=interaction.guild.id)
    return True


async def defer_and_authorize_applicant_interaction(
    *,
    interaction: discord.Interaction,
    applicant_user_id: int | None = None,
    caller_error: str = CALLER_ONLY_APPLICANT_CONTROL_ERROR,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.MESSAGE_UPDATE,
) -> bool:
    """Verifies guild and optional applicant identity, defers, then checks active timeout only."""
    active_mode = await _precheck_and_defer(
        interaction=interaction,
        deferred_mode=deferred_mode,
        author_id=applicant_user_id,
        caller_error=caller_error,
    )
    if active_mode is None:
        return False
    return await authorize_applicant_interaction(
        interaction=interaction,
        applicant_user_id=applicant_user_id,
        caller_error=caller_error,
        deferred_mode=active_mode,
    )


async def _authorize_caller_not_restricted(
    *,
    interaction: discord.Interaction,
    author_id: int,
    caller_error: str,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
) -> bool:
    if not await precheck_interaction_guild_caller(
        interaction=interaction,
        author_id=author_id,
        caller_error=caller_error,
        deferred_mode=deferred_mode,
    ):
        return False
    assert interaction.guild is not None

    return await _authorize_not_restricted(
        interaction=interaction,
        guild_id=interaction.guild.id,
        deferred_mode=deferred_mode,
    )


async def authorize_caller_interaction(
    *,
    interaction: discord.Interaction,
    author_id: int,
    caller_error: str = CALLER_ONLY_CONTROL_ERROR,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
) -> bool:
    """Verifies guild, caller identity, and restriction status without checking admin permissions."""
    if not await _authorize_caller_not_restricted(
        interaction=interaction,
        author_id=author_id,
        caller_error=caller_error,
        deferred_mode=deferred_mode,
    ):
        return False
    assert interaction.guild is not None
    _record_authorized_ui_interaction(interaction=interaction, guild_id=interaction.guild.id)
    return True


async def defer_and_authorize_caller_interaction(
    *,
    interaction: discord.Interaction,
    author_id: int,
    caller_error: str = CALLER_ONLY_CONTROL_ERROR,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.MESSAGE_UPDATE,
) -> bool:
    """Verifies guild/caller, defers for `deferred_mode`, then checks restriction status."""
    active_mode = await _precheck_and_defer(
        interaction=interaction,
        deferred_mode=deferred_mode,
        author_id=author_id,
        caller_error=caller_error,
    )
    if active_mode is None:
        return False
    return await authorize_caller_interaction(
        interaction=interaction,
        author_id=author_id,
        caller_error=caller_error,
        deferred_mode=active_mode,
    )


async def _authorize_admin_server_config(
    *,
    interaction: discord.Interaction,
    author_id: int | None,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
) -> ServerConfig | None:
    """Verifies guild, optional caller identity, restriction status, and current admin permission."""
    if not await precheck_interaction_guild_caller(
        interaction=interaction,
        author_id=author_id,
        caller_error=CALLER_ONLY_CONTROL_ERROR,
        deferred_mode=deferred_mode,
    ):
        return None
    assert interaction.guild is not None

    if not await _authorize_not_restricted(
        interaction=interaction,
        guild_id=interaction.guild.id,
        deferred_mode=deferred_mode,
    ):
        return None

    try:
        config = await authorize_server_admin(
            guild_id=interaction.guild.id,
            user=interaction.user,
        )
    except AdminPermissionError:
        await send_deferred_ephemeral_notice(
            interaction=interaction,
            message=ADMIN_PERMISSION_ERROR,
            deferred_mode=deferred_mode,
        )
        return None
    except Exception as err:
        logger.exception("Failed to load server config for server %s", interaction.guild.id)
        await send_deferred_ephemeral_notice(
            interaction=interaction,
            message=sanitize_db_error_message(err=err, fallback=SERVER_CONFIG_LOAD_ERROR),
            deferred_mode=deferred_mode,
        )
        return None
    _record_authorized_ui_interaction(interaction=interaction, guild_id=interaction.guild.id, config=config)
    return config


async def authorize_admin_server_config(
    *,
    interaction: discord.Interaction,
    author_id: int,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
) -> ServerConfig | None:
    """Verifies caller, restriction status, and current admin permission, returning the latest ServerConfig or None."""
    return await _authorize_admin_server_config(
        interaction=interaction,
        author_id=author_id,
        deferred_mode=deferred_mode,
    )


async def authorize_shared_admin_server_config(
    *,
    interaction: discord.Interaction,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
) -> ServerConfig | None:
    """Verifies guild, restriction status, and admin permission without caller-only ownership enforcement."""
    return await _authorize_admin_server_config(
        interaction=interaction,
        author_id=None,
        deferred_mode=deferred_mode,
    )


async def defer_and_authorize_shared_admin_server_config(
    *,
    interaction: discord.Interaction,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.MESSAGE_UPDATE,
) -> ServerConfig | None:
    """Verifies guild, defers for `deferred_mode`, then checks restriction and admin permission."""
    active_mode = await _precheck_and_defer(
        interaction=interaction,
        deferred_mode=deferred_mode,
    )
    if active_mode is None:
        return None
    return await authorize_shared_admin_server_config(
        interaction=interaction,
        deferred_mode=active_mode,
    )


async def authorize_shared_admin_interaction(
    *,
    interaction: discord.Interaction,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
) -> bool:
    """Verifies guild, restriction status, and admin permission for shared admin cards and dashboards."""
    return (
        await authorize_shared_admin_server_config(
            interaction=interaction,
            deferred_mode=deferred_mode,
        )
        is not None
    )


async def defer_and_authorize_shared_admin_interaction(
    *,
    interaction: discord.Interaction,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.MESSAGE_UPDATE,
) -> bool:
    """Verifies guild, defers for `deferred_mode`, then checks restriction and admin permission."""
    return (
        await defer_and_authorize_shared_admin_server_config(
            interaction=interaction,
            deferred_mode=deferred_mode,
        )
        is not None
    )


async def defer_and_authorize_admin_server_config(
    *,
    interaction: discord.Interaction,
    author_id: int,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.MESSAGE_UPDATE,
) -> ServerConfig | None:
    """Verifies guild/caller, defers for `deferred_mode`, then checks restriction and admin permission."""
    active_mode = await _precheck_and_defer(
        interaction=interaction,
        deferred_mode=deferred_mode,
        author_id=author_id,
        caller_error=CALLER_ONLY_CONTROL_ERROR,
    )
    if active_mode is None:
        return None
    return await authorize_admin_server_config(
        interaction=interaction,
        author_id=author_id,
        deferred_mode=active_mode,
    )


async def authorize_admin_interaction(
    *,
    interaction: discord.Interaction,
    author_id: int,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.NONE,
) -> bool:
    """Verifies guild, caller identity, restriction status, and current admin permission."""
    return (
        await authorize_admin_server_config(
            interaction=interaction,
            author_id=author_id,
            deferred_mode=deferred_mode,
        )
        is not None
    )


async def defer_and_authorize_admin_interaction(
    *,
    interaction: discord.Interaction,
    author_id: int,
    deferred_mode: DeferredNoticeMode = DeferredNoticeMode.MESSAGE_UPDATE,
) -> bool:
    """Verifies guild/caller, defers for `deferred_mode`, then checks restriction and admin permission."""
    return (
        await defer_and_authorize_admin_server_config(
            interaction=interaction,
            author_id=author_id,
            deferred_mode=deferred_mode,
        )
        is not None
    )


async def edit_view_from_interaction(
    *,
    interaction: discord.Interaction,
    view: discord.ui.LayoutView,
    attachments: Sequence[discord.Attachment | discord.File] | None = None,
) -> None:
    """Updates the source message of a component or modal interaction with `view` without pinging.

    Pass `attachments=[]` when replacing a Components V2 message that previously held `discord.ui.File`
    items so Discord clears the removed attachment instead of returning `400 Bad Request`.
    """
    if interaction.response.is_done() is True:
        if attachments is not None:
            await interaction.edit_original_response(
                view=view,
                attachments=attachments,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await interaction.edit_original_response(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    elif attachments is not None:
        await interaction.response.edit_message(
            view=view,
            attachments=attachments,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await interaction.response.edit_message(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def safe_edit_layout_view(
    *,
    view: discord.ui.LayoutView,
    is_ephemeral: bool,
    message: discord.Message | None,
    interaction: discord.Interaction | None,
    context_label: str,
    attachments: Sequence[discord.Attachment | discord.File] | None = None,
) -> None:
    """Updates a public message or ephemeral original interaction response, ignoring Discord HTTP errors.

    Pass `attachments=[]` when replacing a Components V2 message that previously held `discord.ui.File`
    items so Discord clears the removed attachment instead of returning `400 Bad Request`.
    """
    if not is_ephemeral and message is not None:
        try:
            if attachments is not None:
                await message.edit(
                    view=view,
                    attachments=attachments,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await message.edit(view=view, allowed_mentions=discord.AllowedMentions.none())
        except (discord.NotFound, discord.HTTPException):
            logger.debug("Could not edit %s message %s", context_label, getattr(message, "id", None))
        return

    if interaction is None:
        return
    try:
        if attachments is not None:
            await interaction.edit_original_response(
                view=view,
                attachments=attachments,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.edit_original_response(view=view, allowed_mentions=discord.AllowedMentions.none())
    except (discord.NotFound, discord.HTTPException):
        logger.debug("Could not edit %s original response", context_label)


def build_user_allowed_mentions(
    *,
    user_ids: Sequence[int],
    max_mentions: int = MAX_DISCORD_ALLOWED_USER_MENTIONS,
) -> discord.AllowedMentions:
    """Builds a user-only `AllowedMentions` allowlist capped at `max_mentions` (Discord max 100)."""
    require_positive_int(value=max_mentions, name="max_mentions")
    if max_mentions > MAX_DISCORD_ALLOWED_USER_MENTIONS:
        raise ValueError(f"max_mentions cannot exceed {MAX_DISCORD_ALLOWED_USER_MENTIONS}")
    deduped = tuple(dict.fromkeys(user_ids))[:max_mentions]
    if not deduped:
        return discord.AllowedMentions.none()
    return discord.AllowedMentions(
        users=[discord.Object(id=uid) for uid in deduped],
        roles=False,
        everyone=False,
        replied_user=False,
    )


def build_default_channel_values(*, channel_id: int | None) -> list[discord.SelectDefaultValue]:
    """Builds the default selection list for a Discord `ChannelSelect` from a persisted channel ID."""
    if channel_id is None:
        return []
    # Pass the ID directly without checking the guild cache so uncached private or archived threads stay selected.
    return [discord.SelectDefaultValue(id=channel_id, type=discord.SelectDefaultValueType.channel)]


def build_default_role_values(
    *,
    role_ids: Sequence[int | str],
    guild: discord.Guild | None,
    limit: int = 25,
) -> list[discord.SelectDefaultValue]:
    """Builds up to `limit` default role selections while filtering out roles deleted from `guild`."""
    defaults: list[discord.SelectDefaultValue] = []
    for role_id in role_ids:
        if isinstance(role_id, int) and not isinstance(role_id, bool):
            numeric_id = role_id
        elif isinstance(role_id, str) and role_id.isascii() and role_id.isdigit():
            numeric_id = int(role_id)
        else:
            continue
        if guild is not None and guild.get_role(numeric_id) is None:
            continue
        defaults.append(discord.SelectDefaultValue(id=numeric_id, type=discord.SelectDefaultValueType.role))
        if len(defaults) >= limit:
            break
    return defaults


def require_positive_int(*, value: int, name: str) -> int:
    """Validates that `value` is a non-boolean positive `int` (`> 0`) and returns it."""
    if not is_strict_int(value) or value <= 0:
        raise ValueError(f"{name} must be positive (expected integer > 0)")
    return value


def format_select_option_text(
    *,
    text: str,
    fallback: str,
    max_length: int = DISCORD_SELECT_OPTION_TEXT_MAX_LENGTH,
) -> str:
    """Normalizes and caps plain Discord SelectOption label or description text at `max_length` characters."""
    require_positive_int(value=max_length, name="max_length")
    normalized = normalize_single_line(text=text) or normalize_single_line(text=fallback) or fallback
    if len(normalized) <= max_length:
        return normalized
    if max_length == 1:
        return "…"
    return f"{normalized[: max_length - 1]}…"


def format_user_display_name(
    *,
    user_id: str | int,
    display_name: str | None = None,
    max_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
) -> str:
    """Formats a compact, escaped single-line display name bounded by `max_length`."""
    require_positive_int(value=max_length, name="max_length")
    normalized = normalize_single_line(text=display_name) if display_name is not None else None
    raw_label = normalized if normalized is not None else f"User {user_id}"
    return format_bounded_discord_text(
        text=raw_label,
        max_length=max_length,
        escape_brackets=True,
    )


def format_user_profile_link(
    *,
    user_id: str | int,
    display_name: str | None = None,
    max_length: int = MAX_USER_DISPLAY_NAME_LENGTH,
    suppress_embeds: bool = False,
) -> str:
    """Formats a clickable masked Discord profile link `[display_name](https://discord.com/users/{id})`."""
    label = format_user_display_name(
        user_id=user_id,
        display_name=display_name,
        max_length=max_length,
    )
    url = f"https://discord.com/users/{user_id}"
    # Wrap in angle brackets for plain-text replies so Discord does not unfurl a link preview card.
    if suppress_embeds:
        return f"[{label}](<{url}>)"
    return f"[{label}]({url})"


def format_pagination_footer(
    *,
    page: int,
    total_pages: int,
    total_count: int,
    singular: str,
    plural: str,
) -> str:
    """Formats the compact `-# Page X of Y` footer line for paginated LayoutViews."""
    noun = singular if total_count == 1 else plural
    if total_pages > 1:
        return f"-# Page {page + 1} of {total_pages} • {total_count} {noun}"
    return f"-# {total_count} {noun}"


def build_paginated_card_items(
    *,
    header_text: str,
    body_text: str,
    page: int,
    total_pages: int,
    total_count: int,
    singular: str,
    plural: str,
    action_row: discord.ui.ActionRow | None = None,
    action_rows: Sequence[discord.ui.ActionRow] = (),
    show_footer_when_empty: bool = False,
    extra_footer_lines: Sequence[str] = (),
) -> list[discord.ui.Item]:
    """Builds the ordered Components V2 container items for a paginated card."""
    if action_row is not None and action_rows:
        raise ValueError("Cannot specify both action_row and action_rows")
    if isinstance(extra_footer_lines, str | bytes):
        raise ValueError("extra_footer_lines must be a sequence of strings")

    items: list[discord.ui.Item] = [
        discord.ui.TextDisplay(header_text),
        discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        discord.ui.TextDisplay(body_text),
    ]
    footer_lines: list[str] = []
    if total_count > 0 or show_footer_when_empty:
        footer_lines.append(
            format_pagination_footer(
                page=page,
                total_pages=total_pages,
                total_count=total_count,
                singular=singular,
                plural=plural,
            )
        )
    for extra_line in extra_footer_lines:
        cleaned = extra_line.strip()
        if cleaned:
            footer_lines.append(cleaned)
    if footer_lines:
        items.append(discord.ui.TextDisplay("\n".join(footer_lines)))
    resolved_rows = (action_row,) if action_row is not None else tuple(action_rows)
    if resolved_rows:
        items.extend(
            (
                discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
                *resolved_rows,
            )
        )
    return items

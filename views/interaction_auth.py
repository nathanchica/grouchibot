import logging
from typing import Final, assert_never

import discord

from data.common.errors import DatabaseUnavailableError
from data.metrics.constants import MetricName
from data.server_config.models import ServerConfig
from domain.errors import AdminPermissionError
from services.common import (
    COLD_START_RESTRICTION_LOOKUP_SECONDS,
    UserRestriction,
    authorize_server_admin,
    check_user_restriction,
    check_user_timeout_only,
)
from services.errors import RestrictionVerificationError
from services.metrics import resolve_metric_user_type, to_metric_actor_type
from utils.constants import (
    ADMIN_PERMISSION_ERROR,
    GENERIC_ERROR,
    GUILD_ONLY_ERROR,
    SERVER_CONFIG_LOAD_ERROR,
)
from utils.interactions import DeferredNoticeMode, send_deferred_ephemeral_notice
from utils.metrics import (
    get_target_metric_metadata,
    increment_metric,
    record_actor_activity,
    set_target_metric_metadata,
)
from utils.validation import is_strict_int
from views.formatting import format_user_restriction_notice, sanitize_db_error_message

logger = logging.getLogger(__name__)

_UI_METRIC_RECORDED_KEY: Final[str] = "_grouchibot_ui_metric_recorded"

CALLER_ONLY_CONTROL_ERROR: Final[str] = "Only the admin who ran this command can use these controls."
CALLER_ONLY_USER_CONTROL_ERROR: Final[str] = "Only the user who ran this command can use these controls."
CALLER_ONLY_APPLICANT_CONTROL_ERROR: Final[str] = "Only the applicant can use these controls."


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
    if is_strict_int(user_id) and user_id > 0:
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

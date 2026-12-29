"""Shared slash command, autocomplete, and response helpers for rotation v2 handlers."""

import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

import discord
from discord import app_commands

from data.metrics.constants import MetricOutcome
from data.rotation_v2.cache import get_rotation_channel_cache
from data.rotation_v2.constants import RotationAccess, RotationStatus
from data.rotation_v2.protocols import (
    RotationChannelCacheProtocol,
    RotationUnitOfWorkFactory,
)
from data.rotation_v2.types import CachedRotationChannelBinding
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import GetRotationInput
from handlers.common import (
    MAX_AUTOCOMPLETE_CHOICES,
    build_autocomplete_choice,
    mark_command_error_outcome,
    run_guild_autocomplete_lookup,
    set_command_metric_outcome,
    validate_interaction_guild,
)
from services.availability.errors import AvailabilityError
from services.errors import AdminPermissionError
from services.rotation_v2.common import RotationActor, RotationRef
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.errors import RotationV2ServiceError
from services.rotation_v2.queries import (
    search_rotations_autocomplete,
    search_slots_autocomplete,
    search_teams_autocomplete,
)
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import (
    DeferredNoticeMode,
    delete_deferred_public_placeholder,
    edit_original_view,
    ensure_interaction_deferred,
    send_deferred_error,
)
from views.availability.formatting import format_availability_error_message
from views.rotation_v2.common import (
    extract_positive_snowflake,
    resolve_rotation_actor,
    resolve_rotation_embed_color,
)
from views.rotation_v2.formatting.errors import format_rotation_v2_error_message
from views.rotation_v2.formatting.notices import build_rotation_notice_embed

from .delivery_helpers import resolve_has_multiple_teams
from .runtime import RotationV2Runtime, get_rotation_v2_runtime
from .validation import RotationDiscordValidationError

logger = logging.getLogger(__name__)


def _interaction_response_is_done(*, interaction: discord.Interaction) -> bool:
    is_done = getattr(interaction.response, "is_done", None)
    return callable(is_done) and is_done() is True


def _extract_namespace_str(*, interaction: discord.Interaction, name: str) -> str | None:
    raw = getattr(getattr(interaction, "namespace", None), name, None)
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned or None
    return None


def resolve_interaction_channel_id(*, interaction: discord.Interaction) -> int | None:
    """Extracts a positive integer channel ID from `interaction.channel` or `interaction.channel_id`."""
    channel_id = extract_positive_snowflake(value=getattr(getattr(interaction, "channel", None), "id", None))
    if channel_id is not None:
        return channel_id
    return extract_positive_snowflake(value=getattr(interaction, "channel_id", None))


def resolve_channel_rotation_ref(*, interaction: discord.Interaction, action: str) -> RotationRef:
    """Builds a channel-bound `RotationRef`, raising a validation error if no channel ID exists."""
    del action
    channel_id = resolve_interaction_channel_id(interaction=interaction)
    if channel_id is None:
        raise RotationDiscordValidationError("Could not determine which channel this command was run in.")
    return RotationRef.by_channel(channel_id)


def resolve_optional_alias_rotation_ref(
    *,
    interaction: discord.Interaction,
    alias: str | None,
    action: str,
) -> RotationRef:
    """Targets `alias` when supplied, or falls back to the interaction's current channel."""
    if alias is not None:
        return RotationRef.by_alias(alias)
    return resolve_channel_rotation_ref(interaction=interaction, action=action)


def resolve_channel_cache(
    *,
    channel_cache: RotationChannelCacheProtocol | None = None,
    runtime: RotationV2Runtime | None = None,
) -> RotationChannelCacheProtocol:
    """Resolves the rotation channel cache from explicit args, the active runtime, or the global singleton."""
    if channel_cache is not None:
        return channel_cache
    resolved_runtime = runtime if runtime is not None else get_rotation_v2_runtime()
    if resolved_runtime is not None:
        return resolved_runtime.channel_cache
    return get_rotation_channel_cache()


async def load_server_channel_bindings(
    *,
    cache: RotationChannelCacheProtocol,
    server_id: int,
    uow_factory: RotationUnitOfWorkFactory | None,
    operation_name: str = "rotation_v2.handlers.load_server_channel_bindings",
) -> dict[int, CachedRotationChannelBinding]:
    """Loads and caches all channel bindings for `server_id`, honoring a custom `uow_factory`."""
    if uow_factory is None:
        return await cache.get_or_load_server_bindings(server_id=server_id)

    async def _load() -> tuple[CachedRotationChannelBinding, ...]:
        return await run_uow_with_retry(
            lambda uow: uow.rotations.list_channel_bindings(server_id=server_id),
            uow_factory=uow_factory,
            idempotent=True,
            operation_name=operation_name,
        )

    return await cache.get_or_load_server_bindings(server_id=server_id, loader=_load)


async def post_public_rotation_view(
    *,
    runtime: RotationV2Runtime | None,
    interaction: discord.Interaction,
    server_id: int,
    channel_id: int,
    rotation_id: UUID,
    view: discord.ui.LayoutView,
    allowed_mentions: discord.AllowedMentions | None = None,
    log: logging.Logger,
    failure_label: str,
) -> None:
    """Posts a public rotation card via `runtime.delivery`, falling back to `interaction.channel.send`."""
    mentions = allowed_mentions if allowed_mentions is not None else discord.AllowedMentions.none()
    if runtime is not None:
        await runtime.delivery.send_public_view(
            server_id=server_id,
            channel_id=channel_id,
            rotation_id=rotation_id,
            view=view,
            allowed_mentions=mentions,
        )
        return

    channel = getattr(interaction, "channel", None)
    send_fn: Callable[..., Awaitable[object]] | None = getattr(channel, "send", None)
    if send_fn is None:
        return
    try:
        await send_fn(view=view, allowed_mentions=mentions)
    except discord.HTTPException:
        log.warning(
            "Could not post %s in channel %s",
            failure_label,
            getattr(channel, "id", None),
            exc_info=True,
        )


def resolve_runtime_and_dispatcher(
    *,
    runtime: RotationV2Runtime | None = None,
    dispatcher: RotationEffectDispatcher | None = None,
) -> tuple[RotationV2Runtime | None, RotationEffectDispatcher | None]:
    """Resolves the active v2 runtime and effect dispatcher from explicit args or the singleton."""
    resolved_runtime = runtime if runtime is not None else get_rotation_v2_runtime()
    resolved_dispatcher = (
        dispatcher
        if dispatcher is not None
        else (resolved_runtime.dispatcher if resolved_runtime is not None else None)
    )
    return resolved_runtime, resolved_dispatcher


def format_handled_rotation_error(*, error: Exception) -> str | None:
    """Maps expected rotation v2, Discord validation, admin, or availability errors to user text."""
    if isinstance(error, AdminPermissionError):
        return ADMIN_PERMISSION_ERROR
    if isinstance(error, RotationDiscordValidationError):
        return error.message
    if isinstance(error, RotationV2ServiceError):
        return format_rotation_v2_error_message(error=error)
    if isinstance(error, AvailabilityError):
        return format_availability_error_message(error=error)
    return None


async def send_ephemeral_embed(
    *,
    interaction: discord.Interaction,
    description: str,
    embed_color: int,
) -> None:
    """Sends a non-pinging ephemeral embed via `edit_original_response` if deferred, else `send_message`."""
    embed = build_rotation_notice_embed(description=description, embed_color=embed_color)
    if _interaction_response_is_done(interaction=interaction):
        await interaction.edit_original_response(
            content=None,
            embeds=[embed],
            attachments=[],
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    await interaction.response.send_message(
        embed=embed,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def send_deferred_ephemeral_embed(
    *,
    interaction: discord.Interaction,
    description: str,
    embed_color: int,
    is_ephemeral: bool,
    log: logging.Logger,
) -> None:
    """Replies with a private notice embed whether the interaction was deferred ephemerally or publicly."""
    if is_ephemeral:
        await send_ephemeral_embed(
            interaction=interaction,
            description=description,
            embed_color=embed_color,
        )
        return

    # Delete the public thinking placeholder first; abort if deletion fails so Discord
    # does not expose the following ephemeral notice publicly.
    if not await delete_deferred_public_placeholder(interaction=interaction, log=log):
        return
    embed = build_rotation_notice_embed(description=description, embed_color=embed_color)
    await interaction.followup.send(
        embed=embed,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def publish_public_rotation_view(
    *,
    interaction: discord.Interaction,
    view: discord.ui.LayoutView,
    is_ephemeral: bool,
    ephemeral_confirmation: str,
    allowed_mentions: discord.AllowedMentions | None = None,
    log: logging.Logger,
) -> None:
    """Publishes a public rotation card, falling back to channel.send when deferred ephemerally."""
    mentions = allowed_mentions if allowed_mentions is not None else discord.AllowedMentions.none()
    if not is_ephemeral:
        await edit_original_view(
            interaction=interaction,
            view=view,
            allowed_mentions=mentions,
        )
        return

    channel = getattr(interaction, "channel", None)
    send_fn: Callable[..., Awaitable[discord.Message]] | None = getattr(channel, "send", None)
    if not callable(send_fn):
        log.warning(
            "Interaction channel %s cannot send publicly; falling back to ephemeral rotation response",
            getattr(channel, "id", None),
        )
        await edit_original_view(
            interaction=interaction,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    # Isolate channel.send from edit_original_response so a placeholder-edit error never
    # logs a send failure or posts a duplicate ephemeral card.
    try:
        await send_fn(view=view, allowed_mentions=mentions)
    except discord.HTTPException:
        log.warning(
            "Could not publish public rotation card to channel %s; falling back to ephemeral response",
            getattr(channel, "id", None),
            exc_info=True,
        )
        await edit_original_view(
            interaction=interaction,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    except BaseException:
        view.stop()
        raise

    try:
        await interaction.edit_original_response(
            content=ephemeral_confirmation,
            embeds=[],
            attachments=[],
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException:
        log.debug("Could not update ephemeral placeholder after public rotation post", exc_info=True)


async def execute_bound_rotation_command[T](
    *,
    interaction: discord.Interaction,
    action: str,
    command_label: str,
    log: logging.Logger,
    default_ephemeral: bool = True,
    operation: Callable[[int, RotationActor, RotationRef], Awaitable[T]],
) -> tuple[int, RotationActor, T, int, bool] | None:
    """Validates guild, defers preserving pre-defer mode, runs `operation`, and handles errors."""
    if not await validate_interaction_guild(interaction=interaction):
        return None
    guild = interaction.guild
    assert guild is not None
    guild_id = guild.id

    deferred_mode = await ensure_interaction_deferred(
        interaction=interaction,
        ephemeral=default_ephemeral,
    )
    # Preserve the caller's requested default when the interaction was already deferred without mode metadata.
    is_ephemeral = (
        default_ephemeral
        if deferred_mode is DeferredNoticeMode.NONE
        else deferred_mode is DeferredNoticeMode.EPHEMERAL_THINKING
    )
    try:
        rotation_ref = resolve_channel_rotation_ref(interaction=interaction, action=action)
        actor = await resolve_rotation_actor(server_id=guild_id, user=interaction.user)
        outcome = await operation(guild_id, actor, rotation_ref)
        embed_color = await resolve_rotation_embed_color(server_id=guild_id)
    except Exception as err:
        handled_message = format_handled_rotation_error(error=err)
        if handled_message is not None:
            set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
            await send_deferred_error(
                interaction=interaction,
                message=handled_message,
                is_ephemeral=is_ephemeral,
            )
            return None
        mark_command_error_outcome(target=interaction, exc=err)
        log.exception("Failed to process %s in server %s", command_label, guild_id)
        await send_deferred_error(
            interaction=interaction,
            message=GENERIC_ERROR,
            is_ephemeral=is_ephemeral,
        )
        return None

    return guild_id, actor, outcome, embed_color, is_ephemeral


async def execute_ephemeral_rotation_command[T](
    *,
    interaction: discord.Interaction,
    action: str,
    command_label: str,
    log: logging.Logger,
    operation: Callable[[int, RotationActor, RotationRef], Awaitable[T]],
) -> tuple[int, RotationActor, T, int] | None:
    """Runs a bound-channel rotation command deferred ephemerally with uniform error handling."""
    executed = await execute_bound_rotation_command(
        interaction=interaction,
        action=action,
        command_label=command_label,
        log=log,
        default_ephemeral=True,
        operation=operation,
    )
    if executed is None:
        return None
    guild_id, actor, outcome, embed_color, _is_ephemeral = executed
    return guild_id, actor, outcome, embed_color


async def _load_alias_choices(
    *,
    server_id: int,
    user: discord.abc.Snowflake,
    prefix: str,
    admin_only: bool,
    status: RotationStatus | None,
    uow_factory: RotationUnitOfWorkFactory | None,
):
    actor = await resolve_rotation_actor(server_id=server_id, user=user)
    return await search_rotations_autocomplete(
        server_id=server_id,
        actor=actor,
        admin_only=admin_only,
        prefix=prefix,
        limit=MAX_AUTOCOMPLETE_CHOICES,
        status=status,
        uow_factory=uow_factory,
    )


async def handle_slash_rotation_alias_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
    admin_only: bool = False,
    status: RotationStatus | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 matching rotation alias autocomplete choices under the 1.25s guard."""
    entries = await run_guild_autocomplete_lookup(
        interaction=interaction,
        log=logger,
        description=lambda ctx: f"rotation v2 aliases in server {ctx.guild_id}",
        loader=lambda ctx: _load_alias_choices(
            server_id=ctx.guild_id,
            user=interaction.user,
            prefix=current,
            admin_only=admin_only,
            status=status,
            uow_factory=uow_factory,
        ),
    )
    if not entries:
        return []
    choices: list[app_commands.Choice[str]] = []
    for entry in entries[:MAX_AUTOCOMPLETE_CHOICES]:
        lock = " 🔒" if entry.access is RotationAccess.PRIVATE else ""
        choices.append(build_autocomplete_choice(name=f"{entry.alias}{lock} - {entry.name}", value=entry.alias))
    return choices


async def handle_slash_rotation_team_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
    leader_or_admin_only: bool = True,
    channel_cache: RotationChannelCacheProtocol | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 team autocomplete choices for the bound channel under the 1.25s guard."""
    channel_id = resolve_interaction_channel_id(interaction=interaction)
    if channel_id is None:
        return []
    cache = resolve_channel_cache(channel_cache=channel_cache)

    async def _load(ctx):
        actor = (
            await resolve_rotation_actor(server_id=ctx.guild_id, user=interaction.user)
            if leader_or_admin_only
            else None
        )
        return await search_teams_autocomplete(
            server_id=ctx.guild_id,
            channel_id=channel_id,
            actor=actor,
            leader_or_admin_only=leader_or_admin_only,
            query=current,
            limit=MAX_AUTOCOMPLETE_CHOICES,
            channel_cache=cache,
            uow_factory=uow_factory,
        )

    entries = await run_guild_autocomplete_lookup(
        interaction=interaction,
        log=logger,
        description=lambda ctx: f"rotation v2 teams in channel {channel_id} (server {ctx.guild_id})",
        loader=_load,
    )
    if not entries:
        return []
    return [
        build_autocomplete_choice(name=entry.name, value=entry.name) for entry in entries[:MAX_AUTOCOMPLETE_CHOICES]
    ]


async def handle_slash_rotation_slot_autocomplete(
    *,
    interaction: discord.Interaction,
    current: str,
    team: str | None = None,
    leader_or_admin_only: bool = True,
    channel_cache: RotationChannelCacheProtocol | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> list[app_commands.Choice[str]]:
    """Returns up to 25 slot autocomplete choices for the bound channel under the 1.25s guard."""
    channel_id = resolve_interaction_channel_id(interaction=interaction)
    if channel_id is None:
        return []
    resolved_team = team if team is not None else _extract_namespace_str(interaction=interaction, name="team")
    cache = resolve_channel_cache(channel_cache=channel_cache)

    async def _load(ctx):
        actor = (
            await resolve_rotation_actor(server_id=ctx.guild_id, user=interaction.user)
            if leader_or_admin_only
            else None
        )
        entries = await search_slots_autocomplete(
            server_id=ctx.guild_id,
            channel_id=channel_id,
            actor=actor,
            leader_or_admin_only=leader_or_admin_only,
            query=current,
            team=resolved_team,
            limit=MAX_AUTOCOMPLETE_CHOICES,
            channel_cache=cache,
            uow_factory=uow_factory,
        )
        if not entries:
            return (), False

        # When the 25-row page only spans one team and no team filter was specified, check the
        # rotation's actual team count so duplicate slot names still emit unambiguous UUIDs.
        has_multiple_teams = len({entry.team_id for entry in entries}) > 1
        if not has_multiple_teams and resolved_team is None:
            binding = cache.peek_binding(server_id=ctx.guild_id, channel_id=channel_id)
            rotation_id: UUID | None = binding.rotation_id if binding is not None else None
            if rotation_id is None:
                rotation = await run_uow_with_retry(
                    lambda uow: uow.rotations.get(GetRotationInput(server_id=ctx.guild_id, channel_id=channel_id)),
                    uow_factory=uow_factory,
                    idempotent=True,
                    operation_name="rotation_v2.autocomplete.get_rotation",
                )
                rotation_id = rotation.id if rotation is not None else None
            if rotation_id is not None:
                has_multiple_teams = await resolve_has_multiple_teams(
                    rotation_id=rotation_id,
                    uow_factory=uow_factory,
                    log=logger,
                )
        return entries, has_multiple_teams

    payload = await run_guild_autocomplete_lookup(
        interaction=interaction,
        log=logger,
        description=lambda ctx: f"rotation v2 slots in channel {channel_id} (server {ctx.guild_id})",
        loader=_load,
    )
    if not payload:
        return []
    entries, has_multiple_teams = payload
    if not entries:
        return []

    choices: list[app_commands.Choice[str]] = []
    for entry in entries[:MAX_AUTOCOMPLETE_CHOICES]:
        # Encode slot UUIDs when multiple teams exist so duplicate slot names stay unambiguous.
        if has_multiple_teams:
            label = f"[{entry.team_name}] {entry.slot_name}"
            value = str(entry.slot_id)
        else:
            label = entry.slot_name
            value = entry.slot_name
        choices.append(build_autocomplete_choice(name=label, value=value))
    return choices

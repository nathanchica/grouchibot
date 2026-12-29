"""Slash command and channel-safety gateway handlers for rotation v2 start/stop lifecycle."""

import logging
from collections.abc import Mapping
from typing import Final

import discord
from discord.ext import commands

from data.rotation_v2.constants import RotationStatus
from data.rotation_v2.protocols import (
    RotationChannelCacheProtocol,
    RotationUnitOfWork,
    RotationUnitOfWorkFactory,
)
from data.rotation_v2.types import CachedRotationChannelBinding
from data.rotation_v2.uow import run_uow_with_retry
from services.rotation_v2.common import (
    RotationActor,
    RotationRef,
    ensure_leader_or_admin_in_uow,
    resolve_rotation_in_uow,
)
from services.rotation_v2.constants import RotationStopReason
from services.rotation_v2.lifecycle import (
    auto_stop_rotation,
    start_rotation,
    stop_rotation,
)
from utils.discord import GuildChannelStatus, is_thread_channel, resolve_guild_channel
from utils.perms import get_missing_channel_permissions
from views.rotation_v2.common import (
    build_server_membership_snapshot,
    extract_positive_snowflake,
)
from views.rotation_v2.lifecycle_views import (
    build_rotation_started_view,
    build_rotation_stopped_view,
)

from .common import (
    execute_bound_rotation_command,
    load_server_channel_bindings,
    publish_public_rotation_view,
    resolve_channel_cache,
    resolve_runtime_and_dispatcher,
)
from .runtime import RotationV2Runtime
from .validation import classify_channel_stop_reason, resolve_rotation_channel

logger = logging.getLogger(__name__)

_MEDIA_CHANNEL_TYPE = getattr(discord.ChannelType, "media", None)
_THREAD_PARENT_CHANNEL_TYPES: Final[frozenset[discord.ChannelType]] = frozenset(
    channel_type
    for channel_type in (discord.ChannelType.text, discord.ChannelType.forum, _MEDIA_CHANNEL_TYPE)
    if isinstance(channel_type, discord.ChannelType)
)


def _can_host_rotation_threads(*, channel: object) -> bool:
    """Returns True when `channel` is a guild channel type that can contain threads."""
    return getattr(channel, "type", None) in _THREAD_PARENT_CHANNEL_TYPES


def _lookup_cached_guild_channel(*, guild: discord.Guild | None, channel_id: int) -> object | None:
    """Looks up a channel or active thread in `guild`'s local cache without making REST calls."""
    if guild is None:
        return None
    get_channel_or_thread = getattr(guild, "get_channel_or_thread", None)
    if callable(get_channel_or_thread):
        return get_channel_or_thread(channel_id)
    get_channel = getattr(guild, "get_channel", None)
    if callable(get_channel):
        return get_channel(channel_id)
    return None


async def _reconcile_uncached_child_threads(
    *,
    bot: commands.Bot,
    guild: discord.Guild | None,
    guild_id: int,
    parent_channel_id: int,
    server_bindings: Mapping[int, CachedRotationChannelBinding],
    handled_channel_ids: set[int],
    runtime: RotationV2Runtime | None,
    channel_cache: RotationChannelCacheProtocol,
    uow_factory: RotationUnitOfWorkFactory | None,
) -> None:
    """Checks running bound channels absent from `after.threads` (such as archived threads) for lost access."""
    for binding_channel_id, binding in server_bindings.items():
        if binding_channel_id in handled_channel_ids or binding.status is not RotationStatus.RUNNING:
            continue

        # Fast-path cached entries without REST calls: only stop cached threads under this parent.
        cached_channel = _lookup_cached_guild_channel(guild=guild, channel_id=binding_channel_id)
        if cached_channel is not None:
            if (
                is_thread_channel(channel=cached_channel)
                and getattr(cached_channel, "parent_id", None) == parent_channel_id
            ):
                await _maybe_auto_stop_channel(
                    guild_id=guild_id,
                    channel_id=binding_channel_id,
                    reason=RotationStopReason.MISSING_PERMISSIONS,
                    runtime=runtime,
                    channel_cache=channel_cache,
                    uow_factory=uow_factory,
                    delete_messages=False,
                )
            continue

        # Uncached running binding may be an archived thread or a deleted channel; resolve it via REST.
        try:
            resolution = await resolve_guild_channel(
                guild=guild,
                channel_id=binding_channel_id,
                bot=bot,
                guild_id=guild_id,
                require_messageable=False,
                require_guild_id=True,
            )
        except Exception:
            logger.exception(
                "Failed to resolve uncached rotation channel %s during parent update in server %s",
                binding_channel_id,
                guild_id,
            )
            continue

        stop_reason: RotationStopReason | None = None
        if resolution.status is GuildChannelStatus.NOT_FOUND:
            stop_reason = RotationStopReason.CHANNEL_DELETED
        elif resolution.status is GuildChannelStatus.FORBIDDEN:
            stop_reason = RotationStopReason.MISSING_PERMISSIONS
        elif resolution.status is GuildChannelStatus.HTTP_ERROR and isinstance(resolution.error, discord.HTTPException):
            stop_reason = classify_channel_stop_reason(error=resolution.error)
        elif (
            resolution.status is GuildChannelStatus.OK
            and resolution.channel is not None
            and is_thread_channel(channel=resolution.channel)
            and getattr(resolution.channel, "parent_id", None) == parent_channel_id
        ):
            stop_reason = (
                RotationStopReason.CHANNEL_LOCKED
                if getattr(resolution.channel, "locked", False) is True
                else RotationStopReason.MISSING_PERMISSIONS
            )

        if stop_reason is not None:
            await _maybe_auto_stop_channel(
                guild_id=guild_id,
                channel_id=binding_channel_id,
                reason=stop_reason,
                runtime=runtime,
                channel_cache=channel_cache,
                uow_factory=uow_factory,
                delete_messages=False,
            )


async def _start_after_channel_check(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    guild_id: int,
    actor: RotationActor,
    rotation_ref: RotationRef,
    dispatcher,
    uow_factory: RotationUnitOfWorkFactory | None,
):
    # Verify rotation binding and leader/admin authorization before probing Discord channel
    # permissions so non-leaders in unbound or inaccessible channels get auth/binding errors.
    async def _precheck(uow: RotationUnitOfWork) -> None:
        rotation = await resolve_rotation_in_uow(
            uow=uow,
            server_id=guild_id,
            ref=rotation_ref,
            lock=False,
            action="start",
        )
        await ensure_leader_or_admin_in_uow(
            uow=uow,
            rotation=rotation,
            actor=actor,
            action="start",
        )

    await run_uow_with_retry(
        _precheck,
        uow_factory=uow_factory,
        idempotent=True,
        operation_name="rotation_v2.lifecycle.start_precheck",
    )
    if rotation_ref.channel_id is not None:
        await resolve_rotation_channel(
            bot=bot,
            guild=interaction.guild,
            guild_id=guild_id,
            channel_id=rotation_ref.channel_id,
        )
    return await start_rotation(
        server_id=guild_id,
        actor=actor,
        rotation=rotation_ref,
        membership=build_server_membership_snapshot(guild=interaction.guild, server_id=guild_id),
        dispatcher=dispatcher,
        uow_factory=uow_factory,
    )


async def _maybe_auto_stop_channel(
    *,
    guild_id: int,
    channel_id: int,
    reason: RotationStopReason,
    runtime: RotationV2Runtime | None,
    channel_cache: RotationChannelCacheProtocol | None,
    uow_factory: RotationUnitOfWorkFactory | None,
    delete_messages: bool,
) -> None:
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    cache = resolve_channel_cache(channel_cache=channel_cache, runtime=resolved_runtime)
    found, binding = cache.lookup_binding(server_id=guild_id, channel_id=channel_id)
    # Warm the server cache on a cold miss so zero-rotation guilds do not hit Neon on every event.
    if not found:
        try:
            server_bindings = await load_server_channel_bindings(
                cache=cache,
                server_id=guild_id,
                uow_factory=uow_factory,
                operation_name="rotation_v2.lifecycle.load_server_channel_bindings",
            )
        except Exception:
            logger.exception(
                "Failed to load rotation bindings while checking channel %s (server %s, reason=%s)",
                channel_id,
                guild_id,
                reason,
            )
            return
        binding = server_bindings.get(channel_id)
    # Fast-exit when cache proves this channel is unbound or already stopped.
    if binding is None or binding.status is not RotationStatus.RUNNING:
        return

    ref = RotationRef.by_id(binding.rotation_id)
    try:
        stopped = await auto_stop_rotation(
            server_id=guild_id,
            rotation=ref,
            reason=reason,
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        )
    except Exception:
        logger.exception(
            "Failed to auto-stop rotation in channel %s (server %s, reason=%s)",
            channel_id,
            guild_id,
            reason,
        )
        return

    if delete_messages and stopped is not None and resolved_runtime is not None:
        await resolved_runtime.delivery.delete_channel_messages(
            server_id=guild_id,
            channel_id=stopped.rotation.channel_id,
            message_ids=(*stopped.cancelled_checkin_message_ids, *stopped.cancelled_fill_message_ids),
        )


async def handle_slash_rotation_start(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Starts the bound channel's rotation after verifying channel access and posts the start card."""
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    executed = await execute_bound_rotation_command(
        interaction=interaction,
        action="start",
        command_label="/rotation start",
        log=logger,
        default_ephemeral=False,
        operation=lambda guild_id, actor, rotation_ref: _start_after_channel_check(
            bot=bot,
            interaction=interaction,
            guild_id=guild_id,
            actor=actor,
            rotation_ref=rotation_ref,
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, result, embed_color, is_ephemeral = executed
    view, allowed_mentions = build_rotation_started_view(result=result, embed_color=embed_color)
    await publish_public_rotation_view(
        interaction=interaction,
        view=view,
        is_ephemeral=is_ephemeral,
        ephemeral_confirmation="Rotation started.",
        allowed_mentions=allowed_mentions,
        log=logger,
    )
    if resolved_runtime is not None and result.opened_fills:
        await resolved_runtime.delivery.deliver_opened_fills(
            rotation=result.rotation,
            opened_fills=result.opened_fills,
        )


async def handle_slash_rotation_stop(
    *,
    bot: commands.Bot,
    interaction: discord.Interaction,
    runtime: RotationV2Runtime | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Stops the bound channel's running rotation, cleans up prompts, and posts the stop card."""
    del bot
    resolved_runtime, dispatcher = resolve_runtime_and_dispatcher(runtime=runtime)
    executed = await execute_bound_rotation_command(
        interaction=interaction,
        action="stop",
        command_label="/rotation stop",
        log=logger,
        default_ephemeral=False,
        operation=lambda guild_id, actor, rotation_ref: stop_rotation(
            server_id=guild_id,
            actor=actor,
            rotation=rotation_ref,
            dispatcher=dispatcher,
            uow_factory=uow_factory,
        ),
    )
    if executed is None:
        return

    _guild_id, _actor, result, embed_color, is_ephemeral = executed
    if resolved_runtime is not None:
        await resolved_runtime.delivery.delete_channel_messages(
            server_id=result.rotation.server_id,
            channel_id=result.rotation.channel_id,
            message_ids=(*result.cancelled_checkin_message_ids, *result.cancelled_fill_message_ids),
        )
    view = build_rotation_stopped_view(result=result, embed_color=embed_color)
    await publish_public_rotation_view(
        interaction=interaction,
        view=view,
        is_ephemeral=is_ephemeral,
        ephemeral_confirmation="Rotation stopped.",
        log=logger,
    )


async def handle_rotation_v2_channel_or_thread_deleted(
    *,
    bot: commands.Bot,
    guild_id: int | None,
    channel_id: int | None,
    reason: RotationStopReason = RotationStopReason.CHANNEL_DELETED,
    runtime: RotationV2Runtime | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Auto-stops a running rotation in O(1) memory when its bound channel or thread is deleted."""
    if getattr(bot, "connect_db", True) is False:
        return
    valid_guild_id = extract_positive_snowflake(value=guild_id)
    valid_channel_id = extract_positive_snowflake(value=channel_id)
    if valid_guild_id is None or valid_channel_id is None:
        return
    await _maybe_auto_stop_channel(
        guild_id=valid_guild_id,
        channel_id=valid_channel_id,
        reason=reason,
        runtime=runtime,
        channel_cache=channel_cache,
        uow_factory=uow_factory,
        delete_messages=False,
    )


async def handle_rotation_v2_thread_update(
    *,
    bot: commands.Bot,
    before: discord.Thread,
    after: discord.Thread,
    runtime: RotationV2Runtime | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Auto-stops a running rotation when its bound thread transitions to locked."""
    if getattr(bot, "connect_db", True) is False:
        return
    was_locked = getattr(before, "locked", False) is True
    is_locked = getattr(after, "locked", False) is True
    if was_locked or not is_locked:
        return
    guild_id = extract_positive_snowflake(value=getattr(getattr(after, "guild", None), "id", None))
    channel_id = extract_positive_snowflake(value=getattr(after, "id", None))
    if guild_id is None or channel_id is None:
        return
    await _maybe_auto_stop_channel(
        guild_id=guild_id,
        channel_id=channel_id,
        reason=RotationStopReason.CHANNEL_LOCKED,
        runtime=runtime,
        channel_cache=channel_cache,
        uow_factory=uow_factory,
        delete_messages=True,
    )


async def handle_rotation_v2_channel_update(
    *,
    bot: commands.Bot,
    before: discord.abc.GuildChannel,
    after: discord.abc.GuildChannel,
    runtime: RotationV2Runtime | None = None,
    channel_cache: RotationChannelCacheProtocol | None = None,
    uow_factory: RotationUnitOfWorkFactory | None = None,
) -> None:
    """Auto-stops a running rotation when the bot loses view or send permissions in its channel."""
    del before
    if getattr(bot, "connect_db", True) is False:
        return
    guild = getattr(after, "guild", None)
    guild_id = extract_positive_snowflake(value=getattr(guild, "id", None))
    channel_id = extract_positive_snowflake(value=getattr(after, "id", None))
    if guild_id is None or channel_id is None:
        return
    cache = resolve_channel_cache(channel_cache=channel_cache, runtime=runtime)
    candidate_targets: list[tuple[int, object]] = [(channel_id, after)]
    candidate_ids: set[int] = {channel_id}
    for thread in getattr(after, "threads", ()):
        thread_id = extract_positive_snowflake(value=getattr(thread, "id", None))
        if thread_id is not None and thread_id != channel_id:
            candidate_targets.append((thread_id, thread))
            candidate_ids.add(thread_id)

    # Check inherited thread permissions on parent channels so archived child threads are reconciled too.
    parent_missing_thread_perms = _can_host_rotation_threads(channel=after) and bool(
        get_missing_channel_permissions(
            guild=guild,
            channel=after,
            required_permissions=("view_channel", "send_messages_in_threads"),
        )
    )

    server_bindings = cache.peek_server_bindings(server_id=guild_id)
    if server_bindings is not None:
        # Warm cache fast path: skip all permission and REST work when the server has no running rotations.
        if not any(binding.status is RotationStatus.RUNNING for binding in server_bindings.values()):
            return
        for target_channel_id, target_channel in candidate_targets:
            binding = server_bindings.get(target_channel_id)
            if binding is None or binding.status is not RotationStatus.RUNNING:
                continue
            missing = get_missing_channel_permissions(
                guild=guild,
                channel=target_channel,
                required_permissions=("view_channel", "send_messages"),
            )
            if not missing:
                continue
            await _maybe_auto_stop_channel(
                guild_id=guild_id,
                channel_id=target_channel_id,
                reason=RotationStopReason.MISSING_PERMISSIONS,
                runtime=runtime,
                channel_cache=cache,
                uow_factory=uow_factory,
                delete_messages=False,
            )
        if parent_missing_thread_perms:
            await _reconcile_uncached_child_threads(
                bot=bot,
                guild=guild,
                guild_id=guild_id,
                parent_channel_id=channel_id,
                server_bindings=server_bindings,
                handled_channel_ids=candidate_ids,
                runtime=runtime,
                channel_cache=cache,
                uow_factory=uow_factory,
            )
        return

    # Cold cache path: inspect permissions before touching the DB so healthy channel edits
    # never wake Neon, then warm bindings once for this guild if any target lost permissions.
    missing_targets = [
        target_channel_id
        for target_channel_id, target_channel in candidate_targets
        if get_missing_channel_permissions(
            guild=guild,
            channel=target_channel,
            required_permissions=("view_channel", "send_messages"),
        )
    ]
    if not missing_targets and not parent_missing_thread_perms:
        return

    try:
        server_bindings = await load_server_channel_bindings(
            cache=cache,
            server_id=guild_id,
            uow_factory=uow_factory,
            operation_name="rotation_v2.lifecycle.load_server_channel_bindings",
        )
    except Exception:
        logger.exception(
            "Failed to load rotation bindings during channel permission check in server %s",
            guild_id,
        )
        return

    for target_channel_id in missing_targets:
        binding = server_bindings.get(target_channel_id)
        if binding is None or binding.status is not RotationStatus.RUNNING:
            continue
        await _maybe_auto_stop_channel(
            guild_id=guild_id,
            channel_id=target_channel_id,
            reason=RotationStopReason.MISSING_PERMISSIONS,
            runtime=runtime,
            channel_cache=cache,
            uow_factory=uow_factory,
            delete_messages=False,
        )
    if parent_missing_thread_perms:
        await _reconcile_uncached_child_threads(
            bot=bot,
            guild=guild,
            guild_id=guild_id,
            parent_channel_id=channel_id,
            server_bindings=server_bindings,
            handled_channel_ids=candidate_ids,
            runtime=runtime,
            channel_cache=cache,
            uow_factory=uow_factory,
        )

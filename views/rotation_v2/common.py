"""Shared Discord-to-service bridge helpers and persistent view runtime registry for rotation v2."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from uuid import UUID

import discord

from data.rotation_v2.types import RotationSummary
from data.server_config.queries import get_server_config
from services.party.types import PartyRoleWarningCode
from services.rotation_v2.checkins import ConfirmCheckinResult, DeclineCheckinResult
from services.rotation_v2.claims import ClaimSlotResult
from services.rotation_v2.common import RotationActor
from services.rotation_v2.cover import DropCoverResult, KeepCoverResult
from services.rotation_v2.effects import RotationEffectDispatcher
from services.rotation_v2.eligibility import ServerMembershipSnapshot
from utils.interactions import send_ephemeral_notice
from utils.perms import is_server_admin
from utils.user import is_guild_chunked
from utils.validation import is_strict_int
from views.components import edit_view_from_interaction
from views.rotation_v2.formatting.common import MAX_ROTATION_INLINE_SLOTS, ROTATION_EMBED_COLOR
from views.rotation_v2.formatting.notices import format_rotation_display_update_failed_message

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RotationV2ViewRuntime:
    """Process-wide callbacks and dispatcher injected into persistent rotation v2 buttons."""

    dispatcher: RotationEffectDispatcher | None = None
    on_checkin_confirmed: Callable[[discord.Interaction, ConfirmCheckinResult], Awaitable[None]] | None = None
    on_checkin_declined: Callable[[discord.Interaction, DeclineCheckinResult], Awaitable[None]] | None = None
    on_cover_kept: Callable[[discord.Interaction, KeepCoverResult], Awaitable[None]] | None = None
    on_cover_dropped: Callable[[discord.Interaction, DropCoverResult], Awaitable[None]] | None = None
    on_slot_claimed: Callable[[discord.Interaction, ClaimSlotResult], Awaitable[None]] | None = None


_runtime: RotationV2ViewRuntime = RotationV2ViewRuntime()


def _extract_member_role_ids(*, member: object, guild_id: int | None = None) -> frozenset[int] | None:
    """Extracts role snowflake IDs from a Discord member, preferring `_roles` to avoid sorting allocations."""
    raw_roles = getattr(member, "_roles", None)
    if isinstance(raw_roles, discord.utils.SnowflakeList):
        role_ids = {role_id for role_id in raw_roles if is_strict_int(role_id) and role_id > 0}
        # Real discord.Member._roles omits the default @everyone role (id == guild.id).
        if is_strict_int(guild_id) and guild_id > 0:
            role_ids.add(guild_id)
        return frozenset(role_ids)
    roles = getattr(member, "roles", None)
    if roles is None:
        return None
    role_ids = set()
    for role in roles:
        role_id = getattr(role, "id", None)
        if is_strict_int(role_id) and role_id > 0:
            role_ids.add(role_id)
    return frozenset(role_ids)


def get_rotation_v2_view_runtime() -> RotationV2ViewRuntime:
    """Returns the currently registered runtime hooks for persistent rotation v2 views."""
    return _runtime


def register_rotation_v2_view_runtime(runtime: RotationV2ViewRuntime) -> None:
    """Replaces the process-wide runtime hooks used by persistent rotation v2 views."""
    global _runtime
    _runtime = runtime


def clear_rotation_v2_view_runtime() -> None:
    """Resets persistent rotation v2 view runtime hooks back to empty defaults."""
    global _runtime
    _runtime = RotationV2ViewRuntime()


def resolve_rotation_v2_dispatcher(
    *,
    dispatcher: RotationEffectDispatcher | None,
) -> RotationEffectDispatcher | None:
    """Returns an explicit dispatcher override, or falls back to the registered runtime dispatcher."""
    if dispatcher is not None:
        return dispatcher
    return _runtime.dispatcher


async def invoke_optional_view_callback[ResultT](
    *,
    callback: Callable[[discord.Interaction, ResultT], Awaitable[None]] | None,
    interaction: discord.Interaction,
    result: ResultT,
    label: str,
) -> None:
    """Runs an optional post-commit view callback while isolating non-cancellation errors."""
    if callback is None:
        return
    try:
        await callback(interaction, result)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Rotation v2 view callback %s failed", label)


async def invoke_optional_interaction_callback(
    *,
    callback: Callable[[discord.Interaction], Awaitable[None]] | None,
    interaction: discord.Interaction,
    label: str,
) -> None:
    """Runs an optional interaction-only view callback while isolating non-cancellation errors."""
    if callback is None:
        return
    try:
        await callback(interaction)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Rotation v2 view callback %s failed", label)


async def run_optional_role_sync_callback[ResultT](
    *,
    callback: Callable[[discord.Interaction, ResultT], Awaitable[Sequence[PartyRoleWarningCode]]] | None,
    interaction: discord.Interaction,
    result: ResultT,
    label: str,
) -> tuple[PartyRoleWarningCode, ...]:
    """Runs an optional Discord role-sync callback while isolating non-cancellation errors."""
    if callback is None:
        return ()
    try:
        return tuple(await callback(interaction, result))
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Rotation v2 role sync callback %s failed", label)
        return ()


async def safe_edit_view_from_interaction(
    *,
    interaction: discord.Interaction,
    view: discord.ui.LayoutView,
    context_label: str,
) -> bool:
    """Edits the source message for `interaction`, returning False on Discord HTTP/NotFound errors."""
    try:
        await edit_view_from_interaction(interaction=interaction, view=view)
    except (discord.NotFound, discord.HTTPException):
        logger.debug("Could not edit %s message for interaction", context_label)
        return False
    return True


async def edit_view_or_send_fallback_confirmation(
    *,
    interaction: discord.Interaction,
    view: discord.ui.LayoutView,
    context_label: str,
    confirmation: str,
    changed: bool = True,
) -> bool:
    """Edits the card via `interaction`, sending an ephemeral fallback confirmation if the edit fails."""
    edited = await safe_edit_view_from_interaction(
        interaction=interaction,
        view=view,
        context_label=context_label,
    )
    if not edited:
        await send_ephemeral_notice(
            interaction=interaction,
            message=format_rotation_display_update_failed_message(
                confirmation=confirmation,
                changed=changed,
            ),
        )
    return edited


async def resolve_rotation_embed_color(*, server_id: int, use_cache: bool = True) -> int:
    """Loads the server's configured embed color from cache, falling back to `ROTATION_EMBED_COLOR`."""
    try:
        config = await get_server_config(server_id=server_id, use_cache=use_cache)
        return config.embed_color.hex_value
    except Exception:
        logger.debug("Falling back to default rotation embed color for server %s", server_id, exc_info=True)
        return ROTATION_EMBED_COLOR


async def resolve_rotation_actor(
    *,
    server_id: int,
    user: discord.abc.Snowflake,
    use_cache: bool = True,
) -> RotationActor:
    """Builds a `RotationActor` using the server's configured admin roles."""
    config = await get_server_config(server_id=server_id, use_cache=use_cache)
    return RotationActor(
        user_id=user.id,
        is_server_admin=is_server_admin(user=user, admin_role_ids=config.admin_role_ids),
    )


def build_server_membership_snapshot(
    *,
    guild: discord.Guild | None,
    server_id: int,
    extra_members: Sequence[discord.Member] = (),
) -> ServerMembershipSnapshot | None:
    """Builds a `ServerMembershipSnapshot` from guild cache plus any explicitly resolved members."""
    if guild is None:
        return None

    member_role_ids_by_user: dict[int, frozenset[int]] = {}
    guild_id = getattr(guild, "id", server_id)
    cached_members = getattr(guild, "members", ())
    for member in cached_members:
        member_id = getattr(member, "id", None)
        if not is_strict_int(member_id) or member_id <= 0:
            continue
        role_ids = _extract_member_role_ids(member=member, guild_id=guild_id)
        if role_ids is not None:
            member_role_ids_by_user[member_id] = role_ids

    # Merge explicit members (such as interaction.user or UserSelect picks) so blocked-role
    # checks stay accurate even when the guild cache is not fully chunked.
    for member in extra_members:
        member_id = getattr(member, "id", None)
        if not is_strict_int(member_id) or member_id <= 0:
            continue
        role_ids = _extract_member_role_ids(member=member, guild_id=guild_id)
        if role_ids is not None:
            member_role_ids_by_user[member_id] = role_ids

    return ServerMembershipSnapshot(
        server_id=server_id,
        is_complete=is_guild_chunked(guild=guild),
        member_role_ids_by_user=member_role_ids_by_user,
    )


def build_interaction_membership_snapshot(
    *,
    guild: discord.Guild | None,
    server_id: int,
    user: object,
) -> ServerMembershipSnapshot | None:
    """Builds a membership snapshot including `user` when Discord resolved them as a `Member`."""
    extra_members = (user,) if isinstance(user, discord.Member) else ()
    return build_server_membership_snapshot(
        guild=guild,
        server_id=server_id,
        extra_members=extra_members,
    )


def extract_positive_snowflake(*, value: object) -> int | None:
    """Returns `value` when it is a strict positive Discord snowflake integer, else `None`."""
    if is_strict_int(value) and value > 0:
        return value
    return None


def collect_summary_display_user_ids(
    *,
    summary: RotationSummary,
    team_id: UUID | None = None,
) -> tuple[int, ...]:
    """Collects deduplicated user IDs needing display names on a rotation overview or team inspector."""
    user_ids: list[int] = list(summary.leader_ids)
    include_inline = team_id is not None or summary.slot_count <= MAX_ROTATION_INLINE_SLOTS
    if include_inline:
        for team in summary.teams:
            if team_id is not None and team.team_id != team_id:
                continue
            for slot in team.slots:
                if slot.seeded_user_id is not None:
                    user_ids.append(slot.seeded_user_id)
                if slot.active_user_id is not None:
                    user_ids.append(slot.active_user_id)
    return tuple(dict.fromkeys(user_ids))


class GuardedRotationViewMixin:
    """Shared busy/resolved/timeout guard state machine for interactive rotation v2 cards."""

    is_ephemeral: bool
    message: discord.Message | None
    _is_busy: bool
    _resolved: bool
    _timeout_pending: bool

    def _init_guard_state(self) -> None:
        self.message = None
        self._is_busy = False
        self._resolved = False
        self._timeout_pending = False

    def _capture_message(self, *, interaction: discord.Interaction) -> None:
        if not self.is_ephemeral and self.message is None and interaction.message is not None:
            self.message = interaction.message

    def _mark_resolved(self) -> None:
        # Clear any deferred timeout once a terminal state completes.
        self._resolved = True
        self._timeout_pending = False

    async def _finish_busy_guard(self) -> None:
        self._is_busy = False
        # Finalize any timeout that fired while an async operation was still in flight.
        if self._timeout_pending and not self._resolved:
            await self._apply_timeout()

    async def _apply_timeout(self) -> None:
        raise NotImplementedError

    async def on_timeout(self) -> None:
        """Defer timeout rendering while busy so in-flight mutations can finish cleanly."""
        if self._resolved:
            return
        if self._is_busy:
            self._timeout_pending = True
            return
        await self._apply_timeout()

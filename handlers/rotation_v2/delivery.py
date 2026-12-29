"""Discord message delivery and cleanup coordinator for rotation v2 prompts and cards."""

import asyncio
import logging
from collections.abc import Collection, Sequence
from enum import StrEnum
from typing import Any
from uuid import UUID

import discord

from data.rotation_v2.constants import (
    RotationCheckinStatus,
    RotationFillStatus,
    RotationStatus,
)
from data.rotation_v2.protocols import (
    RotationUnitOfWork,
    RotationUnitOfWorkFactory,
)
from data.rotation_v2.types import (
    RotationRecord,
    RotationSlotRecord,
)
from data.rotation_v2.uow import run_uow_with_retry
from data.rotation_v2.validators import GetRotationInput
from services.rotation_v2.checkins import DeclineCheckinResult, OpenedCheckin, set_checkin_message_id
from services.rotation_v2.claims import ClaimSlotResult
from services.rotation_v2.constants import RotationMemberRemoveReason, RotationStopReason
from services.rotation_v2.cover import DropCoverResult, KeepCoverResult
from services.rotation_v2.errors import RotationV2ErrorCode, RotationV2ServiceError
from services.rotation_v2.fill_lifecycle import AdvancedFillPing, set_fill_prompt_message_id
from services.rotation_v2.fills import OpenedFillRequest
from services.rotation_v2.hooks.types import RotationHookReconcileSummary
from services.rotation_v2.members import RemoveMemberResult
from services.rotation_v2.rotations import MoveRotationChannelResult
from services.rotation_v2.scheduler.types import RotationStartupRecoveryResult, RotationWakeDispatchResult
from utils.validation import is_strict_int
from views.rotation_v2.common import resolve_rotation_embed_color
from views.rotation_v2.formatting.shifts import (
    format_checkin_expired_card,
    format_cover_dropped_card,
    format_fill_expired_card,
)
from views.rotation_v2.shift_views import (
    build_checkin_prompt_view,
    build_checkin_resolved_view,
    build_claim_completed_view,
    build_fill_request_prompt_view,
    build_fill_resolved_view,
)

from .delivery_helpers import (
    ChannelUnreachableCallback,
    invoke_unreachable_callback,
    resolve_has_multiple_teams,
    resolve_sendable_rotation_channel,
    safe_delete_message,
)
from .roles import unassign_rotation_role_for_users
from .validation import DISCORD_UNKNOWN_CHANNEL_CODE, classify_channel_stop_reason

logger = logging.getLogger(__name__)


class _MessageEditOutcome(StrEnum):
    EDITED = "edited"
    NOT_FOUND = "not_found"
    UNREACHABLE = "unreachable"
    FAILED = "failed"


def _classify_message_edit_stop_reason(*, error: discord.HTTPException) -> RotationStopReason | None:
    """Classifies channel-level edit failures without mistaking deleted messages for deleted channels."""
    if isinstance(error, discord.NotFound):
        if error.code == DISCORD_UNKNOWN_CHANNEL_CODE:
            return RotationStopReason.CHANNEL_DELETED
        return None
    return classify_channel_stop_reason(error=error)


def _dedupe_positive_ids(
    *,
    message_ids: Sequence[int],
    exclude_message_ids: Collection[int] = (),
) -> tuple[int, ...]:
    excluded = set(exclude_message_ids)
    return tuple(dict.fromkeys(mid for mid in message_ids if is_strict_int(mid) and mid > 0 and mid not in excluded))


class RotationDiscordDelivery:
    """Delivers, edits, reposts, and cleans up rotation v2 Discord prompt messages."""

    def __init__(
        self,
        *,
        bot: discord.Client,
        uow_factory: RotationUnitOfWorkFactory | None = None,
        on_channel_unreachable: ChannelUnreachableCallback | None = None,
    ) -> None:
        self._bot = bot
        self._uow_factory = uow_factory
        self._on_channel_unreachable = on_channel_unreachable

    async def _resolve_sendable_channel(
        self,
        *,
        server_id: int,
        channel_id: int,
        rotation_id: UUID | None = None,
    ) -> Any | None:
        channel, stop_reason = await resolve_sendable_rotation_channel(
            bot=self._bot,
            server_id=server_id,
            channel_id=channel_id,
            rotation_id=rotation_id,
        )
        if channel is not None:
            return channel
        if rotation_id is not None and stop_reason is not None:
            await invoke_unreachable_callback(
                callback=self._on_channel_unreachable,
                server_id=server_id,
                rotation_id=rotation_id,
                reason=stop_reason,
                log=logger,
            )
        return None

    async def _send_view(
        self,
        *,
        channel: Any,
        server_id: int,
        rotation_id: UUID,
        view: discord.ui.LayoutView,
        allowed_mentions: discord.AllowedMentions,
    ) -> discord.Message | None:
        try:
            return await channel.send(view=view, allowed_mentions=allowed_mentions)
        except discord.HTTPException as err:
            stop_reason = classify_channel_stop_reason(error=err)
            if stop_reason is not None:
                await invoke_unreachable_callback(
                    callback=self._on_channel_unreachable,
                    server_id=server_id,
                    rotation_id=rotation_id,
                    reason=stop_reason,
                    log=logger,
                )
                return None
            logger.warning(
                "Failed sending rotation v2 prompt in server %s rotation %s",
                server_id,
                rotation_id,
                exc_info=True,
            )
            return None

    async def _edit_or_delete_prompt(
        self,
        *,
        channel: Any,
        server_id: int,
        rotation_id: UUID,
        message_id: int,
        view: discord.ui.LayoutView,
    ) -> _MessageEditOutcome:
        """Edits a resolved prompt card, stopping unreachable rotations or deleting on transient failure."""
        try:
            await channel.get_partial_message(message_id).edit(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as err:
            stop_reason = _classify_message_edit_stop_reason(error=err)
            if stop_reason is not None:
                await invoke_unreachable_callback(
                    callback=self._on_channel_unreachable,
                    server_id=server_id,
                    rotation_id=rotation_id,
                    reason=stop_reason,
                    log=logger,
                )
                return _MessageEditOutcome.UNREACHABLE
            if isinstance(err, discord.NotFound):
                # Message was already deleted; no fallback delete or rotation stop is needed.
                return _MessageEditOutcome.NOT_FOUND
            logger.debug("Could not edit rotation v2 message %s", message_id, exc_info=True)
            # Delete the live prompt so stale interactive buttons do not linger when editing fails.
            await safe_delete_message(channel=channel, message_id=message_id, log=logger)
            return _MessageEditOutcome.FAILED
        return _MessageEditOutcome.EDITED

    async def _resolve_structure_meta(
        self,
        *,
        server_id: int,
        rotation_id: UUID,
    ) -> tuple[bool, dict[UUID, tuple[str, RotationSlotRecord]]]:
        """Loads team count and slot records for labeling expired or reposted prompt cards."""

        async def _load(
            uow: RotationUnitOfWork,
        ) -> tuple[bool, dict[UUID, tuple[str, RotationSlotRecord]]]:
            teams = await uow.structure.list_teams(server_id=server_id, rotation_id=rotation_id)
            slots = await uow.structure.list_slots(server_id=server_id, rotation_id=rotation_id)
            teams_by_id = {team.id: team.name for team in teams}
            slot_meta = {slot.id: (teams_by_id.get(slot.team_id, ""), slot) for slot in slots}
            return len(teams) > 1, slot_meta

        return await run_uow_with_retry(
            _load,
            uow_factory=self._uow_factory,
            idempotent=True,
            operation_name="rotation_v2.delivery.load_structure_meta",
        )

    async def _load_rotation_by_id_only(self, *, rotation_id: UUID) -> RotationRecord | None:
        """Looks up a rotation record by primary key."""
        return await run_uow_with_retry(
            lambda uow: uow.rotations.get(GetRotationInput(rotation_id=rotation_id)),
            uow_factory=self._uow_factory,
            idempotent=True,
            operation_name="rotation_v2.delivery.get_rotation",
        )

    async def _send_and_persist_checkin(
        self,
        *,
        channel: Any,
        rotation: RotationRecord,
        opened: OpenedCheckin,
        has_multiple_teams: bool,
        embed_color: int,
        suppress_mentions: bool = False,
    ) -> None:
        view, allowed_mentions = build_checkin_prompt_view(
            rotation=rotation,
            opened=opened,
            has_multiple_teams=has_multiple_teams,
            embed_color=embed_color,
        )
        sent = await self._send_view(
            channel=channel,
            server_id=rotation.server_id,
            rotation_id=rotation.id,
            view=view,
            allowed_mentions=discord.AllowedMentions.none() if suppress_mentions else allowed_mentions,
        )
        if sent is None:
            return
        try:
            updated = await set_checkin_message_id(
                server_id=rotation.server_id,
                checkin_id=opened.checkin.id,
                message_id=sent.id,
                uow_factory=self._uow_factory,
            )
        except asyncio.CancelledError:
            raise
        except RotationV2ServiceError as err:
            if err.code is RotationV2ErrorCode.CHECKIN_NOT_FOUND:
                await safe_delete_message(channel=channel, message_id=sent.id, log=logger)
                return
            logger.exception(
                "Failed persisting check-in message ID %s for check-in %s in rotation %s",
                sent.id,
                opened.checkin.id,
                rotation.id,
            )
            return
        except Exception:
            # Leave the live card in chat; buttons use DynamicItem and the commit may have succeeded.
            logger.exception(
                "Failed persisting check-in message ID %s for check-in %s in rotation %s",
                sent.id,
                opened.checkin.id,
                rotation.id,
            )
            return
        # Clean up the sent prompt if the check-in resolved or was replaced while sending.
        if updated.status is not RotationCheckinStatus.PINGED or updated.message_id != sent.id:
            await safe_delete_message(channel=channel, message_id=sent.id, log=logger)

    async def _send_and_persist_fill(
        self,
        *,
        channel: Any,
        rotation: RotationRecord,
        fill_request_id: UUID,
        view: discord.ui.LayoutView,
        allowed_mentions: discord.AllowedMentions,
    ) -> discord.Message | None:
        sent = await self._send_view(
            channel=channel,
            server_id=rotation.server_id,
            rotation_id=rotation.id,
            view=view,
            allowed_mentions=allowed_mentions,
        )
        if sent is None:
            return None
        try:
            updated = await set_fill_prompt_message_id(
                server_id=rotation.server_id,
                fill_request_id=fill_request_id,
                prompt_message_id=sent.id,
                uow_factory=self._uow_factory,
            )
        except asyncio.CancelledError:
            raise
        except RotationV2ServiceError as err:
            if err.code is RotationV2ErrorCode.FILL_REQUEST_NOT_FOUND:
                await safe_delete_message(channel=channel, message_id=sent.id, log=logger)
                return None
            logger.exception(
                "Failed persisting fill prompt message ID %s for fill %s in rotation %s",
                sent.id,
                fill_request_id,
                rotation.id,
            )
            return None
        except Exception:
            # Leave the live card in chat and return None so callers do not delete an earlier prompt.
            logger.exception(
                "Failed persisting fill prompt message ID %s for fill %s in rotation %s",
                sent.id,
                fill_request_id,
                rotation.id,
            )
            return None
        # Clean up the sent prompt if the fill request closed or was superseded while sending.
        if updated.status is not RotationFillStatus.ACTIVE or updated.prompt_message_id != sent.id:
            await safe_delete_message(channel=channel, message_id=sent.id, log=logger)
            return None
        return sent

    async def send_public_view(
        self,
        *,
        server_id: int,
        channel_id: int,
        rotation_id: UUID,
        view: discord.ui.LayoutView,
        allowed_mentions: discord.AllowedMentions | None = None,
    ) -> discord.Message | None:
        """Resolves a rotation's live channel and posts `view` with unreachable-channel handling."""
        channel = await self._resolve_sendable_channel(
            server_id=server_id,
            channel_id=channel_id,
            rotation_id=rotation_id,
        )
        if channel is None:
            return None
        return await self._send_view(
            channel=channel,
            server_id=server_id,
            rotation_id=rotation_id,
            view=view,
            allowed_mentions=allowed_mentions if allowed_mentions is not None else discord.AllowedMentions.none(),
        )

    async def delete_channel_messages(
        self,
        *,
        server_id: int,
        channel_id: int,
        message_ids: Sequence[int],
        exclude_message_ids: Collection[int] = (),
    ) -> None:
        """Best-effort deletes unique positive Discord message IDs in one channel."""
        targets = _dedupe_positive_ids(
            message_ids=message_ids,
            exclude_message_ids=exclude_message_ids,
        )
        if not targets:
            return
        channel = await self._resolve_sendable_channel(server_id=server_id, channel_id=channel_id)
        if channel is None:
            return
        for message_id in targets:
            await safe_delete_message(channel=channel, message_id=message_id, log=logger)

    async def deliver_opened_checkins(
        self,
        *,
        rotation: RotationRecord,
        opened_checkins: Sequence[OpenedCheckin],
        has_multiple_teams: bool | None = None,
    ) -> None:
        """Posts check-in prompt cards and persists their Discord message IDs."""
        if not opened_checkins:
            return
        channel = await self._resolve_sendable_channel(
            server_id=rotation.server_id,
            channel_id=rotation.channel_id,
            rotation_id=rotation.id,
        )
        if channel is None:
            return
        multi_team = (
            has_multiple_teams
            if has_multiple_teams is not None
            else await resolve_has_multiple_teams(rotation_id=rotation.id, uow_factory=self._uow_factory, log=logger)
        )
        embed_color = await resolve_rotation_embed_color(server_id=rotation.server_id)
        for opened in opened_checkins:
            await self._send_and_persist_checkin(
                channel=channel,
                rotation=rotation,
                opened=opened,
                has_multiple_teams=multi_team,
                embed_color=embed_color,
            )

    async def deliver_opened_fills(
        self,
        *,
        rotation: RotationRecord,
        opened_fills: Sequence[OpenedFillRequest],
        has_multiple_teams: bool | None = None,
    ) -> None:
        """Posts newly opened fill/cover prompt cards and persists their Discord message IDs."""
        if not opened_fills:
            return
        channel = await self._resolve_sendable_channel(
            server_id=rotation.server_id,
            channel_id=rotation.channel_id,
            rotation_id=rotation.id,
        )
        if channel is None:
            return
        multi_team = (
            has_multiple_teams
            if has_multiple_teams is not None
            else await resolve_has_multiple_teams(rotation_id=rotation.id, uow_factory=self._uow_factory, log=logger)
        )
        embed_color = await resolve_rotation_embed_color(server_id=rotation.server_id)
        for opened in opened_fills:
            view, allowed_mentions = build_fill_request_prompt_view(
                rotation=rotation,
                fill_request=opened.fill_request,
                slot_name=opened.slot.name,
                team_name=opened.team_name,
                ping_user_ids=opened.initial_ping_user_ids,
                remaining_candidate_count=opened.remaining_candidate_count,
                has_multiple_teams=multi_team,
                embed_color=embed_color,
            )
            await self._send_and_persist_fill(
                channel=channel,
                rotation=rotation,
                fill_request_id=opened.fill_request.id,
                view=view,
                allowed_mentions=allowed_mentions,
            )

    async def deliver_advanced_fill_pings(
        self,
        *,
        rotation: RotationRecord,
        advanced_pings: Sequence[AdvancedFillPing],
        has_multiple_teams: bool | None = None,
    ) -> None:
        """Posts replacement fill ping cards and deletes superseded prompt messages."""
        if not advanced_pings:
            return
        channel = await self._resolve_sendable_channel(
            server_id=rotation.server_id,
            channel_id=rotation.channel_id,
            rotation_id=rotation.id,
        )
        if channel is None:
            return
        multi_team = (
            has_multiple_teams
            if has_multiple_teams is not None
            else await resolve_has_multiple_teams(rotation_id=rotation.id, uow_factory=self._uow_factory, log=logger)
        )
        embed_color = await resolve_rotation_embed_color(server_id=rotation.server_id)
        for ping in advanced_pings:
            view, allowed_mentions = build_fill_request_prompt_view(
                rotation=rotation,
                fill_request=ping.fill_request,
                slot_name=ping.slot.name,
                team_name=ping.team_name,
                ping_user_ids=ping.ping_user_ids,
                remaining_candidate_count=ping.remaining_candidate_count,
                has_multiple_teams=multi_team,
                embed_color=embed_color,
            )
            sent = await self._send_and_persist_fill(
                channel=channel,
                rotation=rotation,
                fill_request_id=ping.fill_request.id,
                view=view,
                allowed_mentions=allowed_mentions,
            )
            if (
                sent is not None
                and ping.previous_prompt_message_id is not None
                and ping.previous_prompt_message_id != sent.id
            ):
                await safe_delete_message(channel=channel, message_id=ping.previous_prompt_message_id, log=logger)

    async def handle_wake_dispatch_result(self, result: RotationWakeDispatchResult) -> None:
        """Dispatches Discord prompts, edits, and deletions produced by one scheduler wake."""
        # Phase 1: Clean up check-in prompts auto-resolved by seamless playtime continuations.
        for pt in result.playtime_results:
            if pt.resolved_checkin_message_ids:
                await self.delete_channel_messages(
                    server_id=pt.rotation.server_id,
                    channel_id=pt.rotation.channel_id,
                    message_ids=pt.resolved_checkin_message_ids,
                )

        # Phase 2: Newly opened or cancelled check-ins and orphan-vacate fills.
        if result.checkin_process_result is not None:
            rotation = result.checkin_process_result.rotation
            await self.delete_channel_messages(
                server_id=rotation.server_id,
                channel_id=rotation.channel_id,
                message_ids=(*result.cancelled_checkin_message_ids, *result.cancelled_fill_message_ids),
            )
            await self.deliver_opened_checkins(
                rotation=rotation,
                opened_checkins=result.checkin_process_result.opened_checkins,
            )
            await self.deliver_opened_fills(
                rotation=rotation,
                opened_fills=result.opened_fills,
            )

        # Phase 3: Expired check-ins (edit prompt to expired card when slot metadata exists).
        if result.checkin_expire_result is not None:
            rotation = result.checkin_expire_result.rotation
            edited_message_ids: set[int] = set()
            channel_unreachable = False
            expired_with_msg = [
                checkin for checkin in result.checkin_expire_result.expired_checkins if checkin.message_id is not None
            ]
            if expired_with_msg:
                channel = await self._resolve_sendable_channel(
                    server_id=rotation.server_id,
                    channel_id=rotation.channel_id,
                    rotation_id=rotation.id,
                )
                if channel is not None:
                    multi_team, slot_meta = await self._resolve_structure_meta(
                        server_id=rotation.server_id,
                        rotation_id=rotation.id,
                    )
                    embed_color = await resolve_rotation_embed_color(server_id=rotation.server_id)
                    for checkin in expired_with_msg:
                        assert checkin.message_id is not None
                        meta = slot_meta.get(checkin.slot_id)
                        if meta is None:
                            await safe_delete_message(channel=channel, message_id=checkin.message_id, log=logger)
                        else:
                            team_name, slot_rec = meta
                            card_text = format_checkin_expired_card(
                                rotation=rotation,
                                checkin=checkin,
                                slot_name=slot_rec.name,
                                team_name=team_name if multi_team else None,
                            )
                            outcome = await self._edit_or_delete_prompt(
                                channel=channel,
                                server_id=rotation.server_id,
                                rotation_id=rotation.id,
                                message_id=checkin.message_id,
                                view=build_checkin_resolved_view(card_text=card_text, embed_color=embed_color),
                            )
                            if outcome is _MessageEditOutcome.UNREACHABLE:
                                channel_unreachable = True
                                break
                            # Only skip later cleanup when the expired prompt was edited successfully.
                            if outcome is _MessageEditOutcome.EDITED:
                                edited_message_ids.add(checkin.message_id)
            if not channel_unreachable:
                await self.delete_channel_messages(
                    server_id=rotation.server_id,
                    channel_id=rotation.channel_id,
                    message_ids=(*result.cancelled_checkin_message_ids, *result.cancelled_fill_message_ids),
                    exclude_message_ids=edited_message_ids,
                )
                await self.deliver_opened_fills(
                    rotation=rotation,
                    opened_fills=result.opened_fills,
                )

        # Phase 4: Fill ping advances and 30-minute rollovers.
        if result.fill_ping_result is not None:
            await self.deliver_advanced_fill_pings(
                rotation=result.fill_ping_result.rotation,
                advanced_pings=result.fill_ping_result.advanced_pings,
            )
        if result.fill_rollover_result is not None:
            await self.deliver_advanced_fill_pings(
                rotation=result.fill_rollover_result.rotation,
                advanced_pings=result.fill_rollover_result.rolled_pings,
            )

        # Phase 5: Expired fill requests (edit prompt to ended card when slot metadata exists).
        if result.fill_expire_result is not None:
            rotation = result.fill_expire_result.rotation
            expired_with_msg = [
                fill for fill in result.fill_expire_result.expired_fills if fill.prompt_message_id is not None
            ]
            if expired_with_msg:
                channel = await self._resolve_sendable_channel(
                    server_id=rotation.server_id,
                    channel_id=rotation.channel_id,
                    rotation_id=rotation.id,
                )
                if channel is not None:
                    multi_team, slot_meta = await self._resolve_structure_meta(
                        server_id=rotation.server_id,
                        rotation_id=rotation.id,
                    )
                    embed_color = await resolve_rotation_embed_color(server_id=rotation.server_id)
                    for fill in expired_with_msg:
                        assert fill.prompt_message_id is not None
                        meta = slot_meta.get(fill.slot_id)
                        if meta is None:
                            await safe_delete_message(channel=channel, message_id=fill.prompt_message_id, log=logger)
                        else:
                            team_name, slot_rec = meta
                            card_text = format_fill_expired_card(
                                rotation=rotation,
                                fill_request=fill,
                                slot_name=slot_rec.name,
                                team_name=team_name if multi_team else None,
                            )
                            outcome = await self._edit_or_delete_prompt(
                                channel=channel,
                                server_id=rotation.server_id,
                                rotation_id=rotation.id,
                                message_id=fill.prompt_message_id,
                                view=build_fill_resolved_view(card_text=card_text, embed_color=embed_color),
                            )
                            if outcome is _MessageEditOutcome.UNREACHABLE:
                                break

    async def handle_startup_recovery_result(self, result: RotationStartupRecoveryResult) -> None:
        """Deletes check-in prompts resolved during startup playtime reconciliation."""
        for pt in result.playtime_results:
            if pt.resolved_checkin_message_ids:
                await self.delete_channel_messages(
                    server_id=pt.rotation.server_id,
                    channel_id=pt.rotation.channel_id,
                    message_ids=pt.resolved_checkin_message_ids,
                )

    async def handle_hook_reconcile_summary(self, summary: RotationHookReconcileSummary) -> None:
        """Cleans up cancelled prompts, syncs role removals, and posts opened fills after hook reconciles."""
        rotations_by_id: dict[UUID, RotationRecord] = {}
        cancelled_by_rotation: dict[UUID, list[int]] = {}
        evicted_users_by_role: dict[tuple[int, int, str], list[int]] = {}

        # Phase 1: Group cancelled prompt IDs and eligible role-removal targets across evictions and soft reconciles.
        for eviction in summary.evictions:
            rotation = eviction.rotation
            rotations_by_id[rotation.id] = rotation
            bucket = cancelled_by_rotation.setdefault(rotation.id, [])
            bucket.extend(eviction.cancelled_checkin_message_ids)
            bucket.extend(eviction.cancelled_fill_message_ids)
            # Only remove Discord roles for members who are still in the server (skip guild departures).
            if (
                eviction.removed_from_roster
                and rotation.role_id is not None
                and eviction.reason is not RotationMemberRemoveReason.GUILD_LEFT
            ):
                role_key = (rotation.server_id, rotation.role_id, rotation.alias)
                evicted_users_by_role.setdefault(role_key, []).append(eviction.removed_user_id)

        for soft in summary.soft_reconciles:
            rotation = soft.rotation
            rotations_by_id[rotation.id] = rotation
            if soft.cancelled_checkin_message_ids:
                cancelled_by_rotation.setdefault(rotation.id, []).extend(soft.cancelled_checkin_message_ids)

        # Phase 2: Delete cancelled check-in and fill prompt messages per rotation.
        for rotation_id, message_ids in cancelled_by_rotation.items():
            if not message_ids:
                continue
            rotation = rotations_by_id[rotation_id]
            await self.delete_channel_messages(
                server_id=rotation.server_id,
                channel_id=rotation.channel_id,
                message_ids=message_ids,
            )

        # Phase 3: Remove Discord rotation roles for evicted members still in the guild.
        for (server_id, role_id, alias), user_ids in evicted_users_by_role.items():
            guild = self._bot.get_guild(server_id) if callable(getattr(self._bot, "get_guild", None)) else None
            if guild is not None:
                await unassign_rotation_role_for_users(
                    guild=guild,
                    role_id=role_id,
                    alias=alias,
                    user_ids=user_ids,
                )

        # Phase 4: Deliver newly opened fill requests for rotations that are still running.
        if not summary.opened_fills:
            return
        fills_by_rotation: dict[UUID, list[OpenedFillRequest]] = {}
        for opened in summary.opened_fills:
            fills_by_rotation.setdefault(opened.fill_request.rotation_id, []).append(opened)
        for rotation_id, fills in fills_by_rotation.items():
            rotation = rotations_by_id.get(rotation_id)
            if rotation is None:
                rotation = await self._load_rotation_by_id_only(rotation_id=rotation_id)
            if rotation is None or rotation.status is not RotationStatus.RUNNING:
                continue
            await self.deliver_opened_fills(rotation=rotation, opened_fills=fills)

    async def handle_channel_moved(self, *, result: MoveRotationChannelResult) -> None:
        """Removes old-channel prompts and reposts active check-ins and fills without re-pinging."""
        if not result.changed:
            return
        rotation = result.rotation
        # Phase 1: Delete cleared prompts from the previous channel.
        await self.delete_channel_messages(
            server_id=rotation.server_id,
            channel_id=result.previous_channel_id,
            message_ids=(*result.cleared_fill_message_ids, *result.cleared_checkin_message_ids),
        )
        # Phase 2: Resolve the new channel and metadata needed to repost active cards.
        if not result.repost_checkins and not result.repost_fills:
            return
        channel = await self._resolve_sendable_channel(
            server_id=rotation.server_id,
            channel_id=rotation.channel_id,
            rotation_id=rotation.id,
        )
        if channel is None:
            return
        multi_team, slot_meta = await self._resolve_structure_meta(
            server_id=rotation.server_id,
            rotation_id=rotation.id,
        )
        embed_color = await resolve_rotation_embed_color(server_id=rotation.server_id)
        # Phase 3: Repost active check-in prompts without re-pinging users.
        for checkin in result.repost_checkins:
            meta = slot_meta.get(checkin.slot_id)
            if meta is None:
                continue
            team_name, slot_rec = meta
            opened = OpenedCheckin(checkin=checkin, slot=slot_rec, team_name=team_name)
            await self._send_and_persist_checkin(
                channel=channel,
                rotation=rotation,
                opened=opened,
                has_multiple_teams=multi_team,
                embed_color=embed_color,
                suppress_mentions=True,
            )
        # Phase 4: Repost active fill prompts without re-pinging users.
        for fill in result.repost_fills:
            meta = slot_meta.get(fill.slot_id)
            if meta is None:
                continue
            team_name, slot_rec = meta
            view, _ = build_fill_request_prompt_view(
                rotation=rotation,
                fill_request=fill,
                slot_name=slot_rec.name,
                team_name=team_name,
                ping_user_ids=(),
                remaining_candidate_count=0,
                has_multiple_teams=multi_team,
                embed_color=embed_color,
            )
            await self._send_and_persist_fill(
                channel=channel,
                rotation=rotation,
                fill_request_id=fill.id,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def handle_checkin_declined(
        self,
        interaction: discord.Interaction,
        result: DeclineCheckinResult,
    ) -> None:
        """Cleans up sibling prompts and posts opened fills after a check-in decline."""
        source_message_id = getattr(getattr(interaction, "message", None), "id", None)
        excluded = (source_message_id,) if is_strict_int(source_message_id) and source_message_id > 0 else ()
        vacate = result.vacate_result
        await self.delete_channel_messages(
            server_id=result.rotation.server_id,
            channel_id=result.rotation.channel_id,
            message_ids=(*vacate.cancelled_checkin_message_ids, *vacate.cancelled_fill_message_ids),
            exclude_message_ids=excluded,
        )
        await self.deliver_opened_fills(
            rotation=result.rotation,
            opened_fills=vacate.opened_fills,
        )

    async def handle_cover_kept(
        self,
        interaction: discord.Interaction,
        result: KeepCoverResult,
    ) -> None:
        """Deletes any stale cover prompt message that differs from the edited button message."""
        if result.cancelled_fill_message_id is None:
            return
        source_message_id = getattr(getattr(interaction, "message", None), "id", None)
        excluded = (source_message_id,) if is_strict_int(source_message_id) and source_message_id > 0 else ()
        await self.delete_channel_messages(
            server_id=result.rotation.server_id,
            channel_id=result.rotation.channel_id,
            message_ids=(result.cancelled_fill_message_id,),
            exclude_message_ids=excluded,
        )

    async def handle_cover_dropped(
        self,
        interaction: discord.Interaction,
        result: DropCoverResult,
    ) -> None:
        """Cleans up cancelled prompts, edits the cover card if unedited, and posts opened fills."""
        vacate = result.vacate_result
        excluded = (result.cancelled_fill_message_id,) if result.cancelled_fill_message_id is not None else ()
        await self.delete_channel_messages(
            server_id=result.rotation.server_id,
            channel_id=result.rotation.channel_id,
            message_ids=(*vacate.cancelled_checkin_message_ids, *vacate.cancelled_fill_message_ids),
            exclude_message_ids=excluded,
        )
        multi_team: bool | None = None
        channel_unreachable = False
        if result.cancelled_fill_message_id is not None:
            # Ensure the dropped card reflects the final state even if the drop confirm view had no source message.
            channel = await self._resolve_sendable_channel(
                server_id=result.rotation.server_id,
                channel_id=result.rotation.channel_id,
                rotation_id=result.rotation.id,
            )
            if channel is not None:
                multi_team = await resolve_has_multiple_teams(
                    rotation_id=result.rotation.id,
                    uow_factory=self._uow_factory,
                    log=logger,
                )
                embed_color = await resolve_rotation_embed_color(server_id=result.rotation.server_id)
                card_text = format_cover_dropped_card(
                    result=result,
                    dropped_by_user_id=interaction.user.id,
                    has_multiple_teams=multi_team,
                )
                outcome = await self._edit_or_delete_prompt(
                    channel=channel,
                    server_id=result.rotation.server_id,
                    rotation_id=result.rotation.id,
                    message_id=result.cancelled_fill_message_id,
                    view=build_fill_resolved_view(card_text=card_text, embed_color=embed_color),
                )
                channel_unreachable = outcome is _MessageEditOutcome.UNREACHABLE
        if not channel_unreachable:
            await self.deliver_opened_fills(
                rotation=result.rotation,
                opened_fills=vacate.opened_fills,
                has_multiple_teams=multi_team,
            )

    async def handle_slot_claimed(
        self,
        interaction: discord.Interaction,
        result: ClaimSlotResult,
    ) -> None:
        """Cleans up superseded prompts, posts the public claim card, and delivers remainder fills."""
        del interaction
        rotation = result.rotation
        vacate = result.remainder_vacate_result
        await self.delete_channel_messages(
            server_id=rotation.server_id,
            channel_id=rotation.channel_id,
            message_ids=(
                *result.closed_fill_message_ids,
                *result.cancelled_checkin_message_ids,
                *(vacate.cancelled_checkin_message_ids if vacate is not None else ()),
                *(vacate.cancelled_fill_message_ids if vacate is not None else ()),
            ),
        )
        channel = await self._resolve_sendable_channel(
            server_id=rotation.server_id,
            channel_id=rotation.channel_id,
            rotation_id=rotation.id,
        )
        multi_team = await resolve_has_multiple_teams(
            rotation_id=rotation.id,
            uow_factory=self._uow_factory,
            log=logger,
        )
        if channel is not None:
            embed_color = await resolve_rotation_embed_color(server_id=rotation.server_id)
            view = build_claim_completed_view(
                result=result,
                has_multiple_teams=multi_team,
                embed_color=embed_color,
            )
            await self._send_view(
                channel=channel,
                server_id=rotation.server_id,
                rotation_id=rotation.id,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        # Only deliver `opened_remainder_fills`; it is already the canonical list for partial claims.
        await self.deliver_opened_fills(
            rotation=rotation,
            opened_fills=result.opened_remainder_fills,
            has_multiple_teams=multi_team,
        )

    async def handle_member_removed_cleanup(self, *, result: RemoveMemberResult) -> None:
        """Cleans up cancelled prompts and posts opened fills after a member leaves or is removed."""
        await self.delete_channel_messages(
            server_id=result.rotation.server_id,
            channel_id=result.rotation.channel_id,
            message_ids=(*result.cancelled_checkin_message_ids, *result.cancelled_fill_message_ids),
        )
        await self.deliver_opened_fills(
            rotation=result.rotation,
            opened_fills=result.opened_fills,
        )

import asyncio
import logging
from collections.abc import Mapping
from typing import assert_never

import discord

from data.common.validators import ensure_utc_datetime
from data.party.constants import PartyKind
from data.party.mutations import delete_expired_party_members
from data.party.queries import get_party
from data.party.types import ExpiredPartyMembers
from data.user_characters.queries import get_first_user_characters
from data.user_settings.queries import get_user_settings
from services.availability.errors import AvailabilityError
from services.availability.find_parser import parse_availability_find_time
from services.availability.projection import resolve_available_users_at_utc
from services.availability.types import AVAILABILITY_FIND_LOOKAHEAD_DAYS, require_positive_int
from services.classicrank.actions import lookup_classicrank_characters
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.classicrank.types import ClassicRankBatchLookupResult
from services.common import resolve_now
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.party.common import (
    ensure_standard_party,
    normalize_party_lookup_args,
    raise_party_read_not_found,
    to_party_ctx,
)
from services.party.queries import build_party_summary
from services.party.role_sync import unassign_expired_entries_reconciled
from services.party.types import AvailablePartyMemberEntry, PartyAvailabilityResult, PartyRef
from utils.user import resolve_display_names
from utils.validation import is_enum_member

logger = logging.getLogger(__name__)


def _party_availability_entry_sort_key(
    entry: AvailablePartyMemberEntry,
) -> tuple[int, int, int, float, str, int]:
    if entry.classicrank_character is not None:
        tier = 0
        neg_level = -entry.classicrank_character.level
    elif entry.character_name is not None:
        tier = 1
        neg_level = 0
    else:
        tier = 2
        neg_level = 0
    beyond_rank = 0 if entry.extends_beyond_lookahead else 1
    return (
        tier,
        neg_level,
        beyond_rank,
        -entry.remaining.total_seconds(),
        entry.display_name.casefold(),
        entry.user_id,
    )


def _seed_requester_display_name(
    *,
    requester: UserTarget,
    requester_id: int,
    guild_id: int,
    existing_display_names: Mapping[str, str] | None,
) -> dict[str, str] | None:
    known_names = dict(existing_display_names) if existing_display_names is not None else {}
    requester_key = str(requester_id)
    if requester_key not in known_names and isinstance(requester, discord.Member):
        requester_guild = getattr(requester, "guild", None)
        requester_guild_id = getattr(requester_guild, "id", None)
        if requester_guild is None or requester_guild_id == guild_id:
            raw_name = getattr(requester, "display_name", None)
            if isinstance(raw_name, str) and raw_name.strip():
                known_names[requester_key] = raw_name.strip()
    return known_names or None


async def load_party_availability(
    *,
    ctx: GuildContext,
    requester: UserTarget,
    party: PartyRef,
    raw_when: str | None = None,
    lookahead_days: int = AVAILABILITY_FIND_LOOKAHEAD_DAYS,
    existing_display_names: Mapping[str, str] | None = None,
    expected_party_kind: PartyKind = PartyKind.STANDARD,
) -> PartyAvailabilityResult:
    """Finds active party members available at `<when>` (defaulting to now), sorted by character level."""
    # Reject invalid party-kind inputs before querying user settings or the database.
    if not is_enum_member(expected_party_kind, PartyKind):
        raise ValueError(f"Unsupported expected_party_kind: {expected_party_kind!r}")
    requester_id = resolve_user_target_id(target=requester)
    lookahead = require_positive_int(value=lookahead_days, name="lookahead_days")
    normalized_oid, validated_alias = normalize_party_lookup_args(party=party)
    party_ctx = to_party_ctx(ctx=ctx)
    curr_time = resolve_now(curr_time=party_ctx.curr_time)

    settings = await get_user_settings(user_id=requester_id, use_cache=True)
    if settings.timezone is None:
        raise AvailabilityError.timezone_required(user_id=requester_id, action="find")

    parsed_when = parse_availability_find_time(
        raw_when=raw_when,
        now_utc=curr_time,
        timezone=settings.timezone,
    )

    loaded_party = await get_party(
        server_id=party_ctx.guild_id,
        curr_time=curr_time,
        party_id=normalized_oid,
        alias=validated_alias,
    )
    if loaded_party is None:
        raise_party_read_not_found(
            ctx=party_ctx,
            party_oid=normalized_oid,
            alias=validated_alias,
            role_warnings=(),
        )
    # Enforce the expected party kind so standard and rotation lookups stay isolated.
    match expected_party_kind:
        case PartyKind.STANDARD:
            ensure_standard_party(party=loaded_party, action="availability")
        case PartyKind.ROTATION:
            if loaded_party.party_kind != PartyKind.ROTATION:
                raise_party_read_not_found(
                    ctx=party_ctx,
                    party_oid=normalized_oid,
                    alias=validated_alias,
                    role_warnings=(),
                )
        case _:
            assert_never(expected_party_kind)

    expired_out: list[ExpiredPartyMembers] = []
    # Only standard parties can have temporary members that expire.
    if loaded_party.party_kind == PartyKind.STANDARD:
        async with party_ctx.locks.acquire((party_ctx.guild_id, str(loaded_party.id))):
            prune_res = await delete_expired_party_members(
                curr_time=curr_time,
                server_id=party_ctx.guild_id,
                party_id=loaded_party.id,
            )
        if prune_res.expired_by_party:
            expired_out.extend(prune_res.expired_by_party)

    role_warnings = await unassign_expired_entries_reconciled(
        ctx=party_ctx,
        expired_entries=expired_out,
    )

    summary = build_party_summary(party=loaded_party)
    eligible_member_ids = [
        member.user_id
        for member in loaded_party.members
        if member.expires_at is None or ensure_utc_datetime(member.expires_at) > parsed_when.target_utc
    ]
    if not eligible_member_ids:
        return PartyAvailabilityResult(
            summary=summary,
            target_utc=parsed_when.target_utc,
            is_now=parsed_when.is_now,
            lookahead_days=lookahead,
            entries=(),
            role_warnings=role_warnings,
        )

    available_windows = await resolve_available_users_at_utc(
        user_ids=eligible_member_ids,
        target_utc=parsed_when.target_utc,
        lookahead_days=lookahead,
    )
    if not available_windows:
        return PartyAvailabilityResult(
            summary=summary,
            target_utc=parsed_when.target_utc,
            is_now=parsed_when.is_now,
            lookahead_days=lookahead,
            entries=(),
            role_warnings=role_warnings,
        )

    available_user_ids = [window.user_id for window in available_windows]
    resolved_guild = (
        party_ctx.guild
        if party_ctx.guild is not None
        else (party_ctx.bot.get_guild(party_ctx.guild_id) if party_ctx.bot is not None else None)
    )
    known_names = _seed_requester_display_name(
        requester=requester,
        requester_id=requester_id,
        guild_id=party_ctx.guild_id,
        existing_display_names=existing_display_names,
    )
    display_names, first_chars = await asyncio.gather(
        resolve_display_names(
            guild=resolved_guild,
            bot=party_ctx.bot,
            user_ids=available_user_ids,
            existing=known_names,
        ),
        get_first_user_characters(user_ids=available_user_ids),
    )

    classicrank_lookup: ClassicRankBatchLookupResult | None = None
    if first_chars:
        try:
            classicrank_lookup = await lookup_classicrank_characters(
                names=[char.name for char in first_chars.values()],
                curr_time=curr_time,
            )
        except ClassicRankError as err:
            if err.code is not ClassicRankErrorCode.AUTH_FAILED:
                logger.warning(
                    "ClassicRank batch lookup failed (%s) during party availability in server %s",
                    err.code.value,
                    party_ctx.guild_id,
                )
        except Exception:
            logger.warning(
                "Unexpected error during ClassicRank batch lookup in party availability for server %s",
                party_ctx.guild_id,
                exc_info=True,
            )

    entries: list[AvailablePartyMemberEntry] = []
    for window in available_windows:
        char = first_chars.get(window.user_id)
        cr_result = (
            classicrank_lookup.get(name=char.name) if (char is not None and classicrank_lookup is not None) else None
        )
        classicrank_char = cr_result.character if cr_result is not None else None
        entries.append(
            AvailablePartyMemberEntry(
                user_id=window.user_id,
                display_name=display_names.get(str(window.user_id), f"User {window.user_id}"),
                available_until_utc=window.available_until_utc,
                remaining=window.remaining,
                extends_beyond_lookahead=window.extends_beyond_lookahead,
                character_name=char.name if char is not None else None,
                classicrank_character=classicrank_char,
            )
        )

    entries.sort(key=_party_availability_entry_sort_key)
    return PartyAvailabilityResult(
        summary=summary,
        target_utc=parsed_when.target_utc,
        is_now=parsed_when.is_now,
        lookahead_days=lookahead,
        entries=tuple(entries),
        role_warnings=role_warnings,
    )

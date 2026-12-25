import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, assert_never

import discord
from pydantic import TypeAdapter, ValidationError

from data.classicrank.cache import peek_cached_classicrank_character
from data.classicrank.mutations import create_classicrank_daily_history
from data.common.errors import (
    DuplicateRecordError,
    UserCharacterAlreadyRegisteredError,
    UserCharacterCapacityError,
)
from data.metrics.constants import MetricName
from data.user_characters.constants import (
    USER_CHARACTER_NAME_MAX_LENGTH,
    USER_CHARACTER_NORMALIZED_NAME_MAX_LENGTH,
    USER_MAX_CHARACTERS,
)
from data.user_characters.models import UserCharacter
from data.user_characters.mutations import create_user_character, delete_user_character
from data.user_characters.queries import (
    get_all_registered_character_user_ids,
    get_all_user_characters,
    get_user_character_by_name,
    get_user_characters,
)
from data.user_characters.validators import (
    CharacterName,
    UserCharacterFieldErrorType,
    normalize_character_name,
    normalize_character_name_key,
)
from services.classicrank.actions import is_snapshot_fresh, lookup_classicrank_character, lookup_classicrank_characters
from services.classicrank.constants import CLASSICRANK_DEFAULT_WORLD, CLASSICRANK_SNAPSHOT_TTL_SECONDS
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode
from services.classicrank.snapshots import load_cached_classicrank_characters, lookup_cached_classicrank_record
from services.classicrank.types import ClassicRankBatchLookupResult, ClassicRankCharacter, ClassicRankLookupResult
from services.common import (
    authorize_server_admin,
    extract_int_ctx,
    extract_str_ctx,
    map_pydantic_validation_error,
    resolve_action_now,
    validate_field_with_adapter,
)
from services.context import GuildContext, UserTarget, resolve_user_target_id
from services.metrics import record_user_scoped_metric
from services.rotation_hooks import notify_rotation_user_updated
from services.user_characters.errors import UserCharactersError
from services.user_characters.types import (
    AddUserCharacterResult,
    CharacterOwnerLookupResult,
    FoundCharacterRegistration,
    MissingCharacterRegistration,
    PrepareAddUserCharacterResult,
    RemoveUserCharacterResult,
    ServerCharacterEntry,
    ServerCharactersSnapshot,
    UnavailableCharacterRegistration,
    UnregisteredServerMemberEntry,
    UnregisteredServerMembersSnapshot,
    UserCharactersSnapshot,
)
from utils.perms import has_any_role
from utils.user import is_bot_or_system_user, is_guild_chunked, lookup_guild_member, resolve_member_display_name
from utils.validation import is_strict_int

logger = logging.getLogger(__name__)
MAX_CHARACTER_AUTOCOMPLETE_RESULTS: Final[int] = 25
GUILD_MEMBER_CHUNK_TIMEOUT_SECONDS: Final[float] = 5.0
_CHARACTER_NAME_ADAPTER: Final[TypeAdapter[str]] = TypeAdapter(CharacterName)


@dataclass(frozen=True, slots=True)
class _ResolvedCharacterActionTarget:
    """Resolved owner, metric attribution actor, and optional admin ID for character mutations."""

    owner_user_id: int
    owner: UserTarget
    metric_actor: UserTarget
    admin_actor_id: int | None = None


def _reject_bot_target(*, user: UserTarget, action: str) -> None:
    """Rejects bot/system accounts as character owners."""
    if not isinstance(user, int) and is_bot_or_system_user(user):
        raise UserCharactersError.bot_target(user_id=resolve_user_target_id(target=user), action=action)


def _ensure_guild_member_target(*, target: UserTarget, guild_id: int, action: str) -> discord.Member:
    """Verifies `target` is a `discord.Member` belonging to `guild_id`."""
    target_id = resolve_user_target_id(target=target)
    if not isinstance(target, discord.Member):
        raise UserCharactersError.member_not_found(user_id=target_id, action=action)
    target_guild_id = getattr(getattr(target, "guild", None), "id", None)
    if is_strict_int(target_guild_id) and target_guild_id != guild_id:
        raise UserCharactersError.member_not_found(user_id=target_id, action=action)
    return target


async def _fetch_current_guild_member(
    *,
    guild: discord.Guild | None,
    user_id: int,
    action: str,
) -> discord.Member:
    """Resolves a guild member from cache when chunked, otherwise fetches over REST."""
    if guild is None:
        raise UserCharactersError.member_not_found(user_id=user_id, action=action)
    if is_guild_chunked(guild=guild):
        cached = guild.get_member(user_id)
        if cached is None:
            raise UserCharactersError.member_not_found(user_id=user_id, action=action)
        return cached
    try:
        return await guild.fetch_member(user_id)
    except discord.NotFound as err:
        raise UserCharactersError.member_not_found(user_id=user_id, action=action) from err


async def _resolve_character_action_target(
    *,
    user: UserTarget,
    actor: discord.User | discord.Member | None,
    ctx: GuildContext | None,
    action: str,
    verify_current_member: bool = False,
) -> _ResolvedCharacterActionTarget:
    """Authorizes admin delegation when `actor != user` and validates target membership and bot status."""
    user_id = resolve_user_target_id(target=user)
    actor_id = resolve_user_target_id(target=actor) if actor is not None else None
    if actor is None or actor_id == user_id:
        _reject_bot_target(user=user, action=action)
        return _ResolvedCharacterActionTarget(
            owner_user_id=user_id,
            owner=user,
            metric_actor=actor if actor is not None else user,
            admin_actor_id=None,
        )

    if ctx is None:
        raise UserCharactersError.guild_only()

    admin_action = f"admin_{action}"
    await authorize_server_admin(guild_id=ctx.guild_id, user=actor)

    if verify_current_member:
        resolved_owner = await _fetch_current_guild_member(
            guild=ctx.guild,
            user_id=user_id,
            action=admin_action,
        )
    else:
        resolved_owner = _ensure_guild_member_target(
            target=user,
            guild_id=ctx.guild_id,
            action=admin_action,
        )

    _reject_bot_target(user=resolved_owner, action=admin_action)
    return _ResolvedCharacterActionTarget(
        owner_user_id=user_id,
        owner=resolved_owner,
        metric_actor=actor,
        admin_actor_id=actor_id,
    )


def _map_user_character_field_error(
    *,
    error_type: UserCharacterFieldErrorType,
    ctx: Mapping[str, object],
    action: str | None = None,
) -> UserCharactersError:
    """Maps one structured character field error type into a `UserCharactersError`."""
    match error_type:
        case UserCharacterFieldErrorType.NAME_MISSING:
            return UserCharactersError.name_missing(
                action=action,
                max_length=extract_int_ctx(ctx=ctx, key="max_length", default=USER_CHARACTER_NAME_MAX_LENGTH),
            )
        case UserCharacterFieldErrorType.NAME_TOO_LONG:
            return UserCharactersError.name_too_long(
                name=extract_str_ctx(ctx=ctx, key="name"),
                action=action,
                max_length=extract_int_ctx(ctx=ctx, key="max_length", default=USER_CHARACTER_NAME_MAX_LENGTH),
            )
        case _:
            assert_never(error_type)


def map_user_character_validation_error(
    *,
    error: ValidationError,
    action: str | None = None,
) -> tuple[UserCharactersError, ...] | None:
    """Translates user-facing character `ValidationError` entries, or returns `None` on caller bugs."""

    def _map_entry(raw_type: str, ctx: Mapping[str, object]) -> UserCharactersError | None:
        try:
            field_error_type = UserCharacterFieldErrorType(raw_type)
        except ValueError:
            return None
        return _map_user_character_field_error(
            error_type=field_error_type,
            ctx=ctx,
            action=action,
        )

    return map_pydantic_validation_error(error=error, map_entry=_map_entry)


def validate_character_name(*, raw_name: object, action: str | None = None) -> str:
    """Validates and normalizes a character name into a single-line NFC string (1-25 chars)."""
    # Treat None as the user omitting the name argument; other non-string values are caller bugs.
    if raw_name is None:
        raise UserCharactersError.name_missing(action=action, max_length=USER_CHARACTER_NAME_MAX_LENGTH)
    return validate_field_with_adapter(
        adapter=_CHARACTER_NAME_ADAPTER,
        value=raw_name,
        map_error=lambda err: map_user_character_validation_error(error=err, action=action),
    )


async def load_user_characters(
    *,
    user: UserTarget,
    use_cache: bool = True,
    include_classicrank: bool = False,
    ctx: GuildContext | None = None,
    curr_time: datetime | None = None,
) -> UserCharactersSnapshot:
    """Loads a user's registered characters ordered oldest-first, optionally enriched via ClassicRank."""
    user_id = resolve_user_target_id(target=user)
    characters = await get_user_characters(user_id=user_id, use_cache=use_cache)
    classicrank_lookup: ClassicRankBatchLookupResult | None = None
    if include_classicrank and characters:
        lookup_now = curr_time if curr_time is not None else (ctx.curr_time if ctx is not None else None)
        try:
            classicrank_lookup = await lookup_classicrank_characters(
                names=[char.name for char in characters],
                curr_time=lookup_now,
            )
        except ClassicRankError as err:
            if err.code is not ClassicRankErrorCode.AUTH_FAILED:
                logger.warning(
                    "ClassicRank list lookup failed (%s) for user %s in server %s",
                    err.code.value,
                    user_id,
                    ctx.guild_id if ctx is not None else None,
                )
        except Exception:
            logger.warning(
                "Unexpected error during ClassicRank list lookup for user %s in server %s",
                user_id,
                ctx.guild_id if ctx is not None else None,
                exc_info=True,
            )

    return UserCharactersSnapshot(
        user_id=user_id,
        characters=tuple(characters),
        max_characters=USER_MAX_CHARACTERS,
        classicrank_lookup=classicrank_lookup,
    )


async def lookup_server_character_owner(
    *,
    ctx: GuildContext,
    raw_name: str | None,
) -> CharacterOwnerLookupResult:
    """Looks up which current non-bot server member owns a globally registered character."""
    # Phase 1: Validate and normalize the requested character name before touching Discord or DB.
    name = validate_character_name(raw_name=raw_name, action="who")

    # Phase 2: Fail closed when no guild object is available so we avoid an unnecessary DB read.
    guild = ctx.resolve_guild()
    if guild is None:
        logger.warning("Cannot look up character owner in guild %s without a resolved guild object", ctx.guild_id)
        raise UserCharactersError.character_not_registered()

    # Phase 3: Look up the character globally by case-insensitive normalized name.
    character = await get_user_character_by_name(name=name)
    if character is None:
        raise UserCharactersError.character_not_registered()

    # Phase 4: Verify the owner is a current non-bot member of this server.
    # Let transient Discord HTTP errors propagate rather than falsely reporting unregistered.
    member = await lookup_guild_member(
        guild=guild,
        user_id=character.user_id,
        raise_on_http_error=True,
    )
    if member is None or is_bot_or_system_user(member):
        raise UserCharactersError.character_not_registered()

    # Phase 5: Resolve the member's display name for the masked profile link.
    display_name = resolve_member_display_name(member=member, user_id=character.user_id)
    return CharacterOwnerLookupResult(
        character=character,
        user_id=character.user_id,
        display_name=display_name,
    )


def _server_character_sort_key(entry: ServerCharacterEntry) -> tuple[int, int, str, str, int]:
    """Sorts leveled characters first (level descending), then by display name, character name, and user ID."""
    has_level_rank = 0 if entry.character_level is not None else 1
    level_desc = -entry.character_level if entry.character_level is not None else 0
    return (
        has_level_rank,
        level_desc,
        entry.display_name.casefold(),
        entry.character_name.casefold(),
        entry.user_id,
    )


async def load_server_characters(
    *,
    ctx: GuildContext,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> ServerCharactersSnapshot:
    """Loads all registered characters belonging to current guild members, sorted by cached level descending."""
    guild = ctx.resolve_guild()
    if guild is None:
        logger.warning("Cannot load server characters for guild %s without a resolved guild object", ctx.guild_id)
        return ServerCharactersSnapshot(server_id=ctx.guild_id)

    # Phase 1: Load all global character registrations and filter down to current non-bot members of this guild.
    all_characters = await get_all_user_characters()
    if not all_characters:
        return ServerCharactersSnapshot(server_id=ctx.guild_id)

    member_display_names: dict[int, str | None] = {}
    guild_rows: list[tuple[UserCharacter, str]] = []
    for row in all_characters:
        if row.user_id not in member_display_names:
            member = guild.get_member(row.user_id)
            if member is None or is_bot_or_system_user(member):
                member_display_names[row.user_id] = None
            else:
                member_display_names[row.user_id] = resolve_member_display_name(
                    member=member,
                    user_id=row.user_id,
                )

        display_name = member_display_names[row.user_id]
        if display_name is None:
            continue
        guild_rows.append((row, display_name))

    if not guild_rows:
        return ServerCharactersSnapshot(server_id=ctx.guild_id)

    # Phase 2: Enrich guild characters with cached ClassicRank snapshots (L1 cache + PostgreSQL, no live API calls).
    cached_cr_by_key = await load_cached_classicrank_characters(
        character_names=[row.name for row, _ in guild_rows],
        world=world,
        log_context=f"server {ctx.guild_id} character list",
    )

    # Phase 3: Build entries, attach matching ClassicRank profiles, and sort by level descending.
    entries: list[ServerCharacterEntry] = []
    for row, display_name in guild_rows:
        cr_record = lookup_cached_classicrank_record(
            records_by_key=cached_cr_by_key,
            character_name=row.name,
        )
        entries.append(
            ServerCharacterEntry(
                user_id=row.user_id,
                display_name=display_name,
                character=row,
                classicrank_character=cr_record.to_character() if cr_record is not None else None,
            )
        )

    entries.sort(key=_server_character_sort_key)
    return ServerCharactersSnapshot(
        server_id=ctx.guild_id,
        entries=tuple(entries),
    )


def _normalize_role_filter(*, role: discord.Role | None, guild_id: int) -> discord.Role | None:
    """Validates that `role` belongs to `guild_id` and treats `@everyone` as unfiltered (`None`)."""
    if role is None:
        return None
    role_guild_id = getattr(getattr(role, "guild", None), "id", None)
    if is_strict_int(role_guild_id) and role_guild_id != guild_id:
        raise ValueError(f"role.guild.id ({role_guild_id}) does not match guild_id ({guild_id})")
    is_default_fn = getattr(role, "is_default", None)
    # Use strict `is True` so mock roles do not accidentally collapse to the default role.
    if (callable(is_default_fn) and is_default_fn() is True) or role.id == guild_id:
        return None
    return role


async def _ensure_guild_members_chunked(*, guild: discord.Guild) -> bool:
    """Populates the guild member cache when unchunked, returning False if chunking failed."""
    # Use strict `is not False` so mocks without a boolean `chunked` flag skip gateway chunking.
    if getattr(guild, "chunked", True) is not False:
        return True
    try:
        await asyncio.wait_for(guild.chunk(cache=True), timeout=GUILD_MEMBER_CHUNK_TIMEOUT_SECONDS)
    except Exception:
        logger.warning(
            "Failed to chunk members for guild %s; falling back to cached members",
            guild.id,
            exc_info=True,
        )
        return False
    return True


def _member_has_role(*, member: discord.Member, role_id: int) -> bool:
    """Checks role membership without allocating a sorted `member.roles` list on real Discord members."""
    raw_roles = getattr(member, "_roles", None)
    if isinstance(raw_roles, discord.utils.SnowflakeList):
        return raw_roles.has(role_id)
    return has_any_role(user=member, role_ids=(role_id,))


def _unregistered_server_member_sort_key(entry: UnregisteredServerMemberEntry) -> tuple[str, int]:
    """Sorts unregistered members alphabetically (case-insensitive) with user ID tie-breaker."""
    return (entry.display_name.casefold(), entry.user_id)


async def load_unregistered_server_members(
    *,
    ctx: GuildContext,
    actor: discord.User | discord.Member,
    role: discord.Role | None = None,
) -> UnregisteredServerMembersSnapshot:
    """Loads current non-bot server members (optionally filtered by `role`) with no registered characters."""
    # Phase 1: Enforce server admin authorization before inspecting members or querying the database.
    await authorize_server_admin(guild_id=ctx.guild_id, user=actor)

    # Phase 2: Normalize the optional role filter and resolve the guild object without REST calls.
    effective_role = _normalize_role_filter(role=role, guild_id=ctx.guild_id)
    role_id = effective_role.id if effective_role is not None else None
    guild = ctx.resolve_guild()
    if guild is None:
        logger.warning(
            "Cannot load unregistered server members for guild %s without a resolved guild object",
            ctx.guild_id,
        )
        return UnregisteredServerMembersSnapshot(
            server_id=ctx.guild_id,
            role_id=role_id,
            member_cache_incomplete=True,
        )

    # Phase 3: Ensure the member cache is populated, then filter out bots, system accounts, and non-matching roles.
    chunked_ok = await _ensure_guild_members_chunked(guild=guild)
    member_cache_incomplete = not chunked_ok
    eligible_members: dict[int, str] = {}
    for member in guild.members:
        if member.id in eligible_members:
            continue
        if is_bot_or_system_user(member):
            continue
        if effective_role is not None and not _member_has_role(member=member, role_id=effective_role.id):
            continue
        eligible_members[member.id] = resolve_member_display_name(member=member, user_id=member.id)

    # Short-circuit with zero DB queries when no eligible members match (lets scale-to-zero DB stay suspended).
    if not eligible_members:
        return UnregisteredServerMembersSnapshot(
            server_id=ctx.guild_id,
            entries=(),
            role_id=role_id,
            eligible_member_count=0,
            member_cache_incomplete=member_cache_incomplete,
        )

    # Phase 4: Query distinct registered user IDs and return remaining members sorted by display name.
    registered_user_ids = await get_all_registered_character_user_ids()
    unregistered_entries = [
        UnregisteredServerMemberEntry(user_id=user_id, display_name=display_name)
        for user_id, display_name in eligible_members.items()
        if user_id not in registered_user_ids
    ]
    unregistered_entries.sort(key=_unregistered_server_member_sort_key)
    return UnregisteredServerMembersSnapshot(
        server_id=ctx.guild_id,
        entries=tuple(unregistered_entries),
        role_id=role_id,
        eligible_member_count=len(eligible_members),
        member_cache_incomplete=member_cache_incomplete,
    )


def _resolve_canonical_character_name(*, requested_name: str, lookup_result: ClassicRankLookupResult) -> str:
    requested_key = normalize_character_name_key(name=requested_name)
    for raw_candidate in (lookup_result.character.display_name, lookup_result.character.name):
        normalized = normalize_character_name(name=raw_candidate)
        if normalized is None:
            continue
        if len(normalized) > USER_CHARACTER_NAME_MAX_LENGTH:
            continue
        candidate_key = normalize_character_name_key(name=normalized)
        if len(candidate_key) > USER_CHARACTER_NORMALIZED_NAME_MAX_LENGTH:
            continue
        if candidate_key == requested_key:
            return normalized
    return requested_name


async def prepare_add_user_character(
    *,
    user: UserTarget,
    raw_name: str | None,
    ctx: GuildContext | None = None,
    curr_time: datetime | None = None,
    actor: discord.User | discord.Member | None = None,
) -> PrepareAddUserCharacterResult:
    """Validates registration eligibility and fetches optional ClassicRank profile info prior to confirmation."""
    resolved = await _resolve_character_action_target(
        user=user,
        actor=actor,
        ctx=ctx,
        action="add",
    )
    user_id = resolved.owner_user_id
    name = validate_character_name(raw_name=raw_name, action="add")

    existing_by_name = await get_user_character_by_name(name=name)
    if existing_by_name is not None:
        if existing_by_name.user_id == user_id:
            raise UserCharactersError.already_exists(name=name)
        raise UserCharactersError.already_registered_by_other(name=name, owner_user_id=existing_by_name.user_id)

    existing_user_characters = await get_user_characters(user_id=user_id, use_cache=False)
    normalized_key = normalize_character_name_key(name=name)
    if any(char.normalized_name == normalized_key for char in existing_user_characters):
        raise UserCharactersError.already_exists(name=name)
    if len(existing_user_characters) >= USER_MAX_CHARACTERS:
        raise UserCharactersError.capacity_reached(
            max_characters=USER_MAX_CHARACTERS,
            current_count=len(existing_user_characters),
        )

    lookup_now = curr_time if curr_time is not None else (ctx.curr_time if ctx is not None else None)
    try:
        lookup_result = await lookup_classicrank_character(name=name, curr_time=lookup_now)
    except ClassicRankError as err:
        if err.code in (ClassicRankErrorCode.NOT_FOUND, ClassicRankErrorCode.INVALID_NAME):
            return MissingCharacterRegistration(character_name=name)
        if err.code is not ClassicRankErrorCode.AUTH_FAILED:
            logger.warning(
                "ClassicRank pre-registration lookup unavailable (%s) for %r in server %s",
                err.code.value,
                name,
                ctx.guild_id if ctx is not None else None,
            )
        return UnavailableCharacterRegistration(character_name=name)

    resolved_name = _resolve_canonical_character_name(
        requested_name=name,
        lookup_result=lookup_result,
    )
    return FoundCharacterRegistration(
        character_name=resolved_name,
        lookup_result=lookup_result,
    )


def _resolve_registration_seed_snapshot(
    *,
    classicrank_snapshot: ClassicRankCharacter | None,
    normalized_name: str,
    curr_time: datetime,
) -> ClassicRankCharacter | None:
    """Selects a fresh ClassicRank snapshot matching `normalized_name` for day-one history seeding."""
    if classicrank_snapshot is not None:
        cleaned_name = normalize_character_name(name=classicrank_snapshot.name)
        if cleaned_name is None or normalize_character_name_key(name=cleaned_name) != normalized_name:
            logger.warning(
                "Skipping day-one history seed due to snapshot name mismatch: expected=%r, got=%r",
                normalized_name,
                classicrank_snapshot.name,
            )
            return None
        return classicrank_snapshot

    # Fall back to the L1 ClassicRank cache when a caller did not pass the prepare-step snapshot directly.
    found, cached = peek_cached_classicrank_character(
        world=CLASSICRANK_DEFAULT_WORLD,
        normalized_name=normalized_name,
    )
    if not found or cached is None:
        return None
    ttl = timedelta(seconds=CLASSICRANK_SNAPSHOT_TTL_SECONDS)
    if not is_snapshot_fresh(fetched_at=cached.fetched_at, curr_time=curr_time, ttl=ttl):
        return None
    return cached.to_character()


async def _seed_registration_daily_history(
    *,
    snapshot: ClassicRankCharacter,
    user_id: int,
    character_name: str,
    curr_time: datetime,
) -> None:
    """Best-effort inserts an initial daily history row without failing registration on seed errors."""
    try:
        await create_classicrank_daily_history(
            snapshot=snapshot,
            utc_day=curr_time.date(),
            recorded_at=curr_time,
        )
    except Exception:
        logger.warning(
            "Failed to seed ClassicRank daily history on registration for character %r (user %s)",
            character_name,
            user_id,
            exc_info=True,
        )


async def add_user_character(
    *,
    user: UserTarget,
    raw_name: str | None,
    ctx: GuildContext | None = None,
    curr_time: datetime | None = None,
    actor: discord.User | discord.Member | None = None,
    verify_target_member: bool = False,
    classicrank_snapshot: ClassicRankCharacter | None = None,
) -> AddUserCharacterResult:
    """Validates and registers a new character for a user."""
    resolved = await _resolve_character_action_target(
        user=user,
        actor=actor,
        ctx=ctx,
        action="add",
        verify_current_member=verify_target_member,
    )
    user_id = resolved.owner_user_id
    curr_time = resolve_action_now(curr_time=curr_time, ctx=ctx)
    name = validate_character_name(raw_name=raw_name, action="add")

    try:
        saved = await create_user_character(
            user_id=user_id,
            name=name,
            curr_time=curr_time,
        )
    except UserCharacterAlreadyRegisteredError as err:
        raise UserCharactersError.already_registered_by_other(name=name, owner_user_id=err.owner_user_id) from err
    except DuplicateRecordError as err:
        raise UserCharactersError.already_exists(name=name) from err
    except UserCharacterCapacityError as err:
        raise UserCharactersError.capacity_reached(
            max_characters=err.max_characters,
            current_count=err.current_count,
        ) from err

    # Seed today's baseline snapshot with ON CONFLICT DO NOTHING so same-day level-ups are detected at 00:00 UTC.
    seed_snapshot = _resolve_registration_seed_snapshot(
        classicrank_snapshot=classicrank_snapshot,
        normalized_name=saved.normalized_name,
        curr_time=curr_time,
    )
    if seed_snapshot is not None:
        await _seed_registration_daily_history(
            snapshot=seed_snapshot,
            user_id=user_id,
            character_name=saved.name,
            curr_time=curr_time,
        )

    record_user_scoped_metric(
        metric_key=MetricName.USER_CHARACTER_ADDED,
        user=resolved.metric_actor,
        ctx=ctx,
    )
    if resolved.admin_actor_id is not None and ctx is not None:
        logger.info(
            "Admin %s added character %r to user %s in server %s",
            resolved.admin_actor_id,
            saved.name,
            user_id,
            ctx.guild_id,
        )
    notify_rotation_user_updated(user_id=user_id)
    return AddUserCharacterResult(character=saved)


async def remove_user_character(
    *,
    user: UserTarget,
    raw_name: str | None,
    ctx: GuildContext | None = None,
    actor: discord.User | discord.Member | None = None,
) -> RemoveUserCharacterResult:
    """Validates and removes one of a user's registered characters by name."""
    resolved = await _resolve_character_action_target(
        user=user,
        actor=actor,
        ctx=ctx,
        action="remove",
    )
    user_id = resolved.owner_user_id
    name = validate_character_name(raw_name=raw_name, action="remove")

    deleted = await delete_user_character(
        user_id=user_id,
        name=name,
    )
    if deleted is None:
        raise UserCharactersError.character_not_found(name=name)

    record_user_scoped_metric(
        metric_key=MetricName.USER_CHARACTER_REMOVED,
        user=resolved.metric_actor,
        ctx=ctx,
    )
    if resolved.admin_actor_id is not None and ctx is not None:
        logger.info(
            "Admin %s removed character %r from user %s in server %s",
            resolved.admin_actor_id,
            deleted.name,
            user_id,
            ctx.guild_id,
        )
    notify_rotation_user_updated(user_id=user_id)
    return RemoveUserCharacterResult(character=deleted)


async def search_user_character_candidates(
    *,
    user: UserTarget,
    query: str = "",
    limit: int = MAX_CHARACTER_AUTOCOMPLETE_RESULTS,
    use_cache: bool = True,
    ctx: GuildContext | None = None,
    actor: discord.User | discord.Member | None = None,
) -> list[UserCharacter]:
    """Searches a user's registered characters for slash autocomplete, ranking prefix matches first."""
    user_id = resolve_user_target_id(target=user)
    if actor is not None and resolve_user_target_id(target=actor) != user_id:
        if ctx is None:
            raise UserCharactersError.guild_only()
        await authorize_server_admin(guild_id=ctx.guild_id, user=actor)

    if limit <= 0:
        return []

    characters = await get_user_characters(user_id=user_id, use_cache=use_cache)
    normalized_query = normalize_character_name(name=query)
    if normalized_query is None:
        return characters[:limit]

    key = normalize_character_name_key(name=normalized_query)
    prefix_matches: list[UserCharacter] = []
    substring_matches: list[UserCharacter] = []
    for character in characters:
        if character.normalized_name.startswith(key):
            prefix_matches.append(character)
        elif key in character.normalized_name:
            substring_matches.append(character)
    return (prefix_matches + substring_matches)[:limit]

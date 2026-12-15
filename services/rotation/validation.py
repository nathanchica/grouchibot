from collections.abc import Mapping, Sequence
from typing import Final, assert_never
from uuid import UUID

import discord
from pydantic import TypeAdapter, ValidationError

from data.common.validators import MAX_BIGINT
from data.party.constants import (
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PartyAccess,
)
from data.party.validators import (
    PartyAccessField,
    PartyAlias,
    PartyDescription,
    PartyFieldErrorType,
    PartyLookupAlias,
    PartyName,
)
from data.rotation.cache import CachedChannelBinding, lookup_cached_channel_binding
from data.rotation.constants import ROTATION_SLOT_NAME_MAX_LENGTH, ROTATION_TEAM_NAME_MAX_LENGTH
from data.rotation.models import RotationSlot, RotationTeam
from data.rotation.validators import RotationFieldErrorType, RotationSlotName, RotationTeamName
from data.server_config.cache import peek_cached_server_config
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.party.types import ALLOWED_PARTY_CHANNEL_TYPES
from services.rotation.errors import RotationError
from services.rotation.types import SlotRef, TeamRef
from utils.perms import is_server_admin
from utils.user import is_bot_or_system_user

_DISCORD_UNKNOWN_CHANNEL_CODE: Final[int] = 10003
_DISCORD_MISSING_ACCESS_CODE: Final[int] = 50001
_DISCORD_MISSING_PERMISSIONS_CODE: Final[int] = 50013
_DISCORD_THREAD_LOCKED_CODE: Final[int] = 50083

_ROTATION_NAME_ADAPTER: Final[TypeAdapter[str]] = TypeAdapter(PartyName)
_ROTATION_ALIAS_ADAPTER: Final[TypeAdapter[str]] = TypeAdapter(PartyAlias)
_ROTATION_LOOKUP_ALIAS_ADAPTER: Final[TypeAdapter[str]] = TypeAdapter(PartyLookupAlias)
_ROTATION_ACCESS_ADAPTER: Final[TypeAdapter[PartyAccess]] = TypeAdapter(PartyAccessField)
_ROTATION_DESCRIPTION_ADAPTER: Final[TypeAdapter[str | None]] = TypeAdapter(PartyDescription)
_ROTATION_TEAM_NAME_ADAPTER: Final[TypeAdapter[str]] = TypeAdapter(RotationTeamName)
_ROTATION_SLOT_NAME_ADAPTER: Final[TypeAdapter[str]] = TypeAdapter(RotationSlotName)


def _extract_int_ctx(*, ctx: Mapping[str, object], key: str, default: int) -> int:
    raw = ctx.get(key)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return default


def _map_party_field_error(
    *,
    error_type: PartyFieldErrorType,
    ctx: Mapping[str, object],
) -> RotationError | None:
    """Maps one structured data-layer field error type into a `RotationError`, or `None` if unsupported."""
    match error_type:
        case PartyFieldErrorType.NAME_MISSING:
            return RotationError.name_missing()
        case PartyFieldErrorType.NAME_TOO_LONG:
            return RotationError.name_too_long(
                max_length=_extract_int_ctx(ctx=ctx, key="max_length", default=PARTY_NAME_MAX_LENGTH)
            )
        case PartyFieldErrorType.ALIAS_MISSING:
            return RotationError.alias_missing(
                max_length=_extract_int_ctx(ctx=ctx, key="max_length", default=PARTY_ALIAS_MAX_LENGTH)
            )
        case PartyFieldErrorType.ALIAS_INVALID_FORMAT:
            raw_alias = ctx.get("alias")
            return RotationError.alias_invalid_format(
                alias=raw_alias if isinstance(raw_alias, str) else "",
                max_length=_extract_int_ctx(ctx=ctx, key="max_length", default=PARTY_ALIAS_MAX_LENGTH),
            )
        case PartyFieldErrorType.ALIAS_RESERVED:
            raw_alias = ctx.get("alias")
            return RotationError.alias_reserved(alias=raw_alias if isinstance(raw_alias, str) else "")
        case PartyFieldErrorType.DESCRIPTION_TOO_LONG:
            return RotationError.description_too_long(
                max_length=_extract_int_ctx(ctx=ctx, key="max_length", default=PARTY_DESCRIPTION_MAX_LENGTH)
            )
        case PartyFieldErrorType.BIO_TOO_LONG:
            return None
        case _:
            assert_never(error_type)


def _map_rotation_field_error(
    *,
    error_type: RotationFieldErrorType,
    ctx: Mapping[str, object],
) -> RotationError:
    """Maps one structured rotation team/slot field error type into a `RotationError`."""
    match error_type:
        case RotationFieldErrorType.TEAM_NAME_MISSING:
            return RotationError.team_name_missing()
        case RotationFieldErrorType.TEAM_NAME_TOO_LONG:
            return RotationError.team_name_too_long(
                max_length=_extract_int_ctx(ctx=ctx, key="max_length", default=ROTATION_TEAM_NAME_MAX_LENGTH)
            )
        case RotationFieldErrorType.SLOT_NAME_MISSING:
            return RotationError.slot_name_missing()
        case RotationFieldErrorType.SLOT_NAME_TOO_LONG:
            return RotationError.slot_name_too_long(
                max_length=_extract_int_ctx(ctx=ctx, key="max_length", default=ROTATION_SLOT_NAME_MAX_LENGTH)
            )
        case _:
            assert_never(error_type)


def map_rotation_validation_error(*, error: ValidationError) -> tuple[RotationError, ...] | None:
    """Translates user-facing `ValidationError` entries into `RotationError`s, or returns `None` on caller bugs."""
    # Step 1: Read all collected Pydantic errors; return None if there are none.
    errors = error.errors()
    if not errors:
        return None

    # Step 2: Map each structured PartyFieldErrorType or RotationFieldErrorType to a RotationError.
    # If any entry is an unexpected type (like missing field, extra field, or wrong Python type),
    # return None so the caller re-raises the ValidationError instead of masking a programmer bug.
    mapped: list[RotationError] = []
    seen_keys: set[tuple[object, object]] = set()
    for entry in errors:
        raw_type = entry.get("type")
        raw_ctx = entry.get("ctx")
        ctx = raw_ctx if isinstance(raw_ctx, Mapping) else {}

        domain_error: RotationError | None = None
        try:
            party_error_type = PartyFieldErrorType(raw_type)
        except ValueError:
            try:
                rotation_error_type = RotationFieldErrorType(raw_type)
            except ValueError:
                return None
            domain_error = _map_rotation_field_error(error_type=rotation_error_type, ctx=ctx)
        else:
            domain_error = _map_party_field_error(error_type=party_error_type, ctx=ctx)

        if domain_error is None:
            return None

        # Step 3: Deduplicate identical domain errors while preserving field order.
        dedupe_key = (domain_error.code, domain_error.context)
        if dedupe_key not in seen_keys:
            seen_keys.add(dedupe_key)
            mapped.append(domain_error)

    return tuple(mapped)


def _validate_rotation_field[T](*, adapter: TypeAdapter[T], value: object) -> T:
    """Validates a single field with `adapter`, translating user-input failures to `RotationError`."""
    try:
        return adapter.validate_python(value)
    except ValidationError as err:
        mapped = map_rotation_validation_error(error=err)
        if mapped is not None:
            raise mapped[0] from err
        raise


def validate_rotation_name(*, name: object) -> str:
    """Validates and single-line normalizes a required rotation display name (1-50 chars)."""
    return _validate_rotation_field(adapter=_ROTATION_NAME_ADAPTER, value=name)


def validate_rotation_alias(*, alias: object, allow_reserved: bool = False) -> str:
    """Validates and lowercases a rotation alias (`^[a-z0-9_-]{1,8}$`), rejecting reserved keywords by default."""
    adapter = _ROTATION_LOOKUP_ALIAS_ADAPTER if allow_reserved else _ROTATION_ALIAS_ADAPTER
    return _validate_rotation_field(adapter=adapter, value=alias)


def validate_rotation_access(*, access: object) -> PartyAccess:
    """Validates and normalizes a rotation access mode string or enum."""
    return _validate_rotation_field(adapter=_ROTATION_ACCESS_ADAPTER, value=access)


def validate_rotation_description(*, description: object) -> str | None:
    """Validates and single-line normalizes an optional rotation description (max 50 chars)."""
    return _validate_rotation_field(adapter=_ROTATION_DESCRIPTION_ADAPTER, value=description)


def validate_rotation_team_name(*, name: object) -> str:
    """Validates and single-line normalizes a required rotation team name (1-50 chars)."""
    return _validate_rotation_field(adapter=_ROTATION_TEAM_NAME_ADAPTER, value=name)


def validate_rotation_slot_name(*, name: object) -> str:
    """Validates and single-line normalizes a required rotation slot name (1-30 chars)."""
    return _validate_rotation_field(adapter=_ROTATION_SLOT_NAME_ADAPTER, value=name)


def _try_parse_uuid(*, value: str) -> UUID | None:
    """Parses `value` as a UUID if valid, otherwise returns `None`."""
    try:
        return UUID(value)
    except ValueError:
        return None


def resolve_rotation_team(
    *,
    teams: Sequence[RotationTeam],
    raw_team: TeamRef | str,
) -> RotationTeam:
    """Resolves a team by UUID first, then case-insensitive exact name match."""
    if isinstance(raw_team, TeamRef):
        if raw_team.team_id is not None:
            for team in teams:
                if team.id == raw_team.team_id:
                    return team
            raise RotationError.team_not_found(team_name=str(raw_team.team_id))
        raw_name = raw_team.name or ""
    else:
        raw_name = raw_team

    candidate = raw_name.strip()
    if not candidate:
        raise RotationError.team_not_found()

    # Step 1: Check UUID match on team.id before falling back to case-insensitive name matching.
    parsed_uuid = _try_parse_uuid(value=candidate)
    if parsed_uuid is not None:
        for team in teams:
            if team.id == parsed_uuid:
                return team

    # Step 2: Fall back to case-insensitive exact match on team.name.
    lowered = candidate.lower()
    for team in teams:
        if team.name.strip().lower() == lowered:
            return team

    raise RotationError.team_not_found(team_name=candidate)


def resolve_rotation_slot(
    *,
    teams: Sequence[RotationTeam],
    raw_slot: SlotRef | str,
    raw_team: TeamRef | str | None = None,
) -> tuple[RotationTeam, RotationSlot]:
    """Resolves a rotation slot using UUID, explicit team, unique bare name, and `<team>:<slot>` split."""
    if isinstance(raw_slot, SlotRef):
        if raw_slot.slot_id is not None:
            for team in teams:
                for slot in team.slots:
                    if slot.id == raw_slot.slot_id:
                        if raw_team is not None:
                            expected_team = resolve_rotation_team(teams=teams, raw_team=raw_team)
                            if slot.team_id != expected_team.id:
                                raise RotationError.slot_team_mismatch(
                                    slot_name=slot.name,
                                    team_name=expected_team.name,
                                )
                        return team, slot
            raise RotationError.slot_not_found(slot_name=str(raw_slot.slot_id))
        raw_slot_str = raw_slot.name or ""
    else:
        raw_slot_str = raw_slot

    trimmed_slot = raw_slot_str.strip()

    # Step 1: Exact UUID match on slot.id within the rotation (verifying optional team filter).
    if trimmed_slot:
        parsed_uuid = _try_parse_uuid(value=trimmed_slot)
        if parsed_uuid is not None:
            for team in teams:
                for slot in team.slots:
                    if slot.id == parsed_uuid:
                        if raw_team is not None:
                            expected_team = resolve_rotation_team(teams=teams, raw_team=raw_team)
                            if slot.team_id != expected_team.id:
                                raise RotationError.slot_team_mismatch(
                                    slot_name=slot.name,
                                    team_name=expected_team.name,
                                )
                        return team, slot

    # Step 2: Explicit team filter + case-insensitive slot name match within that team.
    if raw_team is not None:
        target_team = resolve_rotation_team(teams=teams, raw_team=raw_team)
        if trimmed_slot:
            lowered_slot = trimmed_slot.lower()
            for slot in target_team.slots:
                if slot.name.strip().lower() == lowered_slot:
                    return target_team, slot
        raise RotationError.slot_not_found(
            slot_name=trimmed_slot or None,
            team_name=target_team.name,
        )

    if not trimmed_slot:
        raise RotationError.slot_not_found()

    # Step 3: Unique bare case-insensitive slot name match across all teams in the rotation.
    lowered_slot = trimmed_slot.lower()
    bare_matches: list[tuple[RotationTeam, RotationSlot]] = [
        (team, slot) for team in teams for slot in team.slots if slot.name.strip().lower() == lowered_slot
    ]
    if len(bare_matches) == 1:
        return bare_matches[0]
    if len(bare_matches) >= 2:
        raise RotationError.slot_ambiguous(
            slot_name=bare_matches[0][1].name,
            matching_team_names=tuple(team.name for team, _ in bare_matches),
        )

    # Step 4: Scan every `:` split index in raw_slot_str for `<team_name>:<slot_name>` matches.
    if ":" in raw_slot_str:
        split_matches: list[tuple[RotationTeam, RotationSlot]] = []
        seen_slot_ids: set[UUID] = set()
        for idx, ch in enumerate(raw_slot_str):
            if ch != ":":
                continue
            left = raw_slot_str[:idx].strip()
            right = raw_slot_str[idx + 1 :].strip()
            if not left or not right:
                continue
            left_lower = left.lower()
            right_lower = right.lower()
            for team in teams:
                if team.name.strip().lower() != left_lower:
                    continue
                for slot in team.slots:
                    if slot.name.strip().lower() == right_lower and slot.id not in seen_slot_ids:
                        seen_slot_ids.add(slot.id)
                        split_matches.append((team, slot))

        if len(split_matches) == 1:
            return split_matches[0]
        if len(split_matches) >= 2:
            raise RotationError.slot_ambiguous(
                slot_name=trimmed_slot,
                matching_team_names=tuple(team.name for team, _ in split_matches),
            )

    raise RotationError.slot_not_found(slot_name=trimmed_slot)


def _validate_guild_id(*, guild_id: int) -> None:
    """Checks that `guild_id` is a valid positive Discord snowflake."""
    if isinstance(guild_id, bool) or not isinstance(guild_id, int) or guild_id <= 0 or guild_id > MAX_BIGINT:
        raise ValueError(f"guild_id must be a positive Discord snowflake, got {guild_id!r}")


def _unwrap_channel(*, channel: object) -> object:
    """Resolves `AppCommandChannel` / `AppCommandThread` wrappers to full cached channels when available."""
    resolve_fn = getattr(channel, "resolve", None)
    if callable(resolve_fn):
        resolved = resolve_fn()
        if resolved is not None:
            return resolved
    return channel


def _extract_channel_guild_ids(*, channel: object) -> tuple[int, ...]:
    """Reads available integer guild IDs from `channel.guild_id` and `channel.guild.id`."""
    guild_ids: list[int] = []
    raw_guild_id = getattr(channel, "guild_id", None)
    if isinstance(raw_guild_id, int) and not isinstance(raw_guild_id, bool):
        guild_ids.append(raw_guild_id)
    guild_obj = getattr(channel, "guild", None)
    guild_obj_id = getattr(guild_obj, "id", None) if guild_obj is not None else None
    if isinstance(guild_obj_id, int) and not isinstance(guild_obj_id, bool):
        guild_ids.append(guild_obj_id)
    return tuple(guild_ids)


def _is_thread_channel_type(*, channel_type: discord.ChannelType) -> bool:
    """Returns True for public or private Discord thread types."""
    return channel_type in (discord.ChannelType.public_thread, discord.ChannelType.private_thread)


def _check_bot_channel_permissions(
    *,
    channel: object,
    channel_id: int,
    channel_type: discord.ChannelType,
    guild: discord.Guild | None,
) -> None:
    """Verifies the bot can view and send messages (or thread messages) in `channel` when role data is available."""
    resolved_guild = guild if guild is not None else getattr(channel, "guild", None)
    bot_member = getattr(resolved_guild, "me", None) if resolved_guild is not None else None
    permissions_for = getattr(channel, "permissions_for", None)
    if bot_member is None or not callable(permissions_for):
        return

    perms = permissions_for(bot_member)
    missing: list[str] = []
    if getattr(perms, "view_channel", None) is False:
        missing.append("view_channel")
    if channel_type is discord.ChannelType.text:
        if getattr(perms, "send_messages", None) is False:
            missing.append("send_messages")
    elif getattr(perms, "send_messages_in_threads", None) is False:
        missing.append("send_messages_in_threads")

    if missing:
        raise RotationError.channel_missing_permissions(
            channel_id=channel_id,
            missing_permissions=tuple(missing),
        )


def validate_rotation_channel(
    *,
    channel: object | None,
    guild_id: int,
    guild: discord.Guild | None = None,
) -> int:
    """Validates a Discord text channel or unlocked thread for a rotation and returns its ID."""
    _validate_guild_id(guild_id=guild_id)
    if channel is None:
        raise RotationError.channel_invalid_type()

    resolved = _unwrap_channel(channel=channel)
    channel_id = getattr(resolved, "id", None)
    if isinstance(channel_id, bool) or not isinstance(channel_id, int) or channel_id <= 0 or channel_id > MAX_BIGINT:
        raise RotationError.channel_invalid_type()

    channel_guild_ids = _extract_channel_guild_ids(channel=resolved)
    if not channel_guild_ids or any(gid != guild_id for gid in channel_guild_ids):
        raise RotationError.channel_invalid_type(channel_id=channel_id)

    channel_type = getattr(resolved, "type", None)
    if not isinstance(channel_type, discord.ChannelType) or channel_type not in ALLOWED_PARTY_CHANNEL_TYPES:
        raise RotationError.channel_invalid_type(channel_id=channel_id)

    if _is_thread_channel_type(channel_type=channel_type) and getattr(resolved, "locked", False) is True:
        raise RotationError.channel_locked(channel_id=channel_id)

    _check_bot_channel_permissions(
        channel=resolved,
        channel_id=channel_id,
        channel_type=channel_type,
        guild=guild,
    )
    return channel_id


async def resolve_rotation_channel(
    *,
    ctx: GuildContext,
    channel_id: int,
) -> discord.abc.GuildChannel | discord.Thread:
    """Resolves a bound rotation channel or thread from cache first, falling back to REST for archived threads."""
    _validate_guild_id(guild_id=ctx.guild_id)
    if isinstance(channel_id, bool) or not isinstance(channel_id, int) or channel_id <= 0 or channel_id > MAX_BIGINT:
        raise RotationError.channel_invalid_type()

    guild = ctx.guild if ctx.guild is not None else (ctx.bot.get_guild(ctx.guild_id) if ctx.bot is not None else None)

    resolved: object | None = None
    get_channel_or_thread = getattr(guild, "get_channel_or_thread", None) if guild is not None else None
    if callable(get_channel_or_thread):
        resolved = get_channel_or_thread(channel_id)

    if resolved is None:
        fetch_channel = getattr(ctx.bot, "fetch_channel", None) if ctx.bot is not None else None
        if not callable(fetch_channel) and guild is not None:
            fetch_channel = getattr(guild, "fetch_channel", None)

        if callable(fetch_channel):
            try:
                resolved = await fetch_channel(channel_id)
            except discord.NotFound as err:
                raise RotationError.channel_not_found(channel_id=channel_id) from err
            except discord.Forbidden as err:
                raise RotationError.channel_missing_permissions(
                    channel_id=channel_id,
                    missing_permissions=("view_channel",),
                ) from err
            except discord.HTTPException as err:
                if err.code == _DISCORD_UNKNOWN_CHANNEL_CODE:
                    raise RotationError.channel_not_found(channel_id=channel_id) from err
                if err.code in (_DISCORD_MISSING_ACCESS_CODE, _DISCORD_MISSING_PERMISSIONS_CODE):
                    raise RotationError.channel_missing_permissions(
                        channel_id=channel_id,
                        missing_permissions=("view_channel",),
                    ) from err
                if err.code == _DISCORD_THREAD_LOCKED_CODE:
                    raise RotationError.channel_locked(channel_id=channel_id) from err
                raise

    if resolved is None:
        raise RotationError.channel_not_found(channel_id=channel_id)

    validate_rotation_channel(channel=resolved, guild_id=ctx.guild_id, guild=guild)
    return resolved  # type: ignore[return-value]


async def validate_or_resolve_rotation_channel(
    *,
    ctx: GuildContext,
    channel: object | None,
) -> int:
    """Validates `channel`, fetching uncached/archived threads via REST when permissions cannot be checked locally."""
    unwrapped = _unwrap_channel(channel=channel) if channel is not None else None
    channel_id = validate_rotation_channel(channel=unwrapped, guild_id=ctx.guild_id, guild=ctx.guild)
    if not callable(getattr(unwrapped, "permissions_for", None)) and (ctx.guild is not None or ctx.bot is not None):
        await resolve_rotation_channel(ctx=ctx, channel_id=channel_id)
    return channel_id


def validate_rotation_create_precheck(
    *,
    guild_id: int,
    actor: discord.User | discord.Member,
    channel: object | None,
    guild: discord.Guild | None = None,
) -> int:
    """Performs zero-DB admin, channel/thread, and cached channel-binding checks before `CreateRotationModal`."""
    _validate_guild_id(guild_id=guild_id)
    cached_config = peek_cached_server_config(server_id=guild_id)
    if cached_config is not None and not is_server_admin(user=actor, admin_role_ids=cached_config.admin_role_ids):
        raise AdminPermissionError()

    channel_id = validate_rotation_channel(channel=channel, guild_id=guild_id, guild=guild)
    found, binding = lookup_cached_channel_binding(server_id=guild_id, channel_id=channel_id)
    if found and binding is not None:
        raise RotationError.channel_already_bound(
            channel_id=channel_id,
            conflict_alias=binding.alias,
            conflict_party_kind=binding.party_kind,
        )
    return channel_id


def validate_rotation_bound_channel_precheck(
    *,
    guild_id: int,
    channel_id: int | None,
    action: str,
) -> CachedChannelBinding | None:
    """Performs a zero-DB check against the channel-binding cache before opening a bound-channel modal."""
    _validate_guild_id(guild_id=guild_id)
    if channel_id is None or isinstance(channel_id, bool) or not isinstance(channel_id, int) or channel_id <= 0:
        raise RotationError.channel_not_bound(channel_id=None, action=action)
    if channel_id > MAX_BIGINT:
        raise RotationError.channel_not_bound(channel_id=None, action=action)

    found, binding = lookup_cached_channel_binding(server_id=guild_id, channel_id=channel_id)
    if found:
        if binding is None or not binding.is_rotation:
            raise RotationError.channel_not_bound(channel_id=channel_id, action=action)
        return binding
    return None


def _ensure_guild_member_target(*, target: object, guild_id: int) -> int:
    """Verifies `target` is a `discord.Member` belonging to `guild_id` and returns its user ID."""
    if not isinstance(target, discord.Member):
        raw_id = getattr(target, "id", None)
        if isinstance(raw_id, int) and not isinstance(raw_id, bool):
            raise RotationError.member_not_found(user_id=raw_id)
        raise TypeError("targets must contain discord.Member instances")
    target_guild_id = getattr(getattr(target, "guild", None), "id", None)
    if isinstance(target_guild_id, int) and not isinstance(target_guild_id, bool) and target_guild_id != guild_id:
        raise RotationError.member_not_found(user_id=target.id)
    return target.id


def resolve_rotation_guild_member_targets(
    *,
    targets: Sequence[discord.Member],
    guild_id: int,
    action: str,
) -> tuple[tuple[int, ...], dict[int, discord.Member]]:
    """Validates and deduplicates non-bot `discord.Member` targets belonging to `guild_id`."""
    if not targets:
        raise ValueError("targets must contain at least one target")

    deduped_ids: list[int] = []
    targets_by_id: dict[int, discord.Member] = {}
    seen_ids: set[int] = set()
    for target in targets:
        target_id = _ensure_guild_member_target(target=target, guild_id=guild_id)
        if is_bot_or_system_user(target):
            raise RotationError.bot_target(user=target, action=action)
        if target_id not in seen_ids:
            seen_ids.add(target_id)
            deduped_ids.append(target_id)
            targets_by_id[target_id] = target
    return tuple(deduped_ids), targets_by_id

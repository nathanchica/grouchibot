from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import discord
import pytest
from pydantic import TypeAdapter, ValidationError

from data.party.constants import (
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PartyAccess,
    PartyKind,
)
from data.party.validators import PartyBio
from data.rotation import cache as rotation_cache
from data.rotation.cache import CachedChannelBinding, load_rotation_channel_cache, put_cached_channel_binding
from data.rotation.constants import RotationStatus
from data.rotation.models import RotationSlot
from data.server_config.cache import put_cached_server_config
from services.context import GuildContext
from services.errors import AdminPermissionError
from services.rotation.errors import RotationError, RotationErrorCode, RotationShiftDurationReason
from services.rotation.types import CreateRotationInput, EditRotationInput, SlotRef, TeamRef
from services.rotation.validation import (
    map_rotation_validation_error,
    parse_rotation_shift_duration,
    resolve_rotation_channel,
    resolve_rotation_guild_member_targets,
    resolve_rotation_slot,
    resolve_rotation_team,
    validate_or_resolve_rotation_channel,
    validate_rotation_access,
    validate_rotation_alias,
    validate_rotation_bound_channel_precheck,
    validate_rotation_channel,
    validate_rotation_create_precheck,
    validate_rotation_description,
    validate_rotation_name,
    validate_rotation_slot_name,
    validate_rotation_team_name,
)
from tests.factories import make_rotation_team, make_server_config
from tests.services.rotation.helpers import (
    ADMIN_ID,
    ADMIN_ROLE_ID,
    BOT_ID,
    CHANNEL_ID_1,
    GUILD_ID,
    OTHER_GUILD_ID,
    USER_2_ID,
    make_guild_with_roles,
    make_member,
    make_text_channel,
    make_thread_channel,
)
from utils.types import UNSET


def test_rotation_metadata_validators() -> None:
    assert validate_rotation_name(name="  Henesys   Map  ") == "Henesys Map"
    with pytest.raises(RotationError) as missing_name:
        validate_rotation_name(name="   ")
    assert missing_name.value.code == RotationErrorCode.NAME_MISSING

    with pytest.raises(RotationError) as long_name:
        validate_rotation_name(name="a" * 51)
    assert long_name.value.code == RotationErrorCode.NAME_TOO_LONG

    assert validate_rotation_alias(alias=" HENE-1 ") == "hene-1"
    with pytest.raises(RotationError) as missing_alias:
        validate_rotation_alias(alias=" ")
    assert missing_alias.value.code == RotationErrorCode.ALIAS_MISSING

    with pytest.raises(RotationError) as bad_alias:
        validate_rotation_alias(alias="bad alias!")
    assert bad_alias.value.code == RotationErrorCode.ALIAS_INVALID_FORMAT

    with pytest.raises(RotationError) as reserved_alias:
        validate_rotation_alias(alias="create")
    assert reserved_alias.value.code == RotationErrorCode.ALIAS_RESERVED
    assert validate_rotation_alias(alias="create", allow_reserved=True) == "create"

    assert validate_rotation_access(access="PRIVATE") == PartyAccess.PRIVATE
    assert validate_rotation_description(description="  line1\nline2 ") == "line1 line2"
    assert validate_rotation_description(description="   ") is None
    with pytest.raises(RotationError) as long_desc:
        validate_rotation_description(description="x" * 51)
    assert long_desc.value.code == RotationErrorCode.DESCRIPTION_TOO_LONG

    # Non-string inputs and invalid enum strings raise ValidationError (a ValueError subclass).
    with pytest.raises(ValidationError):
        validate_rotation_name(name=123)
    with pytest.raises(ValidationError):
        validate_rotation_alias(alias=123)
    with pytest.raises(ValidationError):
        validate_rotation_description(description=123)
    with pytest.raises(ValidationError):
        validate_rotation_access(access="bogus")


def test_rotation_input_models_and_option_b_error_mapping() -> None:
    created = CreateRotationInput(
        name="  Henesys   Map ",
        alias=" HENE ",
        access="PRIVATE",
        description="   ",
    )
    assert created.name == "Henesys Map"
    assert created.alias == "hene"
    assert created.access is PartyAccess.PRIVATE
    assert created.description is None
    with pytest.raises(ValidationError):
        created.name = "Other"  # type: ignore[misc]

    edited_defaults = EditRotationInput()
    assert edited_defaults.name is UNSET
    assert edited_defaults.alias is UNSET
    assert edited_defaults.access is UNSET
    assert edited_defaults.description is UNSET

    edited = EditRotationInput(name="  Leafre ", description=None, access="public")
    assert edited.name == "Leafre"
    assert edited.alias is UNSET
    assert edited.access is PartyAccess.PUBLIC
    assert edited.description is None

    # Multi-field errors on CreateRotationInput collect and map all invalid fields in order.
    with pytest.raises(ValidationError) as create_exc:
        CreateRotationInput(
            name="   ",
            alias="create",
            description="x" * (PARTY_DESCRIPTION_MAX_LENGTH + 1),
        )
    mapped_create = map_rotation_validation_error(error=create_exc.value)
    assert mapped_create is not None
    assert [(err.code, err.context.alias, err.context.limit) for err in mapped_create] == [
        (RotationErrorCode.NAME_MISSING, None, None),
        (RotationErrorCode.ALIAS_RESERVED, "create", None),
        (RotationErrorCode.DESCRIPTION_TOO_LONG, None, PARTY_DESCRIPTION_MAX_LENGTH),
    ]

    # Multi-field errors on EditRotationInput map cleanly without UnsetType union noise.
    with pytest.raises(ValidationError) as edit_exc:
        EditRotationInput(
            name="n" * (PARTY_NAME_MAX_LENGTH + 1),
            alias="bad alias!",
            description="d" * (PARTY_DESCRIPTION_MAX_LENGTH + 1),
        )
    mapped_edit = map_rotation_validation_error(error=edit_exc.value)
    assert mapped_edit is not None
    assert [(err.code, err.context.alias, err.context.limit) for err in mapped_edit] == [
        (RotationErrorCode.NAME_TOO_LONG, None, PARTY_NAME_MAX_LENGTH),
        (RotationErrorCode.ALIAS_INVALID_FORMAT, "bad alias!", PARTY_ALIAS_MAX_LENGTH),
        (RotationErrorCode.DESCRIPTION_TOO_LONG, None, PARTY_DESCRIPTION_MAX_LENGTH),
    ]

    # Single-field error maps cleanly.
    with pytest.raises(ValidationError) as single_exc:
        CreateRotationInput(name="Henesys", alias="   ")
    mapped_single = map_rotation_validation_error(error=single_exc.value)
    assert mapped_single is not None
    assert [(err.code, err.context.limit) for err in mapped_single] == [
        (RotationErrorCode.ALIAS_MISSING, PARTY_ALIAS_MAX_LENGTH),
    ]

    # Programmer errors and mixed programmer/user errors return None so callers do not mask bugs.
    programmer_errors: list[ValidationError] = []
    for bad_call in (
        lambda: CreateRotationInput(name="Henesys"),  # type: ignore[call-arg]
        lambda: CreateRotationInput(name="Henesys", alias="hene", extra_field=1),  # type: ignore[call-arg]
        lambda: CreateRotationInput(name=123, alias="hene"),  # type: ignore[arg-type]
        lambda: CreateRotationInput(name="Henesys", alias="hene", access="invalid"),
        lambda: CreateRotationInput(name="   ", alias="hene", extra_field=1),  # type: ignore[call-arg]
        lambda: CreateRotationInput(name="   ", alias=123),  # type: ignore[arg-type]
        lambda: TypeAdapter(PartyBio).validate_python("b" * 200),
    ):
        with pytest.raises(ValidationError) as exc_info:
            bad_call()
        programmer_errors.append(exc_info.value)

    for err in programmer_errors:
        assert map_rotation_validation_error(error=err) is None


def test_validate_rotation_channel_types_locks_and_permissions() -> None:
    guild = make_guild_with_roles()
    text_ch = make_text_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID)
    assert validate_rotation_channel(channel=text_ch, guild_id=GUILD_ID, guild=guild) == CHANNEL_ID_1

    # Archived but unlocked threads are valid because sending unarchives them.
    archived_thread = make_thread_channel(
        channel_id=CHANNEL_ID_1,
        guild_id=GUILD_ID,
        thread_type=discord.ChannelType.private_thread,
        archived=True,
        locked=False,
    )
    assert validate_rotation_channel(channel=archived_thread, guild_id=GUILD_ID, guild=guild) == CHANNEL_ID_1

    locked_thread = make_thread_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID, locked=True)
    with pytest.raises(RotationError) as locked_err:
        validate_rotation_channel(channel=locked_thread, guild_id=GUILD_ID, guild=guild)
    assert locked_err.value.code == RotationErrorCode.CHANNEL_LOCKED

    no_send_text = make_text_channel(
        channel_id=CHANNEL_ID_1,
        guild_id=GUILD_ID,
        view_channel=False,
        send_messages=False,
    )
    with pytest.raises(RotationError) as perm_err:
        validate_rotation_channel(channel=no_send_text, guild_id=GUILD_ID, guild=guild)
    assert perm_err.value.code == RotationErrorCode.CHANNEL_MISSING_PERMISSIONS
    assert perm_err.value.context.missing_permissions == ("view_channel", "send_messages")

    no_send_thread = make_thread_channel(
        channel_id=CHANNEL_ID_1,
        guild_id=GUILD_ID,
        send_messages_in_threads=False,
    )
    with pytest.raises(RotationError) as thread_perm_err:
        validate_rotation_channel(channel=no_send_thread, guild_id=GUILD_ID, guild=guild)
    assert thread_perm_err.value.code == RotationErrorCode.CHANNEL_MISSING_PERMISSIONS
    assert thread_perm_err.value.context.missing_permissions == ("send_messages_in_threads",)

    voice_ch = SimpleNamespace(id=CHANNEL_ID_1, guild_id=GUILD_ID, type=discord.ChannelType.voice)
    with pytest.raises(RotationError) as voice_err:
        validate_rotation_channel(channel=voice_ch, guild_id=GUILD_ID, guild=guild)
    assert voice_err.value.code == RotationErrorCode.CHANNEL_INVALID_TYPE

    other_guild_ch = make_text_channel(channel_id=CHANNEL_ID_1, guild_id=OTHER_GUILD_ID)
    with pytest.raises(RotationError) as other_err:
        validate_rotation_channel(channel=other_guild_ch, guild_id=GUILD_ID, guild=guild)
    assert other_err.value.code == RotationErrorCode.CHANNEL_INVALID_TYPE

    with pytest.raises(RotationError) as none_err:
        validate_rotation_channel(channel=None, guild_id=GUILD_ID, guild=guild)
    assert none_err.value.code == RotationErrorCode.CHANNEL_INVALID_TYPE


async def test_resolve_rotation_channel_cache_and_fetch_fallback() -> None:
    archived_thread = make_thread_channel(
        channel_id=CHANNEL_ID_1,
        guild_id=GUILD_ID,
        archived=True,
        locked=False,
    )
    guild = make_guild_with_roles(channels=[archived_thread])
    bot = MagicMock(spec=discord.Client)
    bot.fetch_channel = AsyncMock()
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, bot=bot)

    resolved = await resolve_rotation_channel(ctx=ctx, channel_id=CHANNEL_ID_1)
    assert resolved is archived_thread
    bot.fetch_channel.assert_not_awaited()

    # On cache miss (typical for archived threads on startup), fall back to bot.fetch_channel.
    uncached_guild = make_guild_with_roles(channels=[])
    bot.fetch_channel = AsyncMock(return_value=archived_thread)
    ctx_miss = GuildContext(guild_id=GUILD_ID, guild=uncached_guild, bot=bot)
    assert await resolve_rotation_channel(ctx=ctx_miss, channel_id=CHANNEL_ID_1) is archived_thread
    bot.fetch_channel.assert_awaited_once_with(CHANNEL_ID_1)

    # Map Discord REST errors cleanly.
    bot.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Channel"))
    with pytest.raises(RotationError) as nf_err:
        await resolve_rotation_channel(ctx=ctx_miss, channel_id=CHANNEL_ID_1)
    assert nf_err.value.code == RotationErrorCode.CHANNEL_NOT_FOUND

    bot.fetch_channel = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))
    with pytest.raises(RotationError) as fb_err:
        await resolve_rotation_channel(ctx=ctx_miss, channel_id=CHANNEL_ID_1)
    assert fb_err.value.code == RotationErrorCode.CHANNEL_MISSING_PERMISSIONS

    locked_http = discord.HTTPException(MagicMock(status=400), "Thread is locked")
    locked_http.code = 50083
    bot.fetch_channel = AsyncMock(side_effect=locked_http)
    with pytest.raises(RotationError) as http_locked_err:
        await resolve_rotation_channel(ctx=ctx_miss, channel_id=CHANNEL_ID_1)
    assert http_locked_err.value.code == RotationErrorCode.CHANNEL_LOCKED


async def test_validate_or_resolve_rotation_channel_fetches_unresolved_app_command_thread() -> None:
    locked_thread = make_thread_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID, locked=True)
    guild = make_guild_with_roles(channels=[])
    bot = MagicMock(spec=discord.Client)
    bot.fetch_channel = AsyncMock(return_value=locked_thread)
    ctx = GuildContext(guild_id=GUILD_ID, guild=guild, bot=bot)

    app_thread = SimpleNamespace(
        id=CHANNEL_ID_1,
        guild_id=GUILD_ID,
        type=discord.ChannelType.public_thread,
        resolve=lambda: None,
    )
    with pytest.raises(RotationError) as err:
        await validate_or_resolve_rotation_channel(ctx=ctx, channel=app_thread)
    assert err.value.code == RotationErrorCode.CHANNEL_LOCKED
    bot.fetch_channel.assert_awaited_once_with(CHANNEL_ID_1)


async def test_zero_db_prechecks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rotation_cache, "run_read", AsyncMock(return_value=[]))
    await load_rotation_channel_cache()
    put_cached_server_config(config=make_server_config(server_id=GUILD_ID, admin_role_ids=(ADMIN_ROLE_ID,)))
    guild = make_guild_with_roles()
    admin_member = make_member(user_id=ADMIN_ID, role_ids=(ADMIN_ROLE_ID,))
    non_admin = make_member(user_id=USER_2_ID, role_ids=())
    text_ch = make_text_channel(channel_id=CHANNEL_ID_1, guild_id=GUILD_ID)

    with pytest.raises(AdminPermissionError):
        validate_rotation_create_precheck(guild_id=GUILD_ID, actor=non_admin, channel=text_ch, guild=guild)

    assert validate_rotation_create_precheck(guild_id=GUILD_ID, actor=admin_member, channel=text_ch, guild=guild) == (
        CHANNEL_ID_1
    )

    put_cached_channel_binding(
        binding=CachedChannelBinding(
            server_id=GUILD_ID,
            channel_id=CHANNEL_ID_1,
            party_id=uuid4(),
            party_kind=PartyKind.STANDARD,
            alias="std",
        )
    )
    with pytest.raises(RotationError) as bound_err:
        validate_rotation_create_precheck(guild_id=GUILD_ID, actor=admin_member, channel=text_ch, guild=guild)
    assert bound_err.value.code == RotationErrorCode.CHANNEL_ALREADY_BOUND
    assert bound_err.value.context.conflict_party_kind is PartyKind.STANDARD

    # Bound channel precheck rejects standard parties and unbound channels, accepts rotations.
    with pytest.raises(RotationError) as not_rot_err:
        validate_rotation_bound_channel_precheck(guild_id=GUILD_ID, channel_id=CHANNEL_ID_1, action="member_add")
    assert not_rot_err.value.code == RotationErrorCode.CHANNEL_NOT_BOUND

    rot_channel_id = CHANNEL_ID_1 + 1
    put_cached_channel_binding(
        binding=CachedChannelBinding(
            server_id=GUILD_ID,
            channel_id=rot_channel_id,
            party_id=uuid4(),
            party_kind=PartyKind.ROTATION,
            alias="hene",
            rotation_status=RotationStatus.STOPPED,
        )
    )
    binding = validate_rotation_bound_channel_precheck(
        guild_id=GUILD_ID,
        channel_id=rot_channel_id,
        action="member_add",
    )
    assert binding is not None and binding.alias == "hene"


def test_resolve_rotation_guild_member_targets() -> None:
    m1 = make_member(user_id=USER_2_ID)
    bot_member = make_member(user_id=BOT_ID, bot=True)
    other_member = make_member(user_id=USER_2_ID + 1, guild_id=OTHER_GUILD_ID)

    ids, by_id = resolve_rotation_guild_member_targets(targets=[m1, m1], guild_id=GUILD_ID, action="promote")
    assert ids == (USER_2_ID,)
    assert by_id[USER_2_ID] is m1

    with pytest.raises(RotationError) as bot_err:
        resolve_rotation_guild_member_targets(targets=[bot_member], guild_id=GUILD_ID, action="promote")
    assert bot_err.value.code == RotationErrorCode.BOT_TARGET

    with pytest.raises(RotationError) as other_err:
        resolve_rotation_guild_member_targets(targets=[other_member], guild_id=GUILD_ID, action="promote")
    assert other_err.value.code == RotationErrorCode.MEMBER_NOT_FOUND


def test_rotation_team_and_slot_name_validators() -> None:
    assert validate_rotation_team_name(name="  Channel   19  ") == "Channel 19"
    with pytest.raises(RotationError) as missing_team:
        validate_rotation_team_name(name="   ")
    assert missing_team.value.code == RotationErrorCode.TEAM_NAME_MISSING

    with pytest.raises(RotationError) as long_team:
        validate_rotation_team_name(name="t" * 51)
    assert long_team.value.code == RotationErrorCode.TEAM_NAME_TOO_LONG

    assert validate_rotation_slot_name(name="  Top   Left  ") == "Top Left"
    with pytest.raises(RotationError) as missing_slot:
        validate_rotation_slot_name(name="   ")
    assert missing_slot.value.code == RotationErrorCode.SLOT_NAME_MISSING

    with pytest.raises(RotationError) as long_slot:
        validate_rotation_slot_name(name="s" * 31)
    assert long_slot.value.code == RotationErrorCode.SLOT_NAME_TOO_LONG

    with pytest.raises(ValidationError):
        validate_rotation_team_name(name=123)
    with pytest.raises(ValidationError):
        validate_rotation_slot_name(name=123)


def test_resolve_rotation_team_and_slot_matrix() -> None:
    rot_id = uuid4()
    t1_id = uuid4()
    t2_id = uuid4()
    t3_id = uuid4()

    s_t1_top = RotationSlot(id=uuid4(), rotation_id=rot_id, team_id=t1_id, name="Top", sort_order=1)
    s_t1_bot = RotationSlot(id=uuid4(), rotation_id=rot_id, team_id=t1_id, name="Bot", sort_order=2)
    s_t2_top = RotationSlot(id=uuid4(), rotation_id=rot_id, team_id=t2_id, name="Top", sort_order=1)
    s_t2_mid = RotationSlot(id=uuid4(), rotation_id=rot_id, team_id=t2_id, name="Mid:Lane", sort_order=2)
    s_t3_colon = RotationSlot(id=uuid4(), rotation_id=rot_id, team_id=t3_id, name="Boss:Main", sort_order=1)

    t1 = make_rotation_team(id=t1_id, rotation_id=rot_id, name="CH1", sort_order=1, slots=(s_t1_top, s_t1_bot))
    t2 = make_rotation_team(id=t2_id, rotation_id=rot_id, name="CH2", sort_order=2, slots=(s_t2_top, s_t2_mid))
    t3 = make_rotation_team(id=t3_id, rotation_id=rot_id, name="Party:Alpha", sort_order=3, slots=(s_t3_colon,))
    teams = (t1, t2, t3)

    # Team resolution: UUID, TeamRef, and case-insensitive name.
    assert resolve_rotation_team(teams=teams, raw_team=str(t1_id)) is t1
    assert resolve_rotation_team(teams=teams, raw_team=TeamRef.by_id(t2_id)) is t2
    assert resolve_rotation_team(teams=teams, raw_team=" ch1 ") is t1
    assert resolve_rotation_team(teams=teams, raw_team=TeamRef.by_name("party:alpha")) is t3

    with pytest.raises(RotationError) as team_miss:
        resolve_rotation_team(teams=teams, raw_team="CH99")
    assert team_miss.value.code == RotationErrorCode.TEAM_NOT_FOUND

    # Step 1: UUID match on slot.id (with matching and mismatching team).
    assert resolve_rotation_slot(teams=teams, raw_slot=str(s_t1_top.id)) == (t1, s_t1_top)
    assert resolve_rotation_slot(teams=teams, raw_slot=SlotRef.by_id(s_t2_top.id), raw_team="ch2") == (t2, s_t2_top)
    with pytest.raises(RotationError) as mismatch:
        resolve_rotation_slot(teams=teams, raw_slot=str(s_t1_top.id), raw_team="ch2")
    assert mismatch.value.code == RotationErrorCode.SLOT_TEAM_MISMATCH

    # Step 2: Explicit team + case-insensitive slot name.
    assert resolve_rotation_slot(teams=teams, raw_slot=" top ", raw_team="ch2") == (t2, s_t2_top)
    with pytest.raises(RotationError) as team_slot_miss:
        resolve_rotation_slot(teams=teams, raw_slot="Bot", raw_team="ch2")
    assert team_slot_miss.value.code == RotationErrorCode.SLOT_NOT_FOUND
    assert team_slot_miss.value.context.team_name == "CH2"

    # Step 3: Unique bare name across teams (including slot names containing `:`) and ambiguity error.
    assert resolve_rotation_slot(teams=teams, raw_slot="bot") == (t1, s_t1_bot)
    assert resolve_rotation_slot(teams=teams, raw_slot="mid:lane") == (t2, s_t2_mid)
    with pytest.raises(RotationError) as ambig:
        resolve_rotation_slot(teams=teams, raw_slot="top")
    assert ambig.value.code == RotationErrorCode.SLOT_AMBIGUOUS
    assert ambig.value.context.matching_team_names == ("CH1", "CH2")

    # Step 4: `<team>:<slot>` split, including team and slot names that contain `:`.
    assert resolve_rotation_slot(teams=teams, raw_slot="ch1:top") == (t1, s_t1_top)
    assert resolve_rotation_slot(teams=teams, raw_slot=" ch2 : top ") == (t2, s_t2_top)
    assert resolve_rotation_slot(teams=teams, raw_slot="party:alpha:boss:main") == (t3, s_t3_colon)

    with pytest.raises(RotationError) as slot_miss:
        resolve_rotation_slot(teams=teams, raw_slot="ch1:missing")
    assert slot_miss.value.code == RotationErrorCode.SLOT_NOT_FOUND


@pytest.mark.parametrize(
    ("raw_duration", "expected_delta"),
    [
        ("30m", timedelta(minutes=30)),
        ("1h", timedelta(hours=1)),
        ("1h 30m", timedelta(hours=1, minutes=30)),
        ("2.5h", timedelta(hours=2, minutes=30)),
        (" 2 hours ", timedelta(hours=2)),
        ("18h", timedelta(hours=18)),
    ],
)
def test_parse_rotation_shift_duration_valid(raw_duration: str, expected_delta: timedelta) -> None:
    assert parse_rotation_shift_duration(raw_duration=raw_duration) == expected_delta


@pytest.mark.parametrize(
    ("raw_duration", "expected_reason"),
    [
        (None, RotationShiftDurationReason.MISSING),
        ("", RotationShiftDurationReason.MISSING),
        ("   ", RotationShiftDurationReason.MISSING),
        ("2", RotationShiftDurationReason.MISSING_UNIT),
        ("abc", RotationShiftDurationReason.UNPARSEABLE),
        ("0m", RotationShiftDurationReason.NON_POSITIVE),
        ("-1h", RotationShiftDurationReason.NON_POSITIVE),
        ("15m", RotationShiftDurationReason.TOO_SHORT),
        ("18h 30m", RotationShiftDurationReason.TOO_LONG),
        ("20h", RotationShiftDurationReason.TOO_LONG),
        ("45m", RotationShiftDurationReason.INVALID_INCREMENT),
        ("1h 15m", RotationShiftDurationReason.INVALID_INCREMENT),
    ],
)
def test_parse_rotation_shift_duration_invalid(
    raw_duration: str | None,
    expected_reason: RotationShiftDurationReason,
) -> None:
    with pytest.raises(RotationError) as exc_info:
        parse_rotation_shift_duration(raw_duration=raw_duration)
    assert exc_info.value.code == RotationErrorCode.INVALID_SHIFT_DURATION
    assert exc_info.value.context.duration_reason is expected_reason

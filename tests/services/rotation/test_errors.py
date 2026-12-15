import pytest

from data.party.constants import PARTY_MAX_LEADERS, PARTY_MAX_MEMBERS, PartyKind
from services.errors import CommonErrorCode
from services.rotation.errors import RotationError, RotationErrorCode
from services.rotation.types import RotationPrerequisiteFailure


def test_rotation_error_constructors_and_context() -> None:
    guild_err = RotationError.guild_only()
    assert guild_err.code == CommonErrorCode.GUILD_ONLY

    assert RotationError.name_missing().code == RotationErrorCode.NAME_MISSING
    assert RotationError.name_too_long(max_length=50).context.limit == 50
    assert RotationError.alias_missing(max_length=8).context.limit == 8
    assert RotationError.alias_invalid_format(alias="bad!").context.alias == "bad!"
    assert RotationError.alias_reserved(alias="create").code == RotationErrorCode.ALIAS_RESERVED
    assert RotationError.description_too_long(max_length=50).context.limit == 50

    ch_err = RotationError.channel_already_bound(
        channel_id=555,
        conflict_alias="hene",
        conflict_party_kind="rotation",
    )
    assert ch_err.code == RotationErrorCode.CHANNEL_ALREADY_BOUND
    assert ch_err.context.channel_id == "555"
    assert ch_err.context.conflict_alias == "hene"
    assert ch_err.context.conflict_party_kind is PartyKind.ROTATION

    perm_err = RotationError.channel_missing_permissions(
        channel_id=555,
        missing_permissions=("view_channel", "send_messages", "view_channel"),
    )
    assert perm_err.context.missing_permissions == ("view_channel", "send_messages")

    unbound = RotationError.channel_not_bound(channel_id=555, action="join")
    assert unbound.code == RotationErrorCode.CHANNEL_NOT_BOUND
    assert unbound.context.channel_id == "555"
    assert unbound.context.action == "join"

    assert RotationError.channel_not_found(channel_id=555).code == RotationErrorCode.CHANNEL_NOT_FOUND
    assert RotationError.channel_locked(channel_id=555).code == RotationErrorCode.CHANNEL_LOCKED
    assert RotationError.channel_invalid_type(channel_id=555).code == RotationErrorCode.CHANNEL_INVALID_TYPE

    not_found = RotationError.not_found(alias="hene")
    assert not_found.code == RotationErrorCode.ROTATION_NOT_FOUND
    assert not_found.context.alias == "hene"

    assert RotationError.member_not_found(user_id=222).context.user_id == "222"
    assert RotationError.permission_denied(action="edit", alias="hene", is_leaderless=True).context.is_leaderless
    assert RotationError.private_join(alias="hene").code == RotationErrorCode.PRIVATE_JOIN
    assert RotationError.already_exists(alias="hene").code == RotationErrorCode.ALREADY_EXISTS
    assert RotationError.already_member(alias="hene", user_id=222).context.user_id == "222"

    cap = RotationError.capacity_reached(alias="hene", current_count=1000, requested_count=1)
    assert cap.context.limit == PARTY_MAX_MEMBERS

    lcap = RotationError.leader_capacity_reached(current_count=25, requested_count=1)
    assert lcap.context.limit == PARTY_MAX_LEADERS

    sys_user = type("SysUser", (), {"system": True, "bot": False})()
    bot_err = RotationError.bot_target(action="promote", user=sys_user)
    assert bot_err.context.is_system is True

    not_mem = RotationError.not_member(alias="hene", user_id=222, action="leave")
    assert not_mem.context.user_id == "222"

    target_err = RotationError.target_not_member(alias="hene", action="remove", user_ids=[222, "222", 333])
    assert target_err.context.user_ids == ("222", "333")

    prereq_err = RotationError.prerequisites_not_met(
        alias="hene",
        user_id=222,
        missing_prerequisites=[
            RotationPrerequisiteFailure.MISSING_TIMEZONE,
            RotationPrerequisiteFailure.MISSING_TIMEZONE,
            RotationPrerequisiteFailure.MISSING_CHARACTER,
        ],
    )
    assert prereq_err.code == RotationErrorCode.PREREQUISITES_NOT_MET
    assert prereq_err.context.missing_prerequisites == (
        RotationPrerequisiteFailure.MISSING_TIMEZONE,
        RotationPrerequisiteFailure.MISSING_CHARACTER,
    )


def test_rotation_error_value_error_guards() -> None:
    with pytest.raises(ValueError, match="Either alias or rotation_id"):
        RotationError.not_found()

    with pytest.raises(ValueError, match="at least one user ID"):
        RotationError.target_not_member(alias="hene", action="remove", user_ids=[])

    with pytest.raises(ValueError, match="at least one failure"):
        RotationError.prerequisites_not_met(alias="hene", user_id=222, missing_prerequisites=[])

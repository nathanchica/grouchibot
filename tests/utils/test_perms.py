from types import SimpleNamespace

import discord
import pytest

from utils.perms import (
    get_missing_channel_permissions,
    has_any_role,
    has_member_role_data,
    has_moderate_members_permission,
    has_role,
    is_role_blocked,
    is_server_admin,
)


def _make_member(
    *,
    role_ids: list[int] | None = None,
    moderate_members: object = False,
    administrator: object = False,
) -> SimpleNamespace:
    roles = [SimpleNamespace(id=role_id) for role_id in (role_ids or [])]
    perms = SimpleNamespace(moderate_members=moderate_members, administrator=administrator)
    return SimpleNamespace(roles=roles, guild_permissions=perms)


def test_has_any_role_matches_member_role_ids() -> None:
    member = _make_member(role_ids=[111, 222])

    assert has_any_role(user=member, role_ids=("999", "222")) is True
    assert has_any_role(user=member, role_ids=(str(id_) for id_ in [111])) is True
    assert has_any_role(user=member, role_ids=["333", "444"]) is False
    assert has_any_role(user=member, role_ids=[]) is False


def test_has_any_role_handles_user_without_roles_attribute() -> None:
    user = SimpleNamespace(id=100)

    assert has_any_role(user=user, role_ids=["111"]) is False


@pytest.mark.parametrize("bad_role_ids", ["111", b"111"])
def test_has_any_role_rejects_string_or_bytes_iterable(bad_role_ids: str | bytes) -> None:
    member = _make_member(role_ids=[111])

    with pytest.raises(TypeError, match="iterable of role ID strings"):
        has_any_role(user=member, role_ids=bad_role_ids)


def test_has_role_handles_roles_snowflakelist_missing_and_invalid_role_id() -> None:
    member = _make_member(role_ids=[111, 222])
    assert has_role(user=member, role_id=222) is True
    assert has_role(user=member, role_id=333) is False

    partial_member = SimpleNamespace(roles=[], _roles=discord.utils.SnowflakeList([444, 555]))
    assert has_role(user=partial_member, role_id=555) is True
    assert has_role(user=partial_member, role_id=999) is False

    # Real discord.Member._roles omits @everyone (id == guild.id), so has_role matches guild.id.
    guild_member = SimpleNamespace(
        roles=[],
        _roles=discord.utils.SnowflakeList([444]),
        guild=SimpleNamespace(id=111),
    )
    assert has_role(user=guild_member, role_id=111) is True
    assert has_role(user=guild_member, role_id=222) is False

    assert has_role(user=SimpleNamespace(id=100), role_id=111) is False

    for bad_role_id in ("111", True, False, None, 1.5):
        with pytest.raises(TypeError, match="role_id must be an int"):
            has_role(user=member, role_id=bad_role_id)  # type: ignore[arg-type]


def test_has_moderate_members_permission_checks_strict_boolean_flags() -> None:
    assert has_moderate_members_permission(user=_make_member(moderate_members=True)) is True
    assert has_moderate_members_permission(user=_make_member(administrator=True)) is True
    assert has_moderate_members_permission(user=_make_member(moderate_members=False, administrator=False)) is False
    assert has_moderate_members_permission(user=_make_member(moderate_members=1, administrator="yes")) is False
    assert has_moderate_members_permission(user=SimpleNamespace()) is False
    assert has_moderate_members_permission(user=SimpleNamespace(guild_permissions=None)) is False


def test_is_server_admin_uses_roles_only_when_configured() -> None:
    admin_by_perm_only = _make_member(role_ids=[999], administrator=True, moderate_members=True)
    admin_by_role_only = _make_member(role_ids=[555], administrator=False, moderate_members=False)

    assert is_server_admin(user=admin_by_perm_only, admin_role_ids=["555"]) is False
    assert is_server_admin(user=admin_by_role_only, admin_role_ids=(r for r in ["555"])) is True


def test_is_server_admin_falls_back_to_moderation_perms_when_roles_empty() -> None:
    mod_member = _make_member(moderate_members=True)
    regular_member = _make_member(role_ids=[555])

    assert is_server_admin(user=mod_member, admin_role_ids=[]) is True
    assert is_server_admin(user=regular_member, admin_role_ids=(r for r in ())) is False


def test_is_server_admin_rejects_string_admin_role_ids() -> None:
    member = _make_member(role_ids=[111])

    with pytest.raises(TypeError, match="iterable of role ID strings"):
        is_server_admin(user=member, admin_role_ids="111")


def test_is_role_blocked_handles_roles_snowflakelist_and_invalid_iterables() -> None:
    member = _make_member(role_ids=[111, 222])
    assert is_role_blocked(user=member, blocked_role_ids=[]) is False
    assert is_role_blocked(user=member, blocked_role_ids=["333", "222"]) is True
    assert is_role_blocked(user=member, blocked_role_ids=("333",)) is False

    user_without_roles = SimpleNamespace(id=100)
    assert is_role_blocked(user=user_without_roles, blocked_role_ids=["111"]) is False

    partial_member = SimpleNamespace(roles=[], _roles=discord.utils.SnowflakeList([444, 555]))
    assert is_role_blocked(user=partial_member, blocked_role_ids=["555"]) is True
    assert is_role_blocked(user=partial_member, blocked_role_ids=["999"]) is False

    for bad_role_ids in ("111", b"111"):
        with pytest.raises(TypeError, match="iterable of role ID strings"):
            is_role_blocked(user=member, blocked_role_ids=bad_role_ids)


def test_has_member_role_data_distinguishes_members_from_users() -> None:
    assert has_member_role_data(user=_make_member(role_ids=[111])) is True
    assert has_member_role_data(user=SimpleNamespace(roles=[])) is True
    assert has_member_role_data(user=SimpleNamespace(_roles=discord.utils.SnowflakeList([444]))) is True
    assert has_member_role_data(user=SimpleNamespace(id=100)) is False
    assert has_member_role_data(user=SimpleNamespace(roles=None, _roles=None)) is False
    assert has_member_role_data(user=100) is False


def test_get_missing_channel_permissions() -> None:
    guild = SimpleNamespace(me=object())
    text_ch = SimpleNamespace(
        type=discord.ChannelType.text,
        permissions_for=lambda _member: discord.Permissions(send_messages=True, embed_links=False, attach_files=False),
    )
    assert get_missing_channel_permissions(
        guild=guild,  # type: ignore[arg-type]
        channel=text_ch,
        required_permissions=("send_messages", "embed_links", "attach_files"),
    ) == ("embed_links", "attach_files")

    # Thread channels remap send_messages -> send_messages_in_threads.
    thread_ch = SimpleNamespace(
        type=discord.ChannelType.public_thread,
        guild=SimpleNamespace(me=object()),
        permissions_for=lambda _member: discord.Permissions(
            send_messages=True,
            send_messages_in_threads=False,
            embed_links=True,
        ),
    )
    assert get_missing_channel_permissions(
        guild=None,
        channel=thread_ch,
        required_permissions=("send_messages", "embed_links"),
    ) == ("send_messages_in_threads",)

    # Administrator bypasses individual permission checks.
    admin_ch = SimpleNamespace(
        type=discord.ChannelType.text,
        permissions_for=lambda _member: SimpleNamespace(administrator=True, send_messages=False),
    )
    assert (
        get_missing_channel_permissions(
            guild=guild,  # type: ignore[arg-type]
            channel=admin_ch,
            required_permissions=("send_messages",),
        )
        == ()
    )

    # Non-boolean True/False attributes are not treated as missing or admin.
    mock_like_perms = SimpleNamespace(administrator="yes", send_messages="no")
    mock_like_ch = SimpleNamespace(type=discord.ChannelType.text, permissions_for=lambda _member: mock_like_perms)
    assert (
        get_missing_channel_permissions(
            guild=guild,  # type: ignore[arg-type]
            channel=mock_like_ch,
            required_permissions=("send_messages",),
        )
        == ()
    )

    # Missing bot_member or non-callable permissions_for returns ().
    assert (
        get_missing_channel_permissions(
            guild=None,
            channel=SimpleNamespace(),
            required_permissions=("send_messages",),
        )
        == ()
    )

    with pytest.raises(TypeError, match="sequence of permission names"):
        get_missing_channel_permissions(
            guild=guild,  # type: ignore[arg-type]
            channel=text_ch,
            required_permissions="send_messages",
        )

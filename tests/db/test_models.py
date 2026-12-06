from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest
from bson import ObjectId
from pydantic import ValidationError

from db.constants import (
    DEFAULT_EMBED_COLOR,
    PARTY_MAX_LEADERS,
    PARTY_MAX_MEMBERS,
    EmbedColor,
    FameSource,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from db.models import FameCard, FameTransaction, Party, PartyMember, ServerConfig, UserFameTotal, UserTimeout


def test_user_fame_total_defaults_roundtrip_and_frozen():
    default_total = UserFameTotal.from_dict({"server_id": 111, "user_id": 333, "last_famed_at": None})
    assert default_total.server_id == "111"
    assert default_total.user_id == "333"
    assert default_total.total_fame == 0
    assert default_total.last_famed_at.tzinfo is not None
    assert default_total._id is None
    assert "_id" not in default_total.to_dict()

    oid = ObjectId()
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    total = UserFameTotal(server_id="123", user_id="456", total_fame=15, last_famed_at=now, _id=oid)
    assert total._id == oid
    assert total.to_dict(include_id=False) == {
        "server_id": "123",
        "user_id": "456",
        "total_fame": 15,
        "last_famed_at": now,
    }
    assert total.to_dict(include_id=True)["_id"] == oid
    assert UserFameTotal.from_dict(total.to_dict()) == total

    with pytest.raises(ValidationError, match="frozen"):
        total.total_fame = 10  # type: ignore[misc]

    with pytest.raises(ValidationError, match="ID must be a non-empty string"):
        UserFameTotal(server_id=None, user_id="456")  # type: ignore[arg-type]


def test_fame_transaction_validation_serialization_and_roundtrip():
    dt = datetime(2026, 11, 8, 14, 30, 0, tzinfo=UTC)
    tx = FameTransaction.from_dict(
        {
            "server_id": 111,
            "giver_id": 222,
            "receiver_id": 333,
            "amount": 1,
            "source": "  GIVE_FAME_BUTTON ",
            "source_id": " 999888 ",
            "idempotency_key": "  mention_command:999888 ",
            "transaction_type": None,
            "timestamp": dt,
        }
    )
    assert tx.server_id == "111"
    assert tx.giver_id == "222"
    assert tx.receiver_id == "333"
    assert tx.transaction_type == "standard"
    assert tx.source == FameSource.GIVE_FAME_BUTTON
    assert tx.source_id == "999888"
    assert tx.idempotency_key == "mention_command:999888"

    dumped = tx.to_dict()
    assert dumped == {
        "server_id": "111",
        "giver_id": "222",
        "receiver_id": "333",
        "amount": 1,
        "transaction_type": "standard",
        "source": "give_fame_button",
        "source_id": "999888",
        "idempotency_key": "mention_command:999888",
        "timestamp": dt,
    }
    assert isinstance(dumped["source"], str)

    oid = ObjectId()
    dumped["_id"] = oid
    reconstructed = FameTransaction.from_dict(dumped)
    assert reconstructed._id == oid
    assert reconstructed.source == FameSource.GIVE_FAME_BUTTON

    default_ts_tx = FameTransaction.from_dict(
        {
            "server_id": "111",
            "giver_id": "222",
            "receiver_id": "333",
            "amount": -1,
            "source": FameSource.FAME_DROP_COMMAND,
            "timestamp": None,
        }
    )
    assert default_ts_tx.timestamp.tzinfo is not None
    assert default_ts_tx.source_id is None
    assert default_ts_tx.idempotency_key is None

    with pytest.raises(ValidationError, match="Field required"):
        FameTransaction(server_id="111", giver_id="222", receiver_id="333", amount=1)  # type: ignore[call-arg]

    for bad_optional in ("", "   ", True):
        with pytest.raises(ValidationError, match="source_id"):
            FameTransaction(
                server_id="111",
                giver_id="222",
                receiver_id="333",
                amount=1,
                source=FameSource.FAME_RAISE_COMMAND,
                source_id=bad_optional,  # type: ignore[arg-type]
            )
        with pytest.raises(ValidationError, match="idempotency_key"):
            FameTransaction(
                server_id="111",
                giver_id="222",
                receiver_id="333",
                amount=1,
                source=FameSource.FAME_MENTION_COMMAND,
                idempotency_key=bad_optional,  # type: ignore[arg-type]
            )

    with pytest.raises(ValidationError, match="frozen"):
        tx.amount = 2  # type: ignore[misc]


def test_server_config_defaults_validation_and_roundtrip():
    default_config = ServerConfig(server_id=" 123456 ")
    assert default_config.server_id == "123456"
    assert default_config.embed_color == DEFAULT_EMBED_COLOR
    assert default_config.admin_role_ids == []
    assert default_config.blocked_role_ids == []
    assert default_config.party_divider_role_id is None
    assert default_config.fame_emoji_id is None
    assert default_config.defame_emoji_id is None

    config = ServerConfig(
        server_id="123456",
        embed_color="  ORANGE ",  # type: ignore[arg-type]
        admin_role_ids=["111", "222", "111"],
        blocked_role_ids=["333", "444", "333"],
        party_divider_role_id=" 555666 ",
        fame_emoji_id=" ⭐ ",
        defame_emoji_id="<a:booing:987654321>",
    )
    assert config.embed_color == EmbedColor.ORANGE
    assert config.admin_role_ids == ["111", "222"]
    assert config.blocked_role_ids == ["333", "444"]
    assert config.party_divider_role_id == "555666"
    assert config.fame_emoji_id == "⭐"
    assert config.defame_emoji_id == "987654321"

    dumped = config.to_dict()
    assert dumped == {
        "server_id": "123456",
        "embed_color": "orange",
        "admin_role_ids": ["111", "222"],
        "blocked_role_ids": ["333", "444"],
        "party_divider_role_id": "555666",
        "fame_emoji_id": "⭐",
        "defame_emoji_id": "987654321",
    }
    oid = ObjectId()
    dumped["_id"] = oid
    reconstructed = ServerConfig.from_dict(dumped)
    assert reconstructed._id == oid
    assert reconstructed.embed_color == EmbedColor.ORANGE
    assert reconstructed.blocked_role_ids == ["333", "444"]


def test_server_config_from_dict_null_defaults_copy_isolation_and_errors():
    from_legacy = ServerConfig.from_dict(
        {
            "server_id": "123",
            "embed_color": None,
            "admin_role_ids": None,
            "blocked_role_ids": None,
            "extra_legacy_field": "ignored",
        }
    )
    assert from_legacy.embed_color == DEFAULT_EMBED_COLOR
    assert from_legacy.admin_role_ids == []
    assert from_legacy.blocked_role_ids == []
    assert from_legacy.party_divider_role_id is None

    with pytest.raises(ValidationError, match="embed_color"):
        ServerConfig(server_id="123", embed_color=None)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="admin_role_ids"):
        ServerConfig(server_id="123", admin_role_ids=123)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="role_ids"):
        ServerConfig(server_id="123", admin_role_ids="111")  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="blocked_role_ids"):
        ServerConfig(server_id="123", blocked_role_ids=123)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="role_ids"):
        ServerConfig(server_id="123", blocked_role_ids="111")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="cannot overlap"):
        ServerConfig(server_id="123", admin_role_ids=["111", "222"], blocked_role_ids=["222", "333"])

    with pytest.raises(ValueError, match="must be different"):
        ServerConfig(server_id="123", fame_emoji_id="⭐", defame_emoji_id="⭐️")

    oid = ObjectId()
    config = ServerConfig(
        server_id="123",
        embed_color=EmbedColor.GOLD,
        admin_role_ids=["111"],
        blocked_role_ids=["222"],
        _id=oid,
    )
    with pytest.raises(ValidationError, match="frozen"):
        config.embed_color = EmbedColor.RED  # type: ignore[misc]

    cloned = config.model_copy(deep=True)
    assert cloned == config and cloned is not config
    assert cloned._id == oid
    assert cloned.admin_role_ids is not config.admin_role_ids
    assert cloned.blocked_role_ids is not config.blocked_role_ids
    cloned.admin_role_ids.append("999")
    cloned.blocked_role_ids.append("888")
    assert config.admin_role_ids == ["111"]
    assert config.blocked_role_ids == ["222"]


def test_user_timeout_model_normalizes_ids_utc_datetimes_and_roundtrips():
    naive_created = datetime(2026, 11, 30, 12, 0, 0)
    pst = timezone(timedelta(hours=-8))
    aware_expires = datetime(2026, 11, 30, 4, 15, 0, tzinfo=pst)

    timeout = UserTimeout.from_dict(
        {
            "server_id": " 111 ",
            "user_id": " 222 ",
            "moderator_id": " 333 ",
            "created_at": naive_created,
            "expires_at": aware_expires,
        }
    )
    assert timeout.server_id == "111"
    assert timeout.user_id == "222"
    assert timeout.moderator_id == "333"
    assert timeout.created_at == datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
    assert timeout.expires_at == datetime(2026, 11, 30, 12, 15, 0, tzinfo=UTC)

    default_created = UserTimeout.from_dict(
        {
            "server_id": "111",
            "user_id": "222",
            "moderator_id": "333",
            "created_at": None,
            "expires_at": naive_created,
        }
    )
    assert default_created.created_at.tzinfo == UTC

    oid = ObjectId()
    dumped = timeout.to_dict(include_id=False)
    assert "_id" not in dumped
    dumped["_id"] = oid
    assert UserTimeout.from_dict(dumped)._id == oid

    with pytest.raises(ValidationError, match="frozen"):
        timeout.user_id = "999"  # type: ignore[misc]

    with pytest.raises(ValidationError, match="user_id"):
        UserTimeout(server_id="111", user_id="   ", moderator_id="333", expires_at=naive_created)


def test_fame_card_model_defaults_validation_and_roundtrip():
    naive_created = datetime(2026, 12, 1, 12, 0, 0)
    naive_expires = naive_created + timedelta(hours=24)
    raw_uuid = "12345678-1234-5678-1234-567812345678"

    default_card = FameCard(server_id="111", actor_id="222", target_ids=["333"], expires_at=naive_expires)
    assert len(default_card.card_id) == 32
    assert UUID(hex=default_card.card_id).hex == default_card.card_id
    assert default_card.action == "raise"
    assert default_card.created_at.tzinfo == UTC

    card = FameCard.from_dict(
        {
            "card_id": f"  {raw_uuid.upper()} ",
            "server_id": " 111 ",
            "actor_id": " 222 ",
            "target_ids": [" 444 ", "333", "444"],
            "action": " RAISE ",
            "created_at": None,
            "expires_at": naive_expires,
        }
    )
    assert card.card_id == "12345678123456781234567812345678"
    assert card.server_id == "111"
    assert card.actor_id == "222"
    assert card.target_ids == ["444", "333"]
    assert card.action == "raise"
    assert card.created_at.tzinfo == UTC
    assert card.expires_at == datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)

    oid = ObjectId()
    dumped = card.to_dict(include_id=False)
    assert "_id" not in dumped
    dumped["_id"] = oid
    assert FameCard.from_dict(dumped)._id == oid

    with pytest.raises(ValidationError, match="frozen"):
        card.actor_id = "999"  # type: ignore[misc]

    for bad_targets in ([], [" "], [True]):
        with pytest.raises(ValidationError):
            FameCard(
                server_id="111",
                actor_id="222",
                target_ids=bad_targets,  # type: ignore[arg-type]
                expires_at=naive_expires,
            )

    for raw_targets in ("333", b"333", None, 123):
        with pytest.raises(TypeError, match="target_ids"):
            FameCard(
                server_id="111",
                actor_id="222",
                target_ids=raw_targets,  # type: ignore[arg-type]
                expires_at=naive_expires,
            )


def test_party_member_model_validation_serialization_and_roundtrip():
    naive_joined = datetime(2026, 12, 1, 10, 0, 0)
    pst = timezone(timedelta(hours=-8))
    aware_expires = datetime(2026, 12, 1, 2, 30, 0, tzinfo=pst)

    perm = PartyMember.from_dict(
        {
            "user_id": " 222 ",
            "membership_type": None,
            "bio": "  Bishop\nLv 265  ",
            "joined_at": None,
        }
    )
    assert perm.user_id == "222"
    assert perm.membership_type == PartyMembershipType.PERMANENT
    assert perm.bio == "Bishop Lv 265"
    assert perm.joined_at.tzinfo == UTC
    assert perm.expires_at is None
    dumped_perm = perm.to_dict()
    assert dumped_perm["membership_type"] == "permanent"
    assert PartyMember.from_dict(dumped_perm) == perm

    temp = PartyMember(
        user_id="333",
        membership_type=" TEMPORARY ",  # type: ignore[arg-type]
        bio="   ",
        joined_at=naive_joined,
        expires_at=aware_expires,
    )
    assert temp.membership_type == PartyMembershipType.TEMPORARY
    assert temp.bio is None
    assert temp.joined_at == datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    assert temp.expires_at == datetime(2026, 12, 1, 10, 30, 0, tzinfo=UTC)
    assert temp.to_dict()["membership_type"] == "temporary"

    with pytest.raises(ValidationError, match="Permanent party members cannot have expires_at"):
        PartyMember(user_id="222", membership_type=PartyMembershipType.PERMANENT, expires_at=aware_expires)

    with pytest.raises(ValidationError, match="Temporary party members must have expires_at"):
        PartyMember(user_id="222", membership_type=PartyMembershipType.TEMPORARY, expires_at=None)

    with pytest.raises(ValidationError, match="frozen"):
        perm.bio = "changed"  # type: ignore[misc]


def test_party_model_validation_ordering_leader_invariants_and_roundtrip():
    t1 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 1, 10, 5, 0, tzinfo=UTC)
    t3 = datetime(2026, 12, 1, 10, 10, 0, tzinfo=UTC)

    oid = ObjectId()
    party = Party(
        _id=oid,
        server_id=" 111 ",
        name="  Hard   Lucid\nRun ",
        alias="  LUCID1 ",
        category=" BOSS ",  # type: ignore[arg-type]
        access=" PRIVATE ",  # type: ignore[arg-type]
        description="  Min\n260+  ",
        role_id=" 555666 ",
        leader_ids=[" 222 ", "222"],
        members=[
            PartyMember(user_id="333", membership_type=PartyMembershipType.TEMPORARY, joined_at=t2, expires_at=t3),
            PartyMember(user_id="222", membership_type=PartyMembershipType.PERMANENT, joined_at=t1),
        ],
        created_by=" 222 ",
        created_at=t1,
        updated_at=t2,
    )
    assert party._id == oid
    assert party.server_id == "111"
    assert party.name == "Hard Lucid Run"
    assert party.alias == "lucid1"
    assert party.category == PartyCategory.BOSS
    assert party.access == PartyAccess.PRIVATE
    assert party.description == "Min 260+"
    assert party.role_id == "555666"
    assert party.leader_ids == ["222"]
    assert [member.user_id for member in party.members] == ["222", "333"]

    dumped = party.to_dict(include_id=False)
    assert "_id" not in dumped
    assert dumped["category"] == "boss"
    assert dumped["access"] == "private"
    assert dumped["leader_ids"] == ["222"]
    assert dumped["members"][0]["membership_type"] == "permanent"
    assert dumped["members"][1]["membership_type"] == "temporary"
    dumped["_id"] = oid
    assert Party.from_dict(dumped) == party

    empty_party = Party.from_dict(
        {
            "server_id": "111",
            "name": "Watch Party",
            "alias": "movie1",
            "category": "movie",
            "access": None,
            "leader_ids": None,
            "members": None,
            "created_by": "222",
            "created_at": None,
            "updated_at": None,
        }
    )
    assert empty_party.access == PartyAccess.PUBLIC
    assert empty_party.role_id is None
    assert empty_party.members == []
    assert empty_party.leader_ids == []
    assert empty_party.created_at.tzinfo == UTC
    assert empty_party.updated_at.tzinfo == UTC

    # Leaderless party with members is explicitly allowed
    leaderless_party = Party(
        server_id="111",
        name="Leaderless Party",
        alias="nolead",
        category=PartyCategory.OTHER,
        leader_ids=[],
        members=[PartyMember(user_id="222", joined_at=t1)],
        created_by="222",
    )
    assert leaderless_party.leader_ids == []

    with pytest.raises(ValidationError, match="Duplicate member user_id"):
        Party(
            server_id="111",
            name="Dupes",
            alias="dupes",
            category=PartyCategory.OTHER,
            leader_ids=["222"],
            members=[
                PartyMember(user_id="222", joined_at=t1),
                PartyMember(user_id="222", joined_at=t2),
            ],
            created_by="222",
        )

    # Empty party with leaders, non-member leaders, and temporary-member leaders are all allowed
    empty_with_leader = Party(
        server_id="111",
        name="Empty With Leader",
        alias="empty1",
        category=PartyCategory.OTHER,
        leader_ids=["222"],
        members=[],
        created_by="222",
    )
    assert empty_with_leader.leader_ids == ["222"]
    assert empty_with_leader.members == []

    non_member_leader = Party(
        server_id="111",
        name="Non-Member Leader",
        alias="ghost",
        category=PartyCategory.OTHER,
        leader_ids=["999"],
        members=[PartyMember(user_id="222", joined_at=t1)],
        created_by="222",
    )
    assert non_member_leader.leader_ids == ["999"]

    temp_leader = Party(
        server_id="111",
        name="Temp Leader",
        alias="tmpldr",
        category=PartyCategory.OTHER,
        leader_ids=["333"],
        members=[
            PartyMember(user_id="333", membership_type=PartyMembershipType.TEMPORARY, joined_at=t1, expires_at=t3),
        ],
        created_by="222",
    )
    assert temp_leader.leader_ids == ["333"]

    with pytest.raises(TypeError, match="leader_ids"):
        Party(
            server_id="111",
            name="Bad Leaders",
            alias="badl",
            category=PartyCategory.OTHER,
            leader_ids="222",  # type: ignore[arg-type]
            members=[PartyMember(user_id="222", joined_at=t1)],
            created_by="222",
        )

    with pytest.raises(ValidationError, match=f"cannot exceed {PARTY_MAX_LEADERS} leaders"):
        Party(
            server_id="111",
            name="Too Many Leaders",
            alias="manyl",
            category=PartyCategory.OTHER,
            leader_ids=[f"u{i}" for i in range(PARTY_MAX_LEADERS + 1)],
            members=[PartyMember(user_id=f"u{i}", joined_at=t1) for i in range(PARTY_MAX_LEADERS + 1)],
            created_by="u0",
        )

    with pytest.raises(TypeError, match="members"):
        Party(
            server_id="111",
            name="Bad Members",
            alias="badm",
            category=PartyCategory.OTHER,
            members=None,  # type: ignore[arg-type]
            created_by="222",
        )

    with pytest.raises(ValidationError, match=f"cannot exceed {PARTY_MAX_MEMBERS} members"):
        Party(
            server_id="111",
            name="Too Many",
            alias="toomany",
            category=PartyCategory.OTHER,
            leader_ids=["u0"],
            members=[PartyMember(user_id=f"u{i}", joined_at=t1) for i in range(PARTY_MAX_MEMBERS + 1)],
            created_by="u0",
        )

    with pytest.raises(ValidationError, match="frozen"):
        party.name = "Changed"  # type: ignore[misc]

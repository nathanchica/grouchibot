import dataclasses
import importlib
import inspect
from datetime import UTC, datetime, timedelta
from typing import get_type_hints
from uuid import uuid4

import pytest

from data.common.types import UNSET, SnowflakeInput, UnsetType, UUIDInput
from data.fame.constants import DEFAULT_FAME_BOARD_PAGE_SIZE, FameSource
from data.fame.types import UserFameTotalEntry, UserFameTotalsPage
from data.party.constants import (
    DEFAULT_PARTY_MEMBERS_PAGE_SIZE,
    DEFAULT_PARTY_PAGE_SIZE,
    PARTY_MEMBERS_PAGE_SIZE,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from data.party.models import Party, PartyMember
from data.party.types import (
    CreatePartyLeadersResult,
    CreatePartyMemberInput,
    CreatePartyMembersResult,
    DeleteExpiredPartyMembersResult,
    DeletePartyLeadersResult,
    DeletePartyMemberResult,
    ExpiredPartyMembers,
    MovePartyMemberResult,
    PartyListEntry,
    PartyListPage,
    PartyMembershipUpdate,
    PartyMembersPage,
    PartyRoleSnapshot,
    PartySummary,
    PermanentMembership,
    TemporaryMembership,
    UpdatePartyMemberResult,
)

EXPECTED_MODULE_FUNCTIONS: dict[str, set[str]] = {
    "data.config.queries": {
        "get_server_config",
    },
    "data.config.mutations": {
        "update_server_config",
        "delete_server_config",
    },
    "data.fame.queries": {
        "get_user_fame_total",
        "get_user_fame_totals",
        "has_fame_transaction",
        "get_fame_card",
    },
    "data.fame.mutations": {
        "increment_users_fame",
        "decrement_users_fame",
        "set_users_fame",
        "create_fame_card",
        "delete_expired_fame_cards",
    },
    "data.party.queries": {
        "get_party",
        "get_parties",
        "get_party_summary",
        "get_party_members",
        "get_party_role_snapshot",
        "get_party_role_ids",
    },
    "data.party.mutations": {
        "create_party",
        "update_party",
        "delete_party",
        "create_party_members",
        "update_party_member",
        "delete_party_member",
        "create_party_leaders",
        "delete_party_leaders",
        "delete_expired_party_members",
        "move_party_member",
    },
    "data.timeout.queries": {
        "get_user_timeout",
        "get_user_timeouts",
    },
    "data.timeout.mutations": {
        "update_user_timeout",
        "delete_user_timeout",
        "delete_expired_user_timeouts",
    },
}

REQUIRED_KWARG_FIXTURES: dict[tuple[str, str], dict[str, object]] = {
    ("data.config.queries", "get_server_config"): {"server_id": 111},
    ("data.config.mutations", "update_server_config"): {"server_id": 111},
    ("data.config.mutations", "delete_server_config"): {"server_id": 111},
    ("data.fame.queries", "get_user_fame_total"): {"server_id": 111, "user_id": 222},
    ("data.fame.queries", "get_user_fame_totals"): {"server_id": 111},
    ("data.fame.queries", "has_fame_transaction"): {"server_id": 111, "idempotency_key": "mention_command:333"},
    ("data.fame.queries", "get_fame_card"): {"card_id": uuid4()},
    ("data.fame.mutations", "increment_users_fame"): {
        "server_id": 111,
        "giver_id": 222,
        "receiver_ids": [333],
        "source": FameSource.FAME_RAISE_COMMAND,
    },
    ("data.fame.mutations", "decrement_users_fame"): {
        "server_id": 111,
        "giver_id": 222,
        "receiver_ids": [333],
        "source": FameSource.FAME_DROP_COMMAND,
    },
    ("data.fame.mutations", "set_users_fame"): {
        "server_id": 111,
        "giver_id": 222,
        "fame_by_user_id": {333: 10},
        "source": FameSource.FAME_SET_COMMAND,
    },
    ("data.fame.mutations", "create_fame_card"): {
        "server_id": 111,
        "actor_id": 222,
        "target_ids": [333],
    },
    ("data.fame.mutations", "delete_expired_fame_cards"): {},
    ("data.party.queries", "get_party"): {"server_id": 111, "alias": "boss1"},
    ("data.party.queries", "get_parties"): {"server_id": 111},
    ("data.party.queries", "get_party_summary"): {"server_id": 111, "alias": "boss1"},
    ("data.party.queries", "get_party_members"): {"server_id": 111, "alias": "boss1"},
    ("data.party.queries", "get_party_role_snapshot"): {"party_id": uuid4(), "server_id": 111},
    ("data.party.queries", "get_party_role_ids"): {"server_id": 111},
    ("data.party.mutations", "create_party"): {
        "server_id": 111,
        "name": "Boss Run",
        "alias": "boss1",
        "category": PartyCategory.BOSS,
        "creator_id": 222,
    },
    ("data.party.mutations", "update_party"): {"party_id": uuid4(), "server_id": 111},
    ("data.party.mutations", "delete_party"): {"party_id": uuid4(), "server_id": 111},
    ("data.party.mutations", "create_party_members"): {
        "party_id": uuid4(),
        "server_id": 111,
        "members": [CreatePartyMemberInput(user_id=222)],
    },
    ("data.party.mutations", "update_party_member"): {"party_id": uuid4(), "server_id": 111, "user_id": 222},
    ("data.party.mutations", "delete_party_member"): {"party_id": uuid4(), "server_id": 111, "user_id": 222},
    ("data.party.mutations", "create_party_leaders"): {"party_id": uuid4(), "server_id": 111, "user_ids": [222]},
    ("data.party.mutations", "delete_party_leaders"): {"party_id": uuid4(), "server_id": 111, "user_ids": [222]},
    ("data.party.mutations", "delete_expired_party_members"): {},
    ("data.party.mutations", "move_party_member"): {
        "from_party_id": uuid4(),
        "to_party_id": uuid4(),
        "server_id": 111,
        "user_id": 222,
    },
    ("data.timeout.queries", "get_user_timeout"): {"server_id": 111, "user_id": 222},
    ("data.timeout.queries", "get_user_timeouts"): {"server_id": 111},
    ("data.timeout.mutations", "update_user_timeout"): {
        "server_id": 111,
        "user_id": 222,
        "moderator_id": 333,
        "expires_at": datetime.now(UTC) + timedelta(minutes=10),
    },
    ("data.timeout.mutations", "delete_user_timeout"): {"server_id": 111, "user_id": 222},
    ("data.timeout.mutations", "delete_expired_user_timeouts"): {},
}


@pytest.mark.parametrize("module_path", sorted(EXPECTED_MODULE_FUNCTIONS))
def test_scaffold_module_exports_expected_public_functions(module_path: str):
    module = importlib.import_module(module_path)
    public_functions = {
        name
        for name, obj in inspect.getmembers(module, inspect.isfunction)
        if obj.__module__ == module_path and not name.startswith("_")
    }
    assert public_functions == EXPECTED_MODULE_FUNCTIONS[module_path]


@pytest.mark.parametrize(
    ("module_path", "func_name"),
    sorted((module_path, func_name) for module_path, names in EXPECTED_MODULE_FUNCTIONS.items() for func_name in names),
)
async def test_scaffold_functions_are_async_keyword_only_typed_stubs(module_path: str, func_name: str):
    module = importlib.import_module(module_path)
    func = getattr(module, func_name)

    assert inspect.iscoroutinefunction(func)

    sig = inspect.signature(func)
    assert sig.return_annotation is not inspect.Signature.empty
    type_hints = get_type_hints(func)
    assert "return" in type_hints

    for param_name, param in sig.parameters.items():
        assert param.kind == inspect.Parameter.KEYWORD_ONLY, (
            f"{module_path}.{func_name} parameter {param_name!r} must be keyword-only"
        )
        assert param_name not in {"db", "session", "now"}

    doc = inspect.getdoc(func)
    assert doc is not None, f"{module_path}.{func_name} must have a docstring"
    assert "Returns:" in doc, f"{module_path}.{func_name} docstring must document Returns:"
    if sig.parameters:
        assert "Args:" in doc, f"{module_path}.{func_name} docstring must document Args:"
        for param_name in sig.parameters:
            assert f"    {param_name}:" in doc, (
                f"{module_path}.{func_name} docstring missing Args entry for {param_name!r}"
            )
    else:
        assert "Args:" not in doc, f"{module_path}.{func_name} has no parameters so docstring should omit Args:"

    kwargs = REQUIRED_KWARG_FIXTURES[(module_path, func_name)]
    with pytest.raises(NotImplementedError):
        await func(**kwargs)


def test_scaffold_constants_and_common_types():
    assert isinstance(UNSET, UnsetType)
    assert SnowflakeInput == (int | str)
    assert UUIDInput == (type(uuid4()) | str)

    assert DEFAULT_FAME_BOARD_PAGE_SIZE == 25
    assert DEFAULT_PARTY_PAGE_SIZE == 25
    assert DEFAULT_PARTY_MEMBERS_PAGE_SIZE == PARTY_MEMBERS_PAGE_SIZE == 15
    assert PartyMembershipUpdate == (PermanentMembership | TemporaryMembership)


def test_fame_and_party_result_dataclasses_are_frozen():
    now = datetime.now(UTC)
    party_id = uuid4()
    other_party_id = uuid4()

    entry = UserFameTotalEntry(user_id=222, total_fame=5, delta=2)
    fame_page = UserFameTotalsPage(entries=(entry,), page=0, page_size=25, total_count=1, total_pages=1)

    party = Party(
        id=party_id,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        created_by=222,
    )
    other_party = Party(
        id=other_party_id,
        server_id=111,
        name="Quest Run",
        alias="quest1",
        category=PartyCategory.QUEST,
        access=PartyAccess.PRIVATE,
        created_by=222,
    )
    member = PartyMember(
        party_id=party_id,
        user_id=222,
        membership_type=PartyMembershipType.PERMANENT,
        joined_at=now,
    )
    member_input = CreatePartyMemberInput(user_id=222)

    party_list_entry = PartyListEntry(
        party_id=party_id,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        member_count=1,
        leader_ids=(222,),
    )
    party_list_page = PartyListPage(
        entries=(party_list_entry,),
        page=0,
        page_size=25,
        total_count=1,
        total_pages=1,
    )
    party_summary = PartySummary(
        party_id=party_id,
        server_id=111,
        name="Boss Run",
        alias="boss1",
        category=PartyCategory.BOSS,
        access=PartyAccess.PUBLIC,
        description=None,
        leader_ids=(222,),
        member_count=1,
    )
    members_page = PartyMembersPage(
        members=(member,),
        page=0,
        page_size=15,
        total_count=1,
        total_pages=1,
    )
    expired = ExpiredPartyMembers(
        server_id=111,
        party_id=party_id,
        alias="boss1",
        role_id=None,
        user_ids=(333,),
    )

    instances: list[tuple[object, str, object]] = [
        (entry, "delta", 99),
        (fame_page, "total_count", 99),
        (PermanentMembership(), "expires_at", now),
        (TemporaryMembership(expires_at=now + timedelta(minutes=30)), "expires_at", now),
        (member_input, "user_id", 999),
        (party_list_entry, "member_count", 99),
        (party_list_page, "total_count", 99),
        (party_summary, "member_count", 99),
        (members_page, "total_count", 99),
        (PartyRoleSnapshot(alias="boss1", role_id=None, active_member_ids=frozenset({222})), "alias", "other"),
        (CreatePartyMembersResult(party=party, created_user_ids=(333,), skipped_user_ids=()), "created_user_ids", ()),
        (DeletePartyMemberResult(party=party, deleted=True), "deleted", False),
        (UpdatePartyMemberResult(party=party, found=True), "found", False),
        (
            CreatePartyLeadersResult(party=party, created_user_ids=(333,), skipped_user_ids=()),
            "created_user_ids",
            (),
        ),
        (
            DeletePartyLeadersResult(party=party, deleted_user_ids=(333,), skipped_user_ids=()),
            "deleted_user_ids",
            (),
        ),
        (expired, "alias", "other"),
        (
            DeleteExpiredPartyMembersResult(parties_updated=1, members_deleted=1, expired_by_party=(expired,)),
            "members_deleted",
            0,
        ),
        (
            MovePartyMemberResult(
                from_party=party,
                to_party=other_party,
                removed_from_source=True,
                added_to_destination=True,
                expired_entries=(),
            ),
            "removed_from_source",
            False,
        ),
    ]

    for obj, field_name, new_value in instances:
        assert dataclasses.is_dataclass(obj)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, field_name, new_value)

"""Unit tests for rotation v2 service constants, enums, and layer boundaries."""

import ast
from pathlib import Path

from services.rotation_v2.constants import (
    DEFAULT_SEED_BLOCK_COUNT,
    MAX_ROTATION_TEAMS,
    MAX_SHIFT_BLOCKS,
    MAX_SHIFT_DURATION_HOURS,
    MAX_SLOT_PRIORITIES,
    MAX_STICKY_DISPLAY_GAPS,
    MAX_TEAM_SLOTS,
    OPT_OUT_RETENTION_HOURS,
    PLAYTIME_SESSION_RETENTION_DAYS,
    ROTATION_DEFAULT_TEAM_NAME,
    ROTATION_MAX_LEADERS,
    ROTATION_MAX_MEMBERS,
    ROTATION_RESERVED_ALIASES,
    ROTATION_ROLE_NAME_PREFIX,
    RotationBlockVacateReason,
    RotationMemberRemoveReason,
    RotationStopReason,
)

FORBIDDEN_IMPORT_ROOTS: frozenset[str] = frozenset({"bot", "cogs", "command_docs", "core", "handlers", "views"})


def test_policy_constants_and_service_enums():
    assert ROTATION_DEFAULT_TEAM_NAME == "Team 1"
    assert ROTATION_ROLE_NAME_PREFIX == "Rotation-"
    assert "cover" in ROTATION_RESERVED_ALIASES
    assert ROTATION_MAX_LEADERS == 25
    assert ROTATION_MAX_MEMBERS == 1000
    assert MAX_ROTATION_TEAMS == 25
    assert MAX_TEAM_SLOTS == 25
    assert MAX_SLOT_PRIORITIES == 25
    assert MAX_STICKY_DISPLAY_GAPS == 25
    assert MAX_SHIFT_DURATION_HOURS == 18
    assert MAX_SHIFT_BLOCKS == 36
    assert DEFAULT_SEED_BLOCK_COUNT == 1
    assert OPT_OUT_RETENTION_HOURS == 24
    assert PLAYTIME_SESSION_RETENTION_DAYS == 14

    assert [r.value for r in RotationStopReason] == [
        "manual",
        "channel_deleted",
        "channel_locked",
        "missing_permissions",
    ]
    assert [r.value for r in RotationMemberRemoveReason] == ["left", "removed", "guild_left", "restricted"]
    assert RotationBlockVacateReason.AVAILABILITY_CHANGED.value == "availability_changed"
    assert RotationBlockVacateReason.SWAPPED.value == "swapped"


def test_services_rotation_v2_respects_layer_encapsulation():
    package_root = Path(__file__).resolve().parents[3] / "services" / "rotation_v2"
    py_files = sorted(package_root.rglob("*.py"))
    assert {
        "__init__.py",
        "constants.py",
        "effects.py",
        "errors.py",
        "policies.py",
        "sticky.py",
        "types.py",
    } <= {py_file.name for py_file in py_files}

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", maxsplit=1)[0]
                    assert root not in FORBIDDEN_IMPORT_ROOTS, f"{py_file} imports {alias.name!r}"
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                root = node.module.split(".", maxsplit=1)[0]
                assert root not in FORBIDDEN_IMPORT_ROOTS, f"{py_file} imports {node.module!r}"

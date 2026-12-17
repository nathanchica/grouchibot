import ast
import logging
import sys
from pathlib import Path

import pytest

from services.rotation_hooks import (
    clear_rotation_hook_listeners,
    notify_rotation_server_config_updated,
    notify_rotation_user_updated,
    register_rotation_hook_listeners,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class _WorkerStub:
    def __init__(self) -> None:
        self.user_events: list[tuple[int, int | None]] = []
        self.server_events: list[int] = []

    def on_user(self, user_id: int, server_id: int | None) -> None:
        self.user_events.append((user_id, server_id))

    def on_server(self, server_id: int) -> None:
        self.server_events.append(server_id)


def _iter_imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
    return imported


def test_notify_is_noop_when_unregistered() -> None:
    clear_rotation_hook_listeners()
    notify_rotation_user_updated(user_id=222)
    notify_rotation_user_updated(user_id=222, server_id=111)
    notify_rotation_server_config_updated(server_id=111)


def test_register_notify_and_unconditional_clear() -> None:
    user_events: list[tuple[int, int | None]] = []
    server_events: list[int] = []

    register_rotation_hook_listeners(
        on_user_updated=lambda uid, sid: user_events.append((uid, sid)),
        on_server_config_updated=lambda sid: server_events.append(sid),
    )

    notify_rotation_user_updated(user_id=222)
    notify_rotation_user_updated(user_id=333, server_id=111)
    notify_rotation_server_config_updated(server_id=111)

    assert user_events == [(222, None), (333, 111)]
    assert server_events == [111]

    clear_rotation_hook_listeners()
    notify_rotation_user_updated(user_id=444)
    notify_rotation_server_config_updated(server_id=222)

    assert user_events == [(222, None), (333, 111)]
    assert server_events == [111]


def test_identity_guarded_and_partial_clear_for_functions_and_bound_methods() -> None:
    first_worker = _WorkerStub()
    second_worker = _WorkerStub()
    extra_server_events: list[int] = []

    def _on_server_fn(server_id: int) -> None:
        extra_server_events.append(server_id)

    # Register bound methods on first_worker; accessing them again creates new bound-method objects.
    register_rotation_hook_listeners(
        on_user_updated=first_worker.on_user,
        on_server_config_updated=first_worker.on_server,
    )

    # Clearing with a different instance's bound method does not clear first_worker.
    clear_rotation_hook_listeners(
        on_user_updated=second_worker.on_user,
        on_server_config_updated=second_worker.on_server,
    )
    notify_rotation_user_updated(user_id=10, server_id=1)
    notify_rotation_server_config_updated(server_id=1)
    assert first_worker.user_events == [(10, 1)]
    assert first_worker.server_events == [1]

    # Partial clear of only on_user_updated clears user slot and leaves server slot intact.
    clear_rotation_hook_listeners(on_user_updated=first_worker.on_user)
    notify_rotation_user_updated(user_id=20, server_id=1)
    notify_rotation_server_config_updated(server_id=2)
    assert first_worker.user_events == [(10, 1)]
    assert first_worker.server_events == [1, 2]

    # Replacing with a plain function and clearing the old bound method leaves the new listener intact.
    register_rotation_hook_listeners(
        on_user_updated=second_worker.on_user,
        on_server_config_updated=_on_server_fn,
    )
    clear_rotation_hook_listeners(
        on_user_updated=first_worker.on_user,
        on_server_config_updated=first_worker.on_server,
    )
    notify_rotation_user_updated(user_id=30, server_id=None)
    notify_rotation_server_config_updated(server_id=3)
    assert second_worker.user_events == [(30, None)]
    assert extra_server_events == [3]

    # Matching function clears only its slot.
    clear_rotation_hook_listeners(on_server_config_updated=_on_server_fn)
    notify_rotation_server_config_updated(server_id=4)
    assert extra_server_events == [3]


def test_notify_suppresses_and_debug_logs_listener_exceptions(caplog: pytest.LogCaptureFixture) -> None:
    def _boom_user(_user_id: int, _server_id: int | None) -> None:
        raise RuntimeError("user hook boom")

    def _boom_server(_server_id: int) -> None:
        raise ValueError("server hook boom")

    register_rotation_hook_listeners(
        on_user_updated=_boom_user,
        on_server_config_updated=_boom_server,
    )

    with caplog.at_level(logging.DEBUG, logger="services.rotation_hooks"):
        notify_rotation_user_updated(user_id=222, server_id=111)
        notify_rotation_server_config_updated(server_id=111)

    messages = [rec.message for rec in caplog.records if rec.levelno == logging.DEBUG]
    assert any("user-updated hook failure" in msg for msg in messages)
    assert any("server-config-updated hook failure" in msg for msg in messages)


def test_rotation_hooks_has_zero_non_stdlib_imports_and_external_domains_never_import_rotation() -> None:
    hooks_imports = _iter_imported_modules(REPO_ROOT / "services" / "rotation_hooks.py")
    top_levels = {name.split(".", 1)[0] for name in hooks_imports}
    assert top_levels <= sys.stdlib_module_names

    external_targets = [
        REPO_ROOT / "core" / "maintenance.py",
        *(REPO_ROOT / "services" / "availability").rglob("*.py"),
        *(REPO_ROOT / "services" / "user_settings").rglob("*.py"),
        *(REPO_ROOT / "services" / "user_characters").rglob("*.py"),
        *(REPO_ROOT / "services" / "timeout").rglob("*.py"),
        *(REPO_ROOT / "services" / "server_config").rglob("*.py"),
    ]
    assert len(external_targets) > 1

    offenders: list[tuple[str, str]] = []
    for py_file in external_targets:
        for mod in _iter_imported_modules(py_file):
            if mod == "services.rotation" or mod.startswith("services.rotation."):
                offenders.append((str(py_file.relative_to(REPO_ROOT)), mod))
    assert offenders == []

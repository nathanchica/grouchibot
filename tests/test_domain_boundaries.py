import ast
from enum import IntEnum
from pathlib import Path
from typing import Literal

REPO_ROOT = Path(__file__).resolve().parents[1]

DOMAIN_ROOT_ERRORS_MODULE = "domain.errors"

ALLOWED_STDLIB_MODULES: frozenset[str] = frozenset(
    {
        "__future__",
        "abc",
        "bisect",
        "calendar",
        "collections",
        "collections.abc",
        "dataclasses",
        "datetime",
        "decimal",
        "enum",
        "fractions",
        "functools",
        "heapq",
        "ipaddress",
        "itertools",
        "json",
        "math",
        "operator",
        "re",
        "string",
        "types",
        "typing",
        "unicodedata",
        "urllib.parse",
        "uuid",
        "zoneinfo",
    }
)

ALLOWED_DOMAIN_THIRD_PARTY: frozenset[str] = frozenset(
    {
        "portion",
        "lark",
        "rapidfuzz",
        "babel",
        "emoji",
        "pytimeparse2",
    }
)

ALLOWED_LEAF_UTILS_THIRD_PARTY: frozenset[str] = frozenset({"emoji", "pytimeparse2"})

ALLOWED_PURE_LEAF_UTILS: frozenset[str] = frozenset(
    {
        "utils.constants",
        "utils.duration",
        "utils.emoji",
        "utils.mentions",
        "utils.pagination",
        "utils.text",
        "utils.types",
        "utils.validation",
    }
)

MIXED_CONTAINER_PACKAGES: frozenset[str] = frozenset({"utils", "urllib"})
DYNAMIC_IMPORT_NAMES: frozenset[str] = frozenset({"__import__", "import_module"})

ScanScope = Literal["domain", "leaf_util"]


class _VisitState(IntEnum):
    UNVISITED = 0
    VISITING = 1
    DONE = 2


def _module_name_and_package_parts(rel_path: Path) -> tuple[str, tuple[str, ...]]:
    """Computes the dotted module name and enclosing package path segments for a repo-relative file."""
    no_suffix = rel_path.with_suffix("").parts
    if no_suffix[-1] == "__init__":
        package_parts = no_suffix[:-1]
        return ".".join(package_parts), package_parts
    package_parts = no_suffix[:-1]
    return ".".join(no_suffix), package_parts


def _matches_prefix(*, target: str, allowlist: frozenset[str]) -> bool:
    return target in allowlist or any(target.startswith(f"{prefix}.") for prefix in allowlist)


def _is_domain_target(target: str) -> bool:
    return target == "domain" or target.startswith("domain.")


def _is_import_target_allowed(*, target: str, scope: ScanScope, current_module: str) -> bool:
    if _matches_prefix(target=target, allowlist=ALLOWED_STDLIB_MODULES):
        return True
    if _matches_prefix(target=target, allowlist=ALLOWED_PURE_LEAF_UTILS):
        return True
    if scope == "leaf_util":
        return _matches_prefix(target=target, allowlist=ALLOWED_LEAF_UTILS_THIRD_PARTY)

    # Inside domain/, third-party pure packages are allowed, and internal domain.* imports are allowed
    # everywhere except domain/errors.py (which must stay at the bottom of the domain layer).
    if _matches_prefix(target=target, allowlist=ALLOWED_DOMAIN_THIRD_PARTY):
        return True
    if _is_domain_target(target):
        return current_module != DOMAIN_ROOT_ERRORS_MODULE
    return False


def _is_mixed_container(*, base: str, scope: ScanScope, current_module: str) -> bool:
    if base in MIXED_CONTAINER_PACKAGES:
        return True
    return scope == "domain" and current_module == DOMAIN_ROOT_ERRORS_MODULE and base == "domain"


def _resolve_import_from_base(
    *,
    node: ast.ImportFrom,
    package_parts: tuple[str, ...],
) -> tuple[str | None, str | None]:
    """Returns `(resolved_base, error_message)` for an `ast.ImportFrom` node."""
    if node.level == 0:
        if node.module is None:
            return None, "missing module name in absolute ImportFrom"
        return node.module, None

    # Resolve relative imports: level 1 stays in package_parts, level 2 steps up one directory, etc.
    # Stepping up to or past len(package_parts) leaves the top-level package (e.g. `from ..utils` in domain/).
    up_levels = node.level - 1
    if up_levels >= len(package_parts):
        dots = "." * node.level
        suffix = node.module or ""
        return None, f"relative import '{dots}{suffix}' escapes beyond top-level package"

    base_parts = package_parts[:-up_levels] if up_levels > 0 else package_parts
    module_parts = tuple(node.module.split(".")) if node.module else ()
    return ".".join(base_parts + module_parts), None


def _scan_module_source(
    *,
    source: str,
    rel_path: Path,
    scope: ScanScope,
    known_domain_modules: frozenset[str],
) -> tuple[list[str], set[str]]:
    """Checks one Python source string for import boundary violations and extracts internal domain edges."""
    tree = ast.parse(source, filename=str(rel_path))
    current_module, package_parts = _module_name_and_package_parts(rel_path)
    violations: list[str] = []
    domain_edges: set[str] = set()

    def record_violation(lineno: int, message: str) -> None:
        violations.append(f"{rel_path}:{lineno}: {message}")

    # Walk the entire AST so TYPE_CHECKING blocks, nested functions, and lazy imports are all checked.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = alias.name
                if not _is_import_target_allowed(target=target, scope=scope, current_module=current_module):
                    record_violation(node.lineno, f"forbidden import '{target}'")
                elif scope == "domain" and target in known_domain_modules:
                    domain_edges.add(target)

        elif isinstance(node, ast.ImportFrom):
            base, resolve_error = _resolve_import_from_base(node=node, package_parts=package_parts)
            if resolve_error is not None or base is None:
                record_violation(node.lineno, resolve_error or "invalid ImportFrom")
                continue

            # For mixed container packages (utils, urllib, or domain inside domain/errors.py),
            # reject wildcard imports and check each imported attribute against the allowlist.
            if _is_mixed_container(base=base, scope=scope, current_module=current_module):
                for alias in node.names:
                    if alias.name == "*":
                        record_violation(node.lineno, f"wildcard import from '{base}' is forbidden")
                        continue
                    qualified = f"{base}.{alias.name}"
                    if not _is_import_target_allowed(target=qualified, scope=scope, current_module=current_module):
                        record_violation(node.lineno, f"forbidden import '{qualified}'")
                    elif scope == "domain" and qualified in known_domain_modules:
                        domain_edges.add(qualified)
                continue

            if not _is_import_target_allowed(target=base, scope=scope, current_module=current_module):
                record_violation(node.lineno, f"forbidden import '{base}'")
                continue

            # Record internal domain DAG edges for both the base module and any submodule aliases.
            if scope == "domain" and _is_domain_target(base):
                if base in known_domain_modules:
                    domain_edges.add(base)
                for alias in node.names:
                    if alias.name != "*":
                        candidate = f"{base}.{alias.name}"
                        if candidate in known_domain_modules:
                            domain_edges.add(candidate)

        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in DYNAMIC_IMPORT_NAMES:
                record_violation(node.lineno, f"forbidden dynamic import call '{node.func.id}(...)'")
            elif isinstance(node.func, ast.Attribute) and node.func.attr in DYNAMIC_IMPORT_NAMES:
                record_violation(node.lineno, f"forbidden dynamic import call '*.{node.func.attr}(...)'")

    return violations, domain_edges


def _find_dependency_cycles(graph: dict[str, set[str]]) -> list[tuple[str, ...]]:
    """Detects cycles in the internal domain import graph using 3-color DFS."""
    visit_state: dict[str, _VisitState] = dict.fromkeys(graph, _VisitState.UNVISITED)
    stack: list[str] = []
    cycles: list[tuple[str, ...]] = []

    def dfs(node: str) -> None:
        visit_state[node] = _VisitState.VISITING
        stack.append(node)
        for neighbor in sorted(graph.get(node, ())):
            neighbor_state = visit_state.get(neighbor, _VisitState.UNVISITED)
            if neighbor_state is _VisitState.VISITING:
                cycle_start = stack.index(neighbor)
                cycles.append((*stack[cycle_start:], neighbor))
            elif neighbor_state is _VisitState.UNVISITED and neighbor in graph:
                dfs(neighbor)
        stack.pop()
        visit_state[node] = _VisitState.DONE

    for module in sorted(graph):
        if visit_state[module] is _VisitState.UNVISITED:
            dfs(module)
    return cycles


def _check_domain_and_leaf_boundaries(
    *,
    domain_sources: dict[Path, str],
    leaf_util_sources: dict[Path, str],
) -> list[str]:
    known_domain_modules = frozenset(_module_name_and_package_parts(path)[0] for path in domain_sources)
    violations: list[str] = []
    domain_graph: dict[str, set[str]] = {}

    for rel_path, source in sorted(domain_sources.items()):
        module_name, _ = _module_name_and_package_parts(rel_path)
        file_violations, edges = _scan_module_source(
            source=source,
            rel_path=rel_path,
            scope="domain",
            known_domain_modules=known_domain_modules,
        )
        violations.extend(file_violations)
        domain_graph[module_name] = edges

    for rel_path, source in sorted(leaf_util_sources.items()):
        file_violations, _ = _scan_module_source(
            source=source,
            rel_path=rel_path,
            scope="leaf_util",
            known_domain_modules=known_domain_modules,
        )
        violations.extend(file_violations)

    for cycle in _find_dependency_cycles(domain_graph):
        violations.append(f"domain import cycle detected: {' -> '.join(cycle)}")

    return violations


def test_repo_domain_and_leaf_util_boundaries() -> None:
    domain_dir = REPO_ROOT / "domain"
    domain_files = sorted(domain_dir.rglob("*.py"))
    domain_rel_paths = {path.relative_to(REPO_ROOT) for path in domain_files}
    assert Path("domain/__init__.py") in domain_rel_paths
    assert Path("domain/errors.py") in domain_rel_paths

    leaf_util_paths = [REPO_ROOT / "utils" / "__init__.py"]
    for mod in sorted(ALLOWED_PURE_LEAF_UTILS):
        path = REPO_ROOT.joinpath(*mod.split(".")).with_suffix(".py")
        assert path.is_file(), f"allowlisted pure leaf util missing: {path}"
        leaf_util_paths.append(path)

    domain_sources = {path.relative_to(REPO_ROOT): path.read_text(encoding="utf-8") for path in domain_files}
    leaf_util_sources = {path.relative_to(REPO_ROOT): path.read_text(encoding="utf-8") for path in leaf_util_paths}

    violations = _check_domain_and_leaf_boundaries(
        domain_sources=domain_sources,
        leaf_util_sources=leaf_util_sources,
    )
    assert violations == []


def test_boundary_checker_rejects_forbidden_imports_escapes_and_dynamic_calls() -> None:
    cases: list[tuple[str, ScanScope, str]] = [
        ("domain/sample.py", "domain", "import os\n"),
        ("domain/sample.py", "domain", "import pathlib\n"),
        ("domain/sample.py", "domain", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import discord\n"),
        ("domain/sample.py", "domain", "def f():\n    import sqlalchemy\n"),
        ("domain/sample.py", "domain", "from data.common.errors import DatabaseUnavailableError\n"),
        ("domain/sample.py", "domain", "from services.errors import ServerConfigLookupError\n"),
        ("domain/sample.py", "domain", "from handlers import common\n"),
        ("domain/sample.py", "domain", "from views import formatting\n"),
        ("domain/sample.py", "domain", "from cogs import time\n"),
        ("domain/sample.py", "domain", "from core import bot\n"),
        ("domain/sample.py", "domain", "import utils\n"),
        ("domain/sample.py", "domain", "from utils import *\n"),
        ("domain/sample.py", "domain", "from utils import discord_text\n"),
        ("domain/sample.py", "domain", "from utils.discord_text import escape_discord_text\n"),
        ("domain/sample.py", "domain", "from utils import experimentation\n"),
        ("domain/sample.py", "domain", "import urllib\n"),
        ("domain/sample.py", "domain", "import urllib.request\n"),
        ("domain/sample.py", "domain", "from urllib import request\n"),
        ("domain/sample.py", "domain", "from urllib import *\n"),
        ("domain/sample.py", "domain", "from ..data import common\n"),
        ("domain/sample.py", "domain", "from ..utils.validation import require_strict_int\n"),
        ("domain/sample.py", "domain", "from ...outside import x\n"),
        ("domain/sample.py", "domain", "__import__('os')\n"),
        ("domain/sample.py", "domain", "from importlib import import_module\n"),
        ("domain/sample.py", "domain", "importlib.import_module('os')\n"),
        ("domain/sample.py", "domain", "import_module('os')\n"),
        ("domain/errors.py", "domain", "from domain import sample\n"),
        ("domain/errors.py", "domain", "from domain.sample import X\n"),
        ("domain/errors.py", "domain", "from .sample import X\n"),
        ("domain/errors.py", "domain", "from . import *\n"),
        ("domain/errors.py", "domain", "import domain.sample\n"),
        ("utils/validation.py", "leaf_util", "from domain.errors import DomainError\n"),
        ("utils/validation.py", "leaf_util", "from data.common.errors import DatabaseUnavailableError\n"),
        ("utils/validation.py", "leaf_util", "from services.common import resolve_now\n"),
        ("utils/validation.py", "leaf_util", "import discord\n"),
        ("utils/validation.py", "leaf_util", "import pydantic\n"),
        ("utils/validation.py", "leaf_util", "import portion\n"),
        ("utils/__init__.py", "leaf_util", "from domain.errors import DomainError\n"),
        ("utils/__init__.py", "leaf_util", "from utils import discord_text\n"),
        ("utils/__init__.py", "leaf_util", "from ..data import common\n"),
    ]
    known = frozenset({"domain", "domain.errors", "domain.sample"})

    for rel_str, scope, source in cases:
        violations, _ = _scan_module_source(
            source=source,
            rel_path=Path(rel_str),
            scope=scope,
            known_domain_modules=known,
        )
        assert violations, f"expected violation for {rel_str} ({scope}): {source!r}"


def test_boundary_checker_accepts_allowed_imports_and_detects_cycles() -> None:
    clean_domain = {
        Path("domain/__init__.py"): "",
        Path("domain/errors.py"): (
            "from dataclasses import dataclass\nfrom enum import StrEnum\nfrom typing import Final\n"
        ),
        Path("domain/alpha.py"): (
            "from __future__ import annotations\n"
            "from collections.abc import Callable\n"
            "from urllib.parse import urlparse\n"
            "from urllib import parse\n"
            "from utils import types\n"
            "from utils.validation import require_strict_int\n"
            "from rapidfuzz.distance import Levenshtein\n"
            "import portion\n"
            "from .errors import DomainError\n"
        ),
        Path("domain/beta.py"): ("from .alpha import something\nfrom domain import errors\n"),
    }
    clean_utils = {
        Path("utils/__init__.py"): "",
        Path("utils/duration.py"): (
            "from datetime import timedelta\nimport pytimeparse2\nfrom .validation import require_positive_int\n"
        ),
        Path("utils/text.py"): "import unicodedata\nfrom typing import Final\n",
        Path("utils/emoji.py"): "import re\nimport emoji\n",
        Path("utils/pagination.py"): (
            "from dataclasses import dataclass\n"
            "from utils.constants import MAX_BIGINT, MIN_BIGINT\n"
            "from utils.validation import require_non_negative_int\n"
        ),
    }
    assert _check_domain_and_leaf_boundaries(domain_sources=clean_domain, leaf_util_sources=clean_utils) == []

    # 2-node cycle: domain.a -> domain.b -> domain.a
    two_cycle = {
        Path("domain/a.py"): "from . import b\n",
        Path("domain/b.py"): "from .a import x\n",
    }
    two_cycle_violations = _check_domain_and_leaf_boundaries(domain_sources=two_cycle, leaf_util_sources={})
    assert any("domain import cycle detected: domain.a -> domain.b -> domain.a" in v for v in two_cycle_violations)

    # 3-node cycle: domain.a -> domain.b -> domain.c -> domain.a
    three_cycle = {
        Path("domain/a.py"): "from domain.b import x\n",
        Path("domain/b.py"): "from domain.c import y\n",
        Path("domain/c.py"): "from domain import a\n",
    }
    three_cycle_violations = _check_domain_and_leaf_boundaries(domain_sources=three_cycle, leaf_util_sources={})
    assert any(
        "domain import cycle detected: domain.a -> domain.b -> domain.c -> domain.a" in v
        for v in three_cycle_violations
    )

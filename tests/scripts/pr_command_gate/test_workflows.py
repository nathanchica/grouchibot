import ast
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PR_COMMAND_GATE_DIR = REPO_ROOT / "scripts" / "pr_command_gate"
PR_COMMAND_GATE_PACKAGE = "scripts.pr_command_gate"


def _is_allowed_import_module(module_name: str) -> bool:
    """Return True when an absolute import targets the stdlib or `scripts.pr_command_gate`."""
    if not module_name:
        return False
    top_level = module_name.split(".", 1)[0]
    if top_level in sys.stdlib_module_names:
        return True
    return module_name == PR_COMMAND_GATE_PACKAGE or module_name.startswith(f"{PR_COMMAND_GATE_PACKAGE}.")


def _relative_import_stays_in_package(*, file_path: Path, level: int) -> bool:
    """Return True when a relative import with `level` dots resolves inside `PR_COMMAND_GATE_DIR`."""
    target_dir = file_path.parent
    for _ in range(level - 1):
        target_dir = target_dir.parent
    return target_dir == PR_COMMAND_GATE_DIR or target_dir.is_relative_to(PR_COMMAND_GATE_DIR)


def _collect_non_stdlib_violations(file_path: Path) -> list[str]:
    """Inspect a Python module's AST for non-stdlib, out-of-package, or dynamic imports."""
    rel_path = file_path.relative_to(REPO_ROOT)
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(rel_path))
    violations: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _is_allowed_import_module(alias.name):
                    violations.append(f"{rel_path}:{node.lineno}: disallowed import '{alias.name}'")
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                if not _relative_import_stays_in_package(file_path=file_path, level=node.level):
                    violations.append(f"{rel_path}:{node.lineno}: relative import escapes package (level={node.level})")
            else:
                module_name = node.module or ""
                if not _is_allowed_import_module(module_name):
                    violations.append(f"{rel_path}:{node.lineno}: disallowed from-import '{module_name}'")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in {"__import__", "import_module"}:
                violations.append(f"{rel_path}:{node.lineno}: disallowed dynamic import call '{node.func.id}()'")
            elif isinstance(node.func, ast.Attribute) and node.func.attr in {"__import__", "import_module"}:
                violations.append(f"{rel_path}:{node.lineno}: disallowed dynamic import call '.{node.func.attr}()'")

    return violations


def _extract_job_mapping(workflow_path: Path, *, section_name: str) -> dict[str, dict[str, str]]:
    """Parse job-level `<section_name>:` mappings from a GitHub Actions workflow YAML file."""
    job_sections: dict[str, dict[str, str]] = {}
    in_jobs = False
    current_job: str | None = None
    in_section = False
    section_header = f"{section_name}:"

    # Walk line by line using the workflow's standard 2/4/6-space indentation so we avoid external YAML deps.
    for raw_line in workflow_path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))

        # Wait until we enter the top-level `jobs:` section, and stop if another top-level key begins.
        if indent == 0:
            in_jobs = stripped == "jobs:"
            current_job = None
            in_section = False
            continue

        if not in_jobs:
            continue

        # A 2-space-indented key under `jobs:` starts a new job block.
        if indent == 2 and stripped.endswith(":"):
            current_job = stripped[:-1].strip()
            job_sections[current_job] = {}
            in_section = False
            continue

        if current_job is None:
            continue

        # A 4-space-indented key toggles whether we are reading the requested mapping for this job.
        if indent == 4:
            in_section = stripped == section_header
            continue

        # A 6-space-indented `key: value` line inside the target mapping records one entry.
        if in_section and indent == 6 and ":" in stripped:
            key, value = stripped.split(":", 1)
            job_sections[current_job][key.strip()] = value.strip()

    return job_sections


def _extract_job_permissions(workflow_path: Path) -> dict[str, dict[str, str]]:
    """Parse job-level `permissions:` blocks from a GitHub Actions workflow YAML file."""
    return _extract_job_mapping(workflow_path, section_name="permissions")


@pytest.mark.parametrize(
    ("workflow_file", "expected_job_perms", "restricted_jobs"),
    [
        (
            "run-tests.yml",
            {
                "gate": {
                    "actions": "read",
                    "contents": "write",
                    "issues": "write",
                    "pull-requests": "write",
                    "statuses": "write",
                },
                "notify-pr": {
                    "contents": "write",
                    "issues": "write",
                    "pull-requests": "write",
                    "statuses": "write",
                },
            },
            ("ci",),
        ),
        (
            "deploy.yml",
            {
                "gate": {
                    "contents": "read",
                    "issues": "write",
                    "pull-requests": "write",
                    "statuses": "read",
                },
                "notify-pr": {
                    "contents": "read",
                    "issues": "write",
                    "pull-requests": "write",
                },
                "notify-pr-failure": {
                    "contents": "read",
                    "issues": "write",
                    "pull-requests": "write",
                },
            },
            ("ci", "deploy"),
        ),
        (
            "docs.yml",
            {
                "gate": {
                    "contents": "read",
                    "issues": "write",
                    "pull-requests": "write",
                },
                "notify-pr": {
                    "contents": "read",
                    "issues": "write",
                    "pull-requests": "write",
                },
            },
            ("publish-docs",),
        ),
    ],
)
def test_pr_command_workflows_grant_pr_write_permissions(
    workflow_file: str,
    expected_job_perms: dict[str, dict[str, str]],
    restricted_jobs: tuple[str, ...],
):
    permissions_by_job = _extract_job_permissions(REPO_ROOT / ".github" / "workflows" / workflow_file)

    for job_name, expected_perms in expected_job_perms.items():
        assert job_name in permissions_by_job
        assert permissions_by_job[job_name] == expected_perms

    # Execution jobs must not declare write permissions so PR code/builds stay least-privilege.
    for job_name in restricted_jobs:
        assert job_name in permissions_by_job
        assert "write" not in permissions_by_job[job_name].values()


def test_run_tests_workflow_notifies_when_ci_is_skipped():
    workflow_path = REPO_ROOT / ".github" / "workflows" / "run-tests.yml"
    workflow_text = workflow_path.read_text(encoding="utf-8")
    assert "needs.ci.result == 'skipped'" in workflow_text
    assert "needs.ci.result == 'cancelled'" in workflow_text

    # Gate and notify-pr must share the same per-PR concurrency group so a new gate cannot race auto-merge.
    concurrency_by_job = _extract_job_mapping(workflow_path, section_name="concurrency")
    expected_concurrency = {
        "group": "run-tests-pr-${{ github.event.issue.number || github.run_id }}",
        "cancel-in-progress": "false",
    }
    assert concurrency_by_job["gate"] == expected_concurrency
    assert concurrency_by_job["notify-pr"] == expected_concurrency
    assert concurrency_by_job["ci"] == {}


@pytest.mark.parametrize(
    ("workflow_file", "expected_invocations"),
    [
        (
            "run-tests.yml",
            (
                "python3 -m scripts.pr_command_gate gate --command run-tests",
                "python3 -m scripts.pr_command_gate notify-tests",
            ),
        ),
        (
            "deploy.yml",
            (
                "python3 -m scripts.pr_command_gate gate --command deploy",
                "python3 -m scripts.pr_command_gate notify-deploy-failure",
            ),
        ),
        (
            "docs.yml",
            (
                "python3 -m scripts.pr_command_gate gate --command publish-docs",
                "python3 -m scripts.pr_command_gate notify-docs",
            ),
        ),
    ],
)
def test_pr_command_workflows_invoke_module_entrypoint(
    workflow_file: str,
    expected_invocations: tuple[str, ...],
):
    workflow_text = (REPO_ROOT / ".github" / "workflows" / workflow_file).read_text(encoding="utf-8")
    assert "scripts/pr_command_gate.py" not in workflow_text
    for invocation in expected_invocations:
        assert invocation in workflow_text


def test_pr_command_gate_package_is_stdlib_only():
    # GitHub Actions gate/notify jobs run system python3 without installing requirements.txt.
    py_files = sorted(PR_COMMAND_GATE_DIR.rglob("*.py"))
    assert py_files, f"Expected Python files under {PR_COMMAND_GATE_DIR}"

    violations: list[str] = []
    for py_file in py_files:
        violations.extend(_collect_non_stdlib_violations(py_file))

    assert not violations, "Non-stdlib or disallowed imports in scripts/pr_command_gate:\n" + "\n".join(violations)

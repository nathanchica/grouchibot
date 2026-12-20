import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_SCRIPT = REPO_ROOT / "scripts" / "deploy.sh"


class RecordedCall(TypedDict):
    tool: str
    cwd: str
    args: list[str]


@dataclass
class DeployHarness:
    app_dir: Path
    deploy_script: Path
    log_path: Path
    env: dict[str, str]
    elsewhere_dir: Path
    migrations_hash_file: Path

    def run(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.deploy_script), *args],
            cwd=cwd or self.app_dir,
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )

    def read_calls(self) -> list[RecordedCall]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def clear_calls(self) -> None:
        if self.log_path.exists():
            self.log_path.unlink()


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture
def deploy_harness(tmp_path: Path) -> DeployHarness:
    app_dir = tmp_path / "grouchibot"
    app_dir.mkdir()
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    elsewhere_dir = tmp_path / "elsewhere"
    elsewhere_dir.mkdir()
    log_path = tmp_path / "calls.jsonl"

    target_deploy = app_dir / "scripts" / "deploy.sh"
    target_deploy.parent.mkdir(parents=True)
    shutil.copy2(DEPLOY_SCRIPT, target_deploy)

    (app_dir / ".env").write_text("DATABASE_URL=postgresql://u:p@localhost:5432/db\n", encoding="utf-8")
    (app_dir / "alembic.ini").write_text("[alembic]\n", encoding="utf-8")
    (app_dir / "sync.py").write_text("# stub\n", encoding="utf-8")

    req_content = b"alembic>=1.14.0\n"
    (app_dir / "requirements.txt").write_bytes(req_content)
    venv_dir = app_dir / ".venv"
    (venv_dir / "bin").mkdir(parents=True)
    (venv_dir / ".requirements.sha256").write_text(f"{hashlib.sha256(req_content).hexdigest()}\n", encoding="utf-8")

    python_stub = f"""#!{sys.executable}
import json
import os
import sys
from pathlib import Path

log_path = Path(os.environ["DEPLOY_TEST_LOG"])
args = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as fp:
    fp.write(json.dumps({{"tool": "python", "cwd": os.getcwd(), "args": args}}) + "\\n")

if len(args) >= 2 and args[0] == "-m" and args[1] == "alembic":
    cmd_args = args[2:]
    if "-c" in cmd_args:
        idx = cmd_args.index("-c")
        cmd_args = cmd_args[:idx] + cmd_args[idx + 2 :]
    subcmd = cmd_args[0] if cmd_args else ""
    if subcmd == "upgrade":
        err = os.environ.get("STUB_ALEMBIC_UPGRADE_STDERR", "")
        if err:
            sys.stderr.write(err)
        sys.stdout.write(os.environ.get("STUB_ALEMBIC_UPGRADE_OUT", ""))
        exit_code = int(os.environ.get("STUB_ALEMBIC_UPGRADE_EXIT", "0"))
        report_file = os.environ.get("ALEMBIC_MIGRATION_REPORT_FILE", "").strip()
        report_json = os.environ.get("STUB_ALEMBIC_REPORT_JSON", "")
        if exit_code == 0 and report_file and report_json:
            Path(report_file).write_text(report_json, encoding="utf-8")
        sys.exit(exit_code)
"""
    _write_executable(venv_dir / "bin" / "python", python_stub)

    fake_bin = tmp_path / "fake_bin"
    _write_executable(
        fake_bin / "sudo",
        f"""#!{sys.executable}
import json
import os
import subprocess
import sys
from pathlib import Path

log_path = Path(os.environ["DEPLOY_TEST_LOG"])
args = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as fp:
    fp.write(json.dumps({{"tool": "sudo", "cwd": os.getcwd(), "args": args}}) + "\\n")

cmd = args[1:] if args and args[0] == "-n" else args
sys.exit(subprocess.call(cmd))
""",
    )
    _write_executable(
        fake_bin / "systemctl",
        f"""#!{sys.executable}
import json
import os
import sys
from pathlib import Path

log_path = Path(os.environ["DEPLOY_TEST_LOG"])
args = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as fp:
    fp.write(json.dumps({{"tool": "systemctl", "cwd": os.getcwd(), "args": args}}) + "\\n")

if args[:2] == ["show", "-p"]:
    prop = args[2] if len(args) > 2 else ""
    if prop == "ActiveState":
        print("active")
    elif prop == "SubState":
        print("running")
""",
    )
    _write_executable(fake_bin / "journalctl", "#!/usr/bin/env bash\nexit 0\n")
    _write_executable(fake_bin / "sleep", "#!/usr/bin/env bash\nexit 0\n")

    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home_dir),
            "PATH": f"{fake_bin}:{env.get('PATH', '')}",
            "DEPLOY_TEST_LOG": str(log_path),
        }
    )

    return DeployHarness(
        app_dir=app_dir,
        deploy_script=target_deploy,
        log_path=log_path,
        env=env,
        elsewhere_dir=elsewhere_dir,
        migrations_hash_file=venv_dir / ".migrations.sha256",
    )


def test_deploy_runs_alembic_upgrade_head_on_every_deploy(deploy_harness: DeployHarness) -> None:
    expected_alembic_call = {
        "tool": "python",
        "cwd": str(deploy_harness.app_dir),
        "args": ["-m", "alembic", "-c", str(deploy_harness.app_dir / "alembic.ini"), "upgrade", "head"],
    }

    first = deploy_harness.run()
    assert first.returncode == 0, first.stderr
    assert "Running database migrations (alembic upgrade head)..." in first.stdout
    assert "Database migrations are up to date." in first.stdout
    assert not deploy_harness.migrations_hash_file.exists()

    first_calls = deploy_harness.read_calls()
    assert [c for c in first_calls if c["tool"] == "python" and c["args"][:2] == ["-m", "alembic"]] == [
        expected_alembic_call
    ]
    assert any(c["tool"] == "systemctl" and c["args"] == ["restart", "grouchibot"] for c in first_calls)

    deploy_harness.clear_calls()
    second = deploy_harness.run()
    assert second.returncode == 0, second.stderr
    assert not deploy_harness.migrations_hash_file.exists()

    second_calls = deploy_harness.read_calls()
    assert [c for c in second_calls if c["tool"] == "python" and c["args"][:2] == ["-m", "alembic"]] == [
        expected_alembic_call
    ]
    assert any(c["tool"] == "systemctl" and c["args"] == ["restart", "grouchibot"] for c in second_calls)


def test_deploy_ignores_stale_migrations_hash_marker(deploy_harness: DeployHarness) -> None:
    deploy_harness.migrations_hash_file.write_text("stale_hash_value\n", encoding="utf-8")

    result = deploy_harness.run()

    assert result.returncode == 0, result.stderr
    calls = deploy_harness.read_calls()
    assert any(
        c["tool"] == "python"
        and c["cwd"] == str(deploy_harness.app_dir)
        and c["args"] == ["-m", "alembic", "-c", str(deploy_harness.app_dir / "alembic.ini"), "upgrade", "head"]
        for c in calls
    )
    assert any(c["tool"] == "systemctl" and c["args"] == ["restart", "grouchibot"] for c in calls)


def test_deploy_aborts_and_recovers_when_alembic_upgrade_fails(deploy_harness: DeployHarness) -> None:
    deploy_harness.env["STUB_ALEMBIC_UPGRADE_EXIT"] = "1"
    deploy_harness.env["STUB_ALEMBIC_UPGRADE_STDERR"] = "DDL migration error\n"

    failed = deploy_harness.run("--sync", "guild")

    assert failed.returncode != 0
    assert "DDL migration error" in failed.stderr

    failed_calls = deploy_harness.read_calls()
    assert any(c["tool"] == "python" and c["args"][-2:] == ["upgrade", "head"] for c in failed_calls)
    assert not any(c["tool"] == "python" and str(deploy_harness.app_dir / "sync.py") in c["args"] for c in failed_calls)
    assert not any(c["tool"] == "systemctl" for c in failed_calls)

    deploy_harness.clear_calls()
    deploy_harness.env["STUB_ALEMBIC_UPGRADE_EXIT"] = "0"
    deploy_harness.env["STUB_ALEMBIC_UPGRADE_STDERR"] = ""

    retried = deploy_harness.run("--sync", "guild")
    assert retried.returncode == 0, retried.stderr
    retried_calls = deploy_harness.read_calls()
    assert any(c["tool"] == "python" and c["args"][-2:] == ["upgrade", "head"] for c in retried_calls)
    assert any(c["tool"] == "python" and str(deploy_harness.app_dir / "sync.py") in c["args"] for c in retried_calls)
    assert any(c["tool"] == "systemctl" and c["args"] == ["restart", "grouchibot"] for c in retried_calls)


def test_deploy_fails_when_alembic_ini_missing(deploy_harness: DeployHarness) -> None:
    (deploy_harness.app_dir / "alembic.ini").unlink()

    result = deploy_harness.run()

    assert result.returncode != 0
    assert "alembic.ini is missing" in result.stderr

    calls = deploy_harness.read_calls()
    assert not any(c["tool"] == "python" and c["args"][:2] == ["-m", "alembic"] for c in calls)
    assert not any(c["tool"] == "systemctl" for c in calls)


def test_deploy_execution_order_and_cwd_from_outside_repo_root(deploy_harness: DeployHarness) -> None:
    (deploy_harness.app_dir / "requirements.txt").write_text("alembic>=1.14.0\ndiscord.py>=2.7.0\n", encoding="utf-8")

    result = deploy_harness.run("--sync", "guild", cwd=deploy_harness.elsewhere_dir)

    assert result.returncode == 0, result.stderr

    calls = deploy_harness.read_calls()
    milestones: list[str] = []
    for call in calls:
        args = call["args"]
        if call["tool"] == "python":
            if args[:3] == ["-m", "pip", "install"]:
                milestones.append("pip_install")
            elif args[:2] == ["-m", "alembic"]:
                assert call["cwd"] == str(deploy_harness.app_dir)
                subcmd = args[4]
                milestones.append(f"alembic_{subcmd}")
            elif args == [str(deploy_harness.app_dir / "sync.py")]:
                milestones.append("sync")
        elif call["tool"] == "systemctl" and args[:1] == ["restart"]:
            milestones.append("systemctl_restart")

    assert milestones == [
        "pip_install",
        "alembic_upgrade",
        "sync",
        "systemctl_restart",
    ]


def test_deploy_emits_migration_status_summary_and_json_metadata(deploy_harness: DeployHarness) -> None:
    deploy_harness.env["DEPLOY_OUTPUT_JSON"] = "1"
    deploy_harness.env["STUB_ALEMBIC_REPORT_JSON"] = json.dumps(
        {
            "status": "applied",
            "before_heads": ["0010_user_availability_paused"],
            "applied_revisions": ["0011_party_channel_id"],
            "after_heads": ["0011_party_channel_id"],
        }
    )

    applied_result = deploy_harness.run()
    assert applied_result.returncode == 0, applied_result.stderr
    assert (
        "Database migration succeeded: 1 migration applied (0010_user_availability_paused -> 0011_party_channel_id)."
    ) in applied_result.stdout
    assert "Database migrations are up to date." not in applied_result.stdout
    applied_marker = next(
        line for line in applied_result.stdout.splitlines() if line.startswith("DEPLOY_MIGRATION_JSON=")
    )
    assert json.loads(applied_marker.removeprefix("DEPLOY_MIGRATION_JSON=")) == {
        "status": "applied",
        "before_heads": ["0010_user_availability_paused"],
        "applied_revisions": ["0011_party_channel_id"],
        "after_heads": ["0011_party_channel_id"],
    }

    deploy_harness.env["STUB_ALEMBIC_REPORT_JSON"] = json.dumps(
        {
            "status": "up_to_date",
            "before_heads": ["0011_party_channel_id"],
            "applied_revisions": [],
            "after_heads": ["0011_party_channel_id"],
        }
    )
    up_to_date_result = deploy_harness.run()
    assert up_to_date_result.returncode == 0, up_to_date_result.stderr
    assert "Database migrations are up to date. Current revision: 0011_party_channel_id." in up_to_date_result.stdout
    up_to_date_marker = next(
        line for line in up_to_date_result.stdout.splitlines() if line.startswith("DEPLOY_MIGRATION_JSON=")
    )
    assert json.loads(up_to_date_marker.removeprefix("DEPLOY_MIGRATION_JSON=")) == {
        "status": "up_to_date",
        "before_heads": ["0011_party_channel_id"],
        "applied_revisions": [],
        "after_heads": ["0011_party_channel_id"],
    }

    # Missing or invalid report falls back cleanly without breaking the deploy.
    deploy_harness.env["STUB_ALEMBIC_REPORT_JSON"] = "{bad-json"
    fallback_result = deploy_harness.run()
    assert fallback_result.returncode == 0
    assert "Warning: Could not parse migration report" in fallback_result.stderr
    assert "Database migrations are up to date." in fallback_result.stdout
    fallback_marker = next(
        line for line in fallback_result.stdout.splitlines() if line.startswith("DEPLOY_MIGRATION_JSON=")
    )
    assert json.loads(fallback_marker.removeprefix("DEPLOY_MIGRATION_JSON=")) == {
        "status": "succeeded",
        "before_heads": [],
        "applied_revisions": [],
        "after_heads": [],
    }

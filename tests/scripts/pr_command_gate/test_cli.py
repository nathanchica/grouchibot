from pathlib import Path
from typing import Any

import pytest

from scripts.pr_command_gate.cli import main
from scripts.pr_command_gate.models import CI_STATUS_CONTEXT
from tests.scripts.pr_command_gate.helpers import sample_ctx


def test_evaluate_gate_accepts_merged_pr_and_writes_github_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    output_file = tmp_path / "github_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_file))
    monkeypatch.setenv("GITHUB_REPOSITORY", "nathanchica/grouchibot")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_test_token")
    monkeypatch.setenv("PR_NUMBER", "77")
    monkeypatch.setenv("COMMENT_ID", "555")
    monkeypatch.setenv("COMMENT_BODY", "!deploy --sync")
    monkeypatch.setenv("COMMENT_AUTHOR", "owner")
    monkeypatch.setenv("COMMENT_AUTHOR_TYPE", "User")

    head_sha = "1111222233334444555566667777888899990000"
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        if "/permission" in url:
            return {"permission": "admin"}
        if "/pulls/77" in url:
            return {
                "merged": True,
                "merged_at": "2026-12-18T00:00:00Z",
                "base": {"ref": "main"},
                "head": {"sha": head_sha},
            }
        if f"/commits/{head_sha}/status" in url:
            return {"statuses": [{"context": CI_STATUS_CONTEXT, "state": "success"}]}
        return {"id": 1}

    monkeypatch.setattr("scripts.pr_command_gate.cli.github_api_json", fake_request)
    assert main(["gate", "--command", "deploy"]) == 0

    assert calls[-1] == (
        "POST",
        "https://api.github.com/repos/nathanchica/grouchibot/issues/comments/555/reactions",
        {"content": "+1"},
    )
    outputs = dict(line.split("=", 1) for line in output_file.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert outputs == {
        "should_run": "true",
        "sync_commands": "global",
        "merge_on_green": "false",
        "pr_number": "77",
        "target_ref": "",
        "target_sha": "",
    }


def test_evaluate_gate_run_tests_accepts_open_pr_and_writes_github_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    output_file = tmp_path / "github_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_file))
    monkeypatch.setenv("GITHUB_REPOSITORY", "nathanchica/grouchibot")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_test_token")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_RUN_ID", "987654321")
    monkeypatch.setenv("PR_NUMBER", "88")
    monkeypatch.setenv("COMMENT_ID", "666")
    monkeypatch.setenv("COMMENT_BODY", "!run-tests --merge-on-green")
    monkeypatch.setenv("COMMENT_AUTHOR", "owner")
    monkeypatch.setenv("COMMENT_AUTHOR_TYPE", "User")

    head_sha_upper = "ABCDEF0123456789ABCDEF0123456789ABCDEF01"
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        if "/permission" in url:
            return {"permission": "admin"}
        if "/pulls/88/files" in url:
            return [{"filename": "cogs/party.py"}]
        if "/pulls/88" in url:
            return {
                "state": "open",
                "merged": False,
                "merged_at": None,
                "base": {"ref": "feature-base"},
                "head": {"sha": head_sha_upper},
            }
        if f"/commits/{head_sha_upper.lower()}/status" in url:
            return {"statuses": []}
        return {"id": 1}

    monkeypatch.setattr("scripts.pr_command_gate.cli.github_api_json", fake_request)
    assert main(["gate", "--command", "run-tests"]) == 0

    assert calls[-2] == (
        "POST",
        f"https://api.github.com/repos/nathanchica/grouchibot/statuses/{head_sha_upper.lower()}",
        {
            "state": "pending",
            "context": CI_STATUS_CONTEXT,
            "description": "Running Ruff, Pyright, and pytest.",
            "target_url": "https://github.com/nathanchica/grouchibot/actions/runs/987654321",
        },
    )
    assert calls[-1] == (
        "POST",
        "https://api.github.com/repos/nathanchica/grouchibot/issues/comments/666/reactions",
        {"content": "+1"},
    )
    outputs = dict(line.split("=", 1) for line in output_file.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert outputs == {
        "should_run": "true",
        "sync_commands": "none",
        "merge_on_green": "true",
        "pr_number": "88",
        "target_ref": "refs/pull/88/head",
        "target_sha": head_sha_upper.lower(),
    }


def test_cli_notify_tests_failure(monkeypatch: pytest.MonkeyPatch):
    ctx = sample_ctx()
    target_sha = "1234567890abcdef1234567890abcdef12345678"
    cli_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_cli_request(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        cli_calls.append((method, url, payload))
        if method == "GET" and f"/commits/{target_sha}/status" in url:
            return {"statuses": []}
        return {"id": 1}

    monkeypatch.setenv("GITHUB_REPOSITORY", ctx.repo)
    monkeypatch.setenv("GITHUB_TOKEN", ctx.token)
    monkeypatch.setenv("GITHUB_SHA", ctx.sha)
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    monkeypatch.setenv("PR_NUMBER", "88")
    monkeypatch.setenv("CI_RESULT", "failure")
    monkeypatch.setenv("TARGET_SHA", target_sha)
    monkeypatch.setattr("scripts.pr_command_gate.cli.github_api_json", fake_cli_request)
    assert main(["notify-tests"]) == 0
    assert len(cli_calls) == 2
    assert cli_calls[0][1].endswith(f"/statuses/{target_sha}")
    assert cli_calls[1][2] is not None
    assert "### ❌ CI Checks Failed" in cli_calls[1][2]["body"]
    assert target_sha in cli_calls[1][2]["body"]


def test_cli_notify_tests_merge_on_green(monkeypatch: pytest.MonkeyPatch):
    ctx = sample_ctx()
    target_sha = "1234567890abcdef1234567890abcdef12345678"
    merge_sha = "2222222222222222222222222222222222222222"
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_merge_success(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        if f"/commits/{target_sha}/status" in url:
            return {
                "statuses": [
                    {
                        "context": CI_STATUS_CONTEXT,
                        "state": "pending",
                        "target_url": f"{ctx.server_url}/{ctx.repo}/actions/runs/{ctx.run_id}",
                    }
                ]
            }
        if url.endswith("/pulls/88"):
            return {"state": "open", "merged": False, "draft": False, "head": {"sha": target_sha}}
        if url.endswith("/pulls/88/merge"):
            return {"merged": True, "sha": merge_sha}
        return {"id": 1}

    monkeypatch.setenv("GITHUB_REPOSITORY", ctx.repo)
    monkeypatch.setenv("GITHUB_TOKEN", ctx.token)
    monkeypatch.setenv("GITHUB_SHA", ctx.sha)
    monkeypatch.setenv("GITHUB_RUN_ID", ctx.run_id)
    monkeypatch.setenv("PR_NUMBER", "88")
    monkeypatch.setenv("CI_RESULT", "success")
    monkeypatch.setenv("TARGET_SHA", target_sha)
    monkeypatch.setenv("MERGE_ON_GREEN", "true")
    monkeypatch.setattr("scripts.pr_command_gate.cli.github_api_json", fake_merge_success)
    assert main(["notify-tests"]) == 0
    assert calls[4] == (
        "PUT",
        "https://api.github.com/repos/nathanchica/grouchibot/pulls/88/merge",
        {"sha": target_sha, "merge_method": "merge"},
    )
    assert calls[5][2] is not None
    assert f"Merged as `{merge_sha[:7]}`." in calls[5][2]["body"]


def test_cli_notify_deploy_failure_and_notify_docs(monkeypatch: pytest.MonkeyPatch):
    ctx = sample_ctx()
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        return {"id": 1}

    monkeypatch.setenv("GITHUB_REPOSITORY", ctx.repo)
    monkeypatch.setenv("GITHUB_TOKEN", ctx.token)
    monkeypatch.setenv("GITHUB_SHA", ctx.sha)
    monkeypatch.setenv("GITHUB_RUN_ID", ctx.run_id)
    monkeypatch.setenv("PR_NUMBER", "42")
    monkeypatch.setenv("CI_RESULT", "success")
    monkeypatch.setenv("DEPLOY_RESULT", "failure")
    monkeypatch.setattr("scripts.pr_command_gate.cli.github_api_json", fake_request)

    assert main(["notify-deploy-failure"]) == 0
    assert len(calls) == 1
    assert calls[0][1].endswith("/issues/42/comments")
    assert calls[0][2] is not None
    assert "### ❌ Production Deploy Failed" in calls[0][2]["body"]

    calls.clear()
    monkeypatch.setenv("DOCS_RESULT", "success")
    monkeypatch.setenv("DOCS_CONFIGURED", "true")
    monkeypatch.setenv("DOCS_BASE_URL", "https://grouchibot-docs.pages.dev")
    assert main(["notify-docs"]) == 0
    assert len(calls) == 1
    assert calls[0][1].endswith("/issues/42/comments")
    assert calls[0][2] is not None
    assert "### ✅ Public Docs Published" in calls[0][2]["body"]


def test_cli_returns_error_on_missing_required_env(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("PR_NUMBER", raising=False)

    assert main(["notify-docs"]) == 1
    assert "Missing required environment variable" in capsys.readouterr().err

    monkeypatch.setenv("GITHUB_REPOSITORY", "nathanchica/grouchibot")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_test_token")
    assert main(["notify-docs"]) == 1
    assert "PR_NUMBER" in capsys.readouterr().err

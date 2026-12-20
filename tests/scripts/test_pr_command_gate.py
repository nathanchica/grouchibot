from pathlib import Path
from typing import Any

import pytest

from scripts.pr_command_gate import (
    GitHubApiError,
    GitHubContext,
    build_deploy_failure_body,
    build_docs_notification_body,
    build_tests_notification_body,
    check_collaborator_permission,
    evaluate_gate,
    main,
    notify_deploy_failure,
    notify_docs_result,
    notify_tests_result,
    parse_pr_command,
)


def _sample_ctx() -> GitHubContext:
    return GitHubContext(
        repo="nathanchica/grouchibot",
        token="ghs_test_token",
        api_url="https://api.github.com",
        server_url="https://github.com",
        sha="92afe8a111111111111111111111111111111111",
        run_id="987654321",
        run_number="42",
        run_attempt="1",
    )


@pytest.mark.parametrize(
    ("body", "expected_status", "expected_sync"),
    [
        ("!deploy", "valid", "none"),
        ("  !DEPLOY  ", "valid", "none"),
        ("!deploy none", "valid", "none"),
        ("!deploy guild", "valid", "guild"),
        ("!deploy GLOBAL", "valid", "global"),
        ("!deploy --sync guild", "valid", "guild"),
        ("!deploy --sync global", "valid", "global"),
        ("!deploy --sync none", "valid", "none"),
        ("!deploy extra", "invalid_args", "none"),
        ("!deploy --sync invalid", "invalid_args", "none"),
        ("!deploy --sync", "invalid_args", "none"),
        ("!deploying soon", "ignore", "none"),
        ("!deploy\nsecond line", "ignore", "none"),
        ("please !deploy", "ignore", "none"),
        ("", "ignore", "none"),
    ],
)
def test_parse_pr_command_deploy(body: str, expected_status: str, expected_sync: str):
    parsed = parse_pr_command(body, "deploy")
    assert parsed.status == expected_status
    assert parsed.sync_commands == expected_sync
    if expected_status == "invalid_args":
        assert "Usage:" in parsed.message
        assert "—" not in parsed.message


@pytest.mark.parametrize(
    ("body", "expected_status"),
    [
        ("!publish-docs", "valid"),
        ("  !PUBLISH-DOCS  ", "valid"),
        ("!publish-docs now", "invalid_args"),
        ("!publish-docs-preview", "ignore"),
        ("!publish-docs\nmore text", "ignore"),
        ("run !publish-docs", "ignore"),
        ("", "ignore"),
    ],
)
def test_parse_pr_command_publish_docs(body: str, expected_status: str):
    parsed = parse_pr_command(body, "publish-docs")
    assert parsed.status == expected_status
    if expected_status == "invalid_args":
        assert "Usage:" in parsed.message
        assert "—" not in parsed.message


@pytest.mark.parametrize(
    ("body", "expected_status"),
    [
        ("!run-tests", "valid"),
        ("  !RUN-TESTS  ", "valid"),
        ("!run-tests extra", "invalid_args"),
        ("!run-tests-all", "ignore"),
        ("!run-tests\nmore text", "ignore"),
        ("please !run-tests", "ignore"),
        ("", "ignore"),
    ],
)
def test_parse_pr_command_run_tests(body: str, expected_status: str):
    parsed = parse_pr_command(body, "run-tests")
    assert parsed.status == expected_status
    if expected_status == "invalid_args":
        assert "Usage:" in parsed.message
        assert "—" not in parsed.message


def test_parse_pr_command_rejects_unknown_command():
    with pytest.raises(ValueError, match="Unsupported command"):
        parse_pr_command("!other", "other")


@pytest.mark.parametrize(
    ("permission", "expected"),
    [
        ("admin", True),
        ("maintain", True),
        ("write", True),
        ("triage", False),
        ("read", False),
        ("none", False),
    ],
)
def test_check_collaborator_permission_levels(permission: str, expected: bool):
    ctx = _sample_ctx()

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        assert method == "GET"
        assert url.endswith("/collaborators/alice%20dev/permission")
        return {"permission": permission}

    assert check_collaborator_permission(ctx=ctx, username="alice dev", request_fn=fake_request) is expected


def test_check_collaborator_permission_returns_false_on_403_and_404():
    ctx = _sample_ctx()
    for code in (403, 404):

        def fake_request(
            *, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None, _code: int = code
        ) -> Any:
            raise GitHubApiError(message="denied", status_code=_code)

        assert check_collaborator_permission(ctx=ctx, username="outsider", request_fn=fake_request) is False


def test_evaluate_gate_ignores_bot_and_non_command():
    ctx = _sample_ctx()

    def fail_if_called(**kwargs: Any) -> Any:
        raise AssertionError(f"Unexpected API call: {kwargs}")

    bot_result = evaluate_gate(
        ctx=ctx,
        expected_command="deploy",
        comment_body="!deploy",
        comment_id=101,
        comment_author="github-actions[bot]",
        comment_author_type="Bot",
        pr_number=42,
        request_fn=fail_if_called,
    )
    assert bot_result.should_run is False
    assert bot_result.reason == "bot_author"

    ignored_result = evaluate_gate(
        ctx=ctx,
        expected_command="deploy",
        comment_body="!deploying tomorrow",
        comment_id=102,
        comment_author="alice",
        comment_author_type="User",
        pr_number=42,
        request_fn=fail_if_called,
    )
    assert ignored_result.should_run is False
    assert ignored_result.reason == "ignored"


def test_evaluate_gate_unauthorized_user_is_silent(capsys: pytest.CaptureFixture[str]):
    ctx = _sample_ctx()
    calls: list[tuple[str, str]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url))
        return {"permission": "read"}

    result = evaluate_gate(
        ctx=ctx,
        expected_command="deploy",
        comment_body="!deploy",
        comment_id=103,
        comment_author="contributor",
        comment_author_type="User",
        pr_number=42,
        request_fn=fake_request,
    )
    assert result.should_run is False
    assert result.reason == "unauthorized"
    assert len(calls) == 1
    assert calls[0][0] == "GET"
    assert "unauthorized user 'contributor'" in capsys.readouterr().out


def test_evaluate_gate_invalid_args_reacts_and_comments():
    ctx = _sample_ctx()
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        if "/permission" in url:
            return {"permission": "write"}
        return {"id": 1}

    result = evaluate_gate(
        ctx=ctx,
        expected_command="deploy",
        comment_body="!deploy bogus",
        comment_id=104,
        comment_author="maintainer",
        comment_author_type="User",
        pr_number=42,
        request_fn=fake_request,
    )
    assert result.should_run is False
    assert result.reason == "invalid_args"
    assert calls[1] == (
        "POST",
        "https://api.github.com/repos/nathanchica/grouchibot/issues/comments/104/reactions",
        {"content": "confused"},
    )
    assert calls[2][0] == "POST"
    assert calls[2][1].endswith("/issues/42/comments")
    assert calls[2][2] is not None
    assert "Usage:" in calls[2][2]["body"]


def test_evaluate_gate_unmerged_pr_and_wrong_base_branch():
    ctx = _sample_ctx()

    for pr_payload, expected_snippet in (
        ({"merged": False, "merged_at": None, "base": {"ref": "main"}}, "must be merged into `main`"),
        (
            {"merged": True, "merged_at": "2026-12-18T00:00:00Z", "base": {"ref": "develop"}},
            "merged into `develop`, not `main`",
        ),
    ):
        calls: list[tuple[str, str, dict[str, Any] | None]] = []

        def fake_request(
            *,
            url: str,
            token: str,
            method: str = "GET",
            payload: dict[str, Any] | None = None,
            _pr: dict[str, Any] = pr_payload,
            _calls: list[tuple[str, str, dict[str, Any] | None]] = calls,
        ) -> Any:
            _calls.append((method, url, payload))
            if "/permission" in url:
                return {"permission": "admin"}
            if "/pulls/42" in url:
                return _pr
            return {"id": 1}

        result = evaluate_gate(
            ctx=ctx,
            expected_command="deploy",
            comment_body="!deploy",
            comment_id=105,
            comment_author="owner",
            comment_author_type="User",
            pr_number=42,
            request_fn=fake_request,
        )
        assert result.should_run is False
        assert result.reason == "pr_not_merged"
        assert calls[2][2] == {"content": "confused"}
        assert calls[3][2] is not None
        assert expected_snippet in calls[3][2]["body"]


def test_evaluate_gate_accepts_merged_pr_and_writes_github_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    output_file = tmp_path / "github_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_file))
    monkeypatch.setenv("GITHUB_REPOSITORY", "nathanchica/grouchibot")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_test_token")
    monkeypatch.setenv("PR_NUMBER", "77")
    monkeypatch.setenv("COMMENT_ID", "555")
    monkeypatch.setenv("COMMENT_BODY", "!deploy guild")
    monkeypatch.setenv("COMMENT_AUTHOR", "owner")
    monkeypatch.setenv("COMMENT_AUTHOR_TYPE", "User")

    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        if "/permission" in url:
            return {"permission": "admin"}
        if "/pulls/77" in url:
            return {"merged": True, "merged_at": "2026-12-18T00:00:00Z", "base": {"ref": "main"}}
        return {"id": 1}

    monkeypatch.setattr("scripts.pr_command_gate.github_api_json", fake_request)
    assert main(["gate", "--command", "deploy"]) == 0

    assert calls[-1] == (
        "POST",
        "https://api.github.com/repos/nathanchica/grouchibot/issues/comments/555/reactions",
        {"content": "eyes"},
    )
    outputs = dict(line.split("=", 1) for line in output_file.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert outputs == {
        "should_run": "true",
        "sync_commands": "guild",
        "pr_number": "77",
        "comment_id": "555",
        "target_ref": "",
        "target_sha": "",
    }


def test_notify_deploy_failure_posts_comment_and_reaction():
    ctx = _sample_ctx()
    body = build_deploy_failure_body(ctx=ctx, ci_result="success", deploy_result="failure")
    assert "### ❌ Production Deploy Failed" in body
    assert "- **CI Job:** `success`" in body
    assert "- **Deploy Job:** `failure`" in body
    assert (
        "[`92afe8a`](https://github.com/nathanchica/grouchibot/commit/92afe8a111111111111111111111111111111111)" in body
    )
    assert "[Run #42](https://github.com/nathanchica/grouchibot/actions/runs/987654321)" in body
    assert "—" not in body

    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        return {"id": 1}

    notify_deploy_failure(
        ctx=ctx,
        pr_number=42,
        comment_id=900,
        ci_result="failure",
        deploy_result="skipped",
        request_fn=fake_request,
    )
    assert calls[0][1].endswith("/issues/42/comments")
    assert calls[1] == (
        "POST",
        "https://api.github.com/repos/nathanchica/grouchibot/issues/comments/900/reactions",
        {"content": "-1"},
    )


def test_notify_docs_result_variants():
    ctx = _sample_ctx()

    success_body, success_reaction = build_docs_notification_body(
        ctx=ctx,
        docs_result="success",
        docs_configured=True,
        docs_base_url="https://grouchibot-docs.pages.dev",
    )
    assert "### ✅ Public Docs Published" in success_body
    assert "https://grouchibot-docs.pages.dev" in success_body
    assert success_reaction == "rocket"
    assert "—" not in success_body

    skipped_body, skipped_reaction = build_docs_notification_body(
        ctx=ctx,
        docs_result="success",
        docs_configured=False,
        docs_base_url="",
    )
    assert "### \u2139\ufe0f Public Docs Publish Skipped" in skipped_body
    assert skipped_reaction is None
    assert "—" not in skipped_body

    failed_body, failed_reaction = build_docs_notification_body(
        ctx=ctx,
        docs_result="failure",
        docs_configured=True,
        docs_base_url="https://grouchibot-docs.pages.dev",
    )
    assert "### ❌ Public Docs Publish Failed" in failed_body
    assert failed_reaction == "-1"
    assert "—" not in failed_body

    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        return {"id": 1}

    notify_docs_result(
        ctx=ctx,
        pr_number=42,
        comment_id=901,
        docs_result="success",
        docs_configured=True,
        docs_base_url="https://grouchibot-docs.pages.dev",
        request_fn=fake_request,
    )
    assert calls[0][1].endswith("/issues/42/comments")
    assert calls[1][2] == {"content": "rocket"}

    calls.clear()
    notify_docs_result(
        ctx=ctx,
        pr_number=42,
        comment_id=902,
        docs_result="success",
        docs_configured=False,
        docs_base_url="",
        request_fn=fake_request,
    )
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("pr_payload", "expected_snippet"),
    [
        (
            {"state": "closed", "merged": False, "merged_at": None, "head": {"sha": "a" * 40}},
            "This PR is closed.",
        ),
        (
            {
                "state": "closed",
                "merged": True,
                "merged_at": "2026-12-18T00:00:00Z",
                "head": {"sha": "a" * 40},
            },
            "This PR has already been merged.",
        ),
    ],
)
def test_evaluate_gate_run_tests_rejects_closed_and_merged_pr(
    pr_payload: dict[str, Any],
    expected_snippet: str,
):
    ctx = _sample_ctx()
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        if "/permission" in url:
            return {"permission": "write"}
        if "/pulls/42" in url:
            return pr_payload
        return {"id": 1}

    result = evaluate_gate(
        ctx=ctx,
        expected_command="run-tests",
        comment_body="!run-tests",
        comment_id=201,
        comment_author="maintainer",
        comment_author_type="User",
        pr_number=42,
        request_fn=fake_request,
    )
    assert result.should_run is False
    assert result.reason == "pr_not_open"
    assert calls[2] == (
        "POST",
        "https://api.github.com/repos/nathanchica/grouchibot/issues/comments/201/reactions",
        {"content": "confused"},
    )
    assert calls[3][2] is not None
    assert expected_snippet in calls[3][2]["body"]
    assert "—" not in calls[3][2]["body"]


@pytest.mark.parametrize("head_sha", ["", "not-a-sha", "abc123"])
def test_evaluate_gate_run_tests_rejects_invalid_head_sha(head_sha: str):
    ctx = _sample_ctx()

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        if "/permission" in url:
            return {"permission": "admin"}
        if "/pulls/42" in url:
            return {"state": "open", "merged": False, "merged_at": None, "head": {"sha": head_sha}}
        return {"id": 1}

    with pytest.raises(GitHubApiError, match="head commit SHA"):
        evaluate_gate(
            ctx=ctx,
            expected_command="run-tests",
            comment_body="!run-tests",
            comment_id=202,
            comment_author="owner",
            comment_author_type="User",
            pr_number=42,
            request_fn=fake_request,
        )


def test_evaluate_gate_run_tests_accepts_open_pr_and_writes_github_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    output_file = tmp_path / "github_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_file))
    monkeypatch.setenv("GITHUB_REPOSITORY", "nathanchica/grouchibot")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_test_token")
    monkeypatch.setenv("PR_NUMBER", "88")
    monkeypatch.setenv("COMMENT_ID", "666")
    monkeypatch.setenv("COMMENT_BODY", "!run-tests")
    monkeypatch.setenv("COMMENT_AUTHOR", "owner")
    monkeypatch.setenv("COMMENT_AUTHOR_TYPE", "User")

    head_sha_upper = "ABCDEF0123456789ABCDEF0123456789ABCDEF01"
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        if "/permission" in url:
            return {"permission": "admin"}
        if "/pulls/88" in url:
            return {
                "state": "open",
                "merged": False,
                "merged_at": None,
                "base": {"ref": "feature-base"},
                "head": {"sha": head_sha_upper},
            }
        return {"id": 1}

    monkeypatch.setattr("scripts.pr_command_gate.github_api_json", fake_request)
    assert main(["gate", "--command", "run-tests"]) == 0

    assert calls[-1] == (
        "POST",
        "https://api.github.com/repos/nathanchica/grouchibot/issues/comments/666/reactions",
        {"content": "eyes"},
    )
    outputs = dict(line.split("=", 1) for line in output_file.read_text(encoding="utf-8").splitlines() if "=" in line)
    assert outputs == {
        "should_run": "true",
        "sync_commands": "none",
        "pr_number": "88",
        "comment_id": "666",
        "target_ref": "refs/pull/88/head",
        "target_sha": head_sha_upper.lower(),
    }


def test_notify_tests_result_variants(monkeypatch: pytest.MonkeyPatch):
    ctx = _sample_ctx()
    target_sha = "1234567890abcdef1234567890abcdef12345678"

    success_body, success_reaction = build_tests_notification_body(
        ctx=ctx,
        ci_result="success",
        target_sha=target_sha,
    )
    assert "### ✅ CI Checks Passed" in success_body
    assert f"[`1234567`](https://github.com/nathanchica/grouchibot/commit/{target_sha})" in success_body
    assert ctx.sha not in success_body
    assert success_reaction == "+1"
    assert "—" not in success_body

    failure_body, failure_reaction = build_tests_notification_body(
        ctx=ctx,
        ci_result="failure",
        target_sha=target_sha,
    )
    assert "### ❌ CI Checks Failed" in failure_body
    assert f"[`1234567`](https://github.com/nathanchica/grouchibot/commit/{target_sha})" in failure_body
    assert "- **CI Job:** `failure`" in failure_body
    assert failure_reaction == "-1"
    assert "—" not in failure_body

    fallback_body, _ = build_tests_notification_body(ctx=ctx, ci_result="success", target_sha="")
    assert f"[`92afe8a`](https://github.com/nathanchica/grouchibot/commit/{ctx.sha})" in fallback_body

    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        return {"id": 1}

    notify_tests_result(
        ctx=ctx,
        pr_number=88,
        comment_id=903,
        ci_result="success",
        target_sha=target_sha,
        request_fn=fake_request,
    )
    assert calls[0][1].endswith("/issues/88/comments")
    assert calls[1] == (
        "POST",
        "https://api.github.com/repos/nathanchica/grouchibot/issues/comments/903/reactions",
        {"content": "+1"},
    )

    calls.clear()
    monkeypatch.setenv("GITHUB_REPOSITORY", ctx.repo)
    monkeypatch.setenv("GITHUB_TOKEN", ctx.token)
    monkeypatch.setenv("GITHUB_SHA", ctx.sha)
    monkeypatch.setenv("PR_NUMBER", "88")
    monkeypatch.setenv("COMMENT_ID", "904")
    monkeypatch.setenv("CI_RESULT", "failure")
    monkeypatch.setenv("TARGET_SHA", target_sha)
    monkeypatch.setattr("scripts.pr_command_gate.github_api_json", fake_request)
    assert main(["notify-tests"]) == 0
    assert calls[0][2] is not None
    assert "### ❌ CI Checks Failed" in calls[0][2]["body"]
    assert target_sha in calls[0][2]["body"]
    assert calls[1][2] == {"content": "-1"}

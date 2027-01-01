from pathlib import Path
from typing import Any

import pytest

from scripts.pr_command_gate import (
    CI_STATUS_CONTEXT,
    DOCS_ONLY_STATUS_DESCRIPTION,
    CommitStatusSnapshot,
    GitHubApiError,
    GitHubContext,
    MergeOutcome,
    add_comment_reaction,
    attempt_merge_pull_request,
    build_deploy_failure_body,
    build_docs_notification_body,
    build_docs_only_tests_body,
    build_tests_notification_body,
    check_collaborator_permission,
    evaluate_gate,
    fetch_commit_status,
    fetch_workflow_run_status,
    is_docs_only_path,
    is_docs_only_pr,
    main,
    notify_deploy_failure,
    notify_docs_result,
    notify_tests_result,
    parse_pr_command,
    set_commit_status,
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
    ("body", "expected_status", "expected_sync"),
    [
        ("!deploy", "valid", "none"),
        ("  !DEPLOY  ", "valid", "none"),
        ("!deploy --sync", "valid", "global"),
        ("  !DEPLOY --SYNC  ", "valid", "global"),
        ("!deploy none", "invalid_args", "none"),
        ("!deploy guild", "invalid_args", "none"),
        ("!deploy global", "invalid_args", "none"),
        ("!deploy --sync global", "invalid_args", "none"),
        ("!deploy --sync guild", "invalid_args", "none"),
        ("!deploy --sync none", "invalid_args", "none"),
        ("!deploy extra", "invalid_args", "none"),
        ("!deploy --sync invalid", "invalid_args", "none"),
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
    ("body", "expected_status", "expected_merge"),
    [
        ("!run-tests", "valid", False),
        ("  !RUN-TESTS  ", "valid", False),
        ("!run-tests --merge-on-green", "valid", True),
        ("  !RUN-TESTS --MERGE-ON-GREEN  ", "valid", True),
        ("!run-tests extra", "invalid_args", False),
        ("!run-tests --merge-on-green extra", "invalid_args", False),
        ("!run-tests --squash", "invalid_args", False),
        ("!run-tests-all", "ignore", False),
        ("!run-tests\nmore text", "ignore", False),
        ("please !run-tests", "ignore", False),
        ("", "ignore", False),
    ],
)
def test_parse_pr_command_run_tests(body: str, expected_status: str, expected_merge: bool):
    parsed = parse_pr_command(body, "run-tests")
    assert parsed.status == expected_status
    assert parsed.merge_on_green is expected_merge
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

    monkeypatch.setattr("scripts.pr_command_gate.github_api_json", fake_request)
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


@pytest.mark.parametrize(
    ("statuses_payload", "expected_snippet", "expected_extra"),
    [
        ([], "was not found", "workflow_dispatch"),
        (
            [{"context": "other/check", "state": "success"}],
            "was not found",
            "workflow_dispatch",
        ),
        (
            [
                {
                    "context": CI_STATUS_CONTEXT,
                    "state": "pending",
                    "target_url": "https://github.com/nathanchica/grouchibot/actions/runs/500",
                }
            ],
            "is still `pending`",
            "workflow_dispatch",
        ),
        (
            [
                {
                    "context": CI_STATUS_CONTEXT,
                    "state": "failure",
                    "target_url": "https://github.com/nathanchica/grouchibot/actions/runs/501",
                }
            ],
            "is `failure`",
            "workflow_dispatch",
        ),
        (
            [
                {
                    "context": CI_STATUS_CONTEXT,
                    "state": "error",
                    "target_url": "https://github.com/nathanchica/grouchibot/actions/runs/502",
                }
            ],
            "is `error`",
            "workflow_dispatch",
        ),
        (
            [
                {
                    "context": CI_STATUS_CONTEXT,
                    "state": "",
                }
            ],
            "is `unknown`",
            "workflow_dispatch",
        ),
    ],
)
def test_evaluate_gate_deploy_rejects_missing_or_non_passing_ci_status(
    statuses_payload: list[dict[str, Any]],
    expected_snippet: str,
    expected_extra: str,
):
    ctx = _sample_ctx()
    head_sha = "abcdef0123456789abcdef0123456789abcdef01"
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
            return {"statuses": statuses_payload}
        return {"id": 1}

    result = evaluate_gate(
        ctx=ctx,
        expected_command="deploy",
        comment_body="!deploy",
        comment_id=556,
        comment_author="owner",
        comment_author_type="User",
        pr_number=77,
        request_fn=fake_request,
    )
    assert result.should_run is False
    assert result.reason == "ci_not_passed"
    assert calls[-2] == (
        "POST",
        "https://api.github.com/repos/nathanchica/grouchibot/issues/comments/556/reactions",
        {"content": "confused"},
    )
    assert calls[-1][2] is not None
    body = calls[-1][2]["body"]
    assert "### Cannot run `!deploy` yet" in body
    assert expected_snippet in body
    assert expected_extra in body
    assert "—" not in body
    if statuses_payload and statuses_payload[0].get("target_url"):
        assert statuses_payload[0]["target_url"] in body


def test_evaluate_gate_deploy_rejects_invalid_head_sha():
    ctx = _sample_ctx()

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        if "/permission" in url:
            return {"permission": "admin"}
        if "/pulls/77" in url:
            return {
                "merged": True,
                "merged_at": "2026-12-18T00:00:00Z",
                "base": {"ref": "main"},
                "head": {"sha": "bad-sha"},
            }
        return {"id": 1}

    with pytest.raises(GitHubApiError, match="missing valid head commit SHA"):
        evaluate_gate(
            ctx=ctx,
            expected_command="deploy",
            comment_body="!deploy",
            comment_id=557,
            comment_author="owner",
            comment_author_type="User",
            pr_number=77,
            request_fn=fake_request,
        )


def test_evaluate_gate_publish_docs_skips_ci_status_check():
    ctx = _sample_ctx()
    calls: list[tuple[str, str]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url))
        if "/permission" in url:
            return {"permission": "admin"}
        if "/pulls/77" in url:
            return {"merged": True, "merged_at": "2026-12-18T00:00:00Z", "base": {"ref": "main"}}
        return {"id": 1}

    result = evaluate_gate(
        ctx=ctx,
        expected_command="publish-docs",
        comment_body="!publish-docs",
        comment_id=558,
        comment_author="owner",
        comment_author_type="User",
        pr_number=77,
        request_fn=fake_request,
    )
    assert result.should_run is True
    assert all("/status" not in url for _, url in calls)


def test_add_comment_reaction_failure_is_best_effort(capsys: pytest.CaptureFixture[str]):
    ctx = _sample_ctx()

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        raise GitHubApiError(message="reaction forbidden", status_code=403)

    add_comment_reaction(ctx=ctx, comment_id=777, content="+1", request_fn=fake_request)
    assert "Failed to add '+1' reaction to comment 777" in capsys.readouterr().err


def test_notify_deploy_failure_posts_comment_only():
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
        ci_result="failure",
        deploy_result="skipped",
        request_fn=fake_request,
    )
    assert len(calls) == 1
    assert calls[0][1].endswith("/issues/42/comments")


def test_notify_docs_result_variants():
    ctx = _sample_ctx()

    success_body = build_docs_notification_body(
        ctx=ctx,
        docs_result="success",
        docs_configured=True,
        docs_base_url="https://grouchibot-docs.pages.dev",
    )
    assert "### ✅ Public Docs Published" in success_body
    assert "https://grouchibot-docs.pages.dev" in success_body
    assert "—" not in success_body

    skipped_body = build_docs_notification_body(
        ctx=ctx,
        docs_result="success",
        docs_configured=False,
        docs_base_url="",
    )
    assert "### \u2139\ufe0f Public Docs Publish Skipped" in skipped_body
    assert "—" not in skipped_body

    failed_body = build_docs_notification_body(
        ctx=ctx,
        docs_result="failure",
        docs_configured=True,
        docs_base_url="https://grouchibot-docs.pages.dev",
    )
    assert "### ❌ Public Docs Publish Failed" in failed_body
    assert "—" not in failed_body

    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        return {"id": 1}

    notify_docs_result(
        ctx=ctx,
        pr_number=42,
        docs_result="success",
        docs_configured=True,
        docs_base_url="https://grouchibot-docs.pages.dev",
        request_fn=fake_request,
    )
    assert len(calls) == 1
    assert calls[0][1].endswith("/issues/42/comments")

    calls.clear()
    notify_docs_result(
        ctx=ctx,
        pr_number=42,
        docs_result="success",
        docs_configured=False,
        docs_base_url="",
        request_fn=fake_request,
    )
    assert len(calls) == 1
    assert calls[0][1].endswith("/issues/42/comments")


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
    if pr_payload["merged"]:
        assert "ci/run-tests" in calls[3][2]["body"]
        assert "manually from GitHub Actions" in calls[3][2]["body"]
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

    monkeypatch.setattr("scripts.pr_command_gate.github_api_json", fake_request)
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


def test_evaluate_gate_run_tests_no_reaction_if_status_update_fails():
    ctx = _sample_ctx()
    head_sha = "abcdef0123456789abcdef0123456789abcdef01"
    calls: list[tuple[str, str]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url))
        if "/permission" in url:
            return {"permission": "admin"}
        if "/pulls/88/files" in url:
            return [{"filename": "bot.py"}]
        if "/pulls/88" in url:
            return {"state": "open", "merged": False, "merged_at": None, "head": {"sha": head_sha}}
        if f"/commits/{head_sha}/status" in url:
            return {"statuses": []}
        if "/statuses/" in url:
            raise GitHubApiError(message="forbidden", status_code=403)
        raise AssertionError(f"Unexpected call after status failure: {method} {url}")

    with pytest.raises(GitHubApiError, match="forbidden"):
        evaluate_gate(
            ctx=ctx,
            expected_command="run-tests",
            comment_body="!run-tests",
            comment_id=667,
            comment_author="owner",
            comment_author_type="User",
            pr_number=88,
            request_fn=fake_request,
        )
    assert all("/reactions" not in url for _, url in calls)


def test_notify_tests_result_variants(monkeypatch: pytest.MonkeyPatch):
    ctx = _sample_ctx()
    target_sha = "1234567890abcdef1234567890abcdef12345678"

    success_body = build_tests_notification_body(
        ctx=ctx,
        ci_result="success",
        target_sha=target_sha,
    )
    assert "### ✅ CI Checks Passed" in success_body
    assert f"[`1234567`](https://github.com/nathanchica/grouchibot/commit/{target_sha})" in success_body
    assert ctx.sha not in success_body
    assert "—" not in success_body

    failure_body = build_tests_notification_body(
        ctx=ctx,
        ci_result="failure",
        target_sha=target_sha,
    )
    assert "### ❌ CI Checks Failed" in failure_body
    assert f"[`1234567`](https://github.com/nathanchica/grouchibot/commit/{target_sha})" in failure_body
    assert "- **CI Job:** `failure`" in failure_body
    assert "—" not in failure_body

    cancelled_body = build_tests_notification_body(
        ctx=ctx,
        ci_result="cancelled",
        target_sha=target_sha,
    )
    assert "### ⚠️ CI Checks Cancelled" in cancelled_body
    assert "was cancelled. Re-run" in cancelled_body
    assert f"[`1234567`](https://github.com/nathanchica/grouchibot/commit/{target_sha})" in cancelled_body
    assert "—" not in cancelled_body

    skipped_body = build_tests_notification_body(
        ctx=ctx,
        ci_result="skipped",
        target_sha=target_sha,
    )
    assert "### ⚠️ CI Checks Cancelled" in skipped_body
    assert "before it started" in skipped_body
    assert f"[`1234567`](https://github.com/nathanchica/grouchibot/commit/{target_sha})" in skipped_body
    assert "—" not in skipped_body

    fallback_body = build_tests_notification_body(ctx=ctx, ci_result="success", target_sha="")
    assert f"[`92afe8a`](https://github.com/nathanchica/grouchibot/commit/{ctx.sha})" in fallback_body

    for ci_result, expected_state in (
        ("success", "success"),
        ("failure", "failure"),
        ("cancelled", "error"),
        ("skipped", "error"),
    ):
        calls: list[tuple[str, str, dict[str, Any] | None]] = []

        def fake_request(
            *,
            url: str,
            token: str,
            method: str = "GET",
            payload: dict[str, Any] | None = None,
            _calls: list[tuple[str, str, dict[str, Any] | None]] = calls,
        ) -> Any:
            _calls.append((method, url, payload))
            if method == "GET" and f"/commits/{target_sha}/status" in url:
                return {
                    "statuses": [
                        {
                            "context": CI_STATUS_CONTEXT,
                            "state": "pending",
                            "target_url": f"{ctx.server_url}/{ctx.repo}/actions/runs/{ctx.run_id}",
                        }
                    ]
                }
            return {"id": 1}

        notify_tests_result(
            ctx=ctx,
            pr_number=88,
            ci_result=ci_result,
            target_sha=target_sha,
            request_fn=fake_request,
        )
        assert len(calls) == 3
        assert calls[0][0] == "GET"
        assert f"/commits/{target_sha}/status" in calls[0][1]
        assert calls[1][1].endswith(f"/statuses/{target_sha}")
        assert calls[1][2] is not None
        assert calls[1][2]["state"] == expected_state
        assert calls[1][2]["context"] == CI_STATUS_CONTEXT
        assert calls[2][1].endswith("/issues/88/comments")

    # Superseded run must NOT overwrite ci/run-tests owned by a different workflow run.
    superseded_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_superseded_request(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        superseded_calls.append((method, url, payload))
        if method == "GET" and f"/commits/{target_sha}/status" in url:
            return {
                "statuses": [
                    {
                        "context": CI_STATUS_CONTEXT,
                        "state": "pending",
                        "target_url": f"{ctx.server_url}/{ctx.repo}/actions/runs/999999999",
                    }
                ]
            }
        return {"id": 1}

    notify_tests_result(
        ctx=ctx,
        pr_number=88,
        ci_result="success",
        target_sha=target_sha,
        request_fn=fake_superseded_request,
    )
    assert len(superseded_calls) == 2
    assert superseded_calls[0][0] == "GET"
    assert f"/commits/{target_sha}/status" in superseded_calls[0][1]
    assert superseded_calls[1][1].endswith("/issues/88/comments")
    assert superseded_calls[1][2] is not None
    assert "left unchanged" in superseded_calls[1][2]["body"]

    # When ctx.run_id is empty, skip ownership check and update commit status directly.
    ctx_no_run = GitHubContext(
        repo=ctx.repo,
        token=ctx.token,
        api_url=ctx.api_url,
        server_url=ctx.server_url,
        sha=ctx.sha,
    )
    no_run_calls: list[tuple[str, str, dict[str, Any] | None]] = []
    notify_tests_result(
        ctx=ctx_no_run,
        pr_number=88,
        ci_result="success",
        target_sha=target_sha,
        request_fn=lambda *, url, token, method="GET", payload=None: no_run_calls.append((method, url, payload)),
    )
    assert len(no_run_calls) == 2
    assert no_run_calls[0][1].endswith(f"/statuses/{target_sha}")
    assert no_run_calls[1][1].endswith("/issues/88/comments")

    # When target_sha is empty, never post a commit status onto ctx.sha (main).
    no_sha_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_no_sha_request(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        no_sha_calls.append((method, url, payload))
        return {"id": 1}

    notify_tests_result(
        ctx=ctx,
        pr_number=88,
        ci_result="success",
        target_sha="",
        request_fn=fake_no_sha_request,
    )
    assert len(no_sha_calls) == 1
    assert no_sha_calls[0][1].endswith("/issues/88/comments")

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
    monkeypatch.setattr("scripts.pr_command_gate.github_api_json", fake_cli_request)
    assert main(["notify-tests"]) == 0
    assert len(cli_calls) == 2
    assert cli_calls[0][1].endswith(f"/statuses/{target_sha}")
    assert cli_calls[1][2] is not None
    assert "### ❌ CI Checks Failed" in cli_calls[1][2]["body"]
    assert target_sha in cli_calls[1][2]["body"]

    # Invalid target_sha fails before making any API requests.
    invalid_calls: list[str] = []
    with pytest.raises(ValueError, match="Invalid commit SHA"):
        notify_tests_result(
            ctx=ctx,
            pr_number=88,
            ci_result="success",
            target_sha="not-a-sha",
            request_fn=lambda *, url, **_: invalid_calls.append(url),
        )
    assert invalid_calls == []

    # Failure to publish commit status aborts before posting a comment.
    status_fail_calls: list[tuple[str, str]] = []

    def fake_status_failure(*, url: str, method: str = "GET", **_: Any) -> Any:
        status_fail_calls.append((method, url))
        if method == "GET":
            return {"statuses": []}
        raise GitHubApiError(message="status error", status_code=422)

    with pytest.raises(GitHubApiError, match="status error"):
        notify_tests_result(
            ctx=ctx,
            pr_number=88,
            ci_result="success",
            target_sha=target_sha,
            request_fn=fake_status_failure,
        )
    assert len(status_fail_calls) == 2
    assert status_fail_calls[0][0] == "GET"
    assert status_fail_calls[1] == (
        "POST",
        f"https://api.github.com/repos/nathanchica/grouchibot/statuses/{target_sha}",
    )


def test_set_and_fetch_commit_status_validation_and_retry():
    ctx = _sample_ctx()
    valid_sha = "a" * 40

    with pytest.raises(ValueError, match="Invalid commit status state"):
        set_commit_status(ctx=ctx, sha=valid_sha, state="bogus", description="x")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="Invalid commit SHA"):
        set_commit_status(ctx=ctx, sha="short", state="success", description="x")

    with pytest.raises(ValueError, match="context must be non-empty"):
        set_commit_status(ctx=ctx, sha=valid_sha, state="success", description="x", context="   ")

    attempts: list[dict[str, Any] | None] = []

    def fake_retry_request(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        attempts.append(payload)
        if len(attempts) == 1:
            raise GitHubApiError(message="temporary", status_code=503)
        return {"id": 1}

    set_commit_status(
        ctx=ctx,
        sha=valid_sha.upper(),
        state="success",
        description="x" * 200,
        request_fn=fake_retry_request,
        sleep_fn=lambda _: None,
    )
    assert len(attempts) == 2
    assert attempts[1] is not None
    assert len(attempts[1]["description"]) == 140
    assert attempts[1]["description"].endswith("...")

    # Non-transient HTTP errors must fail immediately without retrying.
    for status_code in (403, 422):
        non_transient_attempts = 0

        def fake_non_transient(
            *,
            url: str,
            token: str,
            method: str = "GET",
            payload: dict[str, Any] | None = None,
            _code: int = status_code,
        ) -> Any:
            nonlocal non_transient_attempts
            non_transient_attempts += 1
            raise GitHubApiError(message="client error", status_code=_code)

        with pytest.raises(GitHubApiError) as exc_info:
            set_commit_status(
                ctx=ctx,
                sha=valid_sha,
                state="success",
                description="ok",
                request_fn=fake_non_transient,
                sleep_fn=lambda _: None,
            )
        assert exc_info.value.status_code == status_code
        assert non_transient_attempts == 1

    # Transient errors stop after MAX_ATTEMPTS (3) and raise GitHubApiError.
    exhausted_attempts = 0

    def fake_always_503(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        nonlocal exhausted_attempts
        exhausted_attempts += 1
        raise GitHubApiError(message="still down", status_code=503)

    with pytest.raises(GitHubApiError, match="still down"):
        set_commit_status(
            ctx=ctx,
            sha=valid_sha,
            state="success",
            description="ok",
            request_fn=fake_always_503,
            sleep_fn=lambda _: None,
        )
    assert exhausted_attempts == 3

    # target_url is omitted when run_id is empty and no override is provided.
    ctx_no_run = GitHubContext(repo=ctx.repo, token=ctx.token, api_url=ctx.api_url, server_url=ctx.server_url)
    captured_payloads: list[dict[str, Any] | None] = []
    set_commit_status(
        ctx=ctx_no_run,
        sha=valid_sha,
        state="pending",
        description="Running",
        request_fn=lambda *, payload=None, **_: captured_payloads.append(payload),
    )
    assert captured_payloads == [
        {"state": "pending", "context": CI_STATUS_CONTEXT, "description": "Running"},
    ]

    with pytest.raises(ValueError, match="Invalid commit SHA"):
        fetch_commit_status(ctx=ctx, sha="not-a-sha")

    with pytest.raises(ValueError, match="context must be non-empty"):
        fetch_commit_status(ctx=ctx, sha=valid_sha, context="   ")

    def fake_status_response(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        return {
            "statuses": [
                {"context": "other/check", "state": "failure"},
                {
                    "context": CI_STATUS_CONTEXT,
                    "state": "SUCCESS",
                    "description": "Passed",
                    "target_url": "https://example.com/run/1",
                },
            ]
        }

    snapshot = fetch_commit_status(
        ctx=ctx,
        sha=valid_sha,
        context=f"  {CI_STATUS_CONTEXT}  ",
        request_fn=fake_status_response,
    )
    assert snapshot == CommitStatusSnapshot(
        state="success",
        description="Passed",
        target_url="https://example.com/run/1",
    )

    assert (
        fetch_commit_status(
            ctx=ctx,
            sha=valid_sha,
            context="missing/context",
            request_fn=fake_status_response,
        )
        is None
    )

    with pytest.raises(GitHubApiError, match="Unexpected payload"):
        fetch_commit_status(
            ctx=ctx,
            sha=valid_sha,
            request_fn=lambda **_: {"statuses": "bad"},
        )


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
    repo_root = Path(__file__).resolve().parents[2]
    permissions_by_job = _extract_job_permissions(repo_root / ".github" / "workflows" / workflow_file)

    for job_name, expected_perms in expected_job_perms.items():
        assert job_name in permissions_by_job
        assert permissions_by_job[job_name] == expected_perms

    # Execution jobs must not declare write permissions so PR code/builds stay least-privilege.
    for job_name in restricted_jobs:
        assert job_name in permissions_by_job
        assert "write" not in permissions_by_job[job_name].values()


def test_run_tests_workflow_notifies_when_ci_is_skipped():
    repo_root = Path(__file__).resolve().parents[2]
    workflow_path = repo_root / ".github" / "workflows" / "run-tests.yml"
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
    ("run_status", "expected_should_run", "expected_reason"),
    [
        ("in_progress", False, "already_in_flight"),
        ("queued", False, "already_in_flight"),
        ("waiting", False, "already_in_flight"),
        ("requested", False, "already_in_flight"),
        ("pending", False, "already_in_flight"),
        ("completed", True, "accepted"),
    ],
)
def test_evaluate_gate_run_tests_in_flight_handling(
    run_status: str,
    expected_should_run: bool,
    expected_reason: str,
):
    ctx = _sample_ctx()
    head_sha = "abcdef0123456789abcdef0123456789abcdef01"
    other_run_url = f"{ctx.server_url}/{ctx.repo}/actions/runs/123456"
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        if "/permission" in url:
            return {"permission": "admin"}
        if "/pulls/88/files" in url:
            return [{"filename": "services/fame.py"}]
        if "/pulls/88" in url:
            return {"state": "open", "merged": False, "merged_at": None, "head": {"sha": head_sha}}
        if f"/commits/{head_sha}/status" in url:
            return {
                "statuses": [
                    {
                        "context": CI_STATUS_CONTEXT,
                        "state": "pending",
                        "target_url": other_run_url,
                    }
                ]
            }
        if url.endswith("/actions/runs/123456"):
            return {"status": run_status}
        return {"id": 1}

    result = evaluate_gate(
        ctx=ctx,
        expected_command="run-tests",
        comment_body="!run-tests",
        comment_id=700,
        comment_author="owner",
        comment_author_type="User",
        pr_number=88,
        request_fn=fake_request,
    )
    assert result.should_run is expected_should_run
    assert result.reason == expected_reason
    if expected_should_run:
        assert calls[-1][2] == {"content": "+1"}
    else:
        assert calls[-2][2] == {"content": "confused"}
        assert calls[-1][2] is not None
        assert "already in flight" in calls[-1][2]["body"]
        assert other_run_url in calls[-1][2]["body"]
        assert all("/statuses/" not in url for _, url, _ in calls)


def test_evaluate_gate_run_tests_stale_pending_and_self_rerun_allowed():
    ctx = _sample_ctx()
    head_sha = "abcdef0123456789abcdef0123456789abcdef01"

    # Case 1: target_url points to a 404 (deleted) run -> allow new run.
    # Case 2: target_url is empty/external -> allow new run without querying Actions API.
    # Case 3: target_url matches ctx.run_id (GitHub UI re-run) -> allow without querying Actions API.
    # Case 4: lookalike repo URL -> ignored as non-matching, allow new run.
    for target_url, simulate_404, expect_actions_call in (
        (f"{ctx.server_url}/{ctx.repo}/actions/runs/111", True, True),
        ("", False, False),
        ("https://example.com/custom/111", False, False),
        (f"{ctx.server_url}/{ctx.repo}/actions/runs/{ctx.run_id}", False, False),
        (f"{ctx.server_url}/{ctx.repo}-fork/actions/runs/111", False, False),
    ):
        actions_called = False

        def fake_request(
            *,
            url: str,
            token: str,
            method: str = "GET",
            payload: dict[str, Any] | None = None,
            _target_url: str = target_url,
            _simulate_404: bool = simulate_404,
        ) -> Any:
            nonlocal actions_called
            if "/permission" in url:
                return {"permission": "admin"}
            if "/pulls/88/files" in url:
                return [{"filename": "services/fame.py"}]
            if "/pulls/88" in url:
                return {"state": "open", "merged": False, "merged_at": None, "head": {"sha": head_sha}}
            if f"/commits/{head_sha}/status" in url:
                return {
                    "statuses": [
                        {
                            "context": CI_STATUS_CONTEXT,
                            "state": "pending",
                            "target_url": _target_url,
                        }
                    ]
                }
            if "/actions/runs/" in url:
                actions_called = True
                if _simulate_404:
                    raise GitHubApiError(message="not found", status_code=404)
                return {"status": "in_progress"}
            return {"id": 1}

        result = evaluate_gate(
            ctx=ctx,
            expected_command="run-tests",
            comment_body="!run-tests",
            comment_id=701,
            comment_author="owner",
            comment_author_type="User",
            pr_number=88,
            request_fn=fake_request,
        )
        assert result.should_run is True
        assert actions_called is expect_actions_call


def test_fetch_workflow_run_status_validation_and_errors():
    ctx = _sample_ctx()

    with pytest.raises(ValueError, match="Invalid workflow run ID"):
        fetch_workflow_run_status(ctx=ctx, run_id="abc")

    assert (
        fetch_workflow_run_status(
            ctx=ctx,
            run_id="404",
            request_fn=lambda **_: (_ for _ in ()).throw(GitHubApiError(message="missing", status_code=404)),
        )
        is None
    )

    with pytest.raises(GitHubApiError, match="forbidden"):
        fetch_workflow_run_status(
            ctx=ctx,
            run_id="403",
            request_fn=lambda **_: (_ for _ in ()).throw(GitHubApiError(message="forbidden", status_code=403)),
        )

    with pytest.raises(GitHubApiError, match="Unexpected payload"):
        fetch_workflow_run_status(
            ctx=ctx,
            run_id="123",
            request_fn=lambda **_: ["not-a-dict"],
        )

    assert (
        fetch_workflow_run_status(
            ctx=ctx,
            run_id=" 123 ",
            request_fn=lambda **_: {"status": " IN_PROGRESS "},
        )
        == "in_progress"
    )
    assert (
        fetch_workflow_run_status(
            ctx=ctx,
            run_id="123",
            request_fn=lambda **_: {"status": ""},
        )
        is None
    )


def test_evaluate_gate_handles_malformed_non_dict_head_and_base_payloads():
    ctx = _sample_ctx()

    def fake_run_tests_request(
        *, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None
    ) -> Any:
        if "/permission" in url:
            return {"permission": "admin"}
        if "/pulls/88" in url:
            return {"state": "open", "merged": False, "merged_at": None, "head": "not-a-dict"}
        return {"id": 1}

    with pytest.raises(GitHubApiError, match="missing valid head commit SHA"):
        evaluate_gate(
            ctx=ctx,
            expected_command="run-tests",
            comment_body="!run-tests",
            comment_id=101,
            comment_author="owner",
            comment_author_type="User",
            pr_number=88,
            request_fn=fake_run_tests_request,
        )

    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_deploy_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        if "/permission" in url:
            return {"permission": "admin"}
        if "/pulls/42" in url:
            return {"merged": True, "merged_at": "2026-12-18T00:00:00Z", "base": "not-a-dict"}
        return {"id": 1}

    result = evaluate_gate(
        ctx=ctx,
        expected_command="deploy",
        comment_body="!deploy",
        comment_id=102,
        comment_author="owner",
        comment_author_type="User",
        pr_number=42,
        request_fn=fake_deploy_request,
    )
    assert result.should_run is False
    assert result.reason == "pr_not_merged"
    assert calls[3][2] is not None
    assert "merged into `unknown`, not `main`" in calls[3][2]["body"]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("docs/Party.md", True),
        ("docs/My Guide.md", True),
        ("docs/internal/SongGuesserTechDesign.md", True),
        ("docs/SUBDIR/GUIDE.MD", True),
        ("README.md", True),
        ("AGENTS.md", True),
        (" docs/Guide.md", False),
        ("docs/Guide.md ", False),
        (" README.md", False),
        ("README.md ", False),
        ("command_docs/help.py", False),
        ("command_docs/README.md", False),
        ("bot.py", False),
        ("docs/image.png", False),
        ("services/README.md", False),
        ("docs/../bot.py", False),
        ("../docs/Party.md", False),
        ("/docs/Party.md", False),
        ("", False),
    ],
)
def test_is_docs_only_path(path: str, expected: bool):
    assert is_docs_only_path(path) is expected


def test_is_docs_only_pr_cases():
    ctx = _sample_ctx()

    # Empty, missing, invalid, or oversized changed_files fail closed without extra API calls.
    for pr_data in (
        {},
        {"changed_files": None},
        {"changed_files": "1"},
        {"changed_files": True},
        {"changed_files": 0},
        {"changed_files": -1},
        {"changed_files": 301},
    ):
        assert (
            is_docs_only_pr(
                ctx=ctx,
                pr_number=10,
                pr_data=pr_data,
                request_fn=lambda **_: (_ for _ in ()).throw(AssertionError("should not fetch files")),
            )
            is False
        )

    # All markdown files under docs/ and repo root -> True.
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 2},
            request_fn=lambda **_: [
                {"filename": "docs/Party.md"},
                {"filename": "README.md", "previous_filename": "docs/OldReadme.md"},
            ],
        )
        is True
    )

    # Renaming a Python file into docs/ must NOT count as docs-only.
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 1},
            request_fn=lambda **_: [
                {"filename": "docs/Renamed.md", "previous_filename": "scripts/old.py"},
            ],
        )
        is False
    )

    # Mixed docs + code -> False.
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 2},
            request_fn=lambda **_: [
                {"filename": "docs/Party.md"},
                {"filename": "command_docs/party.py"},
            ],
        )
        is False
    )

    # Explicit null previous_filename is treated as a non-rename -> True.
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 1},
            request_fn=lambda **_: [{"filename": "docs/New.md", "previous_filename": None}],
        )
        is True
    )

    # Malformed or blank previous_filename must fail closed -> False.
    for bad_previous in (123, "", "   ", ["docs/Old.md"], True, {"path": "docs/Old.md"}):
        assert (
            is_docs_only_pr(
                ctx=ctx,
                pr_number=10,
                pr_data={"changed_files": 1},
                request_fn=lambda _bad=bad_previous, **_: [
                    {"filename": "docs/New.md", "previous_filename": _bad},
                ],
            )
            is False
        )

    # Leading/trailing whitespace in filename or previous_filename must not be stripped into a docs path.
    for entry in (
        {"filename": " docs/Guide.md"},
        {"filename": "docs/Guide.md "},
        {"filename": "docs/New.md", "previous_filename": " docs/Old.md"},
        {"filename": "docs/New.md", "previous_filename": "docs/Old.md "},
    ):
        assert (
            is_docs_only_pr(
                ctx=ctx,
                pr_number=10,
                pr_data={"changed_files": 1},
                request_fn=lambda _entry=entry, **_: [_entry],
            )
            is False
        )

    # Empty array or malformed file entry -> False.
    assert is_docs_only_pr(ctx=ctx, pr_number=10, pr_data={"changed_files": 1}, request_fn=lambda **_: []) is False
    assert is_docs_only_pr(ctx=ctx, pr_number=10, pr_data={"changed_files": 1}, request_fn=lambda **_: ["bad"]) is False
    assert (
        is_docs_only_pr(ctx=ctx, pr_number=10, pr_data={"changed_files": 1}, request_fn=lambda **_: [{"filename": ""}])
        is False
    )

    # Incomplete or mismatched API file counts must fail closed.
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 2},
            request_fn=lambda **_: [{"filename": "docs/OnlyOne.md"}],
        )
        is False
    )
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 1},
            request_fn=lambda **_: [{"filename": "docs/A.md"}, {"filename": "docs/B.md"}],
        )
        is False
    )
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 101},
            request_fn=lambda *, url, **_: (
                [{"filename": f"docs/doc_{i}.md"} for i in range(100)] if "&page=1" in url else []
            ),
        )
        is False
    )

    # Non-list API payload raises GitHubApiError.
    with pytest.raises(GitHubApiError, match="expected JSON array"):
        is_docs_only_pr(ctx=ctx, pr_number=10, pr_data={"changed_files": 1}, request_fn=lambda **_: {"not": "list"})

    # Exact page boundary (100 files followed by empty page 2) -> True when count matches.
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 100},
            request_fn=lambda *, url, **_: (
                [{"filename": f"docs/doc_{i}.md"} for i in range(100)] if "&page=1" in url else []
            ),
        )
        is True
    )

    # Pagination across 2 pages -> True when second page is partial and total matches changed_files.
    pages_called: list[str] = []

    def fake_two_pages(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        pages_called.append(url)
        if "&page=1" in url:
            return [{"filename": f"docs/doc_{i}.md"} for i in range(100)]
        return [{"filename": "docs/last.md"}]

    assert is_docs_only_pr(ctx=ctx, pr_number=10, pr_data={"changed_files": 101}, request_fn=fake_two_pages) is True
    assert len(pages_called) == 2

    # Exact cap (300 docs files with empty confirmation page 4) -> True; extra files on page 4 -> False.
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 300},
            request_fn=lambda *, url, **_: (
                [] if "&page=4" in url else [{"filename": f"docs/doc_{i}.md"} for i in range(100)]
            ),
        )
        is True
    )
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 300},
            request_fn=lambda **_: [{"filename": "docs/a.md"} for _ in range(100)],
        )
        is False
    )


def test_evaluate_gate_run_tests_docs_only_short_circuits_and_optionally_merges():
    ctx = _sample_ctx()
    head_sha = "abcdef0123456789abcdef0123456789abcdef01"
    merge_sha = "1111111111111111111111111111111111111111"

    # Docs-only without --merge-on-green: sets ci/run-tests=success, reacts +1, comments, no merge.
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_docs_only(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        if "/permission" in url:
            return {"permission": "write"}
        if "/pulls/55/files" in url:
            return [{"filename": "docs/Deployment.md"}]
        if "/pulls/55" in url:
            return {
                "state": "open",
                "merged": False,
                "merged_at": None,
                "draft": False,
                "changed_files": 1,
                "head": {"sha": head_sha},
            }
        if f"/commits/{head_sha}/status" in url:
            return {"statuses": []}
        return {"id": 1}

    result = evaluate_gate(
        ctx=ctx,
        expected_command="run-tests",
        comment_body="!run-tests",
        comment_id=900,
        comment_author="owner",
        comment_author_type="User",
        pr_number=55,
        request_fn=fake_docs_only,
    )
    assert result.should_run is False
    assert result.reason == "docs_only"
    assert result.merge_on_green is False
    assert calls[-3] == (
        "POST",
        f"https://api.github.com/repos/nathanchica/grouchibot/statuses/{head_sha}",
        {
            "state": "success",
            "context": CI_STATUS_CONTEXT,
            "description": DOCS_ONLY_STATUS_DESCRIPTION,
            "target_url": f"{ctx.server_url}/{ctx.repo}/actions/runs/{ctx.run_id}",
        },
    )
    assert calls[-2][2] == {"content": "+1"}
    assert calls[-1][2] is not None
    assert "CI Checks Skipped (Docs Only)" in calls[-1][2]["body"]
    assert "Auto-Merge" not in calls[-1][2]["body"]
    assert "—" not in calls[-1][2]["body"]
    assert all("/merge" not in url for _, url, _ in calls)

    # Docs-only WITH --merge-on-green: merges exact SHA and reports merge SHA in comment.
    merge_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_docs_merge(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        merge_calls.append((method, url, payload))
        if "/permission" in url:
            return {"permission": "admin"}
        if "/pulls/55/files" in url:
            return [{"filename": "docs/Party.md"}]
        if "/pulls/55/merge" in url:
            return {"merged": True, "sha": merge_sha}
        if "/pulls/55" in url:
            return {
                "state": "open",
                "merged": False,
                "merged_at": None,
                "draft": False,
                "changed_files": 1,
                "head": {"sha": head_sha},
            }
        if f"/commits/{head_sha}/status" in url:
            return {"statuses": []}
        return {"id": 1}

    merge_result = evaluate_gate(
        ctx=ctx,
        expected_command="run-tests",
        comment_body="!run-tests --merge-on-green",
        comment_id=901,
        comment_author="owner",
        comment_author_type="User",
        pr_number=55,
        request_fn=fake_docs_merge,
    )
    assert merge_result.should_run is False
    assert merge_result.reason == "docs_only"
    assert merge_result.merge_on_green is True
    assert merge_calls[-2] == (
        "PUT",
        "https://api.github.com/repos/nathanchica/grouchibot/pulls/55/merge",
        {"sha": head_sha, "merge_method": "merge"},
    )
    assert merge_calls[-1][2] is not None
    assert f"Merged as `{merge_sha[:7]}`." in merge_calls[-1][2]["body"]

    # Docs-only WITH --merge-on-green re-fetches PR state so draft/closed transitions skip PUT /merge.
    for updated_state, expected_snippet in (
        ({"state": "open", "merged": False, "merged_at": None, "draft": True}, "Skipped because the PR is a draft."),
        (
            {"state": "closed", "merged": False, "merged_at": None, "draft": False},
            "Skipped because the PR is no longer open.",
        ),
    ):
        pr_fetches = 0
        stale_calls: list[tuple[str, str, dict[str, Any] | None]] = []

        def fake_docs_stale_state(
            *,
            url: str,
            token: str,
            method: str = "GET",
            payload: dict[str, Any] | None = None,
            _updated: dict[str, Any] = updated_state,
            _calls: list[tuple[str, str, dict[str, Any] | None]] = stale_calls,
        ) -> Any:
            nonlocal pr_fetches
            _calls.append((method, url, payload))
            if "/permission" in url:
                return {"permission": "admin"}
            if "/pulls/55/files" in url:
                return [{"filename": "docs/Party.md"}]
            if "/pulls/55/merge" in url:
                raise AssertionError("must not call PUT /merge after PR became draft or closed")
            if url.endswith("/pulls/55"):
                pr_fetches += 1
                if pr_fetches == 1:
                    return {
                        "state": "open",
                        "merged": False,
                        "merged_at": None,
                        "draft": False,
                        "changed_files": 1,
                        "head": {"sha": head_sha},
                    }
                return {**_updated, "changed_files": 1, "head": {"sha": head_sha}}
            if f"/commits/{head_sha}/status" in url:
                return {"statuses": []}
            return {"id": 1}

        stale_result = evaluate_gate(
            ctx=ctx,
            expected_command="run-tests",
            comment_body="!run-tests --merge-on-green",
            comment_id=902,
            comment_author="owner",
            comment_author_type="User",
            pr_number=55,
            request_fn=fake_docs_stale_state,
        )
        assert stale_result.should_run is False
        assert stale_result.reason == "docs_only"
        assert pr_fetches == 2
        assert all("/merge" not in url for _, url, _ in stale_calls)
        assert stale_calls[-1][2] is not None
        assert expected_snippet in stale_calls[-1][2]["body"]


def test_attempt_merge_pull_request_edge_cases():
    ctx = _sample_ctx()
    head_sha = "abcdef0123456789abcdef0123456789abcdef01"
    other_sha = "9999999999999999999999999999999999999999"
    open_pr = {"state": "open", "merged": False, "draft": False, "head": {"sha": head_sha}}

    # Draft PR is skipped without calling PUT /merge.
    draft_outcome = attempt_merge_pull_request(
        ctx=ctx,
        pr_number=12,
        sha=head_sha,
        request_fn=lambda *, url, **_: (
            {"state": "open", "merged": False, "draft": True, "head": {"sha": head_sha}}
            if url.endswith("/pulls/12")
            else (_ for _ in ()).throw(AssertionError("must not call merge"))
        ),
    )
    assert draft_outcome == MergeOutcome(state="skipped_draft")

    # Closed/already merged PR is skipped.
    closed_outcome = attempt_merge_pull_request(
        ctx=ctx,
        pr_number=12,
        sha=head_sha,
        request_fn=lambda *, url, **_: (
            {"state": "closed", "merged": True, "merged_at": "2027-01-01T00:00:00Z", "head": {"sha": head_sha}}
            if url.endswith("/pulls/12")
            else (_ for _ in ()).throw(AssertionError("must not call merge"))
        ),
    )
    assert closed_outcome == MergeOutcome(state="skipped_not_open")

    # Moved PR head is rejected without calling PUT /merge.
    moved_outcome = attempt_merge_pull_request(
        ctx=ctx,
        pr_number=12,
        sha=head_sha,
        request_fn=lambda *, url, **_: (
            {"state": "open", "merged": False, "draft": False, "head": {"sha": other_sha}}
            if url.endswith("/pulls/12")
            else (_ for _ in ()).throw(AssertionError("must not call merge"))
        ),
    )
    assert moved_outcome.state == "failed"
    assert "PR head moved" in moved_outcome.detail

    # Fetch error returns failed MergeOutcome instead of raising.
    fetch_err_outcome = attempt_merge_pull_request(
        ctx=ctx,
        pr_number=12,
        sha=head_sha,
        request_fn=lambda **_: (_ for _ in ()).throw(
            GitHubApiError(message='GitHub API GET failed with HTTP 500: {"message": "Server error"}', status_code=500)
        ),
    )
    assert fetch_err_outcome == MergeOutcome(state="failed", detail="Server error")

    # HTTP 405 mentioning required status check retries briefly and succeeds.
    merge_attempts = 0
    sleeps: list[float] = []

    def fake_propagation_lag(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        nonlocal merge_attempts
        if url.endswith("/pulls/12"):
            return open_pr
        if f"/commits/{head_sha}/status" in url:
            return {
                "statuses": [
                    {
                        "context": CI_STATUS_CONTEXT,
                        "state": "success",
                        "target_url": f"{ctx.server_url}/{ctx.repo}/actions/runs/{ctx.run_id}",
                    }
                ]
            }
        merge_attempts += 1
        if merge_attempts == 1:
            raise GitHubApiError(
                message=(
                    "GitHub API PUT failed with HTTP 405: "
                    '{"message": "Required status check ci/run-tests is expected."}'
                ),
                status_code=405,
            )
        return {"merged": True, "sha": other_sha}

    lag_outcome = attempt_merge_pull_request(
        ctx=ctx,
        pr_number=12,
        sha=head_sha,
        request_fn=fake_propagation_lag,
        sleep_fn=sleeps.append,
    )
    assert lag_outcome == MergeOutcome(state="merged", detail=other_sha)
    assert merge_attempts == 2
    assert len(sleeps) == 1

    # Superseded ownership detected right before PUT /merge skips merging.
    superseded_outcome = attempt_merge_pull_request(
        ctx=ctx,
        pr_number=12,
        sha=head_sha,
        request_fn=lambda *, url, method="GET", **_: (
            open_pr
            if method == "GET" and url.endswith("/pulls/12")
            else (
                {
                    "statuses": [
                        {
                            "context": CI_STATUS_CONTEXT,
                            "state": "pending",
                            "target_url": f"{ctx.server_url}/{ctx.repo}/actions/runs/999999999",
                        }
                    ]
                }
                if method == "GET" and f"/commits/{head_sha}/status" in url
                else (_ for _ in ()).throw(AssertionError("must not call merge"))
            )
        ),
    )
    assert superseded_outcome == MergeOutcome(state="skipped_superseded")

    # Superseded ownership between a 405 retry attempt and the next attempt stops retrying and skips.
    retry_status_checks = 0
    retry_merge_calls = 0

    def fake_superseded_on_retry(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        nonlocal retry_status_checks, retry_merge_calls
        if method == "GET" and url.endswith("/pulls/12"):
            return open_pr
        if method == "GET" and f"/commits/{head_sha}/status" in url:
            retry_status_checks += 1
            owner_run_id = ctx.run_id if retry_status_checks == 1 else "999999999"
            return {
                "statuses": [
                    {
                        "context": CI_STATUS_CONTEXT,
                        "state": "pending" if retry_status_checks > 1 else "success",
                        "target_url": f"{ctx.server_url}/{ctx.repo}/actions/runs/{owner_run_id}",
                    }
                ]
            }
        retry_merge_calls += 1
        raise GitHubApiError(
            message=(
                'GitHub API PUT failed with HTTP 405: {"message": "Required status check ci/run-tests is expected."}'
            ),
            status_code=405,
        )

    retry_superseded_outcome = attempt_merge_pull_request(
        ctx=ctx,
        pr_number=12,
        sha=head_sha,
        request_fn=fake_superseded_on_retry,
        sleep_fn=lambda _: None,
    )
    assert retry_superseded_outcome == MergeOutcome(state="skipped_superseded")
    assert retry_status_checks == 2
    assert retry_merge_calls == 1

    # Status check API error right before PUT /merge returns failed MergeOutcome without raising.
    status_err_outcome = attempt_merge_pull_request(
        ctx=ctx,
        pr_number=12,
        sha=head_sha,
        request_fn=lambda *, url, **_: (
            open_pr
            if url.endswith("/pulls/12")
            else (_ for _ in ()).throw(
                GitHubApiError(
                    message='GitHub API GET failed with HTTP 502: {"message": "Bad gateway"}',
                    status_code=502,
                )
            )
        ),
    )
    assert status_err_outcome == MergeOutcome(state="failed", detail="Bad gateway")

    # Non-propagation HTTP 405 fails immediately without retrying.
    non_lag_attempts = 0

    def fake_blocked_merge(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        nonlocal non_lag_attempts
        if url.endswith("/pulls/12"):
            return open_pr
        if f"/commits/{head_sha}/status" in url:
            return {"statuses": []}
        non_lag_attempts += 1
        raise GitHubApiError(
            message='GitHub API PUT failed with HTTP 405: {"message": "Pull request is not mergeable"}',
            status_code=405,
        )

    blocked_outcome = attempt_merge_pull_request(
        ctx=ctx,
        pr_number=12,
        sha=head_sha,
        request_fn=fake_blocked_merge,
        sleep_fn=sleeps.append,
    )
    assert blocked_outcome == MergeOutcome(state="failed", detail="Pull request is not mergeable")
    assert non_lag_attempts == 1

    # HTTP 200 with merged=False reports failure message cleanly.
    declined_outcome = attempt_merge_pull_request(
        ctx=ctx,
        pr_number=12,
        sha=head_sha,
        request_fn=lambda *, url, **_: (
            open_pr
            if url.endswith("/pulls/12")
            else (
                {"statuses": []}
                if f"/commits/{head_sha}/status" in url
                else {"merged": False, "message": "Base branch requires review."}
            )
        ),
    )
    assert declined_outcome == MergeOutcome(state="failed", detail="Base branch requires review.")


def test_notify_tests_result_merge_on_green(monkeypatch: pytest.MonkeyPatch):
    ctx = _sample_ctx()
    target_sha = "1234567890abcdef1234567890abcdef12345678"
    merge_sha = "2222222222222222222222222222222222222222"

    # Success + merge_on_green -> updates status, fetches PR, merges, comments.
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
    monkeypatch.setattr("scripts.pr_command_gate.github_api_json", fake_merge_success)
    assert main(["notify-tests"]) == 0
    assert calls[4] == (
        "PUT",
        "https://api.github.com/repos/nathanchica/grouchibot/pulls/88/merge",
        {"sha": target_sha, "merge_method": "merge"},
    )
    assert calls[5][2] is not None
    assert f"Merged as `{merge_sha[:7]}`." in calls[5][2]["body"]

    # Ownership claimed between initial status update and PUT /merge must skip merging.
    late_status_checks = 0
    late_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_late_superseded(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        nonlocal late_status_checks
        late_calls.append((method, url, payload))
        if method == "GET" and f"/commits/{target_sha}/status" in url:
            late_status_checks += 1
            owner_run_id = ctx.run_id if late_status_checks == 1 else "999999999"
            return {
                "statuses": [
                    {
                        "context": CI_STATUS_CONTEXT,
                        "state": "pending",
                        "target_url": f"{ctx.server_url}/{ctx.repo}/actions/runs/{owner_run_id}",
                    }
                ]
            }
        if url.endswith("/pulls/88"):
            return {"state": "open", "merged": False, "draft": False, "head": {"sha": target_sha}}
        return {"id": 1}

    notify_tests_result(
        ctx=ctx,
        pr_number=88,
        ci_result="success",
        target_sha=target_sha,
        merge_on_green=True,
        request_fn=fake_late_superseded,
    )
    assert all("/merge" not in url for _, url, _ in late_calls)
    assert late_calls[-1][2] is not None
    assert "another workflow run owns the current status" in late_calls[-1][2]["body"]

    # Superseded run must NOT auto-merge.
    superseded_calls: list[tuple[str, str]] = []

    def fake_superseded(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        superseded_calls.append((method, url))
        if f"/commits/{target_sha}/status" in url:
            return {
                "statuses": [
                    {
                        "context": CI_STATUS_CONTEXT,
                        "state": "pending",
                        "target_url": f"{ctx.server_url}/{ctx.repo}/actions/runs/999999999",
                    }
                ]
            }
        return {"id": 1}

    notify_tests_result(
        ctx=ctx,
        pr_number=88,
        ci_result="success",
        target_sha=target_sha,
        merge_on_green=True,
        request_fn=fake_superseded,
    )
    assert all("/merge" not in url for _, url in superseded_calls)

    # Failed CI must NOT auto-merge.
    fail_calls: list[tuple[str, str]] = []
    notify_tests_result(
        ctx=ctx,
        pr_number=88,
        ci_result="failure",
        target_sha=target_sha,
        merge_on_green=True,
        request_fn=lambda *, url, method="GET", **_: (
            fail_calls.append((method, url)),
            {"statuses": []} if method == "GET" else {"id": 1},
        )[1],
    )
    assert all("/merge" not in url for _, url in fail_calls)

    # Empty target_sha must NOT auto-merge and reports skipped_no_sha.
    no_sha_comments: list[str] = []
    notify_tests_result(
        ctx=ctx,
        pr_number=88,
        ci_result="success",
        target_sha="",
        merge_on_green=True,
        request_fn=lambda *, payload=None, **_: no_sha_comments.append((payload or {}).get("body", "")),
    )
    assert len(no_sha_comments) == 1
    assert "no PR head commit SHA" in no_sha_comments[0]

    # build_docs_only_tests_body handles no merge_outcome and draft outcome cleanly.
    draft_body = build_docs_only_tests_body(
        ctx=ctx,
        target_sha=target_sha,
        merge_outcome=MergeOutcome(state="skipped_draft"),
    )
    assert "Skipped because the PR is a draft." in draft_body
    assert "—" not in draft_body

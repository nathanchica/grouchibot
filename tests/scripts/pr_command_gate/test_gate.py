from typing import Any

import pytest

from scripts.pr_command_gate.gate import evaluate_gate
from scripts.pr_command_gate.models import (
    CI_STATUS_CONTEXT,
    DOCS_ONLY_STATUS_DESCRIPTION,
    GitHubApiError,
)
from tests.scripts.pr_command_gate.helpers import sample_ctx


def test_evaluate_gate_ignores_bot_and_non_command():
    ctx = sample_ctx()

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
    ctx = sample_ctx()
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
    ctx = sample_ctx()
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
    ctx = sample_ctx()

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
    ctx = sample_ctx()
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
    ctx = sample_ctx()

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
    ctx = sample_ctx()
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
    ctx = sample_ctx()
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
    ctx = sample_ctx()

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


def test_evaluate_gate_run_tests_no_reaction_if_status_update_fails():
    ctx = sample_ctx()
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
    ctx = sample_ctx()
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
    ctx = sample_ctx()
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


def test_evaluate_gate_handles_malformed_non_dict_head_and_base_payloads():
    ctx = sample_ctx()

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


def test_evaluate_gate_run_tests_docs_only_short_circuits_and_optionally_merges():
    ctx = sample_ctx()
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


def test_evaluate_gate_docs_only_merge_and_branch_delete():
    ctx = sample_ctx()
    target_sha = "1234567890abcdef1234567890abcdef12345678"
    merge_sha = "4444444444444444444444444444444444444444"
    full_pr = {
        "state": "open",
        "merged": False,
        "merged_at": None,
        "draft": False,
        "changed_files": 1,
        "head": {
            "sha": target_sha,
            "ref": "docs/update-guide",
            "repo": {"full_name": ctx.repo, "default_branch": "main"},
        },
        "base": {"ref": "main", "repo": {"default_branch": "main"}},
    }

    docs_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_docs_merge_delete(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        docs_calls.append((method, url, payload))
        if "/permission" in url:
            return {"permission": "admin"}
        if "/pulls/55/files" in url:
            return [{"filename": "docs/Party.md"}]
        if "/pulls/55/merge" in url:
            return {"merged": True, "sha": merge_sha}
        if url.endswith("/pulls/55"):
            return full_pr
        if f"/commits/{target_sha}/status" in url:
            return {"statuses": []}
        if "pulls?state=open&base=docs%2Fupdate-guide" in url:
            return []
        if method == "DELETE" and url.endswith("/git/refs/heads/docs/update-guide"):
            return None
        return {"id": 1}

    docs_result = evaluate_gate(
        ctx=ctx,
        expected_command="run-tests",
        comment_body="!run-tests --merge-on-green",
        comment_id=910,
        comment_author="owner",
        comment_author_type="User",
        pr_number=55,
        request_fn=fake_docs_merge_delete,
    )
    assert docs_result.reason == "docs_only"
    assert docs_calls[-2][:2] == (
        "DELETE",
        "https://api.github.com/repos/nathanchica/grouchibot/git/refs/heads/docs/update-guide",
    )
    assert docs_calls[-1][2] is not None
    assert f"Merged as `{merge_sha[:7]}` and deleted branch `docs/update-guide`." in docs_calls[-1][2]["body"]
    assert "—" not in docs_calls[-1][2]["body"]

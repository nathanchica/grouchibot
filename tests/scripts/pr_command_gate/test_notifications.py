from typing import Any

import pytest

from scripts.pr_command_gate.models import CI_STATUS_CONTEXT, GitHubApiError, GitHubContext
from scripts.pr_command_gate.notifications import (
    notify_deploy_failure,
    notify_docs_result,
    notify_tests_result,
)
from tests.scripts.pr_command_gate.helpers import sample_ctx


def test_notify_deploy_failure_posts_comment_only():
    ctx = sample_ctx()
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
    ctx = sample_ctx()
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


def test_notify_tests_result_variants():
    ctx = sample_ctx()
    target_sha = "1234567890abcdef1234567890abcdef12345678"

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


def test_notify_tests_result_merge_on_green():
    ctx = sample_ctx()
    target_sha = "1234567890abcdef1234567890abcdef12345678"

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


def test_notify_tests_result_merge_and_branch_delete():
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

    notify_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_notify_merge_delete(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        notify_calls.append((method, url, payload))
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
            return full_pr
        if url.endswith("/pulls/88/merge"):
            return {"merged": True, "sha": merge_sha}
        if "pulls?state=open&base=docs%2Fupdate-guide" in url:
            return []
        if method == "DELETE" and url.endswith("/git/refs/heads/docs/update-guide"):
            return None
        return {"id": 1}

    notify_tests_result(
        ctx=ctx,
        pr_number=88,
        ci_result="success",
        target_sha=target_sha,
        merge_on_green=True,
        request_fn=fake_notify_merge_delete,
    )
    assert notify_calls[-2][:2] == (
        "DELETE",
        "https://api.github.com/repos/nathanchica/grouchibot/git/refs/heads/docs/update-guide",
    )
    assert notify_calls[-1][2] is not None
    assert f"Merged as `{merge_sha[:7]}` and deleted branch `docs/update-guide`." in notify_calls[-1][2]["body"]
    assert "—" not in notify_calls[-1][2]["body"]

import json
from typing import Any

from scripts.pr_command_gate.merge import attempt_delete_pr_head_branch, attempt_merge_pull_request
from scripts.pr_command_gate.models import (
    CI_STATUS_CONTEXT,
    BranchDeleteOutcome,
    GitHubApiError,
    MergeOutcome,
)
from tests.scripts.pr_command_gate.helpers import sample_ctx


def test_attempt_merge_pull_request_edge_cases():
    ctx = sample_ctx()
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


def test_attempt_delete_pr_head_branch_edge_cases():
    ctx = sample_ctx()

    def make_pr(
        *,
        head_ref: str = "feat/fix#42",
        head_repo: Any = "__default__",
        base_ref: str = "main",
        base_default_branch: str | None = "main",
    ) -> dict[str, Any]:
        head: dict[str, Any] = {"ref": head_ref}
        if head_repo == "__default__":
            head["repo"] = {"full_name": ctx.repo, "default_branch": "main"}
        elif head_repo != "__omit__":
            head["repo"] = head_repo
        base_repo: dict[str, Any] = {}
        if base_default_branch is not None:
            base_repo["default_branch"] = base_default_branch
        return {"head": head, "base": {"ref": base_ref, "repo": base_repo}}

    # Same-repo branch with slash and '#' encodes ?base= fully and preserves '/' in DELETE ref path.
    delete_calls: list[tuple[str, str]] = []

    def fake_delete_ok(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        delete_calls.append((method, url))
        if method == "GET":
            return []
        return None

    outcome = attempt_delete_pr_head_branch(ctx=ctx, pr_data=make_pr(), request_fn=fake_delete_ok)
    assert outcome == BranchDeleteOutcome(state="deleted", branch="feat/fix#42")
    assert delete_calls == [
        ("GET", "https://api.github.com/repos/nathanchica/grouchibot/pulls?state=open&base=feat%2Ffix%2342&per_page=1"),
        ("DELETE", "https://api.github.com/repos/nathanchica/grouchibot/git/refs/heads/feat/fix%2342"),
    ]

    # HTTP 422 "Reference does not exist" and HTTP 404 both return already_deleted.
    for status_code, msg in (
        (422, "Reference does not exist"),
        (404, "Not Found"),
    ):

        def fake_already_deleted(
            *,
            url: str,
            token: str,
            method: str = "GET",
            payload: dict[str, Any] | None = None,
            _status: int = status_code,
            _msg: str = msg,
        ) -> Any:
            if method == "GET":
                return []
            raise GitHubApiError(
                message=f'GitHub API DELETE {url} failed with HTTP {_status}: {{"message": "{_msg}"}}',
                status_code=_status,
            )

        assert attempt_delete_pr_head_branch(
            ctx=ctx,
            pr_data=make_pr(head_ref="chore/cleanup"),
            request_fn=fake_already_deleted,
        ) == BranchDeleteOutcome(state="already_deleted", branch="chore/cleanup")

    def fail_if_called(**_: Any) -> Any:
        raise AssertionError("must not call GitHub API")

    # Fork PR and deleted fork repository both skip deletion with zero API calls.
    assert attempt_delete_pr_head_branch(
        ctx=ctx,
        pr_data=make_pr(head_repo={"full_name": "other-user/grouchibot", "default_branch": "main"}),
        request_fn=fail_if_called,
    ) == BranchDeleteOutcome(state="skipped_fork", branch="feat/fix#42")
    assert attempt_delete_pr_head_branch(
        ctx=ctx,
        pr_data=make_pr(head_repo=None),
        request_fn=fail_if_called,
    ) == BranchDeleteOutcome(state="skipped_fork", branch="feat/fix#42")

    # Protected branches (base.ref, default_branch, and fallback "main") skip deletion with zero API calls.
    assert attempt_delete_pr_head_branch(
        ctx=ctx,
        pr_data=make_pr(head_ref="release/1.0", base_ref="release/1.0"),
        request_fn=fail_if_called,
    ) == BranchDeleteOutcome(state="skipped_protected", branch="release/1.0")
    assert attempt_delete_pr_head_branch(
        ctx=ctx,
        pr_data=make_pr(
            head_ref="develop",
            head_repo={"full_name": ctx.repo, "default_branch": "develop"},
            base_ref="release/1.0",
            base_default_branch=None,
        ),
        request_fn=fail_if_called,
    ) == BranchDeleteOutcome(state="skipped_protected", branch="develop")
    assert attempt_delete_pr_head_branch(
        ctx=ctx,
        pr_data=make_pr(
            head_ref="main",
            head_repo={"full_name": ctx.repo},
            base_ref="release/1.0",
            base_default_branch=None,
        ),
        request_fn=fail_if_called,
    ) == BranchDeleteOutcome(state="skipped_protected", branch="main")

    # Open dependent PR targeting head.ref skips deletion without issuing DELETE.
    dependent_calls: list[tuple[str, str]] = []

    def fake_has_dependent(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        dependent_calls.append((method, url))
        if method == "DELETE":
            raise AssertionError("must not delete branch with dependent open PR")
        return [{"number": 99}]

    assert attempt_delete_pr_head_branch(
        ctx=ctx,
        pr_data=make_pr(head_ref="feat/base"),
        request_fn=fake_has_dependent,
    ) == BranchDeleteOutcome(state="skipped_dependent_pr", branch="feat/base")
    assert len(dependent_calls) == 1
    assert dependent_calls[0][0] == "GET"

    # Dependent PR lookup API error and non-list payload return failed without issuing DELETE.
    def fake_dep_error(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        if method == "DELETE":
            raise AssertionError("must not delete branch when dependent PR lookup failed")
        raise GitHubApiError(
            message='GitHub API GET failed with HTTP 500: {"message": "Internal error"}',
            status_code=500,
        )

    assert attempt_delete_pr_head_branch(
        ctx=ctx,
        pr_data=make_pr(head_ref="feat/dep-err"),
        request_fn=fake_dep_error,
    ) == BranchDeleteOutcome(state="failed", branch="feat/dep-err", detail="Internal error")

    def fake_dep_bad_payload(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        if method == "DELETE":
            raise AssertionError("must not delete branch on malformed dependent PR payload")
        return {"unexpected": True}

    bad_payload_outcome = attempt_delete_pr_head_branch(
        ctx=ctx,
        pr_data=make_pr(head_ref="feat/dep-bad"),
        request_fn=fake_dep_bad_payload,
    )
    assert bad_payload_outcome == BranchDeleteOutcome(
        state="failed",
        branch="feat/dep-bad",
        detail="Unexpected response while checking dependent pull requests.",
    )

    # DELETE failure (e.g. branch protection rule) returns failed without raising.
    def fake_delete_forbidden(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        if method == "GET":
            return []
        raise GitHubApiError(
            message='GitHub API DELETE failed with HTTP 403: {"message": "Resource not accessible by integration"}',
            status_code=403,
        )

    assert attempt_delete_pr_head_branch(
        ctx=ctx,
        pr_data=make_pr(head_ref="feat/protected-rule"),
        request_fn=fake_delete_forbidden,
    ) == BranchDeleteOutcome(
        state="failed",
        branch="feat/protected-rule",
        detail="Resource not accessible by integration",
    )

    # Missing head.ref or missing "repo" key returns None with zero API calls.
    assert attempt_delete_pr_head_branch(ctx=ctx, pr_data={"head": {}}, request_fn=fail_if_called) is None
    assert (
        attempt_delete_pr_head_branch(
            ctx=ctx,
            pr_data=make_pr(head_repo="__omit__"),
            request_fn=fail_if_called,
        )
        is None
    )

    # Invalid branch names fail closed with zero API calls.
    for bad_branch in ("../main", "/leading", "has space", ".", "feat/."):
        assert attempt_delete_pr_head_branch(
            ctx=ctx,
            pr_data=make_pr(head_ref=bad_branch),
            request_fn=fail_if_called,
        ) == BranchDeleteOutcome(state="failed", branch=bad_branch, detail="Invalid branch name.")


def test_attempt_merge_pull_request_deletes_head_branch():
    ctx = sample_ctx()
    head_sha = "abcdef0123456789abcdef0123456789abcdef01"
    merge_sha = "3333333333333333333333333333333333333333"
    full_pr = {
        "state": "open",
        "merged": False,
        "draft": False,
        "head": {
            "sha": head_sha,
            "ref": "feat/auto-cleanup",
            "repo": {"full_name": ctx.repo, "default_branch": "main"},
        },
        "base": {"ref": "main", "repo": {"default_branch": "main"}},
    }

    # Successful merge + branch delete returns merged outcome with deleted branch detail.
    calls: list[tuple[str, str]] = []

    def fake_merge_and_delete(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        calls.append((method, url))
        if url.endswith("/pulls/12"):
            return full_pr
        if f"/commits/{head_sha}/status" in url:
            return {"statuses": []}
        if url.endswith("/pulls/12/merge"):
            return {"merged": True, "sha": merge_sha}
        if "pulls?state=open&base=feat%2Fauto-cleanup" in url:
            return []
        if method == "DELETE" and url.endswith("/git/refs/heads/feat/auto-cleanup"):
            return None
        raise AssertionError(f"unexpected call: {method} {url}")

    ok_outcome = attempt_merge_pull_request(
        ctx=ctx,
        pr_number=12,
        sha=head_sha,
        request_fn=fake_merge_and_delete,
    )
    assert ok_outcome == MergeOutcome(
        state="merged",
        detail=merge_sha,
        branch_delete=BranchDeleteOutcome(state="deleted", branch="feat/auto-cleanup"),
    )
    assert calls[-1] == (
        "DELETE",
        "https://api.github.com/repos/nathanchica/grouchibot/git/refs/heads/feat/auto-cleanup",
    )

    # Branch delete failure after a completed merge still reports state="merged".
    def fake_merge_ok_delete_fail(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        if url.endswith("/pulls/12"):
            return full_pr
        if f"/commits/{head_sha}/status" in url:
            return {"statuses": []}
        if url.endswith("/pulls/12/merge"):
            return {"merged": True, "sha": merge_sha}
        if "pulls?state=open&base=feat%2Fauto-cleanup" in url:
            return []
        if method == "DELETE":
            raise GitHubApiError(
                message='GitHub API DELETE failed with HTTP 422: {"message": "Cannot delete protected branch"}',
                status_code=422,
            )
        raise AssertionError(f"unexpected call: {method} {url}")

    partial_outcome = attempt_merge_pull_request(
        ctx=ctx,
        pr_number=12,
        sha=head_sha,
        request_fn=fake_merge_ok_delete_fail,
    )
    assert partial_outcome == MergeOutcome(
        state="merged",
        detail=merge_sha,
        branch_delete=BranchDeleteOutcome(
            state="failed",
            branch="feat/auto-cleanup",
            detail="Cannot delete protected branch",
        ),
    )


def test_branch_delete_handles_json_decode_errors():
    ctx = sample_ctx()
    pr_data = {
        "head": {
            "ref": "feat/bad-json",
            "repo": {"full_name": ctx.repo, "default_branch": "main"},
        },
        "base": {"ref": "main", "repo": {"default_branch": "main"}},
    }

    # attempt_delete_pr_head_branch catches direct json.JSONDecodeError on both GET and DELETE.
    def fake_dep_json_error(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        raise json.JSONDecodeError("Expecting value", "<html>", 0)

    dep_err = attempt_delete_pr_head_branch(ctx=ctx, pr_data=pr_data, request_fn=fake_dep_json_error)
    assert dep_err is not None
    assert dep_err.state == "failed"
    assert dep_err.branch == "feat/bad-json"
    assert "Invalid JSON response while checking dependent pull requests" in dep_err.detail

    def fake_delete_json_error(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        if method == "GET":
            return []
        raise json.JSONDecodeError("Expecting value", "<html>", 0)

    del_err = attempt_delete_pr_head_branch(ctx=ctx, pr_data=pr_data, request_fn=fake_delete_json_error)
    assert del_err is not None
    assert del_err.state == "failed"
    assert del_err.branch == "feat/bad-json"
    assert "Invalid JSON response while deleting branch" in del_err.detail

"""PR status notification handlers for deploy, docs publish, and CI test workflows."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from scripts.pr_command_gate.formatting import (
    build_deploy_failure_body,
    build_docs_notification_body,
    build_tests_notification_body,
)
from scripts.pr_command_gate.github_api import (
    github_api_json,
    is_status_owned_by_other_run,
    post_issue_comment,
    set_commit_status,
)
from scripts.pr_command_gate.merge import attempt_merge_pull_request
from scripts.pr_command_gate.models import (
    CI_STATUS_CONTEXT,
    SHORT_SHA_LENGTH,
    CommitStatusState,
    GitHubContext,
    MergeOutcome,
    build_run_url,
    normalize_commit_sha,
)


def _map_ci_result_to_status(ci_result: str) -> tuple[CommitStatusState, str]:
    normalized = ci_result.strip().lower()
    if normalized == "success":
        return ("success", "Ruff, Pyright, and pytest passed.")
    if normalized == "cancelled":
        return ("error", "CI run was cancelled. Re-run !run-tests.")
    if normalized == "skipped":
        return ("error", "CI run was skipped (cancelled before starting). Re-run !run-tests.")
    return ("failure", "CI checks failed. See workflow logs.")


def notify_deploy_failure(
    *,
    ctx: GitHubContext,
    pr_number: int,
    ci_result: str,
    deploy_result: str,
    request_fn: Callable[..., Any] = github_api_json,
) -> None:
    """Post a deploy failure comment on `pr_number`."""
    body = build_deploy_failure_body(ctx=ctx, ci_result=ci_result, deploy_result=deploy_result)
    post_issue_comment(ctx=ctx, pr_number=pr_number, body=body, request_fn=request_fn)


def notify_docs_result(
    *,
    ctx: GitHubContext,
    pr_number: int,
    docs_result: str,
    docs_configured: bool,
    docs_base_url: str,
    request_fn: Callable[..., Any] = github_api_json,
) -> None:
    """Post a public docs workflow outcome comment on `pr_number`."""
    body = build_docs_notification_body(
        ctx=ctx,
        docs_result=docs_result,
        docs_configured=docs_configured,
        docs_base_url=docs_base_url,
    )
    post_issue_comment(ctx=ctx, pr_number=pr_number, body=body, request_fn=request_fn)


def notify_tests_result(
    *,
    ctx: GitHubContext,
    pr_number: int,
    ci_result: str,
    target_sha: str = "",
    merge_on_green: bool = False,
    request_fn: Callable[..., Any] = github_api_json,
) -> None:
    """Publish the `ci/run-tests` status on `target_sha` (when owned by this run), optionally merge, and comment."""
    resolved_target_sha = normalize_commit_sha(target_sha, purpose="CI status update") if target_sha.strip() else ""
    status_superseded = False
    if resolved_target_sha:
        current_run_url = build_run_url(ctx=ctx)
        status_superseded, owner_url = is_status_owned_by_other_run(
            ctx=ctx,
            sha=resolved_target_sha,
            request_fn=request_fn,
        )
        # Do not overwrite ci/run-tests if a different workflow run has taken ownership of this commit.
        if status_superseded:
            print(
                f"Skipping '{CI_STATUS_CONTEXT}' status update for {resolved_target_sha[:SHORT_SHA_LENGTH]}: "
                f"owned by {owner_url} instead of {current_run_url}."
            )
        else:
            status_state, status_description = _map_ci_result_to_status(ci_result)
            # Update the commit status before commenting or merging so the merge gate updates cleanly.
            set_commit_status(
                ctx=ctx,
                sha=resolved_target_sha,
                state=status_state,
                description=status_description,
                request_fn=request_fn,
            )

    merge_outcome: MergeOutcome | None = None
    if merge_on_green and ci_result.strip().lower() == "success":
        if status_superseded:
            merge_outcome = MergeOutcome(state="skipped_superseded")
        elif not resolved_target_sha:
            merge_outcome = MergeOutcome(state="skipped_no_sha")
        else:
            merge_outcome = attempt_merge_pull_request(
                ctx=ctx,
                pr_number=pr_number,
                sha=resolved_target_sha,
                request_fn=request_fn,
            )

    body = build_tests_notification_body(
        ctx=ctx,
        ci_result=ci_result,
        target_sha=resolved_target_sha,
        merge_outcome=merge_outcome,
    )
    if status_superseded:
        body = (
            f"{body}\n\n_Note: `{CI_STATUS_CONTEXT}` was left unchanged because another workflow run "
            "owns the current status for this commit._"
        )
    post_issue_comment(ctx=ctx, pr_number=pr_number, body=body, request_fn=request_fn)

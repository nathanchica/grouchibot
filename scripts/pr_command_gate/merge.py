"""Auto-merge and post-merge head branch cleanup helpers."""

from __future__ import annotations

import json
import time
import urllib.parse
from collections.abc import Callable
from typing import Any

from scripts.pr_command_gate.github_api import (
    extract_github_error_message,
    fetch_pull_request,
    github_api_json,
    is_status_owned_by_other_run,
)
from scripts.pr_command_gate.models import (
    DEFAULT_TARGET_BRANCH,
    MAX_ATTEMPTS,
    MERGE_STATUS_PROPAGATION_BACKOFF_SECONDS,
    SHORT_SHA_LENGTH,
    BranchDeleteOutcome,
    GitHubApiError,
    GitHubContext,
    MergeOutcome,
    normalize_commit_sha,
)


def _is_safe_branch_name(branch: str) -> bool:
    """Return True if `branch` is safe to interpolate into a GitHub branch ref URL."""
    if not branch or branch != branch.strip():
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in branch):
        return False
    return not (
        branch.startswith("/")
        or branch.endswith("/")
        or "//" in branch
        or ".." in branch
        or "\\" in branch
        or "." in branch.split("/")
    )


def _collect_protected_branch_names(*, pr_data: dict[str, Any], head_repo: dict[str, Any]) -> set[str]:
    """Collect base and default branch names that must never be deleted after merging."""
    protected: set[str] = set()
    has_default_branch = False

    base_data = pr_data.get("base")
    if isinstance(base_data, dict):
        raw_base_ref = base_data.get("ref")
        if isinstance(raw_base_ref, str) and raw_base_ref.strip():
            protected.add(raw_base_ref.strip())

        base_repo = base_data.get("repo")
        if isinstance(base_repo, dict):
            raw_base_default = base_repo.get("default_branch")
            if isinstance(raw_base_default, str) and raw_base_default.strip():
                protected.add(raw_base_default.strip())
                has_default_branch = True

    raw_head_default = head_repo.get("default_branch")
    if isinstance(raw_head_default, str) and raw_head_default.strip():
        protected.add(raw_head_default.strip())
        has_default_branch = True

    # Fall back to the default target branch when repo metadata omits default_branch.
    if not has_default_branch:
        protected.add(DEFAULT_TARGET_BRANCH)

    return protected


def attempt_delete_pr_head_branch(
    *,
    ctx: GitHubContext,
    pr_data: dict[str, Any],
    request_fn: Callable[..., Any] = github_api_json,
) -> BranchDeleteOutcome | None:
    """Delete a merged PR's head branch when it belongs to this repo and is safe to remove."""
    head_data = pr_data.get("head")
    if not isinstance(head_data, dict):
        return None

    raw_head_ref = head_data.get("ref")
    if not isinstance(raw_head_ref, str) or not raw_head_ref.strip():
        return None

    # Require explicit head repository metadata so we never guess branch ownership.
    if "repo" not in head_data:
        return None

    head_repo = head_data["repo"]
    if head_repo is None:
        return BranchDeleteOutcome(state="skipped_fork", branch=raw_head_ref.strip())
    if not isinstance(head_repo, dict):
        return None

    raw_repo_name = head_repo.get("full_name")
    if not isinstance(raw_repo_name, str) or not raw_repo_name.strip():
        return None
    if raw_repo_name.strip().lower() != ctx.repo.strip().lower():
        return BranchDeleteOutcome(state="skipped_fork", branch=raw_head_ref.strip())

    # Reject unsafe branch names before building GitHub API URLs.
    if not _is_safe_branch_name(raw_head_ref):
        return BranchDeleteOutcome(state="failed", branch=raw_head_ref.strip(), detail="Invalid branch name.")

    # Never delete base or default branches.
    protected_branches = _collect_protected_branch_names(pr_data=pr_data, head_repo=head_repo)
    if raw_head_ref in protected_branches:
        return BranchDeleteOutcome(state="skipped_protected", branch=raw_head_ref)

    # Check for stacked open PRs targeting this branch so deleting it does not auto-close them.
    encoded_base = urllib.parse.quote(raw_head_ref, safe="")
    dependent_url = f"{ctx.api_url}/repos/{ctx.repo}/pulls?state=open&base={encoded_base}&per_page=1"
    try:
        dependent_prs = request_fn(url=dependent_url, token=ctx.token, method="GET")
    except GitHubApiError as exc:
        return BranchDeleteOutcome(
            state="failed",
            branch=raw_head_ref,
            detail=extract_github_error_message(exc),
        )
    except json.JSONDecodeError as exc:
        return BranchDeleteOutcome(
            state="failed",
            branch=raw_head_ref,
            detail=f"Invalid JSON response while checking dependent pull requests: {exc}",
        )
    if not isinstance(dependent_prs, list):
        return BranchDeleteOutcome(
            state="failed",
            branch=raw_head_ref,
            detail="Unexpected response while checking dependent pull requests.",
        )
    if dependent_prs:
        return BranchDeleteOutcome(state="skipped_dependent_pr", branch=raw_head_ref)

    # Preserve slash separators for GitHub's Git Refs wildcard route while encoding special characters.
    encoded_ref = urllib.parse.quote(raw_head_ref, safe="/")
    delete_url = f"{ctx.api_url}/repos/{ctx.repo}/git/refs/heads/{encoded_ref}"
    try:
        request_fn(url=delete_url, token=ctx.token, method="DELETE")
    except GitHubApiError as exc:
        error_message = extract_github_error_message(exc)
        if exc.status_code == 404 or (exc.status_code == 422 and "reference does not exist" in error_message.lower()):
            return BranchDeleteOutcome(state="already_deleted", branch=raw_head_ref)
        return BranchDeleteOutcome(state="failed", branch=raw_head_ref, detail=error_message)
    except json.JSONDecodeError as exc:
        return BranchDeleteOutcome(
            state="failed",
            branch=raw_head_ref,
            detail=f"Invalid JSON response while deleting branch: {exc}",
        )

    return BranchDeleteOutcome(state="deleted", branch=raw_head_ref)


def attempt_merge_pull_request(
    *,
    ctx: GitHubContext,
    pr_number: int,
    sha: str,
    request_fn: Callable[..., Any] = github_api_json,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> MergeOutcome:
    """Attempt to merge `pr_number` at the exact tested commit `sha` using a merge commit."""
    normalized_sha = normalize_commit_sha(sha, purpose="auto-merge")

    # Fetch fresh PR state so draft, closed, or moved PRs fail cleanly without calling PUT /merge.
    try:
        resolved_pr = fetch_pull_request(ctx=ctx, pr_number=pr_number, request_fn=request_fn)
    except GitHubApiError as exc:
        return MergeOutcome(state="failed", detail=extract_github_error_message(exc))

    pr_state = str(resolved_pr.get("state") or "").strip().lower()
    is_merged = bool(resolved_pr.get("merged")) and bool(resolved_pr.get("merged_at"))
    if pr_state != "open" or is_merged:
        return MergeOutcome(state="skipped_not_open")
    if bool(resolved_pr.get("draft")):
        return MergeOutcome(state="skipped_draft")

    head_data = resolved_pr.get("head")
    head_sha = head_data.get("sha") if isinstance(head_data, dict) else None
    if isinstance(head_sha, str) and head_sha.strip() and head_sha.strip().lower() != normalized_sha:
        return MergeOutcome(
            state="failed",
            detail=(
                f"PR head moved from `{normalized_sha[:SHORT_SHA_LENGTH]}` to `{head_sha.strip()[:SHORT_SHA_LENGTH]}`"
            ),
        )

    url = f"{ctx.api_url}/repos/{ctx.repo}/pulls/{pr_number}/merge"
    payload = {"sha": normalized_sha, "merge_method": "merge"}

    # Retry briefly if GitHub has not yet propagated the required ci/run-tests status we just posted.
    for attempt in range(1, MAX_ATTEMPTS + 1):
        # Re-check ownership right before each PUT /merge so a newly started run cannot be bypassed.
        try:
            superseded, owner_url = is_status_owned_by_other_run(
                ctx=ctx,
                sha=normalized_sha,
                request_fn=request_fn,
            )
        except GitHubApiError as exc:
            return MergeOutcome(state="failed", detail=extract_github_error_message(exc))
        if superseded:
            print(
                f"Skipping auto-merge for PR #{pr_number} ({normalized_sha[:SHORT_SHA_LENGTH]}): "
                f"status owned by {owner_url}."
            )
            return MergeOutcome(state="skipped_superseded")

        try:
            data = request_fn(url=url, token=ctx.token, method="PUT", payload=payload)
        except GitHubApiError as exc:
            error_message = extract_github_error_message(exc)
            is_status_propagation_lag = exc.status_code == 405 and "required status check" in error_message.lower()
            if is_status_propagation_lag and attempt < MAX_ATTEMPTS:
                sleep_fn(MERGE_STATUS_PROPAGATION_BACKOFF_SECONDS)
                continue
            return MergeOutcome(state="failed", detail=error_message)

        if isinstance(data, dict) and data.get("merged") is True:
            merge_sha = str(data.get("sha") or "").strip()
            # Clean up the PR head branch on a best-effort basis without failing the completed merge.
            branch_delete = attempt_delete_pr_head_branch(ctx=ctx, pr_data=resolved_pr, request_fn=request_fn)
            return MergeOutcome(state="merged", detail=merge_sha, branch_delete=branch_delete)
        message = data.get("message") if isinstance(data, dict) else None
        return MergeOutcome(
            state="failed",
            detail=str(message).strip() if message else "GitHub declined to merge.",
        )

    return MergeOutcome(state="failed", detail="Exhausted merge attempts.")

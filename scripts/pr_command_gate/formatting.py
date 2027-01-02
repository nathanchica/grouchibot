"""Markdown formatting helpers for PR command gate and status notification comments."""

from __future__ import annotations

import re
from typing import assert_never

from scripts.pr_command_gate.models import (
    CI_STATUS_CONTEXT,
    SHORT_SHA_LENGTH,
    BranchDeleteOutcome,
    CommitStatusSnapshot,
    GitHubContext,
    MergeOutcome,
    build_run_url,
)


def _format_markdown_code_span(value: str) -> str:
    """Wrap `value` in a CommonMark-safe inline code span so backticks or newlines cannot break Markdown."""
    single_line = " ".join(value.split())
    longest_backtick_run = max((len(match.group(0)) for match in re.finditer(r"`+", single_line)), default=0)
    fence = "`" * (longest_backtick_run + 1)
    # Pad with spaces when the content starts or ends with a backtick so CommonMark preserves them verbatim.
    if single_line.startswith("`") or single_line.endswith("`"):
        return f"{fence} {single_line} {fence}"
    return f"{fence}{single_line}{fence}"


def _format_branch_delete_suffix(branch_delete: BranchDeleteOutcome) -> str:
    """Format the branch-cleanup suffix appended to a successful auto-merge line."""
    clean_branch = branch_delete.branch.strip()
    branch_span = _format_markdown_code_span(clean_branch) if clean_branch else ""
    match branch_delete.state:
        case "deleted":
            return f" and deleted branch {branch_span}"
        case "already_deleted":
            return f" (branch {branch_span} was already deleted)"
        case "skipped_fork":
            return f" (kept fork branch {branch_span})" if branch_span else " (kept fork branch)"
        case "skipped_protected":
            return f" (kept protected branch {branch_span})"
        case "skipped_dependent_pr":
            return f" (kept branch {branch_span} because another open PR targets it)"
        case "failed":
            detail = branch_delete.detail.strip() or "Branch could not be deleted."
            detail_span = _format_markdown_code_span(detail)
            return f" (failed to delete branch {branch_span}: {detail_span})"
        case _ as unreachable:
            assert_never(unreachable)


def _format_merge_outcome_line(merge_outcome: MergeOutcome) -> str:
    """Format a single markdown bullet summarizing an auto-merge attempt."""
    match merge_outcome.state:
        case "merged":
            base_summary = (
                f"Merged as `{merge_outcome.detail[:SHORT_SHA_LENGTH]}`" if merge_outcome.detail else "Merged"
            )
            if merge_outcome.branch_delete is not None:
                base_summary = f"{base_summary}{_format_branch_delete_suffix(merge_outcome.branch_delete)}"
            return f"- **Auto-Merge:** {base_summary}."
        case "skipped_draft":
            return "- **Auto-Merge:** Skipped because the PR is a draft."
        case "skipped_not_open":
            return "- **Auto-Merge:** Skipped because the PR is no longer open."
        case "skipped_superseded":
            return "- **Auto-Merge:** Skipped because another workflow run owns the current status for this commit."
        case "skipped_no_sha":
            return "- **Auto-Merge:** Skipped because no PR head commit SHA was provided."
        case "failed":
            detail = merge_outcome.detail.strip() or "Merge could not be completed."
            return f"- **Auto-Merge:** Failed ({detail})."
        case _ as unreachable:
            assert_never(unreachable)


def build_run_link(*, ctx: GitHubContext) -> str | None:
    """Return a markdown link to the current GitHub Actions run, or None when unset."""
    run_url = build_run_url(ctx=ctx)
    if run_url is None:
        return None
    run_label = f"Run #{ctx.run_number}" if ctx.run_number else "View workflow run"
    if ctx.run_attempt and ctx.run_attempt != "1":
        run_label = f"{run_label} (attempt {ctx.run_attempt})"
    return f"[{run_label}]({run_url})"


def build_commit_link(*, ctx: GitHubContext, sha: str | None = None) -> str | None:
    """Return a markdown link to a short commit SHA in `ctx.repo`, or None when empty."""
    resolved_sha = (sha if sha is not None else ctx.sha).strip()
    if not resolved_sha:
        return None
    short_sha = resolved_sha[:SHORT_SHA_LENGTH]
    commit_url = f"{ctx.server_url}/{ctx.repo}/commit/{resolved_sha}"
    return f"[`{short_sha}`]({commit_url})"


def build_missing_ci_reason(
    *,
    ctx: GitHubContext,
    head_sha: str,
    status: CommitStatusSnapshot | None,
) -> str:
    """Explain why `!deploy` cannot proceed based on the PR head commit's `ci/run-tests` status."""
    commit_link = build_commit_link(ctx=ctx, sha=head_sha) or f"`{head_sha[:SHORT_SHA_LENGTH]}`"
    run_suffix = f" ([latest run]({status.target_url}))" if status and status.target_url else ""

    if status is None:
        return (
            f"Required status check `{CI_STATUS_CONTEXT}` was not found for PR head commit {commit_link}. "
            "Run `!run-tests` on pull requests before merging, or run the Deploy workflow manually via "
            "GitHub Actions (`workflow_dispatch`) if this PR was intentionally merged without `!run-tests`."
        )
    state_label = status.state or "unknown"
    if state_label == "pending":
        return (
            f"Required status check `{CI_STATUS_CONTEXT}` is still `pending` for PR head commit {commit_link}"
            f"{run_suffix}. Wait for it to pass before running `!deploy`, or run the Deploy workflow "
            "manually via GitHub Actions (`workflow_dispatch`) if the status check is stuck."
        )
    return (
        f"Required status check `{CI_STATUS_CONTEXT}` is `{state_label}` for PR head commit {commit_link}"
        f"{run_suffix}. Fix the failure in a follow-up PR and run `!run-tests` there before merging and "
        "running `!deploy` on that PR, or run the Deploy workflow manually via GitHub Actions "
        "(`workflow_dispatch`) if you only need to re-run checks and deploy `main`."
    )


def build_deploy_failure_body(*, ctx: GitHubContext, ci_result: str, deploy_result: str) -> str:
    """Format the PR comment announcing a failed CI or production deploy run."""
    lines = [
        "### ❌ Production Deploy Failed",
        "",
        "The requested deploy did not complete successfully.",
        "",
    ]
    commit_link = build_commit_link(ctx=ctx)
    if commit_link:
        lines.append(f"- **Commit:** {commit_link}")
    lines.append(f"- **CI Job:** `{ci_result or 'unknown'}`")
    lines.append(f"- **Deploy Job:** `{deploy_result or 'unknown'}`")
    run_link = build_run_link(ctx=ctx)
    if run_link:
        lines.append(f"- **Workflow Run:** {run_link}")
    return "\n".join(lines)


def build_docs_notification_body(
    *,
    ctx: GitHubContext,
    docs_result: str,
    docs_configured: bool,
    docs_base_url: str,
) -> str:
    """Return the comment body for a public docs publish workflow result."""
    normalized_result = docs_result.strip().lower()
    commit_link = build_commit_link(ctx=ctx)
    run_link = build_run_link(ctx=ctx)

    if normalized_result == "success" and docs_configured:
        lines = [
            "### ✅ Public Docs Published",
            "",
            "Updated public documentation has been deployed to Cloudflare Pages.",
            "",
        ]
        if commit_link:
            lines.append(f"- **Commit:** {commit_link}")
        clean_url = docs_base_url.strip()
        if clean_url:
            lines.append(f"- **Site URL:** {clean_url}")
        if run_link:
            lines.append(f"- **Workflow Run:** {run_link}")
        return "\n".join(lines)

    if normalized_result == "success" and not docs_configured:
        lines = [
            "### \u2139\ufe0f Public Docs Publish Skipped",
            "",
            "Cloudflare Pages secrets/variables are not configured for this repository, so publishing was skipped.",
            "",
        ]
        if run_link:
            lines.append(f"- **Workflow Run:** {run_link}")
        return "\n".join(lines)

    lines = [
        "### ❌ Public Docs Publish Failed",
        "",
        "Publishing public documentation did not complete successfully.",
        "",
    ]
    if commit_link:
        lines.append(f"- **Commit:** {commit_link}")
    if run_link:
        lines.append(f"- **Workflow Run:** {run_link}")
    return "\n".join(lines)


def build_docs_only_tests_body(
    *,
    ctx: GitHubContext,
    target_sha: str,
    merge_outcome: MergeOutcome | None = None,
) -> str:
    """Return the comment body when `!run-tests` skips CI for a docs-only PR."""
    commit_link = build_commit_link(ctx=ctx, sha=target_sha)
    run_link = build_run_link(ctx=ctx)
    lines = [
        "### ✅ CI Checks Skipped (Docs Only)",
        "",
        f"This PR only changes markdown documentation files, so `{CI_STATUS_CONTEXT}` was marked `success` "
        "without running Ruff, Pyright, or `pytest`.",
        "",
    ]
    if commit_link:
        lines.append(f"- **Commit:** {commit_link}")
    if merge_outcome is not None:
        lines.append(_format_merge_outcome_line(merge_outcome))
    if run_link:
        lines.append(f"- **Workflow Run:** {run_link}")
    return "\n".join(lines)


def build_tests_notification_body(
    *,
    ctx: GitHubContext,
    ci_result: str,
    target_sha: str = "",
    merge_outcome: MergeOutcome | None = None,
) -> str:
    """Return the comment body for a PR CI test run result."""
    normalized_result = ci_result.strip().lower()
    commit_link = build_commit_link(ctx=ctx, sha=target_sha or ctx.sha)
    run_link = build_run_link(ctx=ctx)

    if normalized_result == "success":
        lines = [
            "### ✅ CI Checks Passed",
            "",
            "Ruff lint/format checks, Pyright type checks, and `pytest` passed.",
            "",
        ]
        if commit_link:
            lines.append(f"- **Commit:** {commit_link}")
        if merge_outcome is not None:
            lines.append(_format_merge_outcome_line(merge_outcome))
        if run_link:
            lines.append(f"- **Workflow Run:** {run_link}")
        return "\n".join(lines)

    if normalized_result in {"cancelled", "skipped"}:
        detail = (
            "The requested CI run was cancelled before it started. Re-run `!run-tests` to update the status check."
            if normalized_result == "skipped"
            else "The requested CI run was cancelled. Re-run `!run-tests` to update the status check."
        )
        lines = [
            "### ⚠️ CI Checks Cancelled",
            "",
            detail,
            "",
        ]
        if commit_link:
            lines.append(f"- **Commit:** {commit_link}")
        if run_link:
            lines.append(f"- **Workflow Run:** {run_link}")
        return "\n".join(lines)

    lines = [
        "### ❌ CI Checks Failed",
        "",
        "The requested CI run did not complete successfully.",
        "",
    ]
    if commit_link:
        lines.append(f"- **Commit:** {commit_link}")
    lines.append(f"- **CI Job:** `{normalized_result or 'unknown'}`")
    if run_link:
        lines.append(f"- **Workflow Run:** {run_link}")
    return "\n".join(lines)

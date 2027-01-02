"""Authorization and eligibility evaluation for PR comment commands."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from scripts.pr_command_gate.commands import parse_pr_command
from scripts.pr_command_gate.docs_only import is_docs_only_pr
from scripts.pr_command_gate.formatting import (
    build_commit_link,
    build_docs_only_tests_body,
    build_missing_ci_reason,
)
from scripts.pr_command_gate.github_api import (
    add_comment_reaction,
    check_collaborator_permission,
    fetch_commit_status,
    fetch_pull_request,
    github_api_json,
    is_in_flight_ci_status,
    post_issue_comment,
    set_commit_status,
)
from scripts.pr_command_gate.merge import attempt_merge_pull_request
from scripts.pr_command_gate.models import (
    CI_STATUS_CONTEXT,
    COMMIT_SHA_PATTERN,
    DEFAULT_TARGET_BRANCH,
    DOCS_ONLY_STATUS_DESCRIPTION,
    SHORT_SHA_LENGTH,
    GateResult,
    GitHubApiError,
    GitHubContext,
    MergeOutcome,
    ParsedCommand,
)


def _extract_pr_head_sha(*, pr_data: dict[str, Any], pr_number: int) -> str:
    head_data = pr_data.get("head")
    raw_head_sha = head_data.get("sha") if isinstance(head_data, dict) else None
    head_sha = raw_head_sha.strip() if isinstance(raw_head_sha, str) else ""
    if not COMMIT_SHA_PATTERN.fullmatch(head_sha):
        raise GitHubApiError(message=f"Pull request #{pr_number} metadata missing valid head commit SHA.")
    return head_sha.lower()


def _evaluate_run_tests_gate(
    *,
    ctx: GitHubContext,
    parsed: ParsedCommand,
    comment_id: int | None,
    pr_number: int,
    pr_data: dict[str, Any],
    is_merged: bool,
    request_fn: Callable[..., Any],
) -> GateResult:
    pr_state = str(pr_data.get("state") or "").strip().lower()
    if pr_state != "open":
        add_comment_reaction(ctx=ctx, comment_id=comment_id, content="confused", request_fn=request_fn)
        if is_merged:
            reason_line = (
                "This PR has already been merged. `!run-tests` only runs on open pull requests "
                "(comment `!deploy` if `ci/run-tests` already passed on this PR's head commit, "
                "or run Run Tests / Deploy manually from GitHub Actions)."
            )
        else:
            reason_line = "This PR is closed. Reopen the PR before running `!run-tests`."
        post_issue_comment(
            ctx=ctx,
            pr_number=pr_number,
            body=f"### Cannot run `!run-tests`\n\n{reason_line}",
            request_fn=request_fn,
        )
        return GateResult(should_run=False, pr_number=pr_number, reason="pr_not_open")

    # Pin CI to the exact PR head SHA observed here so a later push cannot swap tested code.
    normalized_sha = _extract_pr_head_sha(pr_data=pr_data, pr_number=pr_number)
    target_ref = f"refs/pull/{pr_number}/head"

    # Reject duplicate !run-tests comments while another run for this commit is still active.
    existing_status = fetch_commit_status(
        ctx=ctx,
        sha=normalized_sha,
        context=CI_STATUS_CONTEXT,
        request_fn=request_fn,
    )
    if is_in_flight_ci_status(ctx=ctx, status=existing_status, request_fn=request_fn):
        add_comment_reaction(ctx=ctx, comment_id=comment_id, content="confused", request_fn=request_fn)
        commit_link = build_commit_link(ctx=ctx, sha=normalized_sha) or f"`{normalized_sha[:SHORT_SHA_LENGTH]}`"
        run_link_suffix = (
            f" ([in-flight run]({existing_status.target_url}))"
            if existing_status and existing_status.target_url
            else ""
        )
        post_issue_comment(
            ctx=ctx,
            pr_number=pr_number,
            body=(
                "### `!run-tests` already in flight\n\n"
                f"A `{CI_STATUS_CONTEXT}` run is already in progress for commit {commit_link}"
                f"{run_link_suffix}. Wait for it to finish before commenting `!run-tests` again."
            ),
            request_fn=request_fn,
        )
        return GateResult(should_run=False, pr_number=pr_number, reason="already_in_flight")

    # Fast path: docs-only PRs skip CI and mark ci/run-tests green immediately.
    if is_docs_only_pr(ctx=ctx, pr_number=pr_number, pr_data=pr_data, request_fn=request_fn):
        # Mark ci/run-tests success first so a failed status update leaves no misleading +1 reaction or merge.
        set_commit_status(
            ctx=ctx,
            sha=normalized_sha,
            state="success",
            description=DOCS_ONLY_STATUS_DESCRIPTION,
            request_fn=request_fn,
        )
        add_comment_reaction(ctx=ctx, comment_id=comment_id, content="+1", request_fn=request_fn)
        merge_outcome: MergeOutcome | None = None
        if parsed.merge_on_green:
            merge_outcome = attempt_merge_pull_request(
                ctx=ctx,
                pr_number=pr_number,
                sha=normalized_sha,
                request_fn=request_fn,
            )
        docs_only_comment_body = build_docs_only_tests_body(
            ctx=ctx,
            target_sha=normalized_sha,
            merge_outcome=merge_outcome,
        )
        post_issue_comment(ctx=ctx, pr_number=pr_number, body=docs_only_comment_body, request_fn=request_fn)
        return GateResult(
            should_run=False,
            merge_on_green=parsed.merge_on_green,
            pr_number=pr_number,
            target_ref=target_ref,
            target_sha=normalized_sha,
            reason="docs_only",
        )

    # Mark the PR head commit pending first so a failed status update leaves no misleading +1 reaction.
    set_commit_status(
        ctx=ctx,
        sha=normalized_sha,
        state="pending",
        description="Running Ruff, Pyright, and pytest.",
        request_fn=request_fn,
    )
    add_comment_reaction(ctx=ctx, comment_id=comment_id, content="+1", request_fn=request_fn)
    return GateResult(
        should_run=True,
        merge_on_green=parsed.merge_on_green,
        pr_number=pr_number,
        target_ref=target_ref,
        target_sha=normalized_sha,
        reason="accepted",
    )


def _evaluate_merged_pr_gate(
    *,
    ctx: GitHubContext,
    expected_command: str,
    parsed: ParsedCommand,
    comment_id: int | None,
    pr_number: int,
    pr_data: dict[str, Any],
    is_merged: bool,
    target_branch: str,
    request_fn: Callable[..., Any],
) -> GateResult:
    base_data = pr_data.get("base")
    raw_base_ref = base_data.get("ref") if isinstance(base_data, dict) else None
    base_ref = raw_base_ref if isinstance(raw_base_ref, str) else None
    if not is_merged or base_ref != target_branch:
        add_comment_reaction(ctx=ctx, comment_id=comment_id, content="confused", request_fn=request_fn)
        if not is_merged:
            reason_line = f"This PR must be merged into `{target_branch}` before running `!{expected_command}`."
        else:
            reason_line = (
                f"This PR was merged into `{base_ref or 'unknown'}`, not `{target_branch}`. "
                f"`!{expected_command}` is only allowed on PRs merged into `{target_branch}`."
            )
        post_issue_comment(
            ctx=ctx,
            pr_number=pr_number,
            body=f"### Cannot run `!{expected_command}` yet\n\n{reason_line}",
            request_fn=request_fn,
        )
        return GateResult(should_run=False, pr_number=pr_number, reason="pr_not_merged")

    # For deploys, require the PR head commit to have passed `!run-tests` before proceeding.
    if expected_command == "deploy":
        head_sha = _extract_pr_head_sha(pr_data=pr_data, pr_number=pr_number)
        ci_status = fetch_commit_status(
            ctx=ctx,
            sha=head_sha,
            context=CI_STATUS_CONTEXT,
            request_fn=request_fn,
        )
        if ci_status is None or ci_status.state != "success":
            add_comment_reaction(ctx=ctx, comment_id=comment_id, content="confused", request_fn=request_fn)
            reason_line = build_missing_ci_reason(ctx=ctx, head_sha=head_sha, status=ci_status)
            post_issue_comment(
                ctx=ctx,
                pr_number=pr_number,
                body=f"### Cannot run `!deploy` yet\n\n{reason_line}",
                request_fn=request_fn,
            )
            return GateResult(should_run=False, pr_number=pr_number, reason="ci_not_passed")

    # Acknowledge accepted command with a thumbs-up reaction.
    add_comment_reaction(ctx=ctx, comment_id=comment_id, content="+1", request_fn=request_fn)
    return GateResult(
        should_run=True,
        sync_commands=parsed.sync_commands,
        pr_number=pr_number,
        reason="accepted",
    )


def evaluate_gate(
    *,
    ctx: GitHubContext,
    expected_command: str,
    comment_body: str,
    comment_id: int | None,
    comment_author: str,
    comment_author_type: str,
    pr_number: int,
    target_branch: str = DEFAULT_TARGET_BRANCH,
    request_fn: Callable[..., Any] = github_api_json,
) -> GateResult:
    """Decide whether a PR comment command is authorized and eligible to run."""
    # Step 1: Ignore automated bot comments to prevent feedback loops.
    if comment_author_type.strip().lower() == "bot" or comment_author.strip().endswith("[bot]"):
        return GateResult(should_run=False, pr_number=pr_number, reason="bot_author")

    # Step 2: Check whether the comment matches the expected command.
    parsed = parse_pr_command(comment_body, expected_command)
    if parsed.status == "ignore":
        return GateResult(should_run=False, pr_number=pr_number, reason="ignored")

    # Step 3: Verify the commenter can modify the repository; stay silent if unauthorized.
    if not comment_author.strip() or not check_collaborator_permission(
        ctx=ctx, username=comment_author.strip(), request_fn=request_fn
    ):
        print(f"Ignoring '!{expected_command}' from unauthorized user '{comment_author}'.")
        return GateResult(should_run=False, pr_number=pr_number, reason="unauthorized")

    # Step 4: Report invalid arguments back to authorized users.
    if parsed.status == "invalid_args":
        add_comment_reaction(ctx=ctx, comment_id=comment_id, content="confused", request_fn=request_fn)
        post_issue_comment(
            ctx=ctx,
            pr_number=pr_number,
            body=f"### Invalid `!{expected_command}` command\n\n{parsed.message}",
            request_fn=request_fn,
        )
        return GateResult(should_run=False, pr_number=pr_number, reason="invalid_args")

    # Step 5: Verify PR state matches the command requirements.
    pr_data = fetch_pull_request(ctx=ctx, pr_number=pr_number, request_fn=request_fn)
    is_merged = bool(pr_data.get("merged")) and bool(pr_data.get("merged_at"))

    if expected_command == "run-tests":
        return _evaluate_run_tests_gate(
            ctx=ctx,
            parsed=parsed,
            comment_id=comment_id,
            pr_number=pr_number,
            pr_data=pr_data,
            is_merged=is_merged,
            request_fn=request_fn,
        )

    return _evaluate_merged_pr_gate(
        ctx=ctx,
        expected_command=expected_command,
        parsed=parsed,
        comment_id=comment_id,
        pr_number=pr_number,
        pr_data=pr_data,
        is_merged=is_merged,
        target_branch=target_branch,
        request_fn=request_fn,
    )

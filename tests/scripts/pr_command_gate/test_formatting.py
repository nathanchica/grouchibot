from scripts.pr_command_gate.formatting import (
    build_deploy_failure_body,
    build_docs_notification_body,
    build_docs_only_tests_body,
    build_tests_notification_body,
)
from scripts.pr_command_gate.models import BranchDeleteOutcome, MergeOutcome
from tests.scripts.pr_command_gate.helpers import sample_ctx


def test_build_deploy_failure_body():
    ctx = sample_ctx()
    body = build_deploy_failure_body(ctx=ctx, ci_result="success", deploy_result="failure")
    assert "### ❌ Production Deploy Failed" in body
    assert "- **CI Job:** `success`" in body
    assert "- **Deploy Job:** `failure`" in body
    assert (
        "[`92afe8a`](https://github.com/nathanchica/grouchibot/commit/92afe8a111111111111111111111111111111111)" in body
    )
    assert "[Run #42](https://github.com/nathanchica/grouchibot/actions/runs/987654321)" in body
    assert "—" not in body


def test_build_docs_notification_body_variants():
    ctx = sample_ctx()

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


def test_build_tests_notification_body_variants():
    ctx = sample_ctx()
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


def test_build_docs_only_tests_body_with_draft_merge_outcome():
    ctx = sample_ctx()
    target_sha = "1234567890abcdef1234567890abcdef12345678"

    draft_body = build_docs_only_tests_body(
        ctx=ctx,
        target_sha=target_sha,
        merge_outcome=MergeOutcome(state="skipped_draft"),
    )
    assert "Skipped because the PR is a draft." in draft_body
    assert "—" not in draft_body


def test_build_tests_notification_body_branch_delete_formatting():
    ctx = sample_ctx()
    target_sha = "1234567890abcdef1234567890abcdef12345678"
    merge_sha = "4444444444444444444444444444444444444444"

    # Verify formatted messages for every BranchDeleteState contain expected text and no em dashes.
    expected_snippets = [
        (
            BranchDeleteOutcome(state="deleted", branch="feat/a"),
            f"Merged as `{merge_sha[:7]}` and deleted branch `feat/a`.",
        ),
        (
            BranchDeleteOutcome(state="already_deleted", branch="feat/a"),
            f"Merged as `{merge_sha[:7]}` (branch `feat/a` was already deleted).",
        ),
        (
            BranchDeleteOutcome(state="skipped_fork", branch="feat/a"),
            f"Merged as `{merge_sha[:7]}` (kept fork branch `feat/a`).",
        ),
        (
            BranchDeleteOutcome(state="skipped_fork", branch=""),
            f"Merged as `{merge_sha[:7]}` (kept fork branch).",
        ),
        (
            BranchDeleteOutcome(state="skipped_fork", branch="   "),
            f"Merged as `{merge_sha[:7]}` (kept fork branch).",
        ),
        (
            BranchDeleteOutcome(state="skipped_protected", branch="main"),
            f"Merged as `{merge_sha[:7]}` (kept protected branch `main`).",
        ),
        (
            BranchDeleteOutcome(state="skipped_dependent_pr", branch="feat/base"),
            f"Merged as `{merge_sha[:7]}` (kept branch `feat/base` because another open PR targets it).",
        ),
        (
            BranchDeleteOutcome(state="failed", branch="feat/a", detail="Permission denied"),
            f"Merged as `{merge_sha[:7]}` (failed to delete branch `feat/a`: `Permission denied`).",
        ),
        (
            BranchDeleteOutcome(state="failed", branch="feat/a", detail=""),
            f"Merged as `{merge_sha[:7]}` (failed to delete branch `feat/a`: `Branch could not be deleted.`).",
        ),
        (
            BranchDeleteOutcome(state="deleted", branch="feat/`bad`"),
            f"Merged as `{merge_sha[:7]}` and deleted branch `` feat/`bad` ``.",
        ),
        (
            BranchDeleteOutcome(
                state="failed",
                branch="feat/``x``",
                detail="Bad `detail`\nwith newline",
            ),
            f"Merged as `{merge_sha[:7]}` (failed to delete branch ``` feat/``x`` ```: ``Bad `detail` with newline``).",
        ),
    ]
    for branch_delete, expected_line in expected_snippets:
        body = build_tests_notification_body(
            ctx=ctx,
            ci_result="success",
            target_sha=target_sha,
            merge_outcome=MergeOutcome(state="merged", detail=merge_sha, branch_delete=branch_delete),
        )
        assert f"- **Auto-Merge:** {expected_line}" in body
        assert "—" not in body

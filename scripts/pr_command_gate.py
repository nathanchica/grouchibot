"""Validate PR comment commands (!deploy, !publish-docs, !run-tests) and post status updates."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

DEFAULT_API_URL: Final[str] = "https://api.github.com"
DEFAULT_SERVER_URL: Final[str] = "https://github.com"
DEFAULT_TARGET_BRANCH: Final[str] = "main"
GITHUB_API_VERSION: Final[str] = "2022-11-28"
USER_AGENT: Final[str] = "grouchibot-pr-command-gate/1.0"
REQUEST_TIMEOUT_SECONDS: Final[float] = 15.0
MAX_ATTEMPTS: Final[int] = 3
RETRY_BACKOFF_SECONDS: Final[float] = 1.5
TRANSIENT_HTTP_STATUSES: Final[frozenset[int]] = frozenset({429, 500, 502, 503, 504})
IDEMPOTENT_READ_METHODS: Final[frozenset[str]] = frozenset({"GET", "HEAD"})
ALLOWED_PERMISSIONS: Final[frozenset[str]] = frozenset({"admin", "maintain", "write"})

SUPPORTED_COMMANDS: Final[frozenset[str]] = frozenset({"deploy", "publish-docs", "run-tests"})
DEPLOY_COMMAND_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^!deploy(?:\s+(?P<sync>--sync))?$",
    re.IGNORECASE,
)
DEPLOY_PREFIX_PATTERN: Final[re.Pattern[str]] = re.compile(r"^!deploy(?:\s|$)", re.IGNORECASE)
PUBLISH_DOCS_COMMAND_PATTERN: Final[re.Pattern[str]] = re.compile(r"^!publish-docs$", re.IGNORECASE)
PUBLISH_DOCS_PREFIX_PATTERN: Final[re.Pattern[str]] = re.compile(r"^!publish-docs(?:\s|$)", re.IGNORECASE)
RUN_TESTS_COMMAND_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^!run-tests(?:\s+(?P<merge_on_green>--merge-on-green))?$",
    re.IGNORECASE,
)
RUN_TESTS_PREFIX_PATTERN: Final[re.Pattern[str]] = re.compile(r"^!run-tests(?:\s|$)", re.IGNORECASE)

DEPLOY_USAGE_MESSAGE: Final[str] = "Usage: `!deploy` or `!deploy --sync` (syncs global slash commands)."
PUBLISH_DOCS_USAGE_MESSAGE: Final[str] = "Usage: `!publish-docs` (no arguments)."
RUN_TESTS_USAGE_MESSAGE: Final[str] = (
    "Usage: `!run-tests` or `!run-tests --merge-on-green` (merges the PR automatically if checks pass)."
)
COMMIT_SHA_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
CI_STATUS_CONTEXT: Final[str] = "ci/run-tests"
DOCS_ONLY_STATUS_DESCRIPTION: Final[str] = "Docs-only change; CI skipped."
MAX_DOCS_ONLY_FILES: Final[int] = 300
PR_FILES_PAGE_SIZE: Final[int] = 100
MERGE_STATUS_PROPAGATION_BACKOFF_SECONDS: Final[float] = 2.0
COMMIT_STATUS_STATES: Final[frozenset[str]] = frozenset({"error", "failure", "pending", "success"})
ACTIVE_WORKFLOW_RUN_STATUSES: Final[frozenset[str]] = frozenset(
    {"queued", "in_progress", "waiting", "requested", "pending"}
)
MAX_STATUS_DESCRIPTION_LEN: Final[int] = 140

CommandStatus = Literal["valid", "invalid_args", "ignore"]
CommitStatusState = Literal["error", "failure", "pending", "success"]
MergeState = Literal[
    "merged",
    "skipped_not_open",
    "skipped_draft",
    "skipped_superseded",
    "skipped_no_sha",
    "failed",
]


class GitHubApiError(RuntimeError):
    """Raised when a GitHub REST API request fails."""

    def __init__(self, *, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class GitHubContext:
    """Repository and authentication context for GitHub REST API calls."""

    repo: str
    token: str
    api_url: str = DEFAULT_API_URL
    server_url: str = DEFAULT_SERVER_URL
    sha: str = ""
    run_id: str = ""
    run_number: str = ""
    run_attempt: str = ""


@dataclass(frozen=True, slots=True)
class ParsedCommand:
    """Result of parsing a PR comment body for a known command."""

    status: CommandStatus
    command: str = ""
    sync_commands: str = "none"
    merge_on_green: bool = False
    message: str = ""


@dataclass(frozen=True, slots=True)
class GateResult:
    """Outcome of evaluating whether a PR comment command should trigger a workflow."""

    should_run: bool
    sync_commands: str = "none"
    merge_on_green: bool = False
    pr_number: int | None = None
    target_ref: str = ""
    target_sha: str = ""
    reason: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class MergeOutcome:
    """Outcome of attempting to auto-merge a pull request after checks pass."""

    state: MergeState
    detail: str = ""


@dataclass(frozen=True, slots=True)
class CommitStatusSnapshot:
    """Latest GitHub commit status entry for a single status context."""

    state: str
    description: str = ""
    target_url: str = ""


def _parse_optional_int(raw: str, *, field_name: str) -> int | None:
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        return int(stripped)
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {field_name}: {stripped!r}") from exc


def _build_run_url(*, ctx: GitHubContext) -> str | None:
    if not ctx.run_id:
        return None
    return f"{ctx.server_url}/{ctx.repo}/actions/runs/{ctx.run_id}"


def _build_run_link(*, ctx: GitHubContext) -> str | None:
    run_url = _build_run_url(ctx=ctx)
    if run_url is None:
        return None
    run_label = f"Run #{ctx.run_number}" if ctx.run_number else "View workflow run"
    if ctx.run_attempt and ctx.run_attempt != "1":
        run_label = f"{run_label} (attempt {ctx.run_attempt})"
    return f"[{run_label}]({run_url})"


def _is_transient_api_error(exc: GitHubApiError) -> bool:
    return exc.status_code is None or exc.status_code in TRANSIENT_HTTP_STATUSES


def _normalize_commit_sha(sha: str, *, purpose: str) -> str:
    normalized = sha.strip().lower()
    if not COMMIT_SHA_PATTERN.fullmatch(normalized):
        raise ValueError(f"Invalid commit SHA for {purpose}: {sha!r}")
    return normalized


def _normalize_status_context(context: str) -> str:
    clean_context = context.strip()
    if not clean_context:
        raise ValueError("Commit status context must be non-empty.")
    return clean_context


def _extract_pr_head_sha(*, pr_data: dict[str, Any], pr_number: int) -> str:
    head_data = pr_data.get("head")
    raw_head_sha = head_data.get("sha") if isinstance(head_data, dict) else None
    head_sha = raw_head_sha.strip() if isinstance(raw_head_sha, str) else ""
    if not COMMIT_SHA_PATTERN.fullmatch(head_sha):
        raise GitHubApiError(message=f"Pull request #{pr_number} metadata missing valid head commit SHA.")
    return head_sha.lower()


def _map_ci_result_to_status(ci_result: str) -> tuple[CommitStatusState, str]:
    normalized = ci_result.strip().lower()
    if normalized == "success":
        return ("success", "Ruff, Pyright, and pytest passed.")
    if normalized == "cancelled":
        return ("error", "CI run was cancelled. Re-run !run-tests.")
    if normalized == "skipped":
        return ("error", "CI run was skipped (cancelled before starting). Re-run !run-tests.")
    return ("failure", "CI checks failed. See workflow logs.")


def _extract_run_id_from_url(*, ctx: GitHubContext, target_url: str) -> str | None:
    clean_url = target_url.strip()
    if not clean_url:
        return None
    prefix = f"{ctx.server_url}/{ctx.repo}/actions/runs/"
    match = re.match(rf"^{re.escape(prefix)}(?P<run_id>\d+)(?:$|[/?#])", clean_url)
    return match.group("run_id") if match else None


def _build_commit_link(*, ctx: GitHubContext, sha: str | None = None) -> str | None:
    resolved_sha = (sha if sha is not None else ctx.sha).strip()
    if not resolved_sha:
        return None
    short_sha = resolved_sha[:7]
    commit_url = f"{ctx.server_url}/{ctx.repo}/commit/{resolved_sha}"
    return f"[`{short_sha}`]({commit_url})"


def _build_missing_ci_reason(
    *,
    ctx: GitHubContext,
    head_sha: str,
    status: CommitStatusSnapshot | None,
) -> str:
    commit_link = _build_commit_link(ctx=ctx, sha=head_sha) or f"`{head_sha[:7]}`"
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


def _extract_github_error_message(exc: GitHubApiError) -> str:
    """Pull a short human-readable message out of a `GitHubApiError`."""
    raw = str(exc)
    # github_api_json appends ": <json body>" when the API returns a response payload.
    marker = ": {"
    json_start = raw.find(marker)
    if json_start != -1:
        try:
            parsed = json.loads(raw[json_start + 2 :])
            if isinstance(parsed, dict) and isinstance(parsed.get("message"), str) and parsed["message"].strip():
                return parsed["message"].strip()
        except json.JSONDecodeError:
            pass
    return raw


def _format_merge_outcome_line(merge_outcome: MergeOutcome) -> str:
    """Format a single markdown bullet summarizing an auto-merge attempt."""
    if merge_outcome.state == "merged":
        if merge_outcome.detail:
            return f"- **Auto-Merge:** Merged as `{merge_outcome.detail[:7]}`."
        return "- **Auto-Merge:** Merged."
    if merge_outcome.state == "skipped_draft":
        return "- **Auto-Merge:** Skipped because the PR is a draft."
    if merge_outcome.state == "skipped_not_open":
        return "- **Auto-Merge:** Skipped because the PR is no longer open."
    if merge_outcome.state == "skipped_superseded":
        return "- **Auto-Merge:** Skipped because another workflow run owns the current status for this commit."
    if merge_outcome.state == "skipped_no_sha":
        return "- **Auto-Merge:** Skipped because no PR head commit SHA was provided."
    detail = merge_outcome.detail.strip() or "Merge could not be completed."
    return f"- **Auto-Merge:** Failed ({detail})."


def is_docs_only_path(path: str) -> bool:
    """Return True if a repo-relative file path is a markdown doc under `docs/` or at repo root."""
    # Preserve exact API-provided path bytes without trimming so surrounding whitespace cannot alter classification.
    if not path or path != path.strip() or path.startswith("/") or ".." in path.split("/"):
        return False
    if not path.lower().endswith(".md"):
        return False
    # Only allow docs/ markdown files and top-level markdown files (never command_docs/ Python code).
    return path.startswith("docs/") or "/" not in path


def _extract_pr_file_paths(file_entry: Any) -> tuple[str, ...] | None:
    """Extract affected paths from a PR file payload, including `previous_filename` for renames."""
    if not isinstance(file_entry, dict):
        return None
    raw_filename = file_entry.get("filename")
    if not isinstance(raw_filename, str) or not raw_filename or not raw_filename.strip():
        return None
    # Treat omitted or null previous_filename as a non-rename, but fail closed on malformed or blank values.
    if "previous_filename" in file_entry and file_entry["previous_filename"] is not None:
        raw_previous = file_entry["previous_filename"]
        if not isinstance(raw_previous, str) or not raw_previous or not raw_previous.strip():
            return None
        return (raw_filename, raw_previous)
    return (raw_filename,)


def _is_status_owned_by_other_run(
    *,
    ctx: GitHubContext,
    sha: str,
    request_fn: Callable[..., Any],
) -> tuple[bool, str]:
    """Return `(True, owner_url)` when `ci/run-tests` on `sha` points to a different workflow run."""
    current_run_url = _build_run_url(ctx=ctx)
    if current_run_url is None:
        return (False, "")
    existing_status = fetch_commit_status(
        ctx=ctx,
        sha=sha,
        context=CI_STATUS_CONTEXT,
        request_fn=request_fn,
    )
    if existing_status is not None and existing_status.target_url and existing_status.target_url != current_run_url:
        return (True, existing_status.target_url)
    return (False, "")


def _write_github_outputs(outputs: dict[str, str]) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not output_path:
        return
    with Path(output_path).open("a", encoding="utf-8") as fp:
        for key, value in outputs.items():
            # Strip newlines so untrusted values cannot inject extra output keys.
            clean_value = value.replace("\r", "").replace("\n", "")
            fp.write(f"{key}={clean_value}\n")


def parse_pr_command(body: str, expected_command: str) -> ParsedCommand:
    """Parse a single-line PR comment body for `!deploy`, `!publish-docs`, or `!run-tests`."""
    if expected_command not in SUPPORTED_COMMANDS:
        raise ValueError(f"Unsupported command: {expected_command!r}")

    normalized = body.strip()
    # Multi-line comments are treated as normal discussion instead of commands.
    if not normalized or "\n" in normalized or "\r" in normalized:
        return ParsedCommand(status="ignore", command=expected_command)

    if expected_command == "deploy":
        match = DEPLOY_COMMAND_PATTERN.fullmatch(normalized)
        if match:
            sync_mode = "global" if match.group("sync") else "none"
            return ParsedCommand(status="valid", command="deploy", sync_commands=sync_mode)
        if DEPLOY_PREFIX_PATTERN.match(normalized):
            return ParsedCommand(status="invalid_args", command="deploy", message=DEPLOY_USAGE_MESSAGE)
        return ParsedCommand(status="ignore", command="deploy")

    if expected_command == "run-tests":
        match = RUN_TESTS_COMMAND_PATTERN.fullmatch(normalized)
        if match:
            return ParsedCommand(
                status="valid",
                command="run-tests",
                merge_on_green=bool(match.group("merge_on_green")),
            )
        if RUN_TESTS_PREFIX_PATTERN.match(normalized):
            return ParsedCommand(status="invalid_args", command="run-tests", message=RUN_TESTS_USAGE_MESSAGE)
        return ParsedCommand(status="ignore", command="run-tests")

    if PUBLISH_DOCS_COMMAND_PATTERN.fullmatch(normalized):
        return ParsedCommand(status="valid", command="publish-docs")
    if PUBLISH_DOCS_PREFIX_PATTERN.match(normalized):
        return ParsedCommand(status="invalid_args", command="publish-docs", message=PUBLISH_DOCS_USAGE_MESSAGE)
    return ParsedCommand(status="ignore", command="publish-docs")


def github_api_json(
    *,
    url: str,
    token: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    """Execute an authenticated GitHub REST API JSON request, retrying idempotent reads."""
    body_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
        "User-Agent": USER_AGENT,
    }
    if body_bytes is not None:
        headers["Content-Type"] = "application/json"

    # Only retry safe read requests so write operations cannot accidentally duplicate comments.
    max_attempts = MAX_ATTEMPTS if method.upper() in IDEMPOTENT_READ_METHODS else 1
    for attempt in range(1, max_attempts + 1):
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace").strip()
            except OSError:
                err_body = ""
            if exc.code in TRANSIENT_HTTP_STATUSES and attempt < max_attempts:
                sleep_fn(RETRY_BACKOFF_SECONDS * attempt)
                continue
            detail = f": {err_body[:300]}" if err_body else ""
            raise GitHubApiError(
                message=f"GitHub API {method} {url} failed with HTTP {exc.code}{detail}",
                status_code=exc.code,
            ) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt < max_attempts:
                sleep_fn(RETRY_BACKOFF_SECONDS * attempt)
                continue
            raise GitHubApiError(
                message=f"GitHub API {method} {url} failed due to network error: {exc}",
            ) from exc

    raise GitHubApiError(message=f"GitHub API {method} {url} exhausted retry attempts.")


def check_collaborator_permission(
    *,
    ctx: GitHubContext,
    username: str,
    request_fn: Callable[..., Any] = github_api_json,
) -> bool:
    """Return True if `username` has write, maintain, or admin permission on `ctx.repo`."""
    encoded_user = urllib.parse.quote(username, safe="")
    url = f"{ctx.api_url}/repos/{ctx.repo}/collaborators/{encoded_user}/permission"
    try:
        data = request_fn(url=url, token=ctx.token, method="GET")
    except GitHubApiError as exc:
        if exc.status_code in {403, 404}:
            return False
        raise
    if not isinstance(data, dict):
        return False
    permission = str(data.get("permission") or "").strip().lower()
    return permission in ALLOWED_PERMISSIONS


def fetch_pull_request(
    *,
    ctx: GitHubContext,
    pr_number: int,
    request_fn: Callable[..., Any] = github_api_json,
) -> dict[str, Any]:
    """Fetch pull request metadata from the GitHub REST API."""
    url = f"{ctx.api_url}/repos/{ctx.repo}/pulls/{pr_number}"
    data = request_fn(url=url, token=ctx.token, method="GET")
    if not isinstance(data, dict):
        raise GitHubApiError(message=f"Unexpected payload from {url}: expected JSON object.")
    return data


def is_docs_only_pr(
    *,
    ctx: GitHubContext,
    pr_number: int,
    pr_data: dict[str, Any],
    request_fn: Callable[..., Any] = github_api_json,
) -> bool:
    """Return True if every changed file in `pr_number` is a markdown doc path."""
    changed_files = pr_data.get("changed_files")
    # Fail closed if the expected file count is missing, invalid, empty, or above our pagination cap.
    if (
        not isinstance(changed_files, int)
        or isinstance(changed_files, bool)
        or changed_files <= 0
        or changed_files > MAX_DOCS_ONLY_FILES
    ):
        return False

    # Allow one extra confirmation page so an exact cap-sized PR can terminate with an empty page.
    max_pages = (MAX_DOCS_ONLY_FILES // PR_FILES_PAGE_SIZE) + 1
    seen_files = 0
    for page in range(1, max_pages + 1):
        url = f"{ctx.api_url}/repos/{ctx.repo}/pulls/{pr_number}/files?per_page={PR_FILES_PAGE_SIZE}&page={page}"
        data = request_fn(url=url, token=ctx.token, method="GET")
        if not isinstance(data, list):
            raise GitHubApiError(message=f"Unexpected payload from {url}: expected JSON array.")
        if not data:
            return seen_files == changed_files
        # Fail closed immediately if the API returns more files than the PR snapshot reported.
        if seen_files + len(data) > changed_files:
            return False

        for entry in data:
            paths = _extract_pr_file_paths(entry)
            if paths is None:
                return False
            seen_files += 1
            if not all(is_docs_only_path(path) for path in paths):
                return False

        if len(data) < PR_FILES_PAGE_SIZE:
            return seen_files == changed_files

    # Reaching the page limit with a full final page means there may be unchecked files remaining.
    return False


def attempt_merge_pull_request(
    *,
    ctx: GitHubContext,
    pr_number: int,
    sha: str,
    request_fn: Callable[..., Any] = github_api_json,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> MergeOutcome:
    """Attempt to merge `pr_number` at the exact tested commit `sha` using a merge commit."""
    normalized_sha = _normalize_commit_sha(sha, purpose="auto-merge")

    # Fetch fresh PR state so draft, closed, or moved PRs fail cleanly without calling PUT /merge.
    try:
        resolved_pr = fetch_pull_request(ctx=ctx, pr_number=pr_number, request_fn=request_fn)
    except GitHubApiError as exc:
        return MergeOutcome(state="failed", detail=_extract_github_error_message(exc))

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
            detail=f"PR head moved from `{normalized_sha[:7]}` to `{head_sha.strip()[:7]}`",
        )

    url = f"{ctx.api_url}/repos/{ctx.repo}/pulls/{pr_number}/merge"
    payload = {"sha": normalized_sha, "merge_method": "merge"}

    # Retry briefly if GitHub has not yet propagated the required ci/run-tests status we just posted.
    for attempt in range(1, MAX_ATTEMPTS + 1):
        # Re-check ownership right before each PUT /merge so a newly started run cannot be bypassed.
        try:
            superseded, owner_url = _is_status_owned_by_other_run(
                ctx=ctx,
                sha=normalized_sha,
                request_fn=request_fn,
            )
        except GitHubApiError as exc:
            return MergeOutcome(state="failed", detail=_extract_github_error_message(exc))
        if superseded:
            print(f"Skipping auto-merge for PR #{pr_number} ({normalized_sha[:7]}): status owned by {owner_url}.")
            return MergeOutcome(state="skipped_superseded")

        try:
            data = request_fn(url=url, token=ctx.token, method="PUT", payload=payload)
        except GitHubApiError as exc:
            error_message = _extract_github_error_message(exc)
            is_status_propagation_lag = exc.status_code == 405 and "required status check" in error_message.lower()
            if is_status_propagation_lag and attempt < MAX_ATTEMPTS:
                sleep_fn(MERGE_STATUS_PROPAGATION_BACKOFF_SECONDS)
                continue
            return MergeOutcome(state="failed", detail=error_message)

        if isinstance(data, dict) and data.get("merged") is True:
            merge_sha = str(data.get("sha") or "").strip()
            return MergeOutcome(state="merged", detail=merge_sha)
        message = data.get("message") if isinstance(data, dict) else None
        return MergeOutcome(
            state="failed",
            detail=str(message).strip() if message else "GitHub declined to merge.",
        )

    return MergeOutcome(state="failed", detail="Exhausted merge attempts.")


def add_comment_reaction(
    *,
    ctx: GitHubContext,
    comment_id: int | None,
    content: str,
    request_fn: Callable[..., Any] = github_api_json,
) -> None:
    """Add an emoji reaction to a comment on a best-effort basis."""
    if comment_id is None:
        return
    url = f"{ctx.api_url}/repos/{ctx.repo}/issues/comments/{comment_id}/reactions"
    try:
        request_fn(url=url, token=ctx.token, method="POST", payload={"content": content})
    except GitHubApiError as exc:
        print(f"::warning::Failed to add '{content}' reaction to comment {comment_id} ({exc}).", file=sys.stderr)


def post_issue_comment(
    *,
    ctx: GitHubContext,
    pr_number: int,
    body: str,
    request_fn: Callable[..., Any] = github_api_json,
) -> None:
    """Post a new comment on a pull request or issue."""
    url = f"{ctx.api_url}/repos/{ctx.repo}/issues/{pr_number}/comments"
    request_fn(url=url, token=ctx.token, method="POST", payload={"body": body})


def set_commit_status(
    *,
    ctx: GitHubContext,
    sha: str,
    state: CommitStatusState,
    description: str,
    context: str = CI_STATUS_CONTEXT,
    target_url: str | None = None,
    request_fn: Callable[..., Any] = github_api_json,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Publish a GitHub commit status on `sha`, retrying transient failures."""
    # Validate inputs at runtime because type annotations are not enforced dynamically.
    if state not in COMMIT_STATUS_STATES:
        raise ValueError(f"Invalid commit status state: {state!r}")
    normalized_sha = _normalize_commit_sha(sha, purpose="status update")
    clean_context = _normalize_status_context(context)

    clean_description = " ".join(description.split())
    if len(clean_description) > MAX_STATUS_DESCRIPTION_LEN:
        clean_description = clean_description[: MAX_STATUS_DESCRIPTION_LEN - 3] + "..."

    payload: dict[str, Any] = {
        "state": state,
        "context": clean_context,
        "description": clean_description,
    }
    raw_target_url = _build_run_url(ctx=ctx) if target_url is None else target_url
    resolved_target_url = raw_target_url.strip() if raw_target_url else ""
    if resolved_target_url:
        payload["target_url"] = resolved_target_url

    url = f"{ctx.api_url}/repos/{ctx.repo}/statuses/{normalized_sha}"
    # Posting an identical commit status is safe to retry on transient network or 5xx errors.
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            request_fn(url=url, token=ctx.token, method="POST", payload=payload)
            return
        except GitHubApiError as exc:
            if not _is_transient_api_error(exc) or attempt >= MAX_ATTEMPTS:
                raise
            sleep_fn(RETRY_BACKOFF_SECONDS * attempt)


def fetch_commit_status(
    *,
    ctx: GitHubContext,
    sha: str,
    context: str = CI_STATUS_CONTEXT,
    request_fn: Callable[..., Any] = github_api_json,
) -> CommitStatusSnapshot | None:
    """Return the latest commit status matching `context` for `sha`, or None if absent."""
    normalized_sha = _normalize_commit_sha(sha, purpose="status lookup")
    clean_context = _normalize_status_context(context)

    url = f"{ctx.api_url}/repos/{ctx.repo}/commits/{normalized_sha}/status?per_page=100"
    data = request_fn(url=url, token=ctx.token, method="GET")
    if not isinstance(data, dict) or not isinstance(data.get("statuses"), list):
        raise GitHubApiError(message=f"Unexpected payload from {url}: expected object with 'statuses' list.")

    for item in data["statuses"]:
        if isinstance(item, dict) and item.get("context") == clean_context:
            state = str(item.get("state") or "").strip().lower()
            description = str(item.get("description") or "").strip()
            target_url = str(item.get("target_url") or "").strip()
            return CommitStatusSnapshot(state=state, description=description, target_url=target_url)
    return None


def fetch_workflow_run_status(
    *,
    ctx: GitHubContext,
    run_id: str,
    request_fn: Callable[..., Any] = github_api_json,
) -> str | None:
    """Return the GitHub Actions workflow run `status` string for `run_id`, or None if not found."""
    clean_run_id = run_id.strip()
    if not clean_run_id.isdigit():
        raise ValueError(f"Invalid workflow run ID: {run_id!r}")

    url = f"{ctx.api_url}/repos/{ctx.repo}/actions/runs/{clean_run_id}"
    try:
        data = request_fn(url=url, token=ctx.token, method="GET")
    except GitHubApiError as exc:
        if exc.status_code == 404:
            return None
        raise
    if not isinstance(data, dict):
        raise GitHubApiError(message=f"Unexpected payload from {url}: expected JSON object.")
    raw_status = data.get("status")
    return raw_status.strip().lower() if isinstance(raw_status, str) and raw_status.strip() else None


def _is_in_flight_ci_status(
    *,
    ctx: GitHubContext,
    status: CommitStatusSnapshot | None,
    request_fn: Callable[..., Any],
) -> bool:
    """Return True when `status` is `pending` and points to a different, still-active workflow run."""
    if status is None or status.state != "pending":
        return False
    existing_run_id = _extract_run_id_from_url(ctx=ctx, target_url=status.target_url)
    # Without a matching run ID in this repo, treat pending as stale so !run-tests cannot deadlock.
    if existing_run_id is None or existing_run_id == ctx.run_id:
        return False
    run_status = fetch_workflow_run_status(ctx=ctx, run_id=existing_run_id, request_fn=request_fn)
    return run_status in ACTIVE_WORKFLOW_RUN_STATUSES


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
        if _is_in_flight_ci_status(ctx=ctx, status=existing_status, request_fn=request_fn):
            add_comment_reaction(ctx=ctx, comment_id=comment_id, content="confused", request_fn=request_fn)
            commit_link = _build_commit_link(ctx=ctx, sha=normalized_sha) or f"`{normalized_sha[:7]}`"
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
            comment_body_out = build_docs_only_tests_body(
                ctx=ctx,
                target_sha=normalized_sha,
                merge_outcome=merge_outcome,
            )
            post_issue_comment(ctx=ctx, pr_number=pr_number, body=comment_body_out, request_fn=request_fn)
            return GateResult(
                should_run=False,
                merge_on_green=parsed.merge_on_green,
                pr_number=pr_number,
                target_ref=target_ref,
                target_sha=normalized_sha,
                reason="docs_only",
            )

        # Step 6: Mark the PR head commit pending first so a failed status update leaves no misleading +1 reaction.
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
            reason_line = _build_missing_ci_reason(ctx=ctx, head_sha=head_sha, status=ci_status)
            post_issue_comment(
                ctx=ctx,
                pr_number=pr_number,
                body=f"### Cannot run `!deploy` yet\n\n{reason_line}",
                request_fn=request_fn,
            )
            return GateResult(should_run=False, pr_number=pr_number, reason="ci_not_passed")

    # Step 6: Acknowledge accepted command with a thumbs-up reaction.
    add_comment_reaction(ctx=ctx, comment_id=comment_id, content="+1", request_fn=request_fn)
    return GateResult(
        should_run=True,
        sync_commands=parsed.sync_commands,
        pr_number=pr_number,
        reason="accepted",
    )


def build_deploy_failure_body(*, ctx: GitHubContext, ci_result: str, deploy_result: str) -> str:
    """Format the PR comment announcing a failed CI or production deploy run."""
    lines = [
        "### ❌ Production Deploy Failed",
        "",
        "The requested deploy did not complete successfully.",
        "",
    ]
    commit_link = _build_commit_link(ctx=ctx)
    if commit_link:
        lines.append(f"- **Commit:** {commit_link}")
    lines.append(f"- **CI Job:** `{ci_result or 'unknown'}`")
    lines.append(f"- **Deploy Job:** `{deploy_result or 'unknown'}`")
    run_link = _build_run_link(ctx=ctx)
    if run_link:
        lines.append(f"- **Workflow Run:** {run_link}")
    return "\n".join(lines)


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


def build_docs_notification_body(
    *,
    ctx: GitHubContext,
    docs_result: str,
    docs_configured: bool,
    docs_base_url: str,
) -> str:
    """Return the comment body for a public docs publish workflow result."""
    normalized_result = docs_result.strip().lower()
    commit_link = _build_commit_link(ctx=ctx)
    run_link = _build_run_link(ctx=ctx)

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


def build_docs_only_tests_body(
    *,
    ctx: GitHubContext,
    target_sha: str,
    merge_outcome: MergeOutcome | None = None,
) -> str:
    """Return the comment body when `!run-tests` skips CI for a docs-only PR."""
    commit_link = _build_commit_link(ctx=ctx, sha=target_sha)
    run_link = _build_run_link(ctx=ctx)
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
    commit_link = _build_commit_link(ctx=ctx, sha=target_sha or ctx.sha)
    run_link = _build_run_link(ctx=ctx)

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
    resolved_target_sha = _normalize_commit_sha(target_sha, purpose="CI status update") if target_sha.strip() else ""
    status_superseded = False
    if resolved_target_sha:
        current_run_url = _build_run_url(ctx=ctx)
        status_superseded, owner_url = _is_status_owned_by_other_run(
            ctx=ctx,
            sha=resolved_target_sha,
            request_fn=request_fn,
        )
        # Do not overwrite ci/run-tests if a different workflow run has taken ownership of this commit.
        if status_superseded:
            print(
                f"Skipping '{CI_STATUS_CONTEXT}' status update for {resolved_target_sha[:7]}: "
                f"owned by {owner_url} instead of {current_run_url}."
            )

        if not status_superseded:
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


def load_github_context_from_env() -> GitHubContext:
    """Load `GitHubContext` from standard GitHub Actions environment variables."""
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    missing = [name for name, value in (("GITHUB_REPOSITORY", repo), ("GITHUB_TOKEN", token)) if not value]
    if missing:
        raise ValueError(f"Missing required environment variable(s): {', '.join(missing)}")

    return GitHubContext(
        repo=repo,
        token=token,
        api_url=(os.environ.get("GITHUB_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL).rstrip("/"),
        server_url=(os.environ.get("GITHUB_SERVER_URL", DEFAULT_SERVER_URL).strip() or DEFAULT_SERVER_URL).rstrip("/"),
        sha=os.environ.get("GITHUB_SHA", "").strip(),
        run_id=os.environ.get("GITHUB_RUN_ID", "").strip(),
        run_number=os.environ.get("GITHUB_RUN_NUMBER", "").strip(),
        run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT", "").strip(),
    )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for `scripts/pr_command_gate.py`."""
    parser = argparse.ArgumentParser(description="Validate PR comment commands and post workflow status comments.")
    subparsers = parser.add_subparsers(dest="mode", required=True)

    gate_parser = subparsers.add_parser("gate", help="Validate a PR comment command and write GitHub outputs.")
    gate_parser.add_argument("--command", required=True, choices=sorted(SUPPORTED_COMMANDS))

    subparsers.add_parser("notify-deploy-failure", help="Comment on a PR when a requested deploy fails.")
    subparsers.add_parser("notify-docs", help="Comment on a PR with the public docs publish outcome.")
    subparsers.add_parser("notify-tests", help="Comment on a PR with the CI test run outcome.")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `scripts/pr_command_gate.py`."""
    args = parse_args(argv)
    try:
        ctx = load_github_context_from_env()
        pr_number = _parse_optional_int(os.environ.get("PR_NUMBER", ""), field_name="PR_NUMBER")
        if pr_number is None:
            raise ValueError("Missing required environment variable: PR_NUMBER")
        if args.mode == "gate":
            comment_id = _parse_optional_int(os.environ.get("COMMENT_ID", ""), field_name="COMMENT_ID")
            result = evaluate_gate(
                ctx=ctx,
                expected_command=args.command,
                comment_body=os.environ.get("COMMENT_BODY", ""),
                comment_id=comment_id,
                comment_author=os.environ.get("COMMENT_AUTHOR", ""),
                comment_author_type=os.environ.get("COMMENT_AUTHOR_TYPE", ""),
                pr_number=pr_number,
                target_branch=os.environ.get("TARGET_BRANCH", DEFAULT_TARGET_BRANCH).strip() or DEFAULT_TARGET_BRANCH,
                request_fn=github_api_json,
            )
            _write_github_outputs(
                {
                    "should_run": "true" if result.should_run else "false",
                    "sync_commands": result.sync_commands,
                    "merge_on_green": "true" if result.merge_on_green else "false",
                    "pr_number": str(result.pr_number) if result.pr_number is not None else "",
                    "target_ref": result.target_ref,
                    "target_sha": result.target_sha,
                }
            )
            print(f"Gate result for '!{args.command}' on PR #{pr_number}: {result.reason}")
            return 0

        if args.mode == "notify-deploy-failure":
            notify_deploy_failure(
                ctx=ctx,
                pr_number=pr_number,
                ci_result=os.environ.get("CI_RESULT", "").strip(),
                deploy_result=os.environ.get("DEPLOY_RESULT", "").strip(),
            )
            print(f"Posted deploy failure comment on PR #{pr_number}.")
            return 0

        if args.mode == "notify-docs":
            docs_configured = os.environ.get("DOCS_CONFIGURED", "").strip().lower() == "true"
            notify_docs_result(
                ctx=ctx,
                pr_number=pr_number,
                docs_result=os.environ.get("DOCS_RESULT", "").strip(),
                docs_configured=docs_configured,
                docs_base_url=os.environ.get("DOCS_BASE_URL", "").strip(),
            )
            print(f"Posted docs publish status comment on PR #{pr_number}.")
            return 0

        if args.mode == "notify-tests":
            merge_on_green = os.environ.get("MERGE_ON_GREEN", "").strip().lower() == "true"
            notify_tests_result(
                ctx=ctx,
                pr_number=pr_number,
                ci_result=os.environ.get("CI_RESULT", "").strip(),
                target_sha=os.environ.get("TARGET_SHA", "").strip(),
                merge_on_green=merge_on_green,
                request_fn=github_api_json,
            )
            print(f"Posted CI test status comment on PR #{pr_number}.")
            return 0
    except (ValueError, GitHubApiError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

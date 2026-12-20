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
    r"^!deploy(?:\s+(?:--sync\s+)?(?P<sync>none|guild|global))?$",
    re.IGNORECASE,
)
DEPLOY_PREFIX_PATTERN: Final[re.Pattern[str]] = re.compile(r"^!deploy(?:\s|$)", re.IGNORECASE)
PUBLISH_DOCS_COMMAND_PATTERN: Final[re.Pattern[str]] = re.compile(r"^!publish-docs$", re.IGNORECASE)
PUBLISH_DOCS_PREFIX_PATTERN: Final[re.Pattern[str]] = re.compile(r"^!publish-docs(?:\s|$)", re.IGNORECASE)
RUN_TESTS_COMMAND_PATTERN: Final[re.Pattern[str]] = re.compile(r"^!run-tests$", re.IGNORECASE)
RUN_TESTS_PREFIX_PATTERN: Final[re.Pattern[str]] = re.compile(r"^!run-tests(?:\s|$)", re.IGNORECASE)

DEPLOY_USAGE_MESSAGE: Final[str] = (
    "Usage: `!deploy`, `!deploy guild`, or `!deploy global` (optional `--sync` flag also supported)."
)
PUBLISH_DOCS_USAGE_MESSAGE: Final[str] = "Usage: `!publish-docs` (no arguments)."
RUN_TESTS_USAGE_MESSAGE: Final[str] = "Usage: `!run-tests` (no arguments)."
NO_ARG_COMMAND_SPECS: Final[dict[str, tuple[re.Pattern[str], re.Pattern[str], str]]] = {
    "publish-docs": (PUBLISH_DOCS_COMMAND_PATTERN, PUBLISH_DOCS_PREFIX_PATTERN, PUBLISH_DOCS_USAGE_MESSAGE),
    "run-tests": (RUN_TESTS_COMMAND_PATTERN, RUN_TESTS_PREFIX_PATTERN, RUN_TESTS_USAGE_MESSAGE),
}
COMMIT_SHA_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)

CommandStatus = Literal["valid", "invalid_args", "ignore"]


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
    message: str = ""


@dataclass(frozen=True, slots=True)
class GateResult:
    """Outcome of evaluating whether a PR comment command should trigger a workflow."""

    should_run: bool
    sync_commands: str = "none"
    pr_number: int | None = None
    comment_id: int | None = None
    target_ref: str = ""
    target_sha: str = ""
    reason: str = ""


def _parse_optional_int(raw: str, *, field_name: str) -> int | None:
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        return int(stripped)
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {field_name}: {stripped!r}") from exc


def _build_run_link(*, ctx: GitHubContext) -> str | None:
    if not ctx.run_id:
        return None
    run_url = f"{ctx.server_url}/{ctx.repo}/actions/runs/{ctx.run_id}"
    run_label = f"Run #{ctx.run_number}" if ctx.run_number else "View workflow run"
    if ctx.run_attempt and ctx.run_attempt != "1":
        run_label = f"{run_label} (attempt {ctx.run_attempt})"
    return f"[{run_label}]({run_url})"


def _build_commit_link(*, ctx: GitHubContext, sha: str | None = None) -> str | None:
    resolved_sha = (sha if sha is not None else ctx.sha).strip()
    if not resolved_sha:
        return None
    short_sha = resolved_sha[:7]
    commit_url = f"{ctx.server_url}/{ctx.repo}/commit/{resolved_sha}"
    return f"[`{short_sha}`]({commit_url})"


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
            sync_mode = (match.group("sync") or "none").lower()
            return ParsedCommand(status="valid", command="deploy", sync_commands=sync_mode)
        if DEPLOY_PREFIX_PATTERN.match(normalized):
            return ParsedCommand(status="invalid_args", command="deploy", message=DEPLOY_USAGE_MESSAGE)
        return ParsedCommand(status="ignore", command="deploy")

    command_pattern, prefix_pattern, usage_message = NO_ARG_COMMAND_SPECS[expected_command]
    if command_pattern.fullmatch(normalized):
        return ParsedCommand(status="valid", command=expected_command)
    if prefix_pattern.match(normalized):
        return ParsedCommand(status="invalid_args", command=expected_command, message=usage_message)
    return ParsedCommand(status="ignore", command=expected_command)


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
        return GateResult(should_run=False, pr_number=pr_number, comment_id=comment_id, reason="bot_author")

    # Step 2: Check whether the comment matches the expected command.
    parsed = parse_pr_command(comment_body, expected_command)
    if parsed.status == "ignore":
        return GateResult(should_run=False, pr_number=pr_number, comment_id=comment_id, reason="ignored")

    # Step 3: Verify the commenter can modify the repository; stay silent if unauthorized.
    if not comment_author.strip() or not check_collaborator_permission(
        ctx=ctx, username=comment_author.strip(), request_fn=request_fn
    ):
        print(f"Ignoring '!{expected_command}' from unauthorized user '{comment_author}'.")
        return GateResult(should_run=False, pr_number=pr_number, comment_id=comment_id, reason="unauthorized")

    # Step 4: Report invalid arguments back to authorized users.
    if parsed.status == "invalid_args":
        add_comment_reaction(ctx=ctx, comment_id=comment_id, content="confused", request_fn=request_fn)
        post_issue_comment(
            ctx=ctx,
            pr_number=pr_number,
            body=f"### Invalid `!{expected_command}` command\n\n{parsed.message}",
            request_fn=request_fn,
        )
        return GateResult(should_run=False, pr_number=pr_number, comment_id=comment_id, reason="invalid_args")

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
                    "(run the Run Tests workflow manually from Actions for `main`, or comment `!deploy` "
                    "to test and deploy `main`)."
                )
            else:
                reason_line = "This PR is closed. Reopen the PR before running `!run-tests`."
            post_issue_comment(
                ctx=ctx,
                pr_number=pr_number,
                body=f"### Cannot run `!run-tests`\n\n{reason_line}",
                request_fn=request_fn,
            )
            return GateResult(should_run=False, pr_number=pr_number, comment_id=comment_id, reason="pr_not_open")

        head_sha = str((pr_data.get("head") or {}).get("sha") or "").strip()
        if not COMMIT_SHA_PATTERN.fullmatch(head_sha):
            raise GitHubApiError(message=f"Pull request #{pr_number} metadata missing valid head commit SHA.")

        # Pin CI to the exact PR head SHA observed here so a later push cannot swap tested code.
        normalized_sha = head_sha.lower()
        target_ref = f"refs/pull/{pr_number}/head"

        # Step 6: Acknowledge accepted command with an eyes reaction.
        add_comment_reaction(ctx=ctx, comment_id=comment_id, content="eyes", request_fn=request_fn)
        return GateResult(
            should_run=True,
            pr_number=pr_number,
            comment_id=comment_id,
            target_ref=target_ref,
            target_sha=normalized_sha,
            reason="accepted",
        )

    base_ref = (pr_data.get("base") or {}).get("ref")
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
        return GateResult(should_run=False, pr_number=pr_number, comment_id=comment_id, reason="pr_not_merged")

    # Step 6: Acknowledge accepted command with an eyes reaction.
    add_comment_reaction(ctx=ctx, comment_id=comment_id, content="eyes", request_fn=request_fn)
    return GateResult(
        should_run=True,
        sync_commands=parsed.sync_commands,
        pr_number=pr_number,
        comment_id=comment_id,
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
    comment_id: int | None,
    ci_result: str,
    deploy_result: str,
    request_fn: Callable[..., Any] = github_api_json,
) -> None:
    """Post a deploy failure comment on `pr_number` and add a `-1` reaction when available."""
    body = build_deploy_failure_body(ctx=ctx, ci_result=ci_result, deploy_result=deploy_result)
    post_issue_comment(ctx=ctx, pr_number=pr_number, body=body, request_fn=request_fn)
    add_comment_reaction(ctx=ctx, comment_id=comment_id, content="-1", request_fn=request_fn)


def build_docs_notification_body(
    *,
    ctx: GitHubContext,
    docs_result: str,
    docs_configured: bool,
    docs_base_url: str,
) -> tuple[str, str | None]:
    """Return `(comment_body, reaction)` for a public docs publish workflow result."""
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
        return "\n".join(lines), "rocket"

    if normalized_result == "success" and not docs_configured:
        lines = [
            "### \u2139\ufe0f Public Docs Publish Skipped",
            "",
            "Cloudflare Pages secrets/variables are not configured for this repository, so publishing was skipped.",
            "",
        ]
        if run_link:
            lines.append(f"- **Workflow Run:** {run_link}")
        return "\n".join(lines), None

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
    return "\n".join(lines), "-1"


def notify_docs_result(
    *,
    ctx: GitHubContext,
    pr_number: int,
    comment_id: int | None,
    docs_result: str,
    docs_configured: bool,
    docs_base_url: str,
    request_fn: Callable[..., Any] = github_api_json,
) -> None:
    """Post a public docs workflow outcome comment and optional reaction on `pr_number`."""
    body, reaction = build_docs_notification_body(
        ctx=ctx,
        docs_result=docs_result,
        docs_configured=docs_configured,
        docs_base_url=docs_base_url,
    )
    post_issue_comment(ctx=ctx, pr_number=pr_number, body=body, request_fn=request_fn)
    if reaction is not None:
        add_comment_reaction(ctx=ctx, comment_id=comment_id, content=reaction, request_fn=request_fn)


def build_tests_notification_body(
    *,
    ctx: GitHubContext,
    ci_result: str,
    target_sha: str = "",
) -> tuple[str, str]:
    """Return `(comment_body, reaction)` for a PR CI test run result."""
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
        if run_link:
            lines.append(f"- **Workflow Run:** {run_link}")
        return "\n".join(lines), "+1"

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
    return "\n".join(lines), "-1"


def notify_tests_result(
    *,
    ctx: GitHubContext,
    pr_number: int,
    comment_id: int | None,
    ci_result: str,
    target_sha: str = "",
    request_fn: Callable[..., Any] = github_api_json,
) -> None:
    """Post a CI test run outcome comment and reaction on `pr_number`."""
    body, reaction = build_tests_notification_body(
        ctx=ctx,
        ci_result=ci_result,
        target_sha=target_sha,
    )
    post_issue_comment(ctx=ctx, pr_number=pr_number, body=body, request_fn=request_fn)
    add_comment_reaction(ctx=ctx, comment_id=comment_id, content=reaction, request_fn=request_fn)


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
        comment_id = _parse_optional_int(os.environ.get("COMMENT_ID", ""), field_name="COMMENT_ID")

        if args.mode == "gate":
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
                    "pr_number": str(result.pr_number) if result.pr_number is not None else "",
                    "comment_id": str(result.comment_id) if result.comment_id is not None else "",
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
                comment_id=comment_id,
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
                comment_id=comment_id,
                docs_result=os.environ.get("DOCS_RESULT", "").strip(),
                docs_configured=docs_configured,
                docs_base_url=os.environ.get("DOCS_BASE_URL", "").strip(),
            )
            print(f"Posted docs publish status comment on PR #{pr_number}.")
            return 0

        if args.mode == "notify-tests":
            notify_tests_result(
                ctx=ctx,
                pr_number=pr_number,
                comment_id=comment_id,
                ci_result=os.environ.get("CI_RESULT", "").strip(),
                target_sha=os.environ.get("TARGET_SHA", "").strip(),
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

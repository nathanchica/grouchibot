from __future__ import annotations

import argparse
import html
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
from typing import Any, Final

DEFAULT_API_URL: Final[str] = "https://api.github.com"
DEFAULT_SERVER_URL: Final[str] = "https://github.com"
GITHUB_API_VERSION: Final[str] = "2022-11-28"
USER_AGENT: Final[str] = "grouchibot-pr-deploy-notifier/1.0"
REQUEST_TIMEOUT_SECONDS: Final[float] = 15.0
MAX_ATTEMPTS: Final[int] = 3
RETRY_BACKOFF_SECONDS: Final[float] = 1.5
TRANSIENT_HTTP_STATUSES: Final[frozenset[int]] = frozenset({429, 500, 502, 503, 504})
IDEMPOTENT_READ_METHODS: Final[frozenset[str]] = frozenset({"GET", "HEAD"})
MAX_COMMENT_PAGES: Final[int] = 20
MAX_COMMIT_SUBJECT_LEN: Final[int] = 180
COMMENT_MARKER_PREFIX: Final[str] = "<!-- grouchibot-deploy-notify:sha="
COMMENT_MARKER_SUFFIX: Final[str] = " -->"
MARKDOWN_ESCAPE_CHARS: Final[frozenset[str]] = frozenset(r"\`*_[]()!~|")
REVISION_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
MIGRATION_STATUS_APPLIED: Final[str] = "applied"
MIGRATION_STATUS_UP_TO_DATE: Final[str] = "up_to_date"
MIGRATION_STATUS_SUCCEEDED: Final[str] = "succeeded"


class GitHubApiError(RuntimeError):
    """Raised when a GitHub REST API request fails."""

    def __init__(self, *, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class DeployContext:
    """GitHub Actions metadata describing a completed production deploy."""

    repo: str
    sha: str
    branch: str
    token: str
    api_url: str = DEFAULT_API_URL
    server_url: str = DEFAULT_SERVER_URL
    run_id: str = ""
    run_number: str = ""
    run_attempt: str = ""
    commit_message: str = ""
    migration_status: str = ""
    migration_before: tuple[str, ...] = ()
    migration_applied: tuple[str, ...] = ()
    migration_after: tuple[str, ...] = ()
    pr_number: int | None = None
    comment_id: int | None = None
    sync_commands: str = ""


@dataclass(frozen=True, slots=True)
class MatchedPullRequest:
    """Minimal pull request details needed to comment on a deployed PR."""

    number: int
    title: str
    html_url: str


def build_comment_marker(*, sha: str) -> str:
    """Returns the hidden HTML marker used to deduplicate deploy comments by commit SHA."""
    return f"{COMMENT_MARKER_PREFIX}{sha}{COMMENT_MARKER_SUFFIX}"


def escape_markdown_html(text: str) -> str:
    """Escapes Markdown punctuation and HTML characters so user-authored text renders literally."""
    escaped_markdown = "".join(f"\\{ch}" if ch in MARKDOWN_ESCAPE_CHARS else ch for ch in text)
    return html.escape(escaped_markdown, quote=False)


def format_commit_subject(raw_message: str) -> str:
    """Extracts, truncates, and escapes a single-line commit subject for GitHub Markdown."""
    stripped = raw_message.strip()
    if not stripped:
        return ""
    first_line = stripped.splitlines()[0].strip()
    single_line = " ".join(first_line.split())
    if len(single_line) > MAX_COMMIT_SUBJECT_LEN:
        single_line = single_line[: MAX_COMMIT_SUBJECT_LEN - 3] + "..."
    return escape_markdown_html(single_line)


def parse_revision_list(raw: str) -> tuple[str, ...]:
    """Splits a comma-separated list of Alembic revision IDs into clean tokens."""
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _format_revision_code(rev: str) -> str:
    cleaned = rev.strip()
    if REVISION_PATTERN.fullmatch(cleaned):
        return f"`{cleaned}`"
    # Strip backticks before wrapping in inline code so unexpected characters cannot break Markdown spans.
    safe = escape_markdown_html(cleaned).replace(r"\`", "").replace("`", "")
    return f"`{safe}`" if safe else "`unknown`"


def format_migration_status_line(*, ctx: DeployContext) -> str | None:
    """Formats the database migration status bullet line when migration metadata is present."""
    status = ctx.migration_status.strip().lower()
    if not status:
        return None

    def _join_revs(revs: Sequence[str]) -> str:
        return ", ".join(_format_revision_code(rev) for rev in revs)

    if status == MIGRATION_STATUS_APPLIED:
        count = len(ctx.migration_applied)
        before_text = _join_revs(ctx.migration_before) if ctx.migration_before else "`base`"
        after_revs = ctx.migration_after or (ctx.migration_applied[-1:] if ctx.migration_applied else ())
        after_text = _join_revs(after_revs) if after_revs else ""
        if count > 0 and after_text:
            noun = "migration" if count == 1 else "migrations"
            return f"- **Database Migrations:** Succeeded ({count} {noun} applied: {before_text} -> {after_text})"
        if count > 0:
            noun = "migration" if count == 1 else "migrations"
            return f"- **Database Migrations:** Succeeded ({count} {noun} applied)"
        if after_text:
            return f"- **Database Migrations:** Succeeded (at {after_text})"
        return "- **Database Migrations:** Succeeded"

    if status == MIGRATION_STATUS_UP_TO_DATE:
        if ctx.migration_after:
            return f"- **Database Migrations:** No new migrations (already at {_join_revs(ctx.migration_after)})"
        return "- **Database Migrations:** No new migrations (already up to date)"

    if status == MIGRATION_STATUS_SUCCEEDED:
        if ctx.migration_after:
            return f"- **Database Migrations:** Succeeded (at {_join_revs(ctx.migration_after)})"
        return "- **Database Migrations:** Succeeded (`alembic upgrade head`)"

    return None


def build_deploy_comment_body(
    *,
    ctx: DeployContext,
    latest_head_sha: str | None,
) -> str:
    """Formats the Markdown PR comment announcing a successful production deploy."""
    short_sha = ctx.sha[:7]
    commit_url = f"{ctx.server_url}/{ctx.repo}/commit/{ctx.sha}"
    commit_link = f"[`{short_sha}`]({commit_url})"

    if latest_head_sha and latest_head_sha == ctx.sha:
        summary = f"Deployed commit {commit_link} to production. Prod is now on the latest `{ctx.branch}` head."
    elif latest_head_sha and latest_head_sha != ctx.sha:
        head_short = latest_head_sha[:7]
        head_url = f"{ctx.server_url}/{ctx.repo}/commit/{latest_head_sha}"
        summary = (
            f"Deployed commit {commit_link} to production. "
            f"(`{ctx.branch}` has since advanced to [`{head_short}`]({head_url}), which deploys separately.)"
        )
    else:
        summary = f"Deployed commit {commit_link} to production."

    subject = format_commit_subject(ctx.commit_message)
    commit_line = f"- **Commit:** {commit_link}" + (f" - {subject}" if subject else "")

    lines = [
        "### ✅ Production Deploy Succeeded",
        "",
        summary,
        "",
        commit_line,
        f"- **Branch:** `{ctx.branch}`",
    ]

    migration_line = format_migration_status_line(ctx=ctx)
    if migration_line:
        lines.append(migration_line)

    sync_mode = ctx.sync_commands.strip().lower()
    if sync_mode in {"guild", "global"}:
        lines.append(f"- **Slash Commands:** Synced (`{sync_mode}`)")

    if ctx.run_id:
        run_url = f"{ctx.server_url}/{ctx.repo}/actions/runs/{ctx.run_id}"
        run_label = f"Run #{ctx.run_number}" if ctx.run_number else "View workflow run"
        if ctx.run_attempt and ctx.run_attempt != "1":
            run_label = f"{run_label} (attempt {ctx.run_attempt})"
        lines.append(f"- **Deploy Run:** [{run_label}]({run_url})")

    lines.append(build_comment_marker(sha=ctx.sha))
    return "\n".join(lines)


def select_merged_pull_requests(
    *,
    pulls: Sequence[dict[str, Any]],
    sha: str,
    target_branch: str,
) -> list[MatchedPullRequest]:
    """Filters `/commits/{sha}/pulls` results down to merged PRs targeting `target_branch`."""
    merged_for_branch: list[dict[str, Any]] = [
        pr
        for pr in pulls
        if isinstance(pr, dict)
        and pr.get("merged_at")
        and (pr.get("base") or {}).get("ref") == target_branch
        and isinstance(pr.get("number"), int)
    ]

    exact_matches = [pr for pr in merged_for_branch if pr.get("merge_commit_sha") == sha]
    candidates = exact_matches or merged_for_branch

    deduped: dict[int, MatchedPullRequest] = {}
    for pr in candidates:
        number = pr["number"]
        deduped[number] = MatchedPullRequest(
            number=number,
            title=str(pr.get("title") or ""),
            html_url=str(pr.get("html_url") or ""),
        )

    return [deduped[num] for num in sorted(deduped)]


def github_api_json(
    *,
    url: str,
    token: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    """Executes an authenticated GitHub REST API JSON request, retrying only idempotent reads."""
    body_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
        "User-Agent": USER_AGENT,
    }
    if body_bytes is not None:
        headers["Content-Type"] = "application/json"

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


def fetch_commit_pull_requests(
    *,
    ctx: DeployContext,
    request_fn: Callable[..., Any] = github_api_json,
) -> list[MatchedPullRequest]:
    """Queries GitHub for merged PRs associated with `ctx.sha` on `ctx.branch`."""
    url = f"{ctx.api_url}/repos/{ctx.repo}/commits/{ctx.sha}/pulls?per_page=100"
    data = request_fn(url=url, token=ctx.token, method="GET")
    if not isinstance(data, list):
        raise GitHubApiError(message=f"Unexpected payload from {url}: expected JSON list.")
    return select_merged_pull_requests(pulls=data, sha=ctx.sha, target_branch=ctx.branch)


def fetch_latest_branch_head_sha(
    *,
    ctx: DeployContext,
    request_fn: Callable[..., Any] = github_api_json,
) -> str | None:
    """Looks up the current head SHA of `ctx.branch`, returning None if unavailable."""
    encoded_branch = urllib.parse.quote(ctx.branch, safe="/")
    url = f"{ctx.api_url}/repos/{ctx.repo}/git/ref/heads/{encoded_branch}"
    try:
        data = request_fn(url=url, token=ctx.token, method="GET")
    except GitHubApiError as exc:
        print(f"::warning::Could not inspect latest '{ctx.branch}' head SHA ({exc}).", file=sys.stderr)
        return None
    if not isinstance(data, dict):
        return None
    sha = (data.get("object") or {}).get("sha")
    return sha if isinstance(sha, str) and sha else None


def find_existing_deploy_comment_id(
    *,
    ctx: DeployContext,
    pr_number: int,
    marker: str,
    request_fn: Callable[..., Any] = github_api_json,
) -> int | None:
    """Searches PR issue comments for an existing comment matching `marker`."""
    for page in range(1, MAX_COMMENT_PAGES + 1):
        url = f"{ctx.api_url}/repos/{ctx.repo}/issues/{pr_number}/comments?per_page=100&page={page}"
        comments = request_fn(url=url, token=ctx.token, method="GET")
        if not isinstance(comments, list) or not comments:
            return None
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            body = comment.get("body")
            comment_id = comment.get("id")
            if isinstance(body, str) and marker in body and isinstance(comment_id, int):
                return comment_id
        if len(comments) < 100:
            return None
    return None


def _is_transient_api_error(exc: GitHubApiError) -> bool:
    return exc.status_code is None or exc.status_code in TRANSIENT_HTTP_STATUSES


def _patch_pr_comment_with_retries(
    *,
    ctx: DeployContext,
    comment_id: int,
    body: str,
    request_fn: Callable[..., Any],
    sleep_fn: Callable[[float], None],
) -> None:
    url = f"{ctx.api_url}/repos/{ctx.repo}/issues/comments/{comment_id}"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            request_fn(url=url, token=ctx.token, method="PATCH", payload={"body": body})
            return
        except GitHubApiError as exc:
            if not _is_transient_api_error(exc) or attempt >= MAX_ATTEMPTS:
                raise
            sleep_fn(RETRY_BACKOFF_SECONDS * attempt)


def upsert_pr_comment(
    *,
    ctx: DeployContext,
    pr_number: int,
    body: str,
    request_fn: Callable[..., Any] = github_api_json,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str:
    """Creates or updates the deploy status comment on `pr_number`, returning 'created' or 'updated'."""
    marker = build_comment_marker(sha=ctx.sha)
    existing_id = find_existing_deploy_comment_id(
        ctx=ctx,
        pr_number=pr_number,
        marker=marker,
        request_fn=request_fn,
    )
    if existing_id is not None:
        _patch_pr_comment_with_retries(
            ctx=ctx,
            comment_id=existing_id,
            body=body,
            request_fn=request_fn,
            sleep_fn=sleep_fn,
        )
        return "updated"

    post_url = f"{ctx.api_url}/repos/{ctx.repo}/issues/{pr_number}/comments"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            request_fn(url=post_url, token=ctx.token, method="POST", payload={"body": body})
            return "created"
        except GitHubApiError as exc:
            if not _is_transient_api_error(exc) or attempt >= MAX_ATTEMPTS:
                raise
            sleep_fn(RETRY_BACKOFF_SECONDS * attempt)
            # The previous POST may have succeeded before the transient error; re-check before retrying.
            existing_id = find_existing_deploy_comment_id(
                ctx=ctx,
                pr_number=pr_number,
                marker=marker,
                request_fn=request_fn,
            )
            if existing_id is not None:
                _patch_pr_comment_with_retries(
                    ctx=ctx,
                    comment_id=existing_id,
                    body=body,
                    request_fn=request_fn,
                    sleep_fn=sleep_fn,
                )
                return "created"

    raise GitHubApiError(message=f"GitHub API POST {post_url} exhausted retry attempts.")


def _parse_optional_int(raw: str, *, field_name: str) -> int | None:
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        return int(stripped)
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {field_name}: {stripped!r}") from exc


def add_comment_reaction(
    *,
    ctx: DeployContext,
    comment_id: int,
    content: str,
    request_fn: Callable[..., Any] = github_api_json,
) -> None:
    """Adds an emoji reaction to a comment on a best-effort basis."""
    url = f"{ctx.api_url}/repos/{ctx.repo}/issues/comments/{comment_id}/reactions"
    try:
        request_fn(url=url, token=ctx.token, method="POST", payload={"content": content})
    except GitHubApiError as exc:
        print(f"::warning::Failed to add '{content}' reaction to comment {comment_id} ({exc}).", file=sys.stderr)


def load_deploy_context_from_env() -> DeployContext:
    """Builds `DeployContext` from standard GitHub Actions environment variables."""
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    sha = os.environ.get("GITHUB_SHA", "").strip()
    branch = os.environ.get("GITHUB_REF_NAME", "").strip() or "main"
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    api_url = (os.environ.get("GITHUB_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL).rstrip("/")
    server_url = (os.environ.get("GITHUB_SERVER_URL", DEFAULT_SERVER_URL).strip() or DEFAULT_SERVER_URL).rstrip("/")

    missing = [
        name
        for name, val in (
            ("GITHUB_REPOSITORY", repo),
            ("GITHUB_SHA", sha),
            ("GITHUB_TOKEN", token),
        )
        if not val
    ]
    if missing:
        raise ValueError(f"Missing required environment variable(s): {', '.join(missing)}")

    return DeployContext(
        repo=repo,
        sha=sha,
        branch=branch,
        token=token,
        api_url=api_url,
        server_url=server_url,
        run_id=os.environ.get("GITHUB_RUN_ID", "").strip(),
        run_number=os.environ.get("GITHUB_RUN_NUMBER", "").strip(),
        run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT", "").strip(),
        commit_message=os.environ.get("COMMIT_MESSAGE", ""),
        migration_status=os.environ.get("MIGRATION_STATUS", "").strip(),
        migration_before=parse_revision_list(os.environ.get("MIGRATION_BEFORE", "")),
        migration_applied=parse_revision_list(os.environ.get("MIGRATION_APPLIED", "")),
        migration_after=parse_revision_list(os.environ.get("MIGRATION_AFTER", "")),
        pr_number=_parse_optional_int(os.environ.get("PR_NUMBER", ""), field_name="PR_NUMBER"),
        comment_id=_parse_optional_int(os.environ.get("COMMENT_ID", ""), field_name="COMMENT_ID"),
        sync_commands=os.environ.get("SYNC_COMMANDS", "").strip(),
    )


def notify_merged_prs(
    *,
    ctx: DeployContext,
    dry_run: bool = False,
    request_fn: Callable[..., Any] = github_api_json,
) -> int:
    """Posts or updates deploy confirmation comments on merged PRs for `ctx.sha`."""
    # When triggered from a PR comment command, target that PR directly instead of searching by commit.
    if ctx.pr_number is not None:
        prs = [MatchedPullRequest(number=ctx.pr_number, title="", html_url="")]
    else:
        prs = fetch_commit_pull_requests(ctx=ctx, request_fn=request_fn)
    if not prs:
        print(f"No merged pull request found for {ctx.sha[:7]} on '{ctx.branch}'; skipping PR notification.")
        return 0

    latest_head_sha = fetch_latest_branch_head_sha(ctx=ctx, request_fn=request_fn)
    body = build_deploy_comment_body(ctx=ctx, latest_head_sha=latest_head_sha)

    for pr in prs:
        if dry_run:
            print(f"[dry-run] Would comment on PR #{pr.number}:\n{body}")
            continue
        action = upsert_pr_comment(
            ctx=ctx,
            pr_number=pr.number,
            body=body,
            request_fn=request_fn,
        )
        print(f"{action.capitalize()} deploy confirmation comment on PR #{pr.number} ({pr.html_url or pr.title}).")

    if not dry_run and ctx.comment_id is not None:
        add_comment_reaction(ctx=ctx, comment_id=ctx.comment_id, content="rocket", request_fn=request_fn)

    return len(prs)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parses CLI arguments for `scripts/notify_pr_deploy.py`."""
    parser = argparse.ArgumentParser(
        description="Comment on merged pull request(s) after a successful production deploy.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve PRs and render comment body without posting to GitHub.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `scripts/notify_pr_deploy.py`."""
    args = parse_args(argv)
    try:
        ctx = load_deploy_context_from_env()
        notify_merged_prs(ctx=ctx, dry_run=args.dry_run)
    except (ValueError, GitHubApiError) as exc:
        print(f"::warning::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

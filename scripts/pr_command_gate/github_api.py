"""GitHub REST API client and commit status helpers for PR command gating."""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from scripts.pr_command_gate.models import (
    ACTIVE_WORKFLOW_RUN_STATUSES,
    ALLOWED_PERMISSIONS,
    CI_STATUS_CONTEXT,
    COMMIT_STATUS_STATES,
    GITHUB_API_VERSION,
    IDEMPOTENT_READ_METHODS,
    MAX_ATTEMPTS,
    MAX_STATUS_DESCRIPTION_LEN,
    REQUEST_TIMEOUT_SECONDS,
    RETRY_BACKOFF_SECONDS,
    TRANSIENT_HTTP_STATUSES,
    USER_AGENT,
    CommitStatusSnapshot,
    CommitStatusState,
    GitHubApiError,
    GitHubContext,
    build_run_url,
    extract_run_id_from_url,
    normalize_commit_sha,
    normalize_status_context,
)


def _is_transient_api_error(exc: GitHubApiError) -> bool:
    return exc.status_code is None or exc.status_code in TRANSIENT_HTTP_STATUSES


def extract_github_error_message(exc: GitHubApiError) -> str:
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
                if not raw:
                    return None
                try:
                    return json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise GitHubApiError(
                        message=f"GitHub API {method} {url} returned invalid JSON: {exc}",
                        status_code=getattr(resp, "status", None),
                    ) from exc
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
    normalized_sha = normalize_commit_sha(sha, purpose="status update")
    clean_context = normalize_status_context(context)

    clean_description = " ".join(description.split())
    if len(clean_description) > MAX_STATUS_DESCRIPTION_LEN:
        clean_description = clean_description[: MAX_STATUS_DESCRIPTION_LEN - 3] + "..."

    payload: dict[str, Any] = {
        "state": state,
        "context": clean_context,
        "description": clean_description,
    }
    raw_target_url = build_run_url(ctx=ctx) if target_url is None else target_url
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
    normalized_sha = normalize_commit_sha(sha, purpose="status lookup")
    clean_context = normalize_status_context(context)

    url = f"{ctx.api_url}/repos/{ctx.repo}/commits/{normalized_sha}/status?per_page=100"
    data = request_fn(url=url, token=ctx.token, method="GET")
    if not isinstance(data, dict) or not isinstance(data.get("statuses"), list):
        raise GitHubApiError(message=f"Unexpected payload from {url}: expected object with 'statuses' list.")

    for status_entry in data["statuses"]:
        if isinstance(status_entry, dict) and status_entry.get("context") == clean_context:
            state = str(status_entry.get("state") or "").strip().lower()
            description = str(status_entry.get("description") or "").strip()
            target_url = str(status_entry.get("target_url") or "").strip()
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


def is_status_owned_by_other_run(
    *,
    ctx: GitHubContext,
    sha: str,
    request_fn: Callable[..., Any],
) -> tuple[bool, str]:
    """Return `(True, owner_url)` when `ci/run-tests` on `sha` points to a different workflow run."""
    current_run_url = build_run_url(ctx=ctx)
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


def is_in_flight_ci_status(
    *,
    ctx: GitHubContext,
    status: CommitStatusSnapshot | None,
    request_fn: Callable[..., Any],
) -> bool:
    """Return True when `status` is `pending` and points to a different, still-active workflow run."""
    if status is None or status.state != "pending":
        return False
    existing_run_id = extract_run_id_from_url(ctx=ctx, target_url=status.target_url)
    # Without a matching run ID in this repo, treat pending as stale so !run-tests cannot deadlock.
    if existing_run_id is None or existing_run_id == ctx.run_id:
        return False
    run_status = fetch_workflow_run_status(ctx=ctx, run_id=existing_run_id, request_fn=request_fn)
    return run_status in ACTIVE_WORKFLOW_RUN_STATUSES

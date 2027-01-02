"""Classification helpers for skipping CI on docs-only pull requests."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from scripts.pr_command_gate.github_api import github_api_json
from scripts.pr_command_gate.models import (
    MAX_DOCS_ONLY_FILES,
    PR_FILES_PAGE_SIZE,
    GitHubApiError,
    GitHubContext,
)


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


def is_docs_only_path(path: str) -> bool:
    """Return True if a repo-relative file path is a markdown doc under `docs/` or at repo root."""
    # Preserve exact API-provided path bytes without trimming so surrounding whitespace cannot alter classification.
    if not path or path != path.strip() or path.startswith("/") or ".." in path.split("/"):
        return False
    if not path.lower().endswith(".md"):
        return False
    # Only allow docs/ markdown files and top-level markdown files (never command_docs/ Python code).
    return path.startswith("docs/") or "/" not in path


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

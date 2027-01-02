"""Shared constants, types, validation helpers, and data models for PR command gating."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final, Literal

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
SHORT_SHA_LENGTH: Final[int] = 7

CommandStatus = Literal["valid", "invalid_args", "ignore"]
CommitStatusState = Literal["error", "failure", "pending", "success"]
BranchDeleteState = Literal[
    "deleted",
    "already_deleted",
    "skipped_fork",
    "skipped_protected",
    "skipped_dependent_pr",
    "failed",
]
MergeState = Literal[
    "merged",
    "skipped_not_open",
    "skipped_draft",
    "skipped_superseded",
    "skipped_no_sha",
    "failed",
]


def build_run_url(*, ctx: GitHubContext) -> str | None:
    """Return the GitHub Actions run URL for `ctx.run_id`, or None when unset."""
    if not ctx.run_id:
        return None
    return f"{ctx.server_url}/{ctx.repo}/actions/runs/{ctx.run_id}"


def extract_run_id_from_url(*, ctx: GitHubContext, target_url: str) -> str | None:
    """Extract the numeric workflow run ID from a run URL belonging to `ctx.repo`."""
    clean_url = target_url.strip()
    if not clean_url:
        return None
    prefix = f"{ctx.server_url}/{ctx.repo}/actions/runs/"
    match = re.match(rf"^{re.escape(prefix)}(?P<run_id>\d+)(?:$|[/?#])", clean_url)
    return match.group("run_id") if match else None


def normalize_commit_sha(sha: str, *, purpose: str) -> str:
    """Validate and lowercase a full 40-character hexadecimal commit SHA."""
    normalized = sha.strip().lower()
    if not COMMIT_SHA_PATTERN.fullmatch(normalized):
        raise ValueError(f"Invalid commit SHA for {purpose}: {sha!r}")
    return normalized


def normalize_status_context(context: str) -> str:
    """Strip and verify that a GitHub commit status context name is non-empty."""
    clean_context = context.strip()
    if not clean_context:
        raise ValueError("Commit status context must be non-empty.")
    return clean_context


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
class BranchDeleteOutcome:
    """Outcome of attempting to delete a PR's head branch after auto-merge."""

    state: BranchDeleteState
    branch: str = ""
    detail: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class MergeOutcome:
    """Outcome of attempting to auto-merge a pull request after checks pass."""

    state: MergeState
    detail: str = ""
    branch_delete: BranchDeleteOutcome | None = None


@dataclass(frozen=True, slots=True)
class CommitStatusSnapshot:
    """Latest GitHub commit status entry for a single status context."""

    state: str
    description: str = ""
    target_url: str = ""

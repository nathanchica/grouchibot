"""Parsing rules for PR comment commands (!deploy, !publish-docs, !run-tests)."""

from __future__ import annotations

import re
from typing import Final

from scripts.pr_command_gate.models import ParsedCommand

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
    "Usage: `!run-tests` or `!run-tests --merge-on-green` "
    "(merges the PR and deletes its head branch automatically if checks pass)."
)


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

"""CLI entrypoint and environment loading for `python3 -m scripts.pr_command_gate`."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from scripts.pr_command_gate.commands import SUPPORTED_COMMANDS
from scripts.pr_command_gate.gate import evaluate_gate
from scripts.pr_command_gate.github_api import github_api_json
from scripts.pr_command_gate.models import (
    DEFAULT_API_URL,
    DEFAULT_SERVER_URL,
    DEFAULT_TARGET_BRANCH,
    GitHubApiError,
    GitHubContext,
)
from scripts.pr_command_gate.notifications import (
    notify_deploy_failure,
    notify_docs_result,
    notify_tests_result,
)


def _parse_optional_int(raw: str, *, field_name: str) -> int | None:
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        return int(stripped)
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {field_name}: {stripped!r}") from exc


def _write_github_outputs(outputs: dict[str, str]) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not output_path:
        return
    with Path(output_path).open("a", encoding="utf-8") as fp:
        for key, value in outputs.items():
            # Strip newlines so untrusted values cannot inject extra output keys.
            clean_value = value.replace("\r", "").replace("\n", "")
            fp.write(f"{key}={clean_value}\n")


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
    """Parse CLI arguments for `python3 -m scripts.pr_command_gate`."""
    parser = argparse.ArgumentParser(description="Validate PR comment commands and post workflow status comments.")
    subparsers = parser.add_subparsers(dest="mode", required=True)

    gate_parser = subparsers.add_parser("gate", help="Validate a PR comment command and write GitHub outputs.")
    gate_parser.add_argument("--command", required=True, choices=sorted(SUPPORTED_COMMANDS))

    subparsers.add_parser("notify-deploy-failure", help="Comment on a PR when a requested deploy fails.")
    subparsers.add_parser("notify-docs", help="Comment on a PR with the public docs publish outcome.")
    subparsers.add_parser("notify-tests", help="Comment on a PR with the CI test run outcome.")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `python3 -m scripts.pr_command_gate`."""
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
                request_fn=github_api_json,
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
                request_fn=github_api_json,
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

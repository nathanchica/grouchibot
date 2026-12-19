import io
import json
import urllib.error
import urllib.request
from email.message import Message
from typing import Any

import pytest

from scripts.notify_pr_deploy import (
    DeployContext,
    GitHubApiError,
    build_comment_marker,
    build_deploy_comment_body,
    escape_markdown_html,
    format_commit_subject,
    format_migration_status_line,
    github_api_json,
    load_deploy_context_from_env,
    main,
    notify_merged_prs,
    parse_revision_list,
    select_merged_pull_requests,
    upsert_pr_comment,
)


def _sample_context(
    *,
    commit_message: str = "Merge pull request #104 from nathanchica/feature",
    migration_status: str = "",
    migration_before: tuple[str, ...] = (),
    migration_applied: tuple[str, ...] = (),
    migration_after: tuple[str, ...] = (),
) -> DeployContext:
    return DeployContext(
        repo="nathanchica/grouchibot",
        sha="92afe8a111111111111111111111111111111111",
        branch="main",
        token="ghs_test_token",
        api_url="https://api.github.com",
        server_url="https://github.com",
        run_id="987654321",
        run_number="42",
        run_attempt="1",
        commit_message=commit_message,
        migration_status=migration_status,
        migration_before=migration_before,
        migration_applied=migration_applied,
        migration_after=migration_after,
    )


def test_format_commit_subject_takes_first_line_truncates_and_escapes():
    assert format_commit_subject("") == ""
    assert format_commit_subject("   \n  ") == ""
    assert format_commit_subject("First line\n\nSecond paragraph") == "First line"
    long_msg = "x" * 200
    formatted = format_commit_subject(long_msg)
    assert len(formatted) == 180
    assert formatted.endswith("...")

    assert escape_markdown_html("[deployment details](https://example.com)") == (
        r"\[deployment details\]\(https://example.com\)"
    )
    assert escape_markdown_html('<img src="x" /> & <!-- comment -->') == (
        r'&lt;img src="x" /&gt; &amp; &lt;\!-- comment --&gt;'
    )
    assert escape_markdown_html(r"\`*_~|!") == r"\\\`\*\_\~\|\!"

    injected = format_commit_subject(
        "Fix [deployment details](https://example.com) & <script>alert(1)</script> *bold* `code`"
    )
    assert injected == (
        r"Fix \[deployment details\]\(https://example.com\) &amp; "
        r"&lt;script&gt;alert\(1\)&lt;/script&gt; \*bold\* \`code\`"
    )


def test_select_merged_pull_requests_filters_and_prefers_exact_merge_commit():
    sha = "92afe8a111111111111111111111111111111111"
    pulls = [
        # Open PR sharing commit: must be ignored
        {
            "number": 105,
            "state": "open",
            "merged_at": None,
            "merge_commit_sha": None,
            "base": {"ref": "main"},
            "title": "Followup",
            "html_url": "https://github.com/nathanchica/grouchibot/pull/105",
        },
        # Merged PR targeting a different branch: must be ignored
        {
            "number": 102,
            "state": "closed",
            "merged_at": "2026-12-09T10:00:00Z",
            "merge_commit_sha": sha,
            "base": {"ref": "staging"},
            "title": "Staging backport",
            "html_url": "https://github.com/nathanchica/grouchibot/pull/102",
        },
        # Older merged PR whose branch commit happened to match, different merge_commit_sha
        {
            "number": 103,
            "state": "closed",
            "merged_at": "2026-12-09T11:00:00Z",
            "merge_commit_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "base": {"ref": "main"},
            "title": "Older PR",
            "html_url": "https://github.com/nathanchica/grouchibot/pull/103",
        },
        # Exact match for merge_commit_sha
        {
            "number": 104,
            "state": "closed",
            "merged_at": "2026-12-10T03:00:00Z",
            "merge_commit_sha": sha,
            "base": {"ref": "main"},
            "title": "Target PR",
            "html_url": "https://github.com/nathanchica/grouchibot/pull/104",
        },
    ]

    matched = select_merged_pull_requests(pulls=pulls, sha=sha, target_branch="main")
    assert [pr.number for pr in matched] == [104]
    assert matched[0].title == "Target PR"


def test_select_merged_pull_requests_falls_back_when_no_exact_merge_commit_sha():
    sha = "92afe8a111111111111111111111111111111111"
    pulls = [
        {
            "number": 104,
            "state": "closed",
            "merged_at": "2026-12-10T03:00:00Z",
            "merge_commit_sha": None,
            "base": {"ref": "main"},
            "title": "Fast-forward PR",
            "html_url": "https://github.com/nathanchica/grouchibot/pull/104",
        },
    ]

    matched = select_merged_pull_requests(pulls=pulls, sha=sha, target_branch="main")
    assert [pr.number for pr in matched] == [104]


def test_build_deploy_comment_body_variants():
    ctx = _sample_context(
        migration_status="applied",
        migration_before=("0010_user_availability_paused",),
        migration_applied=("0011_party_channel_id",),
        migration_after=("0011_party_channel_id",),
    )

    latest_body = build_deploy_comment_body(ctx=ctx, latest_head_sha=ctx.sha)
    assert "### ✅ Production Deploy Succeeded" in latest_body
    assert "Prod is now on the latest `main` head." in latest_body
    assert "—" not in latest_body
    assert "[`92afe8a`](https://github.com/nathanchica/grouchibot/commit/92afe8a111111111111111111111111111111111)" in (
        latest_body
    )
    assert " - Merge pull request #104 from nathanchica/feature" in latest_body
    assert (
        "- **Database Migrations:** Succeeded (1 migration applied: "
        "`0010_user_availability_paused` -> `0011_party_channel_id`)"
    ) in latest_body
    assert "[Run #42](https://github.com/nathanchica/grouchibot/actions/runs/987654321)" in latest_body
    assert build_comment_marker(sha=ctx.sha) in latest_body

    advanced_sha = "abcdef1222222222222222222222222222222222"
    advanced_body = build_deploy_comment_body(ctx=ctx, latest_head_sha=advanced_sha)
    assert "`main` has since advanced to [`abcdef1`](https://github.com/nathanchica/grouchibot/commit/" in advanced_body
    assert "Prod is now on the latest" not in advanced_body
    assert "—" not in advanced_body

    fallback_body = build_deploy_comment_body(
        ctx=DeployContext(
            repo="nathanchica/grouchibot",
            sha=ctx.sha,
            branch="main",
            token="ghs_test_token",
            run_id="987654321",
            run_number="42",
            run_attempt="2",
            commit_message="",
        ),
        latest_head_sha=None,
    )
    assert "Deployed commit [`92afe8a`]" in fallback_body
    assert "Run #42 (attempt 2)" in fallback_body
    assert "—" not in fallback_body
    assert " - " not in fallback_body
    assert "Database Migrations" not in fallback_body

    malicious_body = build_deploy_comment_body(
        ctx=_sample_context(commit_message="[deployment details](https://example.com) <a href='x'>hi</a>"),
        latest_head_sha=ctx.sha,
    )
    assert "[deployment details](https://example.com)" not in malicious_body
    assert r"\[deployment details\]\(https://example.com\)" in malicious_body
    assert "<a " not in malicious_body
    assert "&lt;a href='x'&gt;hi&lt;/a&gt;" in malicious_body


def test_format_migration_status_line_variants():
    assert parse_revision_list(" 0010_a , , 0011_b ") == ("0010_a", "0011_b")
    assert parse_revision_list("") == ()

    assert format_migration_status_line(ctx=_sample_context()) is None
    assert format_migration_status_line(ctx=_sample_context(migration_status="unknown")) is None

    assert (
        format_migration_status_line(
            ctx=_sample_context(
                migration_status="applied",
                migration_applied=("0001_init", "0002_next"),
                migration_after=("0002_next",),
            )
        )
        == "- **Database Migrations:** Succeeded (2 migrations applied: `base` -> `0002_next`)"
    )
    assert (
        format_migration_status_line(
            ctx=_sample_context(
                migration_status="applied",
                migration_applied=("0011_party_channel_id",),
            )
        )
        == "- **Database Migrations:** Succeeded (1 migration applied: `base` -> `0011_party_channel_id`)"
    )
    assert (
        format_migration_status_line(
            ctx=_sample_context(
                migration_status="applied",
                migration_after=("0011_party_channel_id",),
            )
        )
        == "- **Database Migrations:** Succeeded (at `0011_party_channel_id`)"
    )
    assert (
        format_migration_status_line(ctx=_sample_context(migration_status="applied"))
        == "- **Database Migrations:** Succeeded"
    )
    assert (
        format_migration_status_line(
            ctx=_sample_context(
                migration_status="up_to_date",
                migration_after=("0011_party_channel_id",),
            )
        )
        == "- **Database Migrations:** No new migrations (already at `0011_party_channel_id`)"
    )
    assert (
        format_migration_status_line(ctx=_sample_context(migration_status="up_to_date"))
        == "- **Database Migrations:** No new migrations (already up to date)"
    )
    assert (
        format_migration_status_line(
            ctx=_sample_context(
                migration_status="succeeded",
                migration_after=("0011_party_channel_id",),
            )
        )
        == "- **Database Migrations:** Succeeded (at `0011_party_channel_id`)"
    )
    assert (
        format_migration_status_line(ctx=_sample_context(migration_status="succeeded"))
        == "- **Database Migrations:** Succeeded (`alembic upgrade head`)"
    )

    sanitized_line = format_migration_status_line(
        ctx=_sample_context(
            migration_status="up_to_date",
            migration_after=("rev`injected<tag>",),
        )
    )
    assert sanitized_line is not None
    assert "<tag>" not in sanitized_line
    assert sanitized_line.count("`") == 2


def test_notify_merged_prs_creates_new_comment():
    ctx = _sample_context()
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        assert token == ctx.token
        calls.append((method, url, payload))
        if url.endswith("/pulls?per_page=100"):
            return [
                {
                    "number": 104,
                    "merged_at": "2026-12-10T03:00:00Z",
                    "merge_commit_sha": ctx.sha,
                    "base": {"ref": "main"},
                    "title": "PR 104",
                    "html_url": "https://github.com/nathanchica/grouchibot/pull/104",
                }
            ]
        if url.endswith("/git/ref/heads/main"):
            return {"object": {"sha": ctx.sha}}
        if "/issues/104/comments?" in url:
            return []
        if method == "POST" and url.endswith("/issues/104/comments"):
            return {"id": 555}
        raise AssertionError(f"Unexpected API call: {method} {url}")

    count = notify_merged_prs(ctx=ctx, request_fn=fake_request)
    assert count == 1
    assert calls[-1][0] == "POST"
    assert calls[-1][1].endswith("/issues/104/comments")
    assert calls[-1][2] is not None
    assert "Prod is now on the latest `main` head." in calls[-1][2]["body"]


def test_notify_merged_prs_updates_existing_marker_comment_across_pages():
    ctx = _sample_context()
    marker = build_comment_marker(sha=ctx.sha)
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    page_one_comments = [{"id": idx, "body": f"comment {idx}"} for idx in range(1, 101)]
    page_two_comments = [{"id": 999, "body": f"Previous message\n{marker}"}]

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        if url.endswith("/pulls?per_page=100"):
            return [
                {
                    "number": 104,
                    "merged_at": "2026-12-10T03:00:00Z",
                    "merge_commit_sha": ctx.sha,
                    "base": {"ref": "main"},
                    "title": "PR 104",
                    "html_url": "https://github.com/nathanchica/grouchibot/pull/104",
                }
            ]
        if url.endswith("/git/ref/heads/main"):
            raise GitHubApiError(message="temporary error", status_code=503)
        if url.endswith("/issues/104/comments?per_page=100&page=1"):
            return page_one_comments
        if url.endswith("/issues/104/comments?per_page=100&page=2"):
            return page_two_comments
        if method == "PATCH" and url.endswith("/issues/comments/999"):
            return {"id": 999}
        raise AssertionError(f"Unexpected API call: {method} {url}")

    count = notify_merged_prs(ctx=ctx, request_fn=fake_request)
    assert count == 1
    assert calls[-1][0] == "PATCH"
    assert calls[-1][1].endswith("/issues/comments/999")
    assert calls[-1][2] is not None
    assert marker in calls[-1][2]["body"]


def test_notify_merged_prs_skips_when_no_pr_found_and_supports_dry_run(capsys: pytest.CaptureFixture[str]):
    ctx = _sample_context()

    def fake_no_pr(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        assert url.endswith("/pulls?per_page=100")
        return []

    assert notify_merged_prs(ctx=ctx, request_fn=fake_no_pr) == 0
    assert "skipping PR notification" in capsys.readouterr().out

    def fake_dry_run(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        assert method == "GET"
        if url.endswith("/pulls?per_page=100"):
            return [
                {
                    "number": 104,
                    "merged_at": "2026-12-10T03:00:00Z",
                    "merge_commit_sha": ctx.sha,
                    "base": {"ref": "main"},
                    "title": "PR 104",
                    "html_url": "https://github.com/nathanchica/grouchibot/pull/104",
                }
            ]
        if url.endswith("/git/ref/heads/main"):
            return {"object": {"sha": ctx.sha}}
        raise AssertionError(f"Dry run should not call {method} {url}")

    assert notify_merged_prs(ctx=ctx, dry_run=True, request_fn=fake_dry_run) == 1
    assert "[dry-run] Would comment on PR #104:" in capsys.readouterr().out


def test_github_api_json_retries_only_idempotent_reads_and_fails_on_403(monkeypatch: pytest.MonkeyPatch):
    attempts = 0
    sleep_delays: list[float] = []

    class FakeResponse:
        def __init__(self, data: dict[str, Any]) -> None:
            self._payload = json.dumps(data).encode("utf-8")

        def read(self) -> bytes:
            return self._payload

        def __enter__(self) -> "FakeResponse":
            return self

        def __exit__(self, *args: object) -> bool:
            return False

    def fake_urlopen_retry(req: Any, timeout: float) -> FakeResponse:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise urllib.error.HTTPError(
                url=req.full_url,
                code=502,
                msg="Bad Gateway",
                hdrs=Message(),
                fp=io.BytesIO(b"bad gateway"),
            )
        return FakeResponse({"ok": True})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_retry)
    result = github_api_json(
        url="https://api.github.com/repos/o/r/commits/abc/pulls",
        token="secret_token",
        sleep_fn=sleep_delays.append,
    )
    assert result == {"ok": True}
    assert attempts == 2
    assert sleep_delays == [1.5]

    post_attempts = 0
    post_sleeps: list[float] = []

    def fake_urlopen_post_502(req: Any, timeout: float) -> FakeResponse:
        nonlocal post_attempts
        post_attempts += 1
        raise urllib.error.HTTPError(
            url=req.full_url,
            code=502,
            msg="Bad Gateway",
            hdrs=Message(),
            fp=io.BytesIO(b"bad gateway"),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_post_502)
    with pytest.raises(GitHubApiError) as post_exc:
        github_api_json(
            url="https://api.github.com/repos/o/r/issues/104/comments",
            token="secret_token",
            method="POST",
            payload={"body": "hi"},
            sleep_fn=post_sleeps.append,
        )
    assert post_exc.value.status_code == 502
    assert post_attempts == 1
    assert post_sleeps == []

    def fake_urlopen_403(req: Any, timeout: float) -> Any:
        raise urllib.error.HTTPError(
            url=req.full_url,
            code=403,
            msg="Forbidden",
            hdrs=Message(),
            fp=io.BytesIO(b"Resource not accessible by integration"),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_403)
    with pytest.raises(GitHubApiError) as exc_info:
        github_api_json(
            url="https://api.github.com/repos/o/r/issues/104/comments",
            token="secret_token",
            method="POST",
            payload={"body": "hi"},
            sleep_fn=sleep_delays.append,
        )
    assert exc_info.value.status_code == 403
    assert "secret_token" not in str(exc_info.value)


def test_upsert_pr_comment_rechecks_marker_after_uncertain_post_failure():
    ctx = _sample_context()
    marker = build_comment_marker(sha=ctx.sha)
    body = f"Deployed\n{marker}"

    # Case 1: POST succeeds server-side before client sees 502 -> re-check finds comment, patches it, no duplicate POST.
    persisted_after_failed_post = False
    calls_server_succeeded: list[tuple[str, str]] = []
    sleeps_case1: list[float] = []

    def fake_request_post_persisted(
        *, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None
    ) -> Any:
        nonlocal persisted_after_failed_post
        calls_server_succeeded.append((method, url))
        if method == "GET" and "/issues/104/comments?" in url:
            return [{"id": 777, "body": body}] if persisted_after_failed_post else []
        if method == "POST":
            persisted_after_failed_post = True
            raise GitHubApiError(message="502 after create", status_code=502)
        if method == "PATCH" and url.endswith("/issues/comments/777"):
            return {"id": 777}
        raise AssertionError(f"Unexpected call: {method} {url}")

    result1 = upsert_pr_comment(
        ctx=ctx,
        pr_number=104,
        body=body,
        request_fn=fake_request_post_persisted,
        sleep_fn=sleeps_case1.append,
    )
    assert result1 == "created"
    assert [m for m, _ in calls_server_succeeded] == ["GET", "POST", "GET", "PATCH"]
    assert sleeps_case1 == [1.5]

    # Case 2: POST fails with network error before reaching GitHub -> re-check finds nothing, retries POST safely.
    post_count = 0
    calls_server_missed: list[tuple[str, str]] = []
    sleeps_case2: list[float] = []

    def fake_request_post_retried(
        *, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None
    ) -> Any:
        nonlocal post_count
        calls_server_missed.append((method, url))
        if method == "GET" and "/issues/104/comments?" in url:
            return []
        if method == "POST":
            post_count += 1
            if post_count == 1:
                raise GitHubApiError(message="network timeout")
            return {"id": 888}
        raise AssertionError(f"Unexpected call: {method} {url}")

    result2 = upsert_pr_comment(
        ctx=ctx,
        pr_number=104,
        body=body,
        request_fn=fake_request_post_retried,
        sleep_fn=sleeps_case2.append,
    )
    assert result2 == "created"
    assert [m for m, _ in calls_server_missed] == ["GET", "POST", "GET", "POST"]
    assert sleeps_case2 == [1.5]

    # Case 3: Non-transient 403 on POST fails immediately without re-checking or retrying.
    calls_403: list[str] = []

    def fake_request_post_403(
        *, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None
    ) -> Any:
        calls_403.append(method)
        if method == "GET":
            return []
        raise GitHubApiError(message="Forbidden", status_code=403)

    with pytest.raises(GitHubApiError) as exc_info:
        upsert_pr_comment(
            ctx=ctx,
            pr_number=104,
            body=body,
            request_fn=fake_request_post_403,
            sleep_fn=lambda _: None,
        )
    assert exc_info.value.status_code == 403
    assert calls_403 == ["GET", "POST"]

    # Case 4: Existing comment PATCH retries idempotently on transient 502.
    patch_count = 0
    calls_patch: list[str] = []

    def fake_request_patch_retry(
        *, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None
    ) -> Any:
        nonlocal patch_count
        calls_patch.append(method)
        if method == "GET":
            return [{"id": 555, "body": body}]
        if method == "PATCH":
            patch_count += 1
            if patch_count == 1:
                raise GitHubApiError(message="502 on patch", status_code=502)
            return {"id": 555}
        raise AssertionError(f"Unexpected call: {method} {url}")

    result4 = upsert_pr_comment(
        ctx=ctx,
        pr_number=104,
        body=body,
        request_fn=fake_request_patch_retry,
        sleep_fn=lambda _: None,
    )
    assert result4 == "updated"
    assert calls_patch == ["GET", "PATCH", "PATCH"]


def test_load_deploy_context_and_main_validation(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    for key in ("GITHUB_REPOSITORY", "GITHUB_SHA", "GITHUB_TOKEN", "GITHUB_REF_NAME"):
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(ValueError, match="GITHUB_REPOSITORY, GITHUB_SHA, GITHUB_TOKEN"):
        load_deploy_context_from_env()

    assert main(["--dry-run"]) == 1
    assert "::warning::Missing required environment variable(s):" in capsys.readouterr().err

    monkeypatch.setenv("GITHUB_REPOSITORY", "nathanchica/grouchibot")
    monkeypatch.setenv("GITHUB_SHA", "92afe8a111111111111111111111111111111111")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_test_token")
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    monkeypatch.setenv("MIGRATION_STATUS", "applied")
    monkeypatch.setenv("MIGRATION_BEFORE", "0010_user_availability_paused")
    monkeypatch.setenv("MIGRATION_APPLIED", "0011_party_channel_id")
    monkeypatch.setenv("MIGRATION_AFTER", "0011_party_channel_id")
    ctx = load_deploy_context_from_env()
    assert ctx.branch == "main"
    assert ctx.repo == "nathanchica/grouchibot"
    assert ctx.migration_status == "applied"
    assert ctx.migration_before == ("0010_user_availability_paused",)
    assert ctx.migration_applied == ("0011_party_channel_id",)
    assert ctx.migration_after == ("0011_party_channel_id",)
    assert ctx.pr_number is None
    assert ctx.comment_id is None
    assert ctx.sync_commands == ""

    monkeypatch.setenv("PR_NUMBER", "108")
    monkeypatch.setenv("COMMENT_ID", "777")
    monkeypatch.setenv("SYNC_COMMANDS", "guild")
    ctx_with_pr = load_deploy_context_from_env()
    assert ctx_with_pr.pr_number == 108
    assert ctx_with_pr.comment_id == 777
    assert ctx_with_pr.sync_commands == "guild"


def test_build_deploy_comment_body_includes_slash_command_sync():
    ctx_guild = DeployContext(
        repo="nathanchica/grouchibot",
        sha="92afe8a111111111111111111111111111111111",
        branch="main",
        token="ghs_test_token",
        sync_commands="guild",
    )
    guild_body = build_deploy_comment_body(ctx=ctx_guild, latest_head_sha=ctx_guild.sha)
    assert "- **Slash Commands:** Synced (`guild`)" in guild_body

    ctx_none = DeployContext(
        repo="nathanchica/grouchibot",
        sha="92afe8a111111111111111111111111111111111",
        branch="main",
        token="ghs_test_token",
        sync_commands="none",
    )
    assert "Slash Commands" not in build_deploy_comment_body(ctx=ctx_none, latest_head_sha=ctx_none.sha)


def test_notify_merged_prs_targets_pr_number_and_adds_rocket_reaction():
    ctx = DeployContext(
        repo="nathanchica/grouchibot",
        sha="92afe8a111111111111111111111111111111111",
        branch="main",
        token="ghs_test_token",
        api_url="https://api.github.com",
        server_url="https://github.com",
        pr_number=108,
        comment_id=777,
        sync_commands="global",
    )
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        calls.append((method, url, payload))
        assert "/pulls?per_page=100" not in url
        if "/git/ref/heads/main" in url:
            return {"object": {"sha": ctx.sha}}
        if method == "GET" and "/issues/108/comments?" in url:
            return []
        if method == "POST" and url.endswith("/issues/108/comments"):
            return {"id": 900}
        if method == "POST" and url.endswith("/issues/comments/777/reactions"):
            return {"id": 1}
        raise AssertionError(f"Unexpected call: {method} {url}")

    assert notify_merged_prs(ctx=ctx, request_fn=fake_request) == 1
    assert calls[-1] == (
        "POST",
        "https://api.github.com/repos/nathanchica/grouchibot/issues/comments/777/reactions",
        {"content": "rocket"},
    )
    assert calls[-2][2] is not None
    assert "- **Slash Commands:** Synced (`global`)" in calls[-2][2]["body"]


def test_notify_merged_prs_reaction_failure_is_best_effort(capsys: pytest.CaptureFixture[str]):
    ctx = DeployContext(
        repo="nathanchica/grouchibot",
        sha="92afe8a111111111111111111111111111111111",
        branch="main",
        token="ghs_test_token",
        api_url="https://api.github.com",
        server_url="https://github.com",
        pr_number=108,
        comment_id=777,
    )

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        if "/git/ref/heads/main" in url:
            return {"object": {"sha": ctx.sha}}
        if method == "GET":
            return []
        if method == "POST" and url.endswith("/reactions"):
            raise GitHubApiError(message="reaction forbidden", status_code=403)
        return {"id": 900}

    assert notify_merged_prs(ctx=ctx, request_fn=fake_request) == 1
    assert "Failed to add 'rocket' reaction to comment 777" in capsys.readouterr().err

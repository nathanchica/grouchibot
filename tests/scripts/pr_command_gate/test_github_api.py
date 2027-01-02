from typing import Any

import pytest

from scripts.pr_command_gate.github_api import (
    add_comment_reaction,
    check_collaborator_permission,
    fetch_commit_status,
    fetch_workflow_run_status,
    github_api_json,
    set_commit_status,
)
from scripts.pr_command_gate.models import (
    CI_STATUS_CONTEXT,
    CommitStatusSnapshot,
    GitHubApiError,
    GitHubContext,
)
from tests.scripts.pr_command_gate.helpers import sample_ctx


@pytest.mark.parametrize(
    ("permission", "expected"),
    [
        ("admin", True),
        ("maintain", True),
        ("write", True),
        ("triage", False),
        ("read", False),
        ("none", False),
    ],
)
def test_check_collaborator_permission_levels(permission: str, expected: bool):
    ctx = sample_ctx()

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        assert method == "GET"
        assert url.endswith("/collaborators/alice%20dev/permission")
        return {"permission": permission}

    assert check_collaborator_permission(ctx=ctx, username="alice dev", request_fn=fake_request) is expected


def test_check_collaborator_permission_returns_false_on_403_and_404():
    ctx = sample_ctx()
    for code in (403, 404):

        def fake_request(
            *, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None, _code: int = code
        ) -> Any:
            raise GitHubApiError(message="denied", status_code=_code)

        assert check_collaborator_permission(ctx=ctx, username="outsider", request_fn=fake_request) is False


def test_add_comment_reaction_failure_is_best_effort(capsys: pytest.CaptureFixture[str]):
    ctx = sample_ctx()

    def fake_request(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        raise GitHubApiError(message="reaction forbidden", status_code=403)

    add_comment_reaction(ctx=ctx, comment_id=777, content="+1", request_fn=fake_request)
    assert "Failed to add '+1' reaction to comment 777" in capsys.readouterr().err


def test_set_and_fetch_commit_status_validation_and_retry():
    ctx = sample_ctx()
    valid_sha = "a" * 40

    with pytest.raises(ValueError, match="Invalid commit status state"):
        set_commit_status(ctx=ctx, sha=valid_sha, state="bogus", description="x")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="Invalid commit SHA"):
        set_commit_status(ctx=ctx, sha="short", state="success", description="x")

    with pytest.raises(ValueError, match="context must be non-empty"):
        set_commit_status(ctx=ctx, sha=valid_sha, state="success", description="x", context="   ")

    attempts: list[dict[str, Any] | None] = []

    def fake_retry_request(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        attempts.append(payload)
        if len(attempts) == 1:
            raise GitHubApiError(message="temporary", status_code=503)
        return {"id": 1}

    set_commit_status(
        ctx=ctx,
        sha=valid_sha.upper(),
        state="success",
        description="x" * 200,
        request_fn=fake_retry_request,
        sleep_fn=lambda _: None,
    )
    assert len(attempts) == 2
    assert attempts[1] is not None
    assert len(attempts[1]["description"]) == 140
    assert attempts[1]["description"].endswith("...")

    # Non-transient HTTP errors must fail immediately without retrying.
    for status_code in (403, 422):
        non_transient_attempts = 0

        def fake_non_transient(
            *,
            url: str,
            token: str,
            method: str = "GET",
            payload: dict[str, Any] | None = None,
            _code: int = status_code,
        ) -> Any:
            nonlocal non_transient_attempts
            non_transient_attempts += 1
            raise GitHubApiError(message="client error", status_code=_code)

        with pytest.raises(GitHubApiError) as exc_info:
            set_commit_status(
                ctx=ctx,
                sha=valid_sha,
                state="success",
                description="ok",
                request_fn=fake_non_transient,
                sleep_fn=lambda _: None,
            )
        assert exc_info.value.status_code == status_code
        assert non_transient_attempts == 1

    # Transient errors stop after MAX_ATTEMPTS (3) and raise GitHubApiError.
    exhausted_attempts = 0

    def fake_always_503(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        nonlocal exhausted_attempts
        exhausted_attempts += 1
        raise GitHubApiError(message="still down", status_code=503)

    with pytest.raises(GitHubApiError, match="still down"):
        set_commit_status(
            ctx=ctx,
            sha=valid_sha,
            state="success",
            description="ok",
            request_fn=fake_always_503,
            sleep_fn=lambda _: None,
        )
    assert exhausted_attempts == 3

    # target_url is omitted when run_id is empty and no override is provided.
    ctx_no_run = GitHubContext(repo=ctx.repo, token=ctx.token, api_url=ctx.api_url, server_url=ctx.server_url)
    captured_payloads: list[dict[str, Any] | None] = []
    set_commit_status(
        ctx=ctx_no_run,
        sha=valid_sha,
        state="pending",
        description="Running",
        request_fn=lambda *, payload=None, **_: captured_payloads.append(payload),
    )
    assert captured_payloads == [
        {"state": "pending", "context": CI_STATUS_CONTEXT, "description": "Running"},
    ]

    with pytest.raises(ValueError, match="Invalid commit SHA"):
        fetch_commit_status(ctx=ctx, sha="not-a-sha")

    with pytest.raises(ValueError, match="context must be non-empty"):
        fetch_commit_status(ctx=ctx, sha=valid_sha, context="   ")

    def fake_status_response(
        *,
        url: str,
        token: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        return {
            "statuses": [
                {"context": "other/check", "state": "failure"},
                {
                    "context": CI_STATUS_CONTEXT,
                    "state": "SUCCESS",
                    "description": "Passed",
                    "target_url": "https://example.com/run/1",
                },
            ]
        }

    snapshot = fetch_commit_status(
        ctx=ctx,
        sha=valid_sha,
        context=f"  {CI_STATUS_CONTEXT}  ",
        request_fn=fake_status_response,
    )
    assert snapshot == CommitStatusSnapshot(
        state="success",
        description="Passed",
        target_url="https://example.com/run/1",
    )

    assert (
        fetch_commit_status(
            ctx=ctx,
            sha=valid_sha,
            context="missing/context",
            request_fn=fake_status_response,
        )
        is None
    )

    with pytest.raises(GitHubApiError, match="Unexpected payload"):
        fetch_commit_status(
            ctx=ctx,
            sha=valid_sha,
            request_fn=lambda **_: {"statuses": "bad"},
        )


def test_fetch_workflow_run_status_validation_and_errors():
    ctx = sample_ctx()

    with pytest.raises(ValueError, match="Invalid workflow run ID"):
        fetch_workflow_run_status(ctx=ctx, run_id="abc")

    assert (
        fetch_workflow_run_status(
            ctx=ctx,
            run_id="404",
            request_fn=lambda **_: (_ for _ in ()).throw(GitHubApiError(message="missing", status_code=404)),
        )
        is None
    )

    with pytest.raises(GitHubApiError, match="forbidden"):
        fetch_workflow_run_status(
            ctx=ctx,
            run_id="403",
            request_fn=lambda **_: (_ for _ in ()).throw(GitHubApiError(message="forbidden", status_code=403)),
        )

    with pytest.raises(GitHubApiError, match="Unexpected payload"):
        fetch_workflow_run_status(
            ctx=ctx,
            run_id="123",
            request_fn=lambda **_: ["not-a-dict"],
        )

    assert (
        fetch_workflow_run_status(
            ctx=ctx,
            run_id=" 123 ",
            request_fn=lambda **_: {"status": " IN_PROGRESS "},
        )
        == "in_progress"
    )
    assert (
        fetch_workflow_run_status(
            ctx=ctx,
            run_id="123",
            request_fn=lambda **_: {"status": ""},
        )
        is None
    )


def test_github_api_json_wraps_invalid_json_error(monkeypatch: pytest.MonkeyPatch):
    class _FakeResponse:
        status = 200

        def read(self) -> bytes:
            return b"<html>not json</html>"

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_: object) -> None:
            return None

    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: _FakeResponse())
    with pytest.raises(GitHubApiError, match="returned invalid JSON") as exc_info:
        github_api_json(url="https://api.github.com/repos/nathanchica/grouchibot/pulls", token="tok")
    assert exc_info.value.status_code == 200

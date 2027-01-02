from typing import Any

import pytest

from scripts.pr_command_gate.docs_only import is_docs_only_path, is_docs_only_pr
from scripts.pr_command_gate.models import GitHubApiError
from tests.scripts.pr_command_gate.helpers import sample_ctx


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("docs/Party.md", True),
        ("docs/My Guide.md", True),
        ("docs/internal/SongGuesserTechDesign.md", True),
        ("docs/SUBDIR/GUIDE.MD", True),
        ("README.md", True),
        ("AGENTS.md", True),
        (" docs/Guide.md", False),
        ("docs/Guide.md ", False),
        (" README.md", False),
        ("README.md ", False),
        ("command_docs/help.py", False),
        ("command_docs/README.md", False),
        ("bot.py", False),
        ("docs/image.png", False),
        ("services/README.md", False),
        ("docs/../bot.py", False),
        ("../docs/Party.md", False),
        ("/docs/Party.md", False),
        ("", False),
    ],
)
def test_is_docs_only_path(path: str, expected: bool):
    assert is_docs_only_path(path) is expected


def test_is_docs_only_pr_cases():
    ctx = sample_ctx()

    # Empty, missing, invalid, or oversized changed_files fail closed without extra API calls.
    for pr_data in (
        {},
        {"changed_files": None},
        {"changed_files": "1"},
        {"changed_files": True},
        {"changed_files": 0},
        {"changed_files": -1},
        {"changed_files": 301},
    ):
        assert (
            is_docs_only_pr(
                ctx=ctx,
                pr_number=10,
                pr_data=pr_data,
                request_fn=lambda **_: (_ for _ in ()).throw(AssertionError("should not fetch files")),
            )
            is False
        )

    # All markdown files under docs/ and repo root -> True.
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 2},
            request_fn=lambda **_: [
                {"filename": "docs/Party.md"},
                {"filename": "README.md", "previous_filename": "docs/OldReadme.md"},
            ],
        )
        is True
    )

    # Renaming a Python file into docs/ must NOT count as docs-only.
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 1},
            request_fn=lambda **_: [
                {"filename": "docs/Renamed.md", "previous_filename": "scripts/old.py"},
            ],
        )
        is False
    )

    # Mixed docs + code -> False.
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 2},
            request_fn=lambda **_: [
                {"filename": "docs/Party.md"},
                {"filename": "command_docs/party.py"},
            ],
        )
        is False
    )

    # Explicit null previous_filename is treated as a non-rename -> True.
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 1},
            request_fn=lambda **_: [{"filename": "docs/New.md", "previous_filename": None}],
        )
        is True
    )

    # Malformed or blank previous_filename must fail closed -> False.
    for bad_previous in (123, "", "   ", ["docs/Old.md"], True, {"path": "docs/Old.md"}):
        assert (
            is_docs_only_pr(
                ctx=ctx,
                pr_number=10,
                pr_data={"changed_files": 1},
                request_fn=lambda _bad=bad_previous, **_: [
                    {"filename": "docs/New.md", "previous_filename": _bad},
                ],
            )
            is False
        )

    # Leading/trailing whitespace in filename or previous_filename must not be stripped into a docs path.
    for entry in (
        {"filename": " docs/Guide.md"},
        {"filename": "docs/Guide.md "},
        {"filename": "docs/New.md", "previous_filename": " docs/Old.md"},
        {"filename": "docs/New.md", "previous_filename": "docs/Old.md "},
    ):
        assert (
            is_docs_only_pr(
                ctx=ctx,
                pr_number=10,
                pr_data={"changed_files": 1},
                request_fn=lambda _entry=entry, **_: [_entry],
            )
            is False
        )

    # Empty array or malformed file entry -> False.
    assert is_docs_only_pr(ctx=ctx, pr_number=10, pr_data={"changed_files": 1}, request_fn=lambda **_: []) is False
    assert is_docs_only_pr(ctx=ctx, pr_number=10, pr_data={"changed_files": 1}, request_fn=lambda **_: ["bad"]) is False
    assert (
        is_docs_only_pr(ctx=ctx, pr_number=10, pr_data={"changed_files": 1}, request_fn=lambda **_: [{"filename": ""}])
        is False
    )

    # Incomplete or mismatched API file counts must fail closed.
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 2},
            request_fn=lambda **_: [{"filename": "docs/OnlyOne.md"}],
        )
        is False
    )
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 1},
            request_fn=lambda **_: [{"filename": "docs/A.md"}, {"filename": "docs/B.md"}],
        )
        is False
    )
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 101},
            request_fn=lambda *, url, **_: (
                [{"filename": f"docs/doc_{i}.md"} for i in range(100)] if "&page=1" in url else []
            ),
        )
        is False
    )

    # Non-list API payload raises GitHubApiError.
    with pytest.raises(GitHubApiError, match="expected JSON array"):
        is_docs_only_pr(ctx=ctx, pr_number=10, pr_data={"changed_files": 1}, request_fn=lambda **_: {"not": "list"})

    # Exact page boundary (100 files followed by empty page 2) -> True when count matches.
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 100},
            request_fn=lambda *, url, **_: (
                [{"filename": f"docs/doc_{i}.md"} for i in range(100)] if "&page=1" in url else []
            ),
        )
        is True
    )

    # Pagination across 2 pages -> True when second page is partial and total matches changed_files.
    pages_called: list[str] = []

    def fake_two_pages(*, url: str, token: str, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
        pages_called.append(url)
        if "&page=1" in url:
            return [{"filename": f"docs/doc_{i}.md"} for i in range(100)]
        return [{"filename": "docs/last.md"}]

    assert is_docs_only_pr(ctx=ctx, pr_number=10, pr_data={"changed_files": 101}, request_fn=fake_two_pages) is True
    assert len(pages_called) == 2

    # Exact cap (300 docs files with empty confirmation page 4) -> True; extra files on page 4 -> False.
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 300},
            request_fn=lambda *, url, **_: (
                [] if "&page=4" in url else [{"filename": f"docs/doc_{i}.md"} for i in range(100)]
            ),
        )
        is True
    )
    assert (
        is_docs_only_pr(
            ctx=ctx,
            pr_number=10,
            pr_data={"changed_files": 300},
            request_fn=lambda **_: [{"filename": "docs/a.md"} for _ in range(100)],
        )
        is False
    )

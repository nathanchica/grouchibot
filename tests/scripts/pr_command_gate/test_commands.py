import pytest

from scripts.pr_command_gate.commands import parse_pr_command


@pytest.mark.parametrize(
    ("body", "expected_status", "expected_sync"),
    [
        ("!deploy", "valid", "none"),
        ("  !DEPLOY  ", "valid", "none"),
        ("!deploy --sync", "valid", "global"),
        ("  !DEPLOY --SYNC  ", "valid", "global"),
        ("!deploy none", "invalid_args", "none"),
        ("!deploy guild", "invalid_args", "none"),
        ("!deploy global", "invalid_args", "none"),
        ("!deploy --sync global", "invalid_args", "none"),
        ("!deploy --sync guild", "invalid_args", "none"),
        ("!deploy --sync none", "invalid_args", "none"),
        ("!deploy extra", "invalid_args", "none"),
        ("!deploy --sync invalid", "invalid_args", "none"),
        ("!deploying soon", "ignore", "none"),
        ("!deploy\nsecond line", "ignore", "none"),
        ("please !deploy", "ignore", "none"),
        ("", "ignore", "none"),
    ],
)
def test_parse_pr_command_deploy(body: str, expected_status: str, expected_sync: str):
    parsed = parse_pr_command(body, "deploy")
    assert parsed.status == expected_status
    assert parsed.sync_commands == expected_sync
    if expected_status == "invalid_args":
        assert "Usage:" in parsed.message
        assert "—" not in parsed.message


@pytest.mark.parametrize(
    ("body", "expected_status"),
    [
        ("!publish-docs", "valid"),
        ("  !PUBLISH-DOCS  ", "valid"),
        ("!publish-docs now", "invalid_args"),
        ("!publish-docs-preview", "ignore"),
        ("!publish-docs\nmore text", "ignore"),
        ("run !publish-docs", "ignore"),
        ("", "ignore"),
    ],
)
def test_parse_pr_command_publish_docs(body: str, expected_status: str):
    parsed = parse_pr_command(body, "publish-docs")
    assert parsed.status == expected_status
    if expected_status == "invalid_args":
        assert "Usage:" in parsed.message
        assert "—" not in parsed.message


@pytest.mark.parametrize(
    ("body", "expected_status", "expected_merge"),
    [
        ("!run-tests", "valid", False),
        ("  !RUN-TESTS  ", "valid", False),
        ("!run-tests --merge-on-green", "valid", True),
        ("  !RUN-TESTS --MERGE-ON-GREEN  ", "valid", True),
        ("!run-tests extra", "invalid_args", False),
        ("!run-tests --merge-on-green extra", "invalid_args", False),
        ("!run-tests --squash", "invalid_args", False),
        ("!run-tests-all", "ignore", False),
        ("!run-tests\nmore text", "ignore", False),
        ("please !run-tests", "ignore", False),
        ("", "ignore", False),
    ],
)
def test_parse_pr_command_run_tests(body: str, expected_status: str, expected_merge: bool):
    parsed = parse_pr_command(body, "run-tests")
    assert parsed.status == expected_status
    assert parsed.merge_on_green is expected_merge
    if expected_status == "invalid_args":
        assert "Usage:" in parsed.message
        assert "—" not in parsed.message


def test_parse_pr_command_rejects_unknown_command():
    with pytest.raises(ValueError, match="Unsupported command"):
        parse_pr_command("!other", "other")

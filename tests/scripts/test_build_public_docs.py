from pathlib import Path

import pytest

from scripts.build_public_docs import (
    DEFAULT_DOCS_DIR,
    SlashCommandSpec,
    SlashParamSpec,
    build_public_docs,
    discover_user_docs,
    format_mention_commands_markdown,
    format_slash_commands_markdown,
    main,
    rewrite_links_for_llms_full,
    strip_ignored_sections,
)
from utils.documentation import CommandDoc


def test_strip_ignored_sections_removes_blocks_directives_and_extra_dividers() -> None:
    raw = (
        "<!-- public-docs: title: Party Guide -->\n"
        "# Party Spec\n\n"
        "User summary.\n\n"
        "---\n\n"
        "<!-- public-docs: ignore-start -->\n"
        "## Internal DB Schema\n\n"
        "Secret table columns.\n"
        "<!-- public-docs: ignore-end -->\n\n"
        "---\n\n"
        "## User Commands\n\n"
        "Run `/party list`.\n\n"
        "---\n\n"
        "<!-- public-docs: ignore-start -->\n"
        "## Codebase Layout\n"
        "<!-- public-docs: ignore-end -->\n"
    )

    cleaned = strip_ignored_sections(markdown=raw)

    assert "Internal DB Schema" not in cleaned
    assert "Codebase Layout" not in cleaned
    assert "public-docs:" not in cleaned
    assert "---\n\n---\n" not in cleaned
    assert not cleaned.rstrip().endswith("---")
    assert "## User Commands" in cleaned
    assert "Run `/party list`." in cleaned


def test_discover_user_docs_auto_includes_new_docs_and_skips_internal(tmp_path: Path) -> None:
    (tmp_path / "FeatureA.md").write_text("# Feature A\n\nHow to use feature A.\n", encoding="utf-8")
    (tmp_path / "guides").mkdir()
    (tmp_path / "guides" / "Rotation.md").write_text(
        "<!-- public-docs: order: 5 -->\n"
        "<!-- public-docs: title: Party Rotation Guide -->\n"
        "# Rotation System\n\n"
        "Build balanced party rotations with [Party Guide](../Party.md).\n",
        encoding="utf-8",
    )
    (tmp_path / "Architecture.md").write_text(
        "<!-- public-docs: ignore -->\n# Architecture\n\nInternal.\n",
        encoding="utf-8",
    )
    (tmp_path / "internal").mkdir()
    (tmp_path / "internal" / "Notes.md").write_text("# Notes\n\nInternal notes.\n", encoding="utf-8")
    (tmp_path / "dev").mkdir()
    (tmp_path / "dev" / "Setup.md").write_text("# Setup\n\nDev notes.\n", encoding="utf-8")
    (tmp_path / "_draft.md").write_text("# Draft\n\nDraft doc.\n", encoding="utf-8")

    docs = discover_user_docs(docs_dir=tmp_path)

    assert [doc.relative_path.as_posix() for doc in docs] == [
        "guides/Rotation.md",
        "FeatureA.md",
    ]
    assert docs[0].title == "Party Rotation Guide"
    assert docs[0].summary == "Build balanced party rotations with Party Guide."
    assert docs[1].title == "Feature A"
    assert docs[1].summary == "How to use feature A."


def test_format_slash_and_mention_commands_include_nested_args_and_choices() -> None:
    slash_md = format_slash_commands_markdown(
        commands=[
            SlashCommandSpec(
                full_path="availability clear",
                description="Clear your saved availability schedule",
                guild_only=True,
                parameters=(
                    SlashParamSpec(
                        name="scope",
                        description="Which part to clear",
                        required=False,
                        type_name="string",
                        choices=("All", "Weekly only"),
                        has_autocomplete=False,
                    ),
                ),
            ),
            SlashCommandSpec(
                full_path="party view",
                description="View a party",
                guild_only=True,
                parameters=(
                    SlashParamSpec(
                        name="alias",
                        description="Party alias",
                        required=True,
                        type_name="string",
                        choices=(),
                        has_autocomplete=True,
                    ),
                ),
            ),
        ]
    )
    assert "`/availability clear [scope]` *(server channels only)*" in slash_md
    assert "Choices: `All`, `Weekly only`." in slash_md
    assert "`/party view <alias>` *(server channels only)*" in slash_md
    assert "`alias` (required, string, autocomplete): Party alias" in slash_md

    mention_root = CommandDoc(
        name="help",
        summary="Help",
        children=(
            CommandDoc(
                name="profile",
                summary="Customize bot profile.",
                children=(
                    CommandDoc(
                        name="set",
                        args="<subcommand>",
                        summary="Set fields.",
                        children=(
                            CommandDoc(
                                name="bio",
                                args="<text>",
                                aliases=("description",),
                                summary="Set bio.",
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )
    mention_md = format_mention_commands_markdown(mention_root=mention_root)
    assert "### `@grouchibot profile`" in mention_md
    assert "`@grouchibot profile set <subcommand>`" in mention_md
    assert "`@grouchibot profile set bio <text>` *(aliases: `description`)*: Set bio." in mention_md


def test_build_public_docs_on_repo_excludes_internal_docs_and_github_identity(tmp_path: Path) -> None:
    # Seed a stale file to make sure old docs are cleaned up on rebuild.
    stale_doc = tmp_path / "docs" / "OldFeature.md"
    stale_doc.parent.mkdir(parents=True)
    stale_doc.write_text("# Old\n", encoding="utf-8")

    result = build_public_docs(
        docs_dir=DEFAULT_DOCS_DIR,
        output_dir=tmp_path,
        base_url="https://grouchibot-docs.pages.dev/",
    )

    assert not stale_doc.exists()
    assert result.llms_full_path.exists()
    assert result.llms_txt_path.exists()
    assert result.index_html_path.exists()
    assert result.headers_path.exists()

    generated_names = {path.name for path in result.doc_paths}
    assert {
        "Availability.md",
        "Fame.md",
        "Party.md",
        "ServerConfig.md",
        "Timeout.md",
        "UserCharacters.md",
        "UserSettings.md",
    }.issubset(generated_names)
    assert "Architecture.md" not in generated_names
    assert "Deployment.md" not in generated_names
    assert "Metrics.md" not in generated_names

    llms_full = result.llms_full_path.read_text(encoding="utf-8")
    assert "`/time`" in llms_full
    assert "`/party channel <alias>`" in llms_full
    assert "`@grouchibot profile set avatar <attachment>`" in llms_full
    assert "Data Model & PostgreSQL Design" not in llms_full
    assert "Codebase Layout" not in llms_full
    assert "Usage Metrics & Reporting Guide" not in llms_full
    assert "Deployment Guide" not in llms_full
    assert "CLOUDFLARE_API_TOKEN" not in llms_full
    assert "VM_SSH_KEY" not in llms_full
    assert "(https://grouchibot-docs.pages.dev/docs/UserSettings.md)" in llms_full
    assert "(https://grouchibot-docs.pages.dev/docs/ServerConfig.md)" in llms_full
    assert "(UserSettings.md)" in (tmp_path / "docs" / "Availability.md").read_text(encoding="utf-8")

    llms_txt = result.llms_txt_path.read_text(encoding="utf-8")
    assert "https://grouchibot-docs.pages.dev/llms-full.txt" in llms_txt
    assert "[Party Guide](https://grouchibot-docs.pages.dev/docs/Party.md)" in llms_txt

    index_html = result.index_html_path.read_text(encoding="utf-8")
    assert "https://chatgpt.com/?q=" in index_html
    assert "github.com" not in index_html.lower()
    assert "nathanchica" not in llms_full.lower()
    assert "nathanchica" not in llms_txt.lower()
    assert "nathanchica" not in index_html.lower()

    headers_text = result.headers_path.read_text(encoding="utf-8")
    assert "/llms-full.txt" in headers_text
    assert "/docs/*" in headers_text


def test_cli_main_builds_relative_links_when_base_url_omitted(tmp_path: Path) -> None:
    docs_dir = tmp_path / "src_docs"
    docs_dir.mkdir()
    (docs_dir / "Example.md").write_text("# Example Guide\n\nSimple summary.\n", encoding="utf-8")
    out_dir = tmp_path / "out_site"

    exit_code = main(
        argv=[
            "--docs-dir",
            str(docs_dir),
            "--output-dir",
            str(out_dir),
            "--base-url",
            "",
        ]
    )

    assert exit_code == 0
    llms_txt = (out_dir / "llms.txt").read_text(encoding="utf-8")
    assert "[Full User Documentation](./llms-full.txt)" in llms_txt
    assert "[Example Guide](./docs/Example.md): Simple summary." in llms_txt


def test_rewrite_links_for_llms_full_handles_nested_anchors_excluded_and_code() -> None:
    markdown = (
        "See [Party Guide](../Party.md#core-rules) and [Local Section](#local).\n"
        "External [ClassicRank](https://classicrank.com) and ignored [Internal](../Deployment.md).\n"
        "Inline code `[Skip](UserSettings.md)` stays untouched.\n"
        "```markdown\n"
        "[FenceSkip](UserSettings.md)\n"
        "```\n"
    )

    rewritten_relative = rewrite_links_for_llms_full(
        markdown=markdown,
        doc_relative_path=Path("guides/Rotation.md"),
        included_paths=frozenset({"Party.md", "UserSettings.md", "guides/Rotation.md"}),
        base_url=None,
    )
    assert "[Party Guide](./docs/Party.md#core-rules)" in rewritten_relative
    assert "[Local Section](#local)" in rewritten_relative
    assert "[ClassicRank](https://classicrank.com)" in rewritten_relative
    assert "and ignored Internal." in rewritten_relative
    assert "`[Skip](UserSettings.md)`" in rewritten_relative
    assert "[FenceSkip](UserSettings.md)" in rewritten_relative

    rewritten_absolute = rewrite_links_for_llms_full(
        markdown=(
            "See [Settings](UserSettings.md?view=compact#timezone) and [OnlyQuery](UserSettings.md?view=compact).\n"
        ),
        doc_relative_path=Path("Availability.md"),
        included_paths=frozenset({"Availability.md", "UserSettings.md"}),
        base_url="https://grouchibot-docs.pages.dev",
    )
    assert rewritten_absolute == (
        "See [Settings](https://grouchibot-docs.pages.dev/docs/UserSettings.md?view=compact#timezone) "
        "and [OnlyQuery](https://grouchibot-docs.pages.dev/docs/UserSettings.md?view=compact).\n"
    )


@pytest.mark.parametrize(
    ("bad_markdown", "expected_msg"),
    [
        ("# Doc\n<!-- public-docs: ignore-start -->\nSecret", "Unclosed public-docs ignore-start"),
        ("# Doc\n<!-- public-docs: ignore-end -->\nBody", "Unmatched public-docs ignore-end"),
        (
            "# Doc\n<!-- public-docs: ignore-start -->\n"
            "<!-- public-docs: ignore-start -->\n<!-- public-docs: ignore-end -->",
            "Nested public-docs ignore-start",
        ),
    ],
)
def test_unbalanced_ignore_markers_fail_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_markdown: str,
    expected_msg: str,
) -> None:
    with pytest.raises(ValueError, match=expected_msg):
        strip_ignored_sections(markdown=bad_markdown, source_label="Bad.md")

    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "Bad.md").write_text(bad_markdown, encoding="utf-8")
    out_dir = tmp_path / "site"

    with pytest.raises(ValueError, match=expected_msg):
        discover_user_docs(docs_dir=docs_dir)

    exit_code = main(argv=["--docs-dir", str(docs_dir), "--output-dir", str(out_dir)])
    assert exit_code == 2
    assert expected_msg in capsys.readouterr().err
    assert not out_dir.exists()


def test_build_public_docs_rejects_overlapping_docs_and_output_dirs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    guide = docs_dir / "Guide.md"
    guide.write_text("# Guide\n\nKeep me intact.\n", encoding="utf-8")

    # Same directory, parent directory (`--output-dir .`), and subdirectory must all fail safely.
    for bad_output in (docs_dir, tmp_path, docs_dir / "nested"):
        with pytest.raises(ValueError, match="must not overlap"):
            build_public_docs(docs_dir=docs_dir, output_dir=bad_output)
        assert guide.read_text(encoding="utf-8") == "# Guide\n\nKeep me intact.\n"

    exit_code = main(argv=["--docs-dir", str(docs_dir), "--output-dir", str(tmp_path)])
    assert exit_code == 2
    assert "must not overlap" in capsys.readouterr().err
    assert guide.exists()

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import setup_discord_server
from db import EmbedColor, ServerConfig


def _make_inputs(responses: list[str]):
    iterator = iter(responses)

    def fake_input(_prompt: str) -> str:
        return next(iterator)

    return fake_input


def test_prompt_server_id_reprompts_until_valid_digits(capsys):
    result = setup_discord_server.prompt_server_id(input_fn=_make_inputs(["", "not_a_number", "123456789012345678 "]))

    assert result == "123456789012345678"
    captured = capsys.readouterr()
    assert "Invalid server ID" in captured.out


def test_prompt_embed_color_default_on_blank():
    result = setup_discord_server.prompt_embed_color(input_fn=_make_inputs([""]))
    assert result == EmbedColor.AQUA


def test_prompt_embed_color_by_number_and_reprompt(capsys):
    colors = list(EmbedColor)
    blurple_index = str(colors.index(EmbedColor.BLURPLE) + 1)

    result = setup_discord_server.prompt_embed_color(input_fn=_make_inputs(["0", "999", blurple_index]))

    assert result == EmbedColor.BLURPLE
    captured = capsys.readouterr()
    assert "Invalid selection" in captured.out


def test_prompt_embed_color_by_name_and_reprompt(capsys):
    result = setup_discord_server.prompt_embed_color(input_fn=_make_inputs(["cyan", "  GOLD "]))

    assert result == EmbedColor.GOLD
    captured = capsys.readouterr()
    assert "Invalid color" in captured.out


def test_prompt_admin_role_ids_blank_returns_empty_list():
    result = setup_discord_server.prompt_admin_role_ids(input_fn=_make_inputs(["   "]))
    assert result == []


def test_prompt_admin_role_ids_parses_deduplicates_and_reprompts(capsys):
    result = setup_discord_server.prompt_admin_role_ids(
        input_fn=_make_inputs(["111, admin_role", "111, 222 , 111, 333,"])
    )

    assert result == ["111", "222", "333"]
    captured = capsys.readouterr()
    assert "Invalid role ID(s): admin_role" in captured.out


def test_prompt_fame_emoji_id_blank_returns_none():
    result = setup_discord_server.prompt_fame_emoji_id(input_fn=_make_inputs(["   "]))
    assert result is None


def test_prompt_fame_emoji_id_reprompts_until_valid_digits(capsys):
    result = setup_discord_server.prompt_fame_emoji_id(input_fn=_make_inputs(["<:star:123>", "444555666777 "]))

    assert result == "444555666777"
    captured = capsys.readouterr()
    assert "Invalid emoji ID" in captured.out


def test_prompt_defame_emoji_id_blank_returns_none():
    result = setup_discord_server.prompt_defame_emoji_id(fame_emoji_id="444", input_fn=_make_inputs([""]))
    assert result is None


def test_prompt_defame_emoji_id_rejects_invalid_and_duplicate_fame_emoji(capsys):
    result = setup_discord_server.prompt_defame_emoji_id(
        fame_emoji_id="444",
        input_fn=_make_inputs(["not_digits", "444", "555"]),
    )

    assert result == "555"
    captured = capsys.readouterr()
    assert "Invalid emoji ID" in captured.out
    assert "cannot be the same as fame emoji ID" in captured.out


async def test_cli_main_exits_when_mongodb_uri_missing(monkeypatch, capsys):
    monkeypatch.setenv("MONGODB_URI", "")

    with (
        patch("setup_discord_server.load_dotenv"),
        patch("setup_discord_server.get_database") as mock_get_db,
        pytest.raises(SystemExit) as exc_info,
    ):
        await setup_discord_server.cli_main(input_fn=_make_inputs([]))

    assert exc_info.value.code == 1
    mock_get_db.assert_not_called()
    assert "MONGODB_URI is not set" in capsys.readouterr().out


async def test_cli_main_upserts_server_config_and_closes_client(monkeypatch, capsys):
    monkeypatch.setenv("MONGODB_URI", "mongodb+srv://user:pass@cluster.mongodb.net/")
    mock_db = MagicMock()
    mock_db.name = "grouchibot"

    saved_config = ServerConfig(
        server_id="123456789",
        embed_color=EmbedColor.BLURPLE,
        admin_role_ids=["111", "222"],
        fame_emoji_id="333",
        defame_emoji_id="444",
    )

    with (
        patch("setup_discord_server.load_dotenv"),
        patch("setup_discord_server.get_database", return_value=mock_db),
        patch("setup_discord_server.ping_database", new=AsyncMock()) as mock_ping,
        patch(
            "setup_discord_server.upsert_server_config",
            new=AsyncMock(return_value=saved_config),
        ) as mock_upsert,
        patch("setup_discord_server.close_mongo_client", new=AsyncMock()) as mock_close,
    ):
        await setup_discord_server.cli_main(input_fn=_make_inputs(["123456789", "blurple", "111, 222", "333", "444"]))

    mock_ping.assert_awaited_once_with(mock_db)
    mock_upsert.assert_awaited_once_with(
        db=mock_db,
        server_id="123456789",
        embed_color=EmbedColor.BLURPLE,
        admin_role_ids=["111", "222"],
        fame_emoji_id="333",
        defame_emoji_id="444",
    )
    mock_close.assert_awaited_once()

    out = capsys.readouterr().out
    assert "123456789" in out
    assert "blurple (#5865F2)" in out
    assert "111, 222" in out
    assert "333" in out
    assert "444" in out


async def test_cli_main_allows_blank_optional_emoji_ids(monkeypatch, capsys):
    monkeypatch.setenv("MONGODB_URI", "mongodb+srv://user:pass@cluster.mongodb.net/")
    mock_db = MagicMock()
    mock_db.name = "grouchibot"

    saved_config = ServerConfig(
        server_id="123456789",
        embed_color=EmbedColor.AQUA,
        admin_role_ids=[],
        fame_emoji_id=None,
        defame_emoji_id=None,
    )

    with (
        patch("setup_discord_server.load_dotenv"),
        patch("setup_discord_server.get_database", return_value=mock_db),
        patch("setup_discord_server.ping_database", new=AsyncMock()),
        patch(
            "setup_discord_server.upsert_server_config",
            new=AsyncMock(return_value=saved_config),
        ) as mock_upsert,
        patch("setup_discord_server.close_mongo_client", new=AsyncMock()),
    ):
        await setup_discord_server.cli_main(input_fn=_make_inputs(["123456789", "", "", "", ""]))

    mock_upsert.assert_awaited_once_with(
        db=mock_db,
        server_id="123456789",
        embed_color=EmbedColor.AQUA,
        admin_role_ids=[],
        fame_emoji_id=None,
        defame_emoji_id=None,
    )
    out = capsys.readouterr().out
    assert "Fame Emoji ID:   (none)" in out
    assert "Defame Emoji ID: (none)" in out


async def test_cli_main_handles_cancel_and_closes_client(monkeypatch, capsys):
    monkeypatch.setenv("MONGODB_URI", "mongodb+srv://user:pass@cluster.mongodb.net/")
    mock_db = MagicMock()
    mock_db.name = "grouchibot"

    def raise_eof(_prompt: str) -> str:
        raise EOFError

    with (
        patch("setup_discord_server.load_dotenv"),
        patch("setup_discord_server.get_database", return_value=mock_db),
        patch("setup_discord_server.ping_database", new=AsyncMock()),
        patch("setup_discord_server.close_mongo_client", new=AsyncMock()) as mock_close,
        pytest.raises(SystemExit) as exc_info,
    ):
        await setup_discord_server.cli_main(input_fn=raise_eof)

    assert exc_info.value.code == 1
    mock_close.assert_awaited_once()
    assert "Cancelled." in capsys.readouterr().out

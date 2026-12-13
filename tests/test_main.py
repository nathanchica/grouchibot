from unittest.mock import patch

import pytest

import bot as bot_module


def test_main_validates_token_database_url_and_alert_webhook_before_running(
    monkeypatch: pytest.MonkeyPatch,
):
    for bad_token in (None, "", "your_bot_token_here"):
        monkeypatch.setattr(bot_module, "TOKEN", bad_token)
        with (
            patch("bot.is_configured_database_url", return_value=True),
            patch("bot.is_configured_alert_webhook_url", return_value=True),
            patch.object(bot_module.bot, "run") as mock_run,
            pytest.raises(SystemExit) as exc_info,
        ):
            bot_module.main()
        assert exc_info.value.code == 1
        mock_run.assert_not_called()

    monkeypatch.setattr(bot_module, "TOKEN", "valid_discord_token")
    with (
        patch("bot.is_configured_database_url", return_value=False),
        patch("bot.is_configured_alert_webhook_url", return_value=True),
        patch.object(bot_module.bot, "run") as mock_run,
        pytest.raises(SystemExit) as exc_info,
    ):
        bot_module.main()
    assert exc_info.value.code == 1
    mock_run.assert_not_called()

    with (
        patch("bot.is_configured_database_url", return_value=True),
        patch("bot.is_configured_alert_webhook_url", return_value=False),
        patch.object(bot_module.bot, "run") as mock_run,
        pytest.raises(SystemExit) as exc_info,
    ):
        bot_module.main()
    assert exc_info.value.code == 1
    mock_run.assert_not_called()

    with (
        patch("bot.is_configured_database_url", return_value=True),
        patch("bot.is_configured_alert_webhook_url", return_value=True),
        patch.object(bot_module.bot, "run") as mock_run,
    ):
        bot_module.main()
    mock_run.assert_called_once_with("valid_discord_token")

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pymongo.errors import DuplicateKeyError

from db.constants import COLLECTION_FAME_TRANSACTIONS, COLLECTION_USER_FAME_TOTALS
from db.fame import (
    drop_user_fame,
    get_user_fame_profile,
    modify_user_fame,
    raise_user_fame,
    set_user_fame_as_admin,
)


def setup_mock_session(mock_db: MagicMock):
    """Sets up an async mock transaction session on mock_db.client."""
    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)

    async def fake_with_transaction(coro):
        return await coro(mock_session)

    mock_session.with_transaction = AsyncMock(side_effect=fake_with_transaction)
    mock_db.client.start_session = AsyncMock(return_value=mock_session)
    return mock_session


async def test_get_user_fame_profile_no_data_returns_zero_read_only():
    mock_db = MagicMock()
    mock_totals = MagicMock()
    mock_totals.find_one = AsyncMock(return_value=None)
    mock_totals.insert_one = AsyncMock()
    mock_totals.find_one_and_update = AsyncMock()
    mock_db.__getitem__.side_effect = lambda name: mock_totals if name == COLLECTION_USER_FAME_TOTALS else MagicMock()

    profile = await get_user_fame_profile(mock_db, server_id="guild_1", user_id="user_unknown")

    assert profile.server_id == "guild_1"
    assert profile.user_id == "user_unknown"
    assert profile.total_fame == 0
    assert profile.last_famed_at is None

    # Crucial: verify check is read-only and did not write anything to database
    mock_totals.find_one.assert_called_once_with({"server_id": "guild_1", "user_id": "user_unknown"})
    mock_totals.insert_one.assert_not_called()
    mock_totals.find_one_and_update.assert_not_called()


async def test_get_user_fame_profile_with_existing_data():
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    mock_db = MagicMock()
    mock_totals = MagicMock()
    mock_totals.find_one = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "user_id": "user_pro",
            "total_fame": 1337,
            "last_famed_at": now,
        }
    )
    mock_db.__getitem__.side_effect = lambda name: mock_totals if name == COLLECTION_USER_FAME_TOTALS else MagicMock()

    profile = await get_user_fame_profile(mock_db, server_id="guild_1", user_id="user_pro")

    assert profile.total_fame == 1337
    assert profile.last_famed_at == now


async def test_raise_user_fame_self_fame_rejected():
    mock_db = MagicMock()
    res = await raise_user_fame(mock_db, server_id="123", giver_id="user_1", receiver_id="user_1")

    assert not res.success
    assert res.message == "You cannot raise your own fame!"
    assert not res.already_famed_today


async def test_raise_user_fame_new_user_initialized_and_incremented():
    mock_db = MagicMock()
    mock_session = setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    # First time user: find_one_and_update returns the newly upserted doc with total_fame = 1
    mock_totals.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "user_id": "receiver_1",
            "total_fame": 1,
        }
    )

    def get_collection(name):
        if name == COLLECTION_FAME_TRANSACTIONS:
            return mock_tx
        if name == COLLECTION_USER_FAME_TOTALS:
            return mock_totals
        return MagicMock()

    mock_db.__getitem__.side_effect = get_collection

    res = await raise_user_fame(
        mock_db,
        server_id="guild_1",
        giver_id="giver_1",
        receiver_id="receiver_1",
    )

    assert res.success
    assert res.new_total == 1
    assert "Successfully raised" in res.message

    # Ensure transaction was recorded with session
    mock_tx.insert_one.assert_called_once()
    assert mock_tx.insert_one.call_args[1]["session"] == mock_session
    tx_doc = mock_tx.insert_one.call_args[0][0]
    assert tx_doc["server_id"] == "guild_1"
    assert tx_doc["giver_id"] == "giver_1"
    assert tx_doc["receiver_id"] == "receiver_1"
    assert tx_doc["amount"] == 1
    assert tx_doc["transaction_type"] == "standard"

    # Ensure upsert on totals was invoked with $inc: 1 and session
    mock_totals.find_one_and_update.assert_called_once()
    assert mock_totals.find_one_and_update.call_args[1]["session"] == mock_session
    filter_arg, update_arg = (
        mock_totals.find_one_and_update.call_args[0][0],
        mock_totals.find_one_and_update.call_args[0][1],
    )
    assert filter_arg == {"server_id": "guild_1", "user_id": "receiver_1"}
    assert update_arg["$inc"] == {"total_fame": 1}
    assert update_arg["$setOnInsert"] == {"server_id": "guild_1", "user_id": "receiver_1"}


async def test_raise_user_fame_already_famed_today():
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    # Simulate duplicate key error from unique compound index on fame_transactions
    mock_tx.insert_one = AsyncMock(side_effect=DuplicateKeyError("E11000 duplicate key error"))

    mock_totals = MagicMock()
    mock_totals.find_one_and_update = AsyncMock()

    mock_db.__getitem__.side_effect = lambda name: mock_tx if name == COLLECTION_FAME_TRANSACTIONS else mock_totals

    res = await raise_user_fame(
        mock_db,
        server_id="guild_1",
        giver_id="giver_1",
        receiver_id="receiver_1",
    )

    assert not res.success
    assert res.already_famed_today
    assert "raise or drop" in res.message
    # user_fame_totals should NOT be updated if transaction was duplicate
    mock_totals.find_one_and_update.assert_not_called()


async def test_modify_user_fame_direct_call():
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    mock_totals.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "user_id": "user_2",
            "total_fame": 5,
        }
    )

    mock_db.__getitem__.side_effect = lambda name: mock_tx if name == COLLECTION_FAME_TRANSACTIONS else mock_totals

    res = await modify_user_fame(mock_db, server_id="guild_1", giver_id="user_1", receiver_id="user_2", amount=1)
    assert res.success
    assert res.new_total == 5
    assert "Successfully raised" in res.message


async def test_drop_user_fame_self_fame_rejected():
    mock_db = MagicMock()
    res = await drop_user_fame(mock_db, server_id="123", giver_id="user_1", receiver_id="user_1")

    assert not res.success
    assert res.message == "You cannot drop your own fame!"
    assert not res.already_famed_today


async def test_drop_user_fame_new_user_initialized_and_decremented():
    mock_db = MagicMock()
    mock_session = setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    mock_totals.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "user_id": "receiver_1",
            "total_fame": -1,
        }
    )

    def get_collection(name):
        if name == COLLECTION_FAME_TRANSACTIONS:
            return mock_tx
        if name == COLLECTION_USER_FAME_TOTALS:
            return mock_totals
        return MagicMock()

    mock_db.__getitem__.side_effect = get_collection

    res = await drop_user_fame(
        mock_db,
        server_id="guild_1",
        giver_id="giver_1",
        receiver_id="receiver_1",
    )

    assert res.success
    assert res.new_total == -1
    assert "Successfully dropped" in res.message

    # Ensure transaction was recorded with session
    mock_tx.insert_one.assert_called_once()
    assert mock_tx.insert_one.call_args[1]["session"] == mock_session
    tx_doc = mock_tx.insert_one.call_args[0][0]
    assert tx_doc["server_id"] == "guild_1"
    assert tx_doc["giver_id"] == "giver_1"
    assert tx_doc["receiver_id"] == "receiver_1"
    assert tx_doc["amount"] == -1
    assert tx_doc["transaction_type"] == "standard"

    # Ensure upsert on totals was invoked with $inc: -1 and session
    mock_totals.find_one_and_update.assert_called_once()
    assert mock_totals.find_one_and_update.call_args[1]["session"] == mock_session
    filter_arg, update_arg = (
        mock_totals.find_one_and_update.call_args[0][0],
        mock_totals.find_one_and_update.call_args[0][1],
    )
    assert filter_arg == {"server_id": "guild_1", "user_id": "receiver_1"}
    assert update_arg["$inc"] == {"total_fame": -1}
    assert update_arg["$setOnInsert"] == {"server_id": "guild_1", "user_id": "receiver_1"}


async def test_drop_user_fame_already_famed_today():
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(side_effect=DuplicateKeyError("E11000 duplicate key error"))

    mock_totals = MagicMock()
    mock_totals.find_one_and_update = AsyncMock()

    mock_db.__getitem__.side_effect = lambda name: mock_tx if name == COLLECTION_FAME_TRANSACTIONS else mock_totals

    res = await drop_user_fame(
        mock_db,
        server_id="guild_1",
        giver_id="giver_1",
        receiver_id="receiver_1",
    )

    assert not res.success
    assert res.already_famed_today
    assert "raise or drop" in res.message
    mock_totals.find_one_and_update.assert_not_called()


async def test_set_user_fame_as_admin_existing_user_calculates_delta_and_updates():
    mock_db = MagicMock()
    mock_session = setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    # ReturnDocument.BEFORE returns the document prior to the atomic update (10 fame)
    mock_totals.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "user_id": "target_1",
            "total_fame": 10,
        }
    )

    def get_collection(name):
        if name == COLLECTION_FAME_TRANSACTIONS:
            return mock_tx
        if name == COLLECTION_USER_FAME_TOTALS:
            return mock_totals
        return MagicMock()

    mock_db.__getitem__.side_effect = get_collection

    res = await set_user_fame_as_admin(
        mock_db,
        server_id="guild_1",
        setter_id="admin_1",
        target_id="target_1",
        new_fame=25,
    )

    assert res.success
    assert res.new_total == 25
    assert "Successfully set" in res.message

    # Ensure admin_override transaction recorded with delta = 25 - 10 = 15 and session
    mock_tx.insert_one.assert_called_once()
    assert mock_tx.insert_one.call_args[1]["session"] == mock_session
    tx_doc = mock_tx.insert_one.call_args[0][0]
    assert tx_doc["server_id"] == "guild_1"
    assert tx_doc["giver_id"] == "admin_1"
    assert tx_doc["receiver_id"] == "target_1"
    assert tx_doc["amount"] == 15
    assert tx_doc["transaction_type"] == "admin_override"

    # Ensure totals was updated with $set and session
    mock_totals.find_one_and_update.assert_called_once()
    assert mock_totals.find_one_and_update.call_args[1]["session"] == mock_session
    filter_arg, update_arg = (
        mock_totals.find_one_and_update.call_args[0][0],
        mock_totals.find_one_and_update.call_args[0][1],
    )
    assert filter_arg == {"server_id": "guild_1", "user_id": "target_1"}
    assert update_arg["$set"]["total_fame"] == 25


async def test_set_user_fame_as_admin_new_user_sets_value():
    mock_db = MagicMock()
    mock_session = setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    # ReturnDocument.BEFORE returns None on an upsert of a new document
    mock_totals.find_one_and_update = AsyncMock(return_value=None)

    def get_collection(name):
        if name == COLLECTION_FAME_TRANSACTIONS:
            return mock_tx
        if name == COLLECTION_USER_FAME_TOTALS:
            return mock_totals
        return MagicMock()

    mock_db.__getitem__.side_effect = get_collection

    res = await set_user_fame_as_admin(
        mock_db,
        server_id="guild_1",
        setter_id="admin_1",
        target_id="target_new",
        new_fame=7,
    )

    assert res.success
    assert res.new_total == 7
    # Delta from 0 to 7 is 7
    mock_tx.insert_one.assert_called_once()
    assert mock_tx.insert_one.call_args[1]["session"] == mock_session
    assert mock_tx.insert_one.call_args[0][0]["amount"] == 7
    assert mock_tx.insert_one.call_args[0][0]["transaction_type"] == "admin_override"
    assert mock_totals.find_one_and_update.call_args[1]["session"] == mock_session


async def test_set_user_fame_as_admin_negative_delta():
    mock_db = MagicMock()
    mock_session = setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    # ReturnDocument.BEFORE returns pre-update total (10 fame)
    mock_totals.find_one_and_update = AsyncMock(
        return_value={
            "server_id": "guild_1",
            "user_id": "target_1",
            "total_fame": 10,
        }
    )

    def get_collection(name):
        if name == COLLECTION_FAME_TRANSACTIONS:
            return mock_tx
        if name == COLLECTION_USER_FAME_TOTALS:
            return mock_totals
        return MagicMock()

    mock_db.__getitem__.side_effect = get_collection

    res = await set_user_fame_as_admin(
        mock_db,
        server_id="guild_1",
        setter_id="admin_1",
        target_id="target_1",
        new_fame=-5,
    )

    assert res.success
    assert res.new_total == -5
    # Delta: -5 - 10 = -15
    mock_tx.insert_one.assert_called_once()
    assert mock_tx.insert_one.call_args[1]["session"] == mock_session
    assert mock_tx.insert_one.call_args[0][0]["amount"] == -15
    assert mock_totals.find_one_and_update.call_args[1]["session"] == mock_session


async def test_modify_user_fame_aborts_transaction_on_unexpected_error():
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(return_value=MagicMock())

    mock_totals = MagicMock()
    mock_totals.find_one_and_update = AsyncMock(side_effect=RuntimeError("Connection lost"))

    mock_db.__getitem__.side_effect = lambda name: mock_tx if name == COLLECTION_FAME_TRANSACTIONS else mock_totals

    with pytest.raises(RuntimeError, match="Connection lost"):
        await modify_user_fame(
            mock_db,
            server_id="guild_1",
            giver_id="giver_1",
            receiver_id="receiver_1",
            amount=1,
        )


async def test_set_user_fame_as_admin_aborts_transaction_on_unexpected_error():
    mock_db = MagicMock()
    setup_mock_session(mock_db)
    mock_tx = MagicMock()
    mock_tx.insert_one = AsyncMock(side_effect=RuntimeError("Insert failed"))

    mock_totals = MagicMock()
    mock_totals.find_one_and_update = AsyncMock(return_value={"total_fame": 10})

    mock_db.__getitem__.side_effect = lambda name: mock_tx if name == COLLECTION_FAME_TRANSACTIONS else mock_totals

    with pytest.raises(RuntimeError, match="Insert failed"):
        await set_user_fame_as_admin(
            mock_db,
            server_id="guild_1",
            setter_id="admin_1",
            target_id="target_1",
            new_fame=20,
        )


async def test_fame_cog_commands():
    from cogs.fame import FameCog

    mock_bot = MagicMock()
    mock_bot.db = MagicMock()
    cog = FameCog(bot=mock_bot)

    # Mock Discord Interaction and Member
    interaction = MagicMock()
    interaction.guild = MagicMock(id=111)
    interaction.user = MagicMock(id=222, mention="<@222>")
    interaction.response.send_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    interaction.channel = MagicMock()
    interaction.channel.send = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()

    target = MagicMock()
    target.id = 333
    target.bot = False
    target.mention = "<@333>"
    target.display_name = "TargetUser"
    target.display_avatar.url = "https://example.com/avatar.png"

    # Test /fame raise (defers publicly before DB, sends public embed followup)
    with patch("cogs.fame.modify_user_fame", new=AsyncMock()) as mock_modify:
        events: list[str] = []
        interaction.response.defer.side_effect = lambda **kwargs: events.append("defer")
        mock_modify.side_effect = lambda **kwargs: events.append("db") or MagicMock(success=True, new_total=10)
        await cog.raise_fame.callback(cog, interaction, target)
        mock_modify.assert_called_once_with(
            db=mock_bot.db,
            server_id="111",
            giver_id="222",
            receiver_id="333",
            amount=1,
        )
        assert events == ["defer", "db"]
        interaction.response.defer.assert_called_once_with()
        interaction.delete_original_response.assert_not_called()
        interaction.followup.send.assert_called_once()
        assert interaction.followup.send.call_args[1].get("ephemeral", False) is False
        embed = interaction.followup.send.call_args[1]["embed"]
        assert "raised" in embed.description

    # Test /fame drop
    interaction.response.defer.reset_mock(side_effect=True)
    interaction.delete_original_response.reset_mock()
    interaction.followup.send.reset_mock()
    with patch("cogs.fame.modify_user_fame", new=AsyncMock()) as mock_modify:
        mock_modify.return_value = MagicMock(success=True, new_total=9)
        await cog.drop_fame.callback(cog, interaction, target)
        mock_modify.assert_called_once_with(
            db=mock_bot.db,
            server_id="111",
            giver_id="222",
            receiver_id="333",
            amount=-1,
        )
        interaction.response.defer.assert_called_once_with()
        interaction.delete_original_response.assert_not_called()
        interaction.followup.send.assert_called_once()
        assert interaction.followup.send.call_args[1].get("ephemeral", False) is False
        embed = interaction.followup.send.call_args[1]["embed"]
        assert "dropped" in embed.description

    # Test /fame set
    interaction.response.defer.reset_mock()
    interaction.delete_original_response.reset_mock()
    interaction.followup.send.reset_mock()
    with patch("cogs.fame.set_user_fame_as_admin", new=AsyncMock()) as mock_set:
        events = []
        interaction.response.defer.side_effect = lambda **kwargs: events.append("defer")
        mock_set.side_effect = lambda **kwargs: events.append("db") or MagicMock(success=True, new_total=42)
        await cog.set_fame.callback(cog, interaction, target, value=42)
        mock_set.assert_called_once_with(
            db=mock_bot.db,
            server_id="111",
            setter_id="222",
            target_id="333",
            new_fame=42,
        )
        assert events == ["defer", "db"]
        interaction.response.defer.assert_called_once_with()
        interaction.delete_original_response.assert_not_called()
        interaction.followup.send.assert_called_once()
        assert interaction.followup.send.call_args[1].get("ephemeral", False) is False
        embed = interaction.followup.send.call_args[1]["embed"]
        assert "set" in embed.description

    # Test failure after defer (deletes public thinking state, sends ephemeral text followup)
    interaction.response.defer.reset_mock(side_effect=True)
    interaction.delete_original_response.reset_mock()
    interaction.followup.send.reset_mock()
    with patch("cogs.fame.modify_user_fame", new=AsyncMock()) as mock_modify:
        mock_modify.return_value = MagicMock(success=False, message="You can't raise or drop anymore today!")
        await cog.raise_fame.callback(cog, interaction, target)
        interaction.response.defer.assert_called_once_with()
        interaction.delete_original_response.assert_called_once()
        interaction.followup.send.assert_called_once_with(
            "You can't raise or drop anymore today!",
            ephemeral=True,
        )

    # Test drop on self rejected (validation fails before defer)
    interaction.response.send_message.reset_mock()
    interaction.response.defer.reset_mock()
    interaction.followup.send.reset_mock()
    target.id = 222  # same as interaction.user.id
    await cog.drop_fame.callback(cog, interaction, target)
    interaction.response.send_message.assert_called_once()
    assert interaction.response.send_message.call_args[1]["ephemeral"] is True
    msg = interaction.response.send_message.call_args[0][0]
    assert "You cannot drop your own fame!" in msg
    interaction.response.defer.assert_not_called()
    interaction.followup.send.assert_not_called()

    # Test drop on bot rejected (validation fails before defer)
    interaction.response.send_message.reset_mock()
    interaction.response.defer.reset_mock()
    target.id = 444
    target.bot = True
    await cog.drop_fame.callback(cog, interaction, target)
    interaction.response.send_message.assert_called_once()
    assert interaction.response.send_message.call_args[1]["ephemeral"] is True
    msg = interaction.response.send_message.call_args[0][0]
    assert "You cannot drop fame for a bot!" in msg
    interaction.response.defer.assert_not_called()

    # Test set on self is permitted
    interaction.response.defer.reset_mock()
    interaction.delete_original_response.reset_mock()
    interaction.followup.send.reset_mock()
    target.id = 222  # same as interaction.user.id
    target.bot = False
    with patch("cogs.fame.set_user_fame_as_admin", new=AsyncMock()) as mock_set:
        mock_set.return_value = MagicMock(success=True, new_total=100)
        await cog.set_fame.callback(cog, interaction, target, value=100)
        interaction.response.defer.assert_called_once_with()
        interaction.delete_original_response.assert_not_called()
        interaction.followup.send.assert_called_once()
        assert interaction.followup.send.call_args[1].get("ephemeral", False) is False

    # Test outside guild rejected
    interaction.response.send_message.reset_mock()
    interaction.guild = None
    await cog.raise_fame.callback(cog, interaction, target)
    interaction.response.send_message.assert_called_once_with(
        "This command can only be used within a server.",
        ephemeral=True,
    )

    # Test /fame check
    interaction.guild = MagicMock(id=111)
    interaction.response.send_message.reset_mock()
    with patch("cogs.fame.get_user_fame_profile", new=AsyncMock()) as mock_profile:
        mock_profile.return_value = MagicMock(total_fame=25)
        await cog.check_fame.callback(cog, interaction, user=target)
        mock_profile.assert_called_once_with(
            db=mock_bot.db,
            server_id="111",
            user_id="222",
        )
        interaction.response.send_message.assert_called_once()
        embed = interaction.response.send_message.call_args[1]["embed"]
        assert embed.fields[0].value == "`25`"


@pytest.mark.parametrize(
    ("status", "reason", "exc_cls", "expects_followup"),
    [
        (404, "Not Found", "NotFound", True),
        (500, "Internal Server Error", "HTTPException", False),
    ],
)
async def test_fame_cog_failure_handles_delete_errors(
    status: int,
    reason: str,
    exc_cls: str,
    expects_followup: bool,
):
    import discord

    from cogs.fame import FameCog

    mock_bot = MagicMock()
    mock_bot.db = MagicMock()
    cog = FameCog(bot=mock_bot)

    interaction = MagicMock()
    interaction.guild = MagicMock(id=111)
    interaction.user = MagicMock(id=222, mention="<@222>")
    interaction.response.defer = AsyncMock()
    mock_response = MagicMock(status=status, reason=reason)
    exc = getattr(discord, exc_cls)(mock_response, {"code": 0, "message": reason})
    interaction.delete_original_response = AsyncMock(side_effect=exc)
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()

    target = MagicMock()
    target.id = 333
    target.bot = False
    target.mention = "<@333>"
    target.display_name = "TargetUser"
    target.display_avatar.url = "https://example.com/avatar.png"

    with patch("cogs.fame.modify_user_fame", new=AsyncMock()) as mock_modify:
        mock_modify.return_value = MagicMock(success=False, message="Daily limit reached")
        await cog.raise_fame.callback(cog, interaction, target)
        interaction.response.defer.assert_called_once_with()
        interaction.delete_original_response.assert_called_once()
        if expects_followup:
            interaction.followup.send.assert_called_once_with("Daily limit reached", ephemeral=True)
        else:
            interaction.followup.send.assert_not_called()


async def test_fame_cog_cleans_up_on_unexpected_db_error():
    from cogs.fame import FameCog

    mock_bot = MagicMock()
    mock_bot.db = MagicMock()
    cog = FameCog(bot=mock_bot)

    interaction = MagicMock()
    interaction.guild = MagicMock(id=111)
    interaction.user = MagicMock(id=222, mention="<@222>")
    interaction.response.defer = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()

    target = MagicMock()
    target.id = 333
    target.bot = False
    target.mention = "<@333>"
    target.display_name = "TargetUser"
    target.display_avatar.url = "https://example.com/avatar.png"

    with patch("cogs.fame.modify_user_fame", new=AsyncMock(side_effect=RuntimeError("MongoDB timeout"))):
        await cog.raise_fame.callback(cog, interaction, target)
        interaction.response.defer.assert_called_once_with()
        interaction.delete_original_response.assert_called_once()
        interaction.followup.send.assert_called_once_with(
            "Something went wrong while updating fame. Please try again later.",
            ephemeral=True,
        )

    interaction.response.defer.reset_mock()
    interaction.delete_original_response.reset_mock()
    interaction.followup.send.reset_mock()
    with patch("cogs.fame.set_user_fame_as_admin", new=AsyncMock(side_effect=RuntimeError("MongoDB timeout"))):
        await cog.set_fame.callback(cog, interaction, target, value=10)
        interaction.response.defer.assert_called_once_with()
        interaction.delete_original_response.assert_called_once()
        interaction.followup.send.assert_called_once_with(
            "Something went wrong while updating fame. Please try again later.",
            ephemeral=True,
        )

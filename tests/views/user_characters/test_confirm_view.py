from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import views.user_characters.confirm_view as confirm_module
from data.classicrank.types import ClassicRankCharacter
from data.user_characters.models import UserCharacter
from services.classicrank.constants import CLASSICRANK_SITE_URL
from services.classicrank.types import ClassicRankLookupResult, ClassicRankLookupSource
from services.context import GuildContext
from services.errors import DatabaseUnavailableError
from services.user_characters.errors import UserCharactersError
from services.user_characters.types import (
    AddUserCharacterResult,
    CharacterAddLookupStatus,
    PrepareAddUserCharacterResult,
)
from utils.constants import GENERIC_ERROR
from views.common import CALLER_ONLY_USER_CONTROL_ERROR, ViewContext
from views.user_characters.confirm_view import CharacterRegisterConfirmView
from views.user_characters.formatting import (
    CHARACTER_REGISTER_CANCELLED_MESSAGE,
    CHARACTER_REGISTER_CONFIRM_PROMPT,
    CHARACTER_REGISTER_CONFIRM_TIMEOUT_SECONDS,
    CHARACTER_REGISTER_CONFIRMED_MESSAGE,
    CHARACTER_REGISTER_TIMEOUT_MESSAGE,
    USER_CHARACTERS_EMBED_COLOR,
    format_user_characters_error_message,
)


def _collect_text(item: object) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content
    parts = [_collect_text(child) for child in getattr(item, "children", ())]
    return "\n".join(part for part in parts if part)


def _collect_buttons(item: object) -> list[discord.ui.Button]:
    if isinstance(item, discord.ui.Button):
        return [item]
    buttons: list[discord.ui.Button] = []
    for child in getattr(item, "children", ()):
        buttons.extend(_collect_buttons(child))
    return buttons


def _make_interaction(
    *,
    guild_id: int = 111,
    user_id: int = 222,
    message: object | None = None,
    response_done: bool = False,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    interaction.guild = guild
    interaction.guild_id = guild_id

    user = MagicMock(spec=discord.Member)
    user.id = user_id
    interaction.user = user
    interaction.client = MagicMock(spec=discord.Client)
    interaction.message = message

    interaction.response = MagicMock()
    is_done = MagicMock(return_value=response_done)

    async def _defer(*_args: object, **_kwargs: object) -> None:
        is_done.return_value = True

    interaction.response.is_done = is_done
    interaction.response.defer = AsyncMock(side_effect=_defer)
    interaction.response.edit_message = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


async def _defer_auth_ok(*, interaction: object, **_kwargs: object) -> bool:
    await interaction.response.defer()  # type: ignore[attr-defined]
    return True


def _assert_non_pinging_view_edit(mock_edit: AsyncMock, expected_view: object) -> None:
    kwargs = mock_edit.await_args.kwargs
    assert kwargs["view"] is expected_view
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles


def _make_lookup_result(
    *,
    with_photo: bool = True,
    source: ClassicRankLookupSource = ClassicRankLookupSource.API,
) -> ClassicRankLookupResult:
    return ClassicRankLookupResult(
        character=ClassicRankCharacter(
            world="windia",
            name="Asianeu",
            display_name="Asianeu",
            level=94,
            job="Hunter",
            fame=220,
            photo_url="https://classicrank.com/api/avatar/windia/Asianeu" if with_photo else None,
            profile_url="https://classicrank.com/user/windia/Asianeu" if with_photo else None,
        ),
        fetched_at=datetime(2026, 12, 9, 15, 30, 0, tzinfo=UTC),
        source=source,
    )


def test_confirm_view_initial_renders_found_not_found_and_unavailable() -> None:
    # FOUND with thumbnail
    found_with_photo = PrepareAddUserCharacterResult(
        character_name="Asianeu",
        lookup_status=CharacterAddLookupStatus.FOUND,
        lookup_result=_make_lookup_result(with_photo=True),
    )
    view_photo = CharacterRegisterConfirmView(
        view_ctx=ViewContext(author_id=222, embed_color=0xABCDEF),
        prepared=found_with_photo,
    )
    assert view_photo.timeout == CHARACTER_REGISTER_CONFIRM_TIMEOUT_SECONDS
    assert view_photo.embed_color == 0xABCDEF
    assert view_photo.container.accent_color == 0xABCDEF
    assert view_photo.profile_section is not None
    assert view_photo.thumbnail is not None
    assert view_photo.thumbnail.media.url == "https://classicrank.com/api/avatar/windia/Asianeu"
    buttons = _collect_buttons(view_photo.container)
    assert [(b.label, b.style, b.disabled) for b in buttons] == [
        ("Confirm", discord.ButtonStyle.success, False),
        ("Cancel", discord.ButtonStyle.secondary, False),
    ]
    rendered = _collect_text(view_photo.container)
    assert "## [Asianeu](https://classicrank.com/user/windia/Asianeu)" in rendered
    assert "- **Job:** Hunter" in rendered
    assert "- **Level:** 94" in rendered
    assert "- **In-Game Fame:** 220" in rendered
    assert f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-09 15:30 UTC)" in rendered
    assert CHARACTER_REGISTER_CONFIRM_PROMPT in rendered
    assert view_photo.content_length() < 4000

    # FOUND without thumbnail
    found_no_photo = PrepareAddUserCharacterResult(
        character_name="Asianeu",
        lookup_status=CharacterAddLookupStatus.FOUND,
        lookup_result=_make_lookup_result(with_photo=False),
    )
    view_no_photo = CharacterRegisterConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=found_no_photo,
    )
    assert view_no_photo.embed_color == USER_CHARACTERS_EMBED_COLOR
    assert view_no_photo.profile_section is None
    assert view_no_photo.thumbnail is None
    assert "## Asianeu" in _collect_text(view_no_photo.container)
    assert CHARACTER_REGISTER_CONFIRM_PROMPT in _collect_text(view_no_photo.container)
    assert view_no_photo.content_length() < 4000

    # NOT_FOUND and UNAVAILABLE
    for status, expected_snippet in (
        (CharacterAddLookupStatus.NOT_FOUND, "not found on ClassicRank"),
        (CharacterAddLookupStatus.UNAVAILABLE, "Could not fetch character info"),
    ):
        prepared = PrepareAddUserCharacterResult(
            character_name="Dark Knight",
            lookup_status=status,
        )
        view = CharacterRegisterConfirmView(
            view_ctx=ViewContext(author_id=222),
            prepared=prepared,
        )
        assert view.profile_section is None
        assert view.thumbnail is None
        assert [(b.label, b.disabled) for b in _collect_buttons(view.container)] == [
            ("Confirm", False),
            ("Cancel", False),
        ]
        text = _collect_text(view.container)
        assert "## Dark Knight" in text
        assert expected_snippet in text
        assert "typed your character name correctly" in text
        assert view.content_length() < 4000


async def test_confirm_view_denies_non_caller_and_handles_confirm_cancel_flows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found_prepared = PrepareAddUserCharacterResult(
        character_name="Asianeu",
        lookup_status=CharacterAddLookupStatus.FOUND,
        lookup_result=_make_lookup_result(with_photo=True),
    )
    not_found_prepared = PrepareAddUserCharacterResult(
        character_name="Unscanned",
        lookup_status=CharacterAddLookupStatus.NOT_FOUND,
    )

    # Non-caller authorization denial on both Confirm and Cancel
    auth_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(confirm_module, "defer_and_authorize_caller_interaction", auth_mock)
    monkeypatch.setattr(confirm_module, "authorize_caller_interaction", auth_mock)
    add_mock = AsyncMock()
    monkeypatch.setattr(confirm_module, "add_user_character", add_mock)

    denied_view = CharacterRegisterConfirmView(view_ctx=ViewContext(author_id=222), prepared=found_prepared)
    other_ix = _make_interaction(user_id=999)
    await denied_view.confirm_button.callback(other_ix)  # type: ignore[arg-type]
    await denied_view.cancel_button.callback(other_ix)  # type: ignore[arg-type]
    assert auth_mock.await_count == 2
    for call in auth_mock.await_args_list:
        assert call.kwargs["author_id"] == 222
        assert call.kwargs["caller_error"] == CALLER_ONLY_USER_CONTROL_ERROR
    add_mock.assert_not_awaited()
    other_ix.response.edit_message.assert_not_awaited()
    assert denied_view.confirm_button.disabled is False
    assert denied_view.cancel_button.disabled is False

    # Confirm success for FOUND, STALE_FALLBACK, and NOT_FOUND
    stale_found_prepared = PrepareAddUserCharacterResult(
        character_name="Asianeu",
        lookup_status=CharacterAddLookupStatus.FOUND,
        lookup_result=_make_lookup_result(with_photo=True, source=ClassicRankLookupSource.STALE_FALLBACK),
    )
    monkeypatch.setattr(confirm_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    monkeypatch.setattr(confirm_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    for prepared, expected_name, expected_snapshot in (
        (found_prepared, "Asianeu", found_prepared.lookup_result.character),  # type: ignore[union-attr]
        (stale_found_prepared, "Asianeu", None),
        (not_found_prepared, "Unscanned", None),
    ):
        saved_char = UserCharacter(
            id=1,
            user_id=222,
            name=expected_name,
            normalized_name=expected_name.casefold(),
            created_at=t0,
        )
        add_mock = AsyncMock(return_value=AddUserCharacterResult(character=saved_char))
        monkeypatch.setattr(confirm_module, "add_user_character", add_mock)

        msg = SimpleNamespace(id=501)
        view = CharacterRegisterConfirmView(view_ctx=ViewContext(author_id=222), prepared=prepared)
        confirm_ix = _make_interaction(guild_id=111, user_id=222, message=msg)
        await view.confirm_button.callback(confirm_ix)  # type: ignore[arg-type]

        add_mock.assert_awaited_once()
        assert add_mock.await_args.kwargs["user"] is confirm_ix.user
        assert add_mock.await_args.kwargs["raw_name"] == expected_name
        assert add_mock.await_args.kwargs["classicrank_snapshot"] is expected_snapshot
        assert isinstance(add_mock.await_args.kwargs["ctx"], GuildContext)
        assert add_mock.await_args.kwargs["ctx"].guild_id == 111

        assert view.message is msg
        assert view.registered_character is saved_char
        assert view.is_finished() is True
        assert view.confirm_button.disabled is True
        assert view.cancel_button.disabled is True
        rendered = _collect_text(view.container)
        assert CHARACTER_REGISTER_CONFIRMED_MESSAGE in rendered
        assert expected_name in rendered
        _assert_non_pinging_view_edit(confirm_ix.edit_original_response, view)

    # Cancel flow for FOUND and NOT_FOUND
    add_mock = AsyncMock()
    monkeypatch.setattr(confirm_module, "add_user_character", add_mock)
    for prepared, expected_name in (
        (found_prepared, "Asianeu"),
        (not_found_prepared, "Unscanned"),
    ):
        view = CharacterRegisterConfirmView(view_ctx=ViewContext(author_id=222), prepared=prepared)
        cancel_ix = _make_interaction(guild_id=111, user_id=222)
        await view.cancel_button.callback(cancel_ix)  # type: ignore[arg-type]

        add_mock.assert_not_awaited()
        assert view.registered_character is None
        assert view.is_finished() is True
        assert view.confirm_button.disabled is True
        assert view.cancel_button.disabled is True
        rendered = _collect_text(view.container)
        assert CHARACTER_REGISTER_CANCELLED_MESSAGE in rendered
        assert expected_name in rendered
        _assert_non_pinging_view_edit(cancel_ix.response.edit_message, view)


async def test_confirm_view_handles_errors_reentry_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(confirm_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    monkeypatch.setattr(confirm_module, "authorize_caller_interaction", AsyncMock(return_value=True))
    prepared = PrepareAddUserCharacterResult(
        character_name="Asianeu",
        lookup_status=CharacterAddLookupStatus.FOUND,
        lookup_result=_make_lookup_result(with_photo=True),
    )

    # Race-condition duplicate errors disable buttons, stop view, and update card text
    for dup_err in (
        UserCharactersError.already_exists(name="Asianeu"),
        UserCharactersError.already_registered_by_other(name="Asianeu"),
    ):
        view = CharacterRegisterConfirmView(view_ctx=ViewContext(author_id=222), prepared=prepared)
        monkeypatch.setattr(confirm_module, "add_user_character", AsyncMock(side_effect=dup_err))
        dup_ix = _make_interaction()
        await view.confirm_button.callback(dup_ix)  # type: ignore[arg-type]
        assert view.is_finished() is True
        assert view.confirm_button.disabled is True
        assert view.cancel_button.disabled is True
        assert format_user_characters_error_message(error=dup_err) in _collect_text(view.container)
        _assert_non_pinging_view_edit(dup_ix.edit_original_response, view)

    # CAPACITY_REACHED, DatabaseUnavailableError, and unexpected RuntimeError send ephemeral notice and keep active
    cap_err = UserCharactersError.capacity_reached(max_characters=10, current_count=10)
    for err, expected_msg in (
        (cap_err, format_user_characters_error_message(error=cap_err)),
        (DatabaseUnavailableError("db down"), GENERIC_ERROR),
        (RuntimeError("boom"), GENERIC_ERROR),
    ):
        view = CharacterRegisterConfirmView(view_ctx=ViewContext(author_id=222), prepared=prepared)
        monkeypatch.setattr(confirm_module, "add_user_character", AsyncMock(side_effect=err))
        err_ix = _make_interaction()
        await view.confirm_button.callback(err_ix)  # type: ignore[arg-type]
        assert view.is_finished() is False
        assert view._is_busy is False
        assert view._resolved is False
        assert view.confirm_button.disabled is False
        assert view.cancel_button.disabled is False
        err_ix.followup.send.assert_awaited_once_with(expected_msg, ephemeral=True)
        err_ix.edit_original_response.assert_not_awaited()

    # Re-entry / double-click guard when _is_busy or _resolved is True
    busy_view = CharacterRegisterConfirmView(view_ctx=ViewContext(author_id=222), prepared=prepared)
    busy_view._is_busy = True
    add_mock = AsyncMock()
    monkeypatch.setattr(confirm_module, "add_user_character", add_mock)
    reentry_confirm_ix = _make_interaction(response_done=False)
    reentry_cancel_ix = _make_interaction(response_done=True)
    await busy_view.confirm_button.callback(reentry_confirm_ix)  # type: ignore[arg-type]
    await busy_view.cancel_button.callback(reentry_cancel_ix)  # type: ignore[arg-type]
    add_mock.assert_not_awaited()
    reentry_confirm_ix.response.defer.assert_awaited_once_with()
    reentry_cancel_ix.response.defer.assert_not_awaited()
    reentry_cancel_ix.response.edit_message.assert_not_awaited()

    # Timeout on public view (even if stop() was already called by discord.py _dispatch_timeout)
    pub_msg = SimpleNamespace(id=601, edit=AsyncMock())
    pub_timeout_view = CharacterRegisterConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=prepared,
        is_ephemeral=False,
    )
    pub_timeout_view.message = pub_msg  # type: ignore[assignment]
    pub_timeout_view.stop()
    await pub_timeout_view.on_timeout()
    assert pub_timeout_view.confirm_button.disabled is True
    assert pub_timeout_view.cancel_button.disabled is True
    assert CHARACTER_REGISTER_TIMEOUT_MESSAGE in _collect_text(pub_timeout_view.container)
    _assert_non_pinging_view_edit(pub_msg.edit, pub_timeout_view)

    # Timeout on ephemeral view edits interaction original response and ignores NotFound
    eph_ix = _make_interaction()
    eph_timeout_view = CharacterRegisterConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=prepared,
        is_ephemeral=True,
        interaction=eph_ix,  # type: ignore[arg-type]
    )
    eph_timeout_view.message = SimpleNamespace(id=602, edit=AsyncMock())  # type: ignore[assignment]
    await eph_timeout_view.on_timeout()
    assert eph_timeout_view.confirm_button.disabled is True
    assert eph_timeout_view.cancel_button.disabled is True
    assert CHARACTER_REGISTER_TIMEOUT_MESSAGE in _collect_text(eph_timeout_view.container)
    eph_timeout_view.message.edit.assert_not_awaited()
    _assert_non_pinging_view_edit(eph_ix.edit_original_response, eph_timeout_view)

    gone_ix = _make_interaction()
    gone_ix.edit_original_response = AsyncMock(
        side_effect=discord.NotFound(response=SimpleNamespace(status=404, reason="Not Found"), message="gone")  # type: ignore[arg-type]
    )
    gone_view = CharacterRegisterConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=prepared,
        is_ephemeral=True,
        interaction=gone_ix,  # type: ignore[arg-type]
    )
    await gone_view.on_timeout()
    _assert_non_pinging_view_edit(gone_ix.edit_original_response, gone_view)

    # Timeout is a no-op if already resolved or currently busy
    resolved_msg = SimpleNamespace(id=603, edit=AsyncMock())
    resolved_view = CharacterRegisterConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=prepared,
        is_ephemeral=False,
    )
    resolved_view.message = resolved_msg  # type: ignore[assignment]
    resolved_view._resolved = True
    await resolved_view.on_timeout()
    resolved_msg.edit.assert_not_awaited()

    in_flight_view = CharacterRegisterConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=prepared,
        is_ephemeral=False,
    )
    in_flight_view.message = resolved_msg  # type: ignore[assignment]
    in_flight_view._is_busy = True
    await in_flight_view.on_timeout()
    assert in_flight_view._timeout_pending is True
    assert in_flight_view._resolved is False
    resolved_msg.edit.assert_not_awaited()


async def test_confirm_view_resolves_inflight_timeout_race(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(confirm_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    prepared = PrepareAddUserCharacterResult(
        character_name="Asianeu",
        lookup_status=CharacterAddLookupStatus.FOUND,
        lookup_result=_make_lookup_result(with_photo=True),
    )

    # Retryable failure after timeout fires in-flight applies pending timeout once callback finishes
    cap_err = UserCharactersError.capacity_reached(max_characters=10, current_count=10)
    for err, expected_notice in (
        (DatabaseUnavailableError("db down"), GENERIC_ERROR),
        (cap_err, format_user_characters_error_message(error=cap_err)),
    ):
        msg = SimpleNamespace(id=701, edit=AsyncMock())
        view = CharacterRegisterConfirmView(
            view_ctx=ViewContext(author_id=222),
            prepared=prepared,
            is_ephemeral=False,
        )
        view.message = msg  # type: ignore[assignment]

        async def _fail_after_timeout(
            *,
            _view: CharacterRegisterConfirmView = view,
            _msg: SimpleNamespace = msg,
            _err: Exception = err,
            **_: object,
        ) -> AddUserCharacterResult:
            _view.stop()
            await _view.on_timeout()
            assert _view._timeout_pending is True
            _msg.edit.assert_not_awaited()
            raise _err

        monkeypatch.setattr(confirm_module, "add_user_character", AsyncMock(side_effect=_fail_after_timeout))
        confirm_ix = _make_interaction(message=msg)
        await view.confirm_button.callback(confirm_ix)  # type: ignore[arg-type]

        confirm_ix.followup.send.assert_awaited_once_with(expected_notice, ephemeral=True)
        confirm_ix.edit_original_response.assert_not_awaited()
        assert view._is_busy is False
        assert view._timeout_pending is False
        assert view._resolved is True
        assert view.confirm_button.disabled is True
        assert view.cancel_button.disabled is True
        assert CHARACTER_REGISTER_TIMEOUT_MESSAGE in _collect_text(view.container)
        msg.edit.assert_awaited_once()
        _assert_non_pinging_view_edit(msg.edit, view)

    # Confirm succeeding after timeout fires in-flight completes registration without overwriting with timeout
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    saved_char = UserCharacter(id=1, user_id=222, name="Asianeu", normalized_name="asianeu", created_at=t0)
    success_msg = SimpleNamespace(id=702, edit=AsyncMock())
    success_view = CharacterRegisterConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=prepared,
        is_ephemeral=False,
    )
    success_view.message = success_msg  # type: ignore[assignment]

    async def _succeed_after_timeout(**_: object) -> AddUserCharacterResult:
        success_view.stop()
        await success_view.on_timeout()
        assert success_view._timeout_pending is True
        success_msg.edit.assert_not_awaited()
        return AddUserCharacterResult(character=saved_char)

    monkeypatch.setattr(confirm_module, "add_user_character", AsyncMock(side_effect=_succeed_after_timeout))
    ok_ix = _make_interaction(message=success_msg)
    await success_view.confirm_button.callback(ok_ix)  # type: ignore[arg-type]

    assert success_view.registered_character is saved_char
    assert success_view._is_busy is False
    assert success_view._timeout_pending is False
    assert success_view._resolved is True
    assert success_view.confirm_button.disabled is True
    assert success_view.cancel_button.disabled is True
    rendered = _collect_text(success_view.container)
    assert CHARACTER_REGISTER_CONFIRMED_MESSAGE in rendered
    assert CHARACTER_REGISTER_TIMEOUT_MESSAGE not in rendered
    ok_ix.edit_original_response.assert_awaited_once()
    _assert_non_pinging_view_edit(ok_ix.edit_original_response, success_view)
    success_msg.edit.assert_not_awaited()


async def test_confirm_view_admin_target_registers_for_target_user(monkeypatch: pytest.MonkeyPatch) -> None:
    from views.common import CALLER_ONLY_CONTROL_ERROR

    prepared = PrepareAddUserCharacterResult(
        character_name="Asianeu",
        lookup_status=CharacterAddLookupStatus.FOUND,
        lookup_result=_make_lookup_result(with_photo=True),
    )
    target = MagicMock(spec=discord.Member)
    target.id = 777
    admin_auth_mock = AsyncMock(side_effect=_defer_auth_ok)
    caller_auth_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(confirm_module, "defer_and_authorize_admin_interaction", admin_auth_mock)
    monkeypatch.setattr(confirm_module, "authorize_caller_interaction", caller_auth_mock)
    saved = UserCharacter(
        id=1,
        user_id=777,
        name="Asianeu",
        normalized_name="asianeu",
        created_at=datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC),
    )
    add_mock = AsyncMock(return_value=AddUserCharacterResult(character=saved))
    monkeypatch.setattr(confirm_module, "add_user_character", add_mock)

    view = CharacterRegisterConfirmView(view_ctx=ViewContext(author_id=222), prepared=prepared, target_user=target)
    assert view.target_user_id == 777
    assert "<@777>'s character" in _collect_text(view.container)

    ix = _make_interaction(guild_id=111, user_id=222, message=SimpleNamespace(id=501))
    await view.confirm_button.callback(ix)  # type: ignore[arg-type]

    admin_auth_mock.assert_awaited_once_with(interaction=ix, author_id=222)
    caller_auth_mock.assert_not_awaited()
    assert add_mock.await_args.kwargs["user"] is target
    assert add_mock.await_args.kwargs["actor"] is ix.user
    assert add_mock.await_args.kwargs["verify_target_member"] is True
    assert "Character successfully registered to <@777>" in _collect_text(view.container)

    # Admin cancel uses CALLER_ONLY_CONTROL_ERROR without running admin check
    admin_auth_mock.reset_mock()
    cancel_view = CharacterRegisterConfirmView(
        view_ctx=ViewContext(author_id=222),
        prepared=prepared,
        target_user=target,
    )
    cancel_ix = _make_interaction(guild_id=111, user_id=222, message=SimpleNamespace(id=502))
    await cancel_view.cancel_button.callback(cancel_ix)  # type: ignore[arg-type]
    admin_auth_mock.assert_not_awaited()
    caller_auth_mock.assert_awaited_once_with(
        interaction=cancel_ix,
        author_id=222,
        caller_error=CALLER_ONLY_CONTROL_ERROR,
    )
    assert cancel_view.is_finished() is True


def test_confirm_view_target_same_as_author_is_ignored() -> None:
    prepared = PrepareAddUserCharacterResult(
        character_name="Asianeu",
        lookup_status=CharacterAddLookupStatus.NOT_FOUND,
    )
    target = MagicMock(spec=discord.Member)
    target.id = 222
    view = CharacterRegisterConfirmView(view_ctx=ViewContext(author_id=222), prepared=prepared, target_user=target)
    assert view.target_user is None
    assert view.target_user_id is None


@pytest.mark.parametrize(
    ("error", "expected_text"),
    [
        (
            UserCharactersError.already_registered_by_other(name="Asianeu", owner_user_id=999),
            "already registered by <@999>",
        ),
        (
            UserCharactersError.bot_target(user_id=777, action="admin_add"),
            "Bots cannot have registered characters.",
        ),
        (
            UserCharactersError.member_not_found(user_id=777, action="admin_add"),
            "Could not find server member <@777>.",
        ),
    ],
)
async def test_confirm_view_admin_target_terminal_errors_resolve_card(
    monkeypatch: pytest.MonkeyPatch,
    error: UserCharactersError,
    expected_text: str,
) -> None:
    prepared = PrepareAddUserCharacterResult(
        character_name="Asianeu",
        lookup_status=CharacterAddLookupStatus.NOT_FOUND,
    )
    target = MagicMock(spec=discord.Member)
    target.id = 777
    monkeypatch.setattr(confirm_module, "defer_and_authorize_admin_interaction", AsyncMock(side_effect=_defer_auth_ok))
    monkeypatch.setattr(confirm_module, "add_user_character", AsyncMock(side_effect=error))

    view = CharacterRegisterConfirmView(view_ctx=ViewContext(author_id=222), prepared=prepared, target_user=target)
    ix = _make_interaction(guild_id=111, user_id=222, message=SimpleNamespace(id=501))
    await view.confirm_button.callback(ix)  # type: ignore[arg-type]

    assert expected_text in _collect_text(view.container)
    assert view.confirm_button.disabled is True
    assert view.cancel_button.disabled is True
    assert view.is_finished() is True


async def test_confirm_view_admin_target_reauthorizes_at_confirm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.errors import AdminPermissionError
    from utils.constants import ADMIN_PERMISSION_ERROR

    prepared = PrepareAddUserCharacterResult(
        character_name="Asianeu",
        lookup_status=CharacterAddLookupStatus.NOT_FOUND,
    )
    target = MagicMock(spec=discord.Member)
    target.id = 777
    add_mock = AsyncMock()
    monkeypatch.setattr(confirm_module, "add_user_character", add_mock)

    # defer_and_authorize_admin_interaction returns False when admin lost access: nothing called, card stays live
    monkeypatch.setattr(confirm_module, "defer_and_authorize_admin_interaction", AsyncMock(return_value=False))
    view = CharacterRegisterConfirmView(view_ctx=ViewContext(author_id=222), prepared=prepared, target_user=target)
    ix = _make_interaction(guild_id=111, user_id=222, message=SimpleNamespace(id=501))
    await view.confirm_button.callback(ix)  # type: ignore[arg-type]
    add_mock.assert_not_awaited()
    assert view.confirm_button.disabled is False
    assert view.is_finished() is False
    view.stop()

    # Defense-in-depth: AdminPermissionError raised by add_user_character sends ephemeral notice, card stays live
    monkeypatch.setattr(confirm_module, "defer_and_authorize_admin_interaction", AsyncMock(side_effect=_defer_auth_ok))
    monkeypatch.setattr(confirm_module, "add_user_character", AsyncMock(side_effect=AdminPermissionError()))
    notice_mock = AsyncMock()
    monkeypatch.setattr(confirm_module, "send_ephemeral_notice", notice_mock)
    view2 = CharacterRegisterConfirmView(view_ctx=ViewContext(author_id=222), prepared=prepared, target_user=target)
    ix2 = _make_interaction(guild_id=111, user_id=222, message=SimpleNamespace(id=502))
    await view2.confirm_button.callback(ix2)  # type: ignore[arg-type]
    notice_mock.assert_awaited_once_with(interaction=ix2, message=ADMIN_PERMISSION_ERROR)
    assert view2.confirm_button.disabled is False
    assert view2.is_finished() is False
    view2.stop()


async def test_confirm_view_self_registration_skips_admin_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    prepared = PrepareAddUserCharacterResult(
        character_name="Asianeu",
        lookup_status=CharacterAddLookupStatus.NOT_FOUND,
    )
    monkeypatch.setattr(confirm_module, "defer_and_authorize_caller_interaction", AsyncMock(side_effect=_defer_auth_ok))
    admin_auth_mock = AsyncMock()
    monkeypatch.setattr(confirm_module, "defer_and_authorize_admin_interaction", admin_auth_mock)
    saved = UserCharacter(
        id=1,
        user_id=222,
        name="Asianeu",
        normalized_name="asianeu",
        created_at=datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC),
    )
    add_mock = AsyncMock(return_value=AddUserCharacterResult(character=saved))
    monkeypatch.setattr(confirm_module, "add_user_character", add_mock)
    view = CharacterRegisterConfirmView(view_ctx=ViewContext(author_id=222), prepared=prepared)
    ix = _make_interaction(guild_id=111, user_id=222, message=SimpleNamespace(id=501))
    await view.confirm_button.callback(ix)  # type: ignore[arg-type]
    admin_auth_mock.assert_not_awaited()
    assert add_mock.await_args.kwargs["user"] is ix.user
    assert add_mock.await_args.kwargs["actor"] is None
    assert add_mock.await_args.kwargs["verify_target_member"] is False

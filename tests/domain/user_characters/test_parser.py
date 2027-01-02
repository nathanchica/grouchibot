import pytest

from domain.user_characters.constants import USER_CHARACTER_NAME_MAX_LENGTH
from domain.user_characters.errors import UserCharactersError, UserCharactersErrorCode
from domain.user_characters.parser import (
    ParsedUserCharactersSyntax,
    is_admin_parse_error,
    is_admin_target_syntax,
    parse_user_characters_command_syntax,
    parse_who_character_name,
    resolve_mention_error_action,
)


def test_parse_user_characters_command_syntax_routes_subcommands_and_rejects_invalid() -> None:
    assert parse_user_characters_command_syntax(args=None).action == "help"
    assert parse_user_characters_command_syntax(args="   ").action == "help"
    assert parse_user_characters_command_syntax(args="HELP").action == "help"

    with pytest.raises(UserCharactersError) as help_exc:
        parse_user_characters_command_syntax(args="help extra")
    assert help_exc.value.code is UserCharactersErrorCode.PARSE_UNEXPECTED_ARGS
    assert help_exc.value.context.action == "help"

    add_single = parse_user_characters_command_syntax(args="ADD Hero")
    assert add_single.action == "add"
    assert add_single.character_name == "Hero"

    add_multi = parse_user_characters_command_syntax(args="  add   Dark\t  Knight ")
    assert add_multi.action == "add"
    assert add_multi.character_name == "Dark Knight"

    remove_cmd = parse_user_characters_command_syntax(args="ReMoVe  Ice  Mage ")
    assert remove_cmd.action == "remove"
    assert remove_cmd.character_name == "Ice Mage"

    view_cmd = parse_user_characters_command_syntax(args="VIEW   Asianeu ")
    assert view_cmd.action == "view"
    assert view_cmd.character_name == "Asianeu"

    for missing_view in ("view", "VIEW   "):
        with pytest.raises(UserCharactersError) as view_missing_exc:
            parse_user_characters_command_syntax(args=missing_view)
        assert view_missing_exc.value.code is UserCharactersErrorCode.NAME_MISSING
        assert view_missing_exc.value.context.action == "view"

    for verb in ("add", "remove"):
        with pytest.raises(UserCharactersError) as missing_exc:
            parse_user_characters_command_syntax(args=verb)
        assert missing_exc.value.code is UserCharactersErrorCode.NAME_MISSING
        assert missing_exc.value.context.action == verb

        with pytest.raises(UserCharactersError) as long_exc:
            parse_user_characters_command_syntax(args=f"{verb} {'x' * (USER_CHARACTER_NAME_MAX_LENGTH + 1)}")
        assert long_exc.value.code is UserCharactersErrorCode.NAME_TOO_LONG
        assert long_exc.value.context.action == verb

    list_self = parse_user_characters_command_syntax(args="LIST")
    assert list_self.action == "list"
    assert list_self.target_user_id is None

    list_mention = parse_user_characters_command_syntax(args="list <@123456789012345678>")
    assert list_mention.action == "list"
    assert list_mention.target_user_id == 123456789012345678

    list_nick_mention = parse_user_characters_command_syntax(args="list <@!123456789012345678>")
    assert list_nick_mention.action == "list"
    assert list_nick_mention.target_user_id == 123456789012345678

    bad_list_cases = (
        ("list <@&123456789012345678>", UserCharactersErrorCode.PARSE_ROLE_TARGET),
        ("list @everyone", UserCharactersErrorCode.PARSE_MASS_MENTION_TARGET),
        ("list @here", UserCharactersErrorCode.PARSE_MASS_MENTION_TARGET),
        ("list <@123456789012345678> <@223456789012345678>", UserCharactersErrorCode.PARSE_MULTIPLE_TARGETS),
        ("list someone", UserCharactersErrorCode.PARSE_INVALID_TARGET_USAGE),
        ("list <@123456789012345678> extra", UserCharactersErrorCode.PARSE_INVALID_TARGET_USAGE),
    )
    for raw_args, expected_code in bad_list_cases:
        with pytest.raises(UserCharactersError) as list_exc:
            parse_user_characters_command_syntax(args=raw_args)
        assert list_exc.value.code is expected_code
        assert list_exc.value.context.action == "list"

    with pytest.raises(UserCharactersError) as unknown_exc:
        parse_user_characters_command_syntax(args="rename Hero")
    assert unknown_exc.value.code is UserCharactersErrorCode.PARSE_UNKNOWN_ACTION
    assert unknown_exc.value.context.action == "rename"
    assert unknown_exc.value.context.token == "rename"


def test_parse_admin_target_syntax_and_error_helpers() -> None:
    assert is_admin_target_syntax(args="<@500000000000000001> add Hero") is True
    assert is_admin_target_syntax(args="<@!500000000000000001> remove Hero") is True
    assert is_admin_target_syntax(args="<@&5> add Hero") is False
    assert is_admin_target_syntax(args="<@foo add Hero") is False
    assert is_admin_target_syntax(args="<@123 add Hero") is False
    assert is_admin_target_syntax(args="add Hero") is False
    assert is_admin_target_syntax(args=None) is False

    add_cmd = parse_user_characters_command_syntax(args="<@500000000000000001>  ADD  Dark   Knight ")
    assert (add_cmd.action, add_cmd.character_name, add_cmd.target_user_id, add_cmd.is_admin_action) == (
        "admin_add",
        "Dark Knight",
        500000000000000001,
        True,
    )
    remove_cmd = parse_user_characters_command_syntax(args="<@!500000000000000001> remove Hero")
    assert (remove_cmd.action, remove_cmd.character_name, remove_cmd.target_user_id, remove_cmd.is_admin_action) == (
        "admin_remove",
        "Hero",
        500000000000000001,
        True,
    )

    for raw, code in (
        ("<@500000000000000001>", UserCharactersErrorCode.PARSE_ADMIN_USAGE),
        ("<@500000000000000001> list", UserCharactersErrorCode.PARSE_ADMIN_USAGE),
        ("<@500000000000000001> view Hero", UserCharactersErrorCode.PARSE_ADMIN_USAGE),
        ("<@500000000000000001> <@600000000000000001> add Hero", UserCharactersErrorCode.PARSE_MULTIPLE_TARGETS),
        ("<@500000000000000001> <@500000000000000001> add Hero", UserCharactersErrorCode.PARSE_MULTIPLE_TARGETS),
    ):
        with pytest.raises(UserCharactersError) as exc:
            parse_user_characters_command_syntax(args=raw)
        assert exc.value.code is code
        assert exc.value.context.action == "admin"

    for verb in ("add", "remove"):
        with pytest.raises(UserCharactersError) as missing:
            parse_user_characters_command_syntax(args=f"<@500000000000000001> {verb}")
        assert missing.value.code is UserCharactersErrorCode.NAME_MISSING
        assert missing.value.context.action == f"admin_{verb}"

    self_id = 500000000000000001
    self_add = parse_user_characters_command_syntax(args=f"<@{self_id}> add Hero", author_id=self_id)
    assert (self_add.action, self_add.character_name, self_add.target_user_id, self_add.is_admin_action) == (
        "add",
        "Hero",
        None,
        False,
    )
    with pytest.raises(UserCharactersError) as self_missing:
        parse_user_characters_command_syntax(args=f"<@{self_id}> add", author_id=self_id)
    assert self_missing.value.code is UserCharactersErrorCode.NAME_MISSING
    assert self_missing.value.context.action == "add"
    assert is_admin_parse_error(error=self_missing.value) is False

    for self_admin_err in (
        f"<@{self_id}> <@600000000000000001> add Hero",
        f"<@{self_id}> list",
    ):
        with pytest.raises(UserCharactersError) as exc:
            parse_user_characters_command_syntax(args=self_admin_err, author_id=self_id)
        assert is_admin_parse_error(error=exc.value) is True

    for non_admin_raw in ("<@&5> add Hero", "<@foo add Hero", "<@123 add Hero"):
        with pytest.raises(UserCharactersError) as non_admin_exc:
            parse_user_characters_command_syntax(args=non_admin_raw)
        assert non_admin_exc.value.code is UserCharactersErrorCode.PARSE_UNKNOWN_ACTION

    for raw_args, expected_action, expected_code, expected_admin_err in (
        ("add", "add", UserCharactersErrorCode.NAME_MISSING, False),
        ("remove", "remove", UserCharactersErrorCode.NAME_MISSING, False),
        ("view", "view", UserCharactersErrorCode.NAME_MISSING, False),
        ("list nope", "list", UserCharactersErrorCode.PARSE_INVALID_TARGET_USAGE, False),
        ("help extra", "help", UserCharactersErrorCode.PARSE_UNEXPECTED_ARGS, False),
        ("edit Hero", None, UserCharactersErrorCode.PARSE_UNKNOWN_ACTION, False),
        ("<@555000000000000001> add", "admin_add", UserCharactersErrorCode.NAME_MISSING, True),
        ("<@555000000000000001> list", None, UserCharactersErrorCode.PARSE_ADMIN_USAGE, True),
    ):
        with pytest.raises(UserCharactersError) as exc_info:
            parse_user_characters_command_syntax(args=raw_args, author_id=111)
        assert exc_info.value.code is expected_code
        assert resolve_mention_error_action(error=exc_info.value) == expected_action
        assert is_admin_parse_error(error=exc_info.value) is expected_admin_err


def test_parse_who_character_name_cases() -> None:
    assert parse_who_character_name(raw_args="Hero") == "Hero"
    assert parse_who_character_name(raw_args="help") == "help"
    assert parse_who_character_name(raw_args="Multi  Word  Name") == "Multi Word Name"
    assert parse_who_character_name(raw_args="is Hero") == "Hero"
    assert parse_who_character_name(raw_args="IS   Multi  Word  ") == "Multi Word"
    assert parse_who_character_name(raw_args="\u200bis Hero") == "Hero"
    assert parse_who_character_name(raw_args="isabel") == "isabel"
    assert parse_who_character_name(raw_args="is is Hero") == "is Hero"

    exact_max = "x" * 25
    assert parse_who_character_name(raw_args=f"is {exact_max}") == exact_max

    for missing_input in (None, "", "   ", "\u200b", "is", "is   ", "IS"):
        with pytest.raises(UserCharactersError) as missing_exc:
            parse_who_character_name(raw_args=missing_input)
        assert missing_exc.value.code is UserCharactersErrorCode.NAME_MISSING
        assert missing_exc.value.context.action == "who"

    with pytest.raises(UserCharactersError) as long_exc:
        parse_who_character_name(raw_args=f"is {'x' * 26}")
    assert long_exc.value.code is UserCharactersErrorCode.NAME_TOO_LONG
    assert long_exc.value.context.action == "who"


def test_parse_who_subcommand_and_error_action() -> None:
    single = parse_user_characters_command_syntax(args="who Hero")
    assert single == ParsedUserCharactersSyntax(action="who", character_name="Hero")

    multi = parse_user_characters_command_syntax(args="WHO   Multi  Word Name  ")
    assert multi == ParsedUserCharactersSyntax(action="who", character_name="Multi Word Name")

    with_is = parse_user_characters_command_syntax(args="who is Hero")
    assert with_is == ParsedUserCharactersSyntax(action="who", character_name="Hero")

    with_is_multi = parse_user_characters_command_syntax(args="WHO IS   Multi  Word")
    assert with_is_multi == ParsedUserCharactersSyntax(action="who", character_name="Multi Word")

    prefix_is = parse_user_characters_command_syntax(args="who isabel")
    assert prefix_is == ParsedUserCharactersSyntax(action="who", character_name="isabel")

    for missing_args in ("who   ", "who is"):
        with pytest.raises(UserCharactersError) as missing_exc:
            parse_user_characters_command_syntax(args=missing_args)
        assert missing_exc.value.code is UserCharactersErrorCode.NAME_MISSING
        assert missing_exc.value.context.action == "who"
        assert resolve_mention_error_action(error=missing_exc.value) == "who"

    with pytest.raises(UserCharactersError) as long_exc:
        parse_user_characters_command_syntax(args=f"who {'x' * 26}")
    assert long_exc.value.code is UserCharactersErrorCode.NAME_TOO_LONG
    assert resolve_mention_error_action(error=long_exc.value) == "who"

    with pytest.raises(UserCharactersError) as admin_who_exc:
        parse_user_characters_command_syntax(args="<@500000000000000001> who Hero")
    assert admin_who_exc.value.code is UserCharactersErrorCode.PARSE_ADMIN_USAGE
    assert admin_who_exc.value.context.action == "admin"

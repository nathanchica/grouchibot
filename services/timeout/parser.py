from discord.ext import commands
from discord.ext.commands.view import StringView

from domain.timeout.errors import TimeoutDomainError


def split_first_token(*, raw_text: str) -> tuple[str, str]:
    """Splits the first shell/mention-quoted token from the remainder of `raw_text`.

    Examples:
        `'<@12345> 15mins'` -> `('<@12345>', '15mins')`
        `'"Jake Smith" 1h 30m'` -> `('Jake Smith', '1h 30m')`
    """
    view = StringView(raw_text.strip())
    try:
        first_token = view.get_quoted_word()
    except commands.ArgumentParsingError as err:
        raise TimeoutDomainError.invalid_quotes() from err
    if not first_token:
        return "", ""
    view.skip_ws()
    remainder = view.read_rest().strip()
    return first_token, remainder

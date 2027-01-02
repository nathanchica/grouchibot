import pytest

from domain.timeout.errors import TimeoutDomainError, TimeoutErrorCode
from services.timeout.parser import split_first_token


def test_split_first_token() -> None:
    assert split_first_token(raw_text="") == ("", "")
    assert split_first_token(raw_text="   \t\n ") == ("", "")
    assert split_first_token(raw_text="lsit") == ("lsit", "")
    assert split_first_token(raw_text="<@12345>   15mins ") == ("<@12345>", "15mins")
    assert split_first_token(raw_text='"Jake Smith" 1h 30m') == ("Jake Smith", "1h 30m")

    with pytest.raises(TimeoutDomainError) as quote_exc:
        split_first_token(raw_text='"unclosed quote 15m')
    assert quote_exc.value.code is TimeoutErrorCode.INVALID_QUOTES

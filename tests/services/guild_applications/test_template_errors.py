from services.guild_applications.template_errors import (
    PreferredNameError,
    PreferredNameErrorCode,
    PreferredNameErrorContext,
)


class TestPreferredNameErrorConstructors:
    def test_builds_expected_codes_and_contexts(self) -> None:
        empty = PreferredNameError.empty(min_length=1, max_length=17)
        assert empty.code is PreferredNameErrorCode.EMPTY
        assert empty.context == PreferredNameErrorContext(min_length=1, max_length=17)

        too_long = PreferredNameError.too_long(actual_length=18, min_length=1, max_length=17)
        assert too_long.code is PreferredNameErrorCode.TOO_LONG
        assert too_long.context == PreferredNameErrorContext(
            min_length=1,
            max_length=17,
            actual_length=18,
        )

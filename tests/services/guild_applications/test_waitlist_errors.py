from services.guild_applications.waitlist_errors import (
    WaitlistError,
    WaitlistErrorCode,
    WaitlistErrorContext,
)


class TestWaitlistErrorConstructors:
    def test_builds_expected_codes_and_contexts(self) -> None:
        full = WaitlistError.waitlist_full(waitlist_size=100, max_size=100)
        assert full.code is WaitlistErrorCode.WAITLIST_FULL
        assert full.context == WaitlistErrorContext(waitlist_size=100, max_size=100)

        already = WaitlistError.application_already_waitlisted(
            application_id=42,
            current_position=3,
            waitlist_size=10,
        )
        assert already.code is WaitlistErrorCode.APPLICATION_ALREADY_WAITLISTED
        assert already.context == WaitlistErrorContext(
            application_id=42,
            current_position=3,
            waitlist_size=10,
        )

        not_found = WaitlistError.application_not_waitlisted(
            application_id=99,
            waitlist_size=5,
        )
        assert not_found.code is WaitlistErrorCode.APPLICATION_NOT_WAITLISTED
        assert not_found.context == WaitlistErrorContext(
            application_id=99,
            waitlist_size=5,
        )

        invalid_default = WaitlistError.invalid_position(raw_position="abc")
        assert invalid_default.code is WaitlistErrorCode.INVALID_POSITION
        assert invalid_default.context == WaitlistErrorContext(
            raw_position="abc",
            min_position=1,
        )

        invalid_explicit = WaitlistError.invalid_position(
            raw_position="##2",
            waitlist_size=12,
            min_position=1,
            max_position=12,
        )
        assert invalid_explicit.code is WaitlistErrorCode.INVALID_POSITION
        assert invalid_explicit.context == WaitlistErrorContext(
            raw_position="##2",
            waitlist_size=12,
            min_position=1,
            max_position=12,
        )

        out_of_range = WaitlistError.position_out_of_range(
            target_position=15,
            min_position=1,
            max_position=10,
            waitlist_size=10,
        )
        assert out_of_range.code is WaitlistErrorCode.POSITION_OUT_OF_RANGE
        assert out_of_range.context == WaitlistErrorContext(
            target_position=15,
            min_position=1,
            max_position=10,
            waitlist_size=10,
        )

        huge_out_of_range = WaitlistError.position_out_of_range(
            target_position=None,
            min_position=1,
            max_position=100,
        )
        assert huge_out_of_range.code is WaitlistErrorCode.POSITION_OUT_OF_RANGE
        assert huge_out_of_range.context == WaitlistErrorContext(
            target_position=None,
            min_position=1,
            max_position=100,
        )

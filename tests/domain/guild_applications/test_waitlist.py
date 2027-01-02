from datetime import UTC, datetime

import pytest

from domain.guild_applications.constants import (
    GUILD_APPLICATIONS_MAX_WAITLIST_SIZE,
    MAX_LIVE_THREAD_POSITION_UPDATES,
    GuildApplicationStatus,
)
from domain.guild_applications.models import WaitlistEntry, WaitlistPositionRow, WaitlistPositionShift
from domain.guild_applications.waitlist import (
    WaitlistDiff,
    WaitlistPositionChange,
    WaitlistSlot,
    append_to_waitlist,
    calculate_waitlist_diff,
    compact_waitlist,
    parse_waitlist_position,
    remove_from_waitlist,
    reorder_waitlist,
    select_pending_waitlist_thread_updates,
)
from domain.guild_applications.waitlist_errors import WaitlistError, WaitlistErrorCode


def _make_entries(*application_ids: int) -> tuple[WaitlistSlot, ...]:
    """Builds a contiguous 1..N waitlist tuple from ordered application IDs."""
    return tuple(WaitlistSlot(application_id=app_id, position=pos) for pos, app_id in enumerate(application_ids, 1))


class TestParseWaitlistPosition:
    @pytest.mark.parametrize(
        ("raw_position", "expected"),
        [
            ("1", 1),
            ("2", 2),
            ("  10  ", 10),
            ("#3", 3),
            ("  #003  ", 3),
            ("\u200b2", 2),
            ("0" * 5000 + "5", 5),
        ],
    )
    def test_parses_valid_positions(self, raw_position: str, expected: int) -> None:
        assert parse_waitlist_position(raw_position=raw_position, waitlist_size=10) == expected

    def test_uses_max_waitlist_size_when_waitlist_size_omitted(self) -> None:
        assert parse_waitlist_position(raw_position="100") == GUILD_APPLICATIONS_MAX_WAITLIST_SIZE

        with pytest.raises(WaitlistError) as exc_info:
            parse_waitlist_position(raw_position="101")
        assert exc_info.value.code is WaitlistErrorCode.POSITION_OUT_OF_RANGE
        assert exc_info.value.context.target_position == 101
        assert exc_info.value.context.min_position == 1
        assert exc_info.value.context.max_position == GUILD_APPLICATIONS_MAX_WAITLIST_SIZE
        assert exc_info.value.context.waitlist_size is None

    @pytest.mark.parametrize(
        "raw_position",
        ["", "   ", "#", "##2", "#-1", "+2", "abc", "1.5", "1 2", "٢", "\u200b"],
    )
    def test_rejects_invalid_position_strings(self, raw_position: str) -> None:
        with pytest.raises(WaitlistError) as exc_info:
            parse_waitlist_position(raw_position=raw_position, waitlist_size=10)
        assert exc_info.value.code is WaitlistErrorCode.INVALID_POSITION
        assert exc_info.value.context.raw_position == raw_position
        assert exc_info.value.context.waitlist_size == 10
        assert exc_info.value.context.min_position == 1
        assert exc_info.value.context.max_position == 10

    @pytest.mark.parametrize(
        ("raw_position", "expected_target"),
        [
            ("0", 0),
            ("#0", 0),
            ("-1", -1),
            ("-0", 0),
            ("-" + "0" * 5000, 0),
            ("11", 11),
            ("9" * 12, 999_999_999_999),
            ("9" * 13, None),
            ("-" + "9" * 13, None),
            ("#" + "9" * 5000, None),
            ("9" * 5000, None),
            ("-" + "9" * 5000, None),
        ],
    )
    def test_rejects_out_of_range_and_huge_digit_strings(
        self,
        raw_position: str,
        expected_target: int | None,
    ) -> None:
        with pytest.raises(WaitlistError) as exc_info:
            parse_waitlist_position(raw_position=raw_position, waitlist_size=10)
        assert exc_info.value.code is WaitlistErrorCode.POSITION_OUT_OF_RANGE
        assert exc_info.value.context.target_position == expected_target
        assert exc_info.value.context.min_position == 1
        assert exc_info.value.context.max_position == 10
        assert exc_info.value.context.waitlist_size == 10

    @pytest.mark.parametrize("bad_size", [0, -1, GUILD_APPLICATIONS_MAX_WAITLIST_SIZE + 1, True, False])
    def test_rejects_invalid_waitlist_size(self, bad_size: object) -> None:
        with pytest.raises(ValueError, match="waitlist_size"):
            parse_waitlist_position(raw_position="1", waitlist_size=bad_size)  # type: ignore[arg-type]


class TestAppendToWaitlist:
    def test_appends_to_empty_waitlist(self) -> None:
        result = append_to_waitlist(entries=(), application_id=101)
        assert result.added_entry == WaitlistSlot(application_id=101, position=1)
        assert result.entries == (WaitlistSlot(application_id=101, position=1),)
        assert result.total == 1
        assert result.diff.added == (WaitlistSlot(application_id=101, position=1),)
        assert result.diff.removed == ()
        assert result.diff.changes == ()
        assert result.diff.previous_total == 0
        assert result.diff.new_total == 1
        assert result.diff.should_update_threads is False

    def test_appends_to_unsorted_valid_waitlist(self) -> None:
        entries = (
            WaitlistSlot(application_id=30, position=3),
            WaitlistSlot(application_id=10, position=1),
            WaitlistSlot(application_id=20, position=2),
        )
        result = append_to_waitlist(entries=entries, application_id=40)
        assert result.added_entry == WaitlistSlot(application_id=40, position=4)
        assert result.entries == _make_entries(10, 20, 30, 40)
        assert result.total == 4

    def test_allows_reaching_max_and_rejects_101st(self) -> None:
        entries_99 = _make_entries(*range(1, 100))
        result_100 = append_to_waitlist(entries=entries_99, application_id=100)
        assert result_100.total == GUILD_APPLICATIONS_MAX_WAITLIST_SIZE
        assert result_100.added_entry == WaitlistSlot(application_id=100, position=100)

        with pytest.raises(WaitlistError) as exc_info:
            append_to_waitlist(entries=result_100.entries, application_id=101)
        assert exc_info.value.code is WaitlistErrorCode.WAITLIST_FULL
        assert exc_info.value.context.waitlist_size == GUILD_APPLICATIONS_MAX_WAITLIST_SIZE
        assert exc_info.value.context.max_size == GUILD_APPLICATIONS_MAX_WAITLIST_SIZE

    def test_reports_duplicate_before_capacity_when_full(self) -> None:
        full_entries = _make_entries(*range(1, GUILD_APPLICATIONS_MAX_WAITLIST_SIZE + 1))
        with pytest.raises(WaitlistError) as exc_info:
            append_to_waitlist(entries=full_entries, application_id=7)
        assert exc_info.value.code is WaitlistErrorCode.APPLICATION_ALREADY_WAITLISTED
        assert exc_info.value.context.application_id == 7
        assert exc_info.value.context.current_position == 7
        assert exc_info.value.context.waitlist_size == GUILD_APPLICATIONS_MAX_WAITLIST_SIZE

    def test_supports_custom_max_size(self) -> None:
        entries = _make_entries(1, 2)
        with pytest.raises(WaitlistError) as exc_info:
            append_to_waitlist(entries=entries, application_id=3, max_size=2)
        assert exc_info.value.code is WaitlistErrorCode.WAITLIST_FULL
        assert exc_info.value.context.waitlist_size == 2
        assert exc_info.value.context.max_size == 2

    @pytest.mark.parametrize("bad_max_size", [0, -5, GUILD_APPLICATIONS_MAX_WAITLIST_SIZE + 1, True])
    def test_rejects_invalid_max_size(self, bad_max_size: object) -> None:
        with pytest.raises(ValueError, match="max_size"):
            append_to_waitlist(entries=(), application_id=1, max_size=bad_max_size)  # type: ignore[arg-type]


class TestReorderWaitlist:
    def test_move_up_shifts_intermediate_entries_down(self) -> None:
        entries = _make_entries(10, 20, 30, 40, 50)
        result = reorder_waitlist(entries=entries, application_id=40, target_position=2)
        assert result.application_id == 40
        assert result.old_position == 4
        assert result.new_position == 2
        assert result.is_noop is False
        assert result.entries == _make_entries(10, 40, 20, 30, 50)
        assert result.diff.changes == (
            WaitlistPositionChange(application_id=40, old_position=4, new_position=2),
            WaitlistPositionChange(application_id=20, old_position=2, new_position=3),
            WaitlistPositionChange(application_id=30, old_position=3, new_position=4),
        )
        assert result.diff.affected_count == 3
        assert result.diff.should_update_threads is True
        assert result.diff.exceeds_live_update_threshold is False
        assert result.diff.live_thread_updates == result.diff.changes

    def test_move_down_shifts_intermediate_entries_up(self) -> None:
        entries = _make_entries(10, 20, 30, 40, 50)
        result = reorder_waitlist(entries=entries, application_id=20, target_position=4)
        assert result.entries == _make_entries(10, 30, 40, 20, 50)
        assert result.diff.changes == (
            WaitlistPositionChange(application_id=30, old_position=3, new_position=2),
            WaitlistPositionChange(application_id=40, old_position=4, new_position=3),
            WaitlistPositionChange(application_id=20, old_position=2, new_position=4),
        )

    def test_move_to_front_back_and_adjacent_swaps(self) -> None:
        entries = _make_entries(1, 2, 3, 4, 5)
        front = reorder_waitlist(entries=entries, application_id=5, target_position=1)
        assert front.entries == _make_entries(5, 1, 2, 3, 4)

        back = reorder_waitlist(entries=entries, application_id=1, target_position=5)
        assert back.entries == _make_entries(2, 3, 4, 5, 1)

        swap_down = reorder_waitlist(entries=entries, application_id=2, target_position=3)
        assert swap_down.entries == _make_entries(1, 3, 2, 4, 5)

        swap_up = reorder_waitlist(entries=entries, application_id=3, target_position=2)
        assert swap_up.entries == _make_entries(1, 3, 2, 4, 5)

    def test_noop_moves_return_empty_diff(self) -> None:
        entries = _make_entries(10, 20, 30)
        result = reorder_waitlist(entries=entries, application_id=20, target_position=2)
        assert result.is_noop is True
        assert result.entries == entries
        assert result.diff.changes == ()
        assert result.diff.affected_count == 0
        assert result.diff.should_update_threads is False
        assert result.diff.live_thread_updates == ()

        single = _make_entries(99)
        single_result = reorder_waitlist(entries=single, application_id=99, target_position=1)
        assert single_result.is_noop is True
        assert single_result.diff.changes == ()

    def test_sorts_unsorted_input_entries(self) -> None:
        entries = (
            WaitlistSlot(application_id=30, position=3),
            WaitlistSlot(application_id=10, position=1),
            WaitlistSlot(application_id=20, position=2),
        )
        result = reorder_waitlist(entries=entries, application_id=30, target_position=1)
        assert result.entries == _make_entries(30, 10, 20)

    def test_live_thread_update_threshold_boundaries(self) -> None:
        entries = _make_entries(*range(1, GUILD_APPLICATIONS_MAX_WAITLIST_SIZE + 1))

        at_threshold = reorder_waitlist(entries=entries, application_id=1, target_position=25)
        assert at_threshold.diff.affected_count == MAX_LIVE_THREAD_POSITION_UPDATES
        assert at_threshold.diff.should_update_threads is True
        assert at_threshold.diff.exceeds_live_update_threshold is False
        assert len(at_threshold.diff.live_thread_updates) == MAX_LIVE_THREAD_POSITION_UPDATES

        over_threshold = reorder_waitlist(entries=entries, application_id=1, target_position=26)
        assert over_threshold.diff.affected_count == MAX_LIVE_THREAD_POSITION_UPDATES + 1
        assert over_threshold.diff.should_update_threads is False
        assert over_threshold.diff.exceeds_live_update_threshold is True
        assert over_threshold.diff.live_thread_updates == ()

        full_shift = reorder_waitlist(entries=entries, application_id=100, target_position=1)
        assert full_shift.diff.affected_count == GUILD_APPLICATIONS_MAX_WAITLIST_SIZE
        assert full_shift.diff.exceeds_live_update_threshold is True
        assert full_shift.diff.live_thread_updates == ()

    def test_checks_membership_before_range_and_rejects_bad_targets(self) -> None:
        with pytest.raises(WaitlistError) as empty_exc:
            reorder_waitlist(entries=(), application_id=1, target_position=999)
        assert empty_exc.value.code is WaitlistErrorCode.APPLICATION_NOT_WAITLISTED
        assert empty_exc.value.context.waitlist_size == 0

        entries = _make_entries(10, 20, 30)
        with pytest.raises(WaitlistError) as missing_exc:
            reorder_waitlist(entries=entries, application_id=99, target_position=999)
        assert missing_exc.value.code is WaitlistErrorCode.APPLICATION_NOT_WAITLISTED
        assert missing_exc.value.context.application_id == 99
        assert missing_exc.value.context.waitlist_size == 3

        for bad_target in (0, -1, 4):
            with pytest.raises(WaitlistError) as range_exc:
                reorder_waitlist(entries=entries, application_id=10, target_position=bad_target)
            assert range_exc.value.code is WaitlistErrorCode.POSITION_OUT_OF_RANGE
            assert range_exc.value.context.target_position == bad_target
            assert range_exc.value.context.min_position == 1
            assert range_exc.value.context.max_position == 3
            assert range_exc.value.context.waitlist_size == 3

        for invalid_type in (True, False, "2"):
            with pytest.raises(ValueError, match="target_position"):
                reorder_waitlist(
                    entries=entries,
                    application_id=10,
                    target_position=invalid_type,  # type: ignore[arg-type]
                )


class TestRemoveAndCompactWaitlist:
    def test_remove_head_middle_tail_and_sole_entry(self) -> None:
        entries = _make_entries(10, 20, 30, 40, 50)

        head = remove_from_waitlist(entries=entries, application_id=10)
        assert head.removed_entry == WaitlistSlot(application_id=10, position=1)
        assert head.entries == _make_entries(20, 30, 40, 50)
        assert head.diff.affected_count == 4
        assert head.diff.removed == (WaitlistSlot(application_id=10, position=1),)

        middle = remove_from_waitlist(entries=entries, application_id=30)
        assert middle.entries == _make_entries(10, 20, 40, 50)
        assert middle.diff.changes == (
            WaitlistPositionChange(application_id=40, old_position=4, new_position=3),
            WaitlistPositionChange(application_id=50, old_position=5, new_position=4),
        )

        tail = remove_from_waitlist(entries=entries, application_id=50)
        assert tail.entries == _make_entries(10, 20, 30, 40)
        assert tail.diff.changes == ()
        assert tail.diff.should_update_threads is False

        sole = remove_from_waitlist(entries=_make_entries(7), application_id=7)
        assert sole.entries == ()
        assert sole.diff.new_total == 0
        assert sole.diff.previous_total == 1
        assert sole.diff.changes == ()

    def test_remove_threshold_boundaries_on_full_waitlist(self) -> None:
        entries = _make_entries(*range(1, GUILD_APPLICATIONS_MAX_WAITLIST_SIZE + 1))

        at_threshold = remove_from_waitlist(entries=entries, application_id=75)
        assert at_threshold.diff.affected_count == MAX_LIVE_THREAD_POSITION_UPDATES
        assert at_threshold.diff.should_update_threads is True
        assert at_threshold.diff.exceeds_live_update_threshold is False

        over_threshold = remove_from_waitlist(entries=entries, application_id=74)
        assert over_threshold.diff.affected_count == MAX_LIVE_THREAD_POSITION_UPDATES + 1
        assert over_threshold.diff.should_update_threads is False
        assert over_threshold.diff.exceeds_live_update_threshold is True
        assert over_threshold.diff.live_thread_updates == ()

        head = remove_from_waitlist(entries=entries, application_id=1)
        assert head.diff.affected_count == GUILD_APPLICATIONS_MAX_WAITLIST_SIZE - 1
        assert head.diff.exceeds_live_update_threshold is True

    def test_remove_missing_application_raises(self) -> None:
        with pytest.raises(WaitlistError) as empty_exc:
            remove_from_waitlist(entries=(), application_id=1)
        assert empty_exc.value.code is WaitlistErrorCode.APPLICATION_NOT_WAITLISTED

        with pytest.raises(WaitlistError) as missing_exc:
            remove_from_waitlist(entries=_make_entries(1, 2), application_id=3)
        assert missing_exc.value.code is WaitlistErrorCode.APPLICATION_NOT_WAITLISTED
        assert missing_exc.value.context.waitlist_size == 2

    def test_compact_waitlist_handles_empty_compact_gapped_and_unsorted(self) -> None:
        empty = compact_waitlist(entries=())
        assert empty.entries == ()
        assert empty.diff.changes == ()

        already_compact = compact_waitlist(entries=_make_entries(10, 20, 30))
        assert already_compact.entries == _make_entries(10, 20, 30)
        assert already_compact.diff.changes == ()

        gapped_unsorted = (
            WaitlistSlot(application_id=30, position=9),
            WaitlistSlot(application_id=10, position=2),
            WaitlistSlot(application_id=20, position=5),
        )
        compacted = compact_waitlist(entries=gapped_unsorted)
        assert compacted.entries == _make_entries(10, 20, 30)
        assert compacted.diff.changes == (
            WaitlistPositionChange(application_id=10, old_position=2, new_position=1),
            WaitlistPositionChange(application_id=20, old_position=5, new_position=2),
            WaitlistPositionChange(application_id=30, old_position=9, new_position=3),
        )

    def test_compact_waitlist_threshold_and_capacity_guard(self) -> None:
        gapped_25 = tuple(WaitlistSlot(application_id=idx, position=idx + 1) for idx in range(1, 26))
        compacted_25 = compact_waitlist(entries=gapped_25)
        assert compacted_25.diff.affected_count == 25
        assert compacted_25.diff.should_update_threads is True

        gapped_26 = tuple(WaitlistSlot(application_id=idx, position=idx + 1) for idx in range(1, 27))
        compacted_26 = compact_waitlist(entries=gapped_26)
        assert compacted_26.diff.affected_count == 26
        assert compacted_26.diff.exceeds_live_update_threshold is True
        assert compacted_26.diff.live_thread_updates == ()

        too_many = _make_entries(*range(1, GUILD_APPLICATIONS_MAX_WAITLIST_SIZE + 2))
        with pytest.raises(ValueError, match="exceeds max_size"):
            compact_waitlist(entries=too_many)


class TestCalculateDiffAndDefensiveGuards:
    def test_calculate_waitlist_diff_reports_added_removed_and_changes(self) -> None:
        before = _make_entries(10, 20, 30)
        after = (
            WaitlistSlot(application_id=30, position=1),
            WaitlistSlot(application_id=10, position=2),
            WaitlistSlot(application_id=40, position=3),
        )
        diff = calculate_waitlist_diff(before=before, after=after, live_update_threshold=0)
        assert diff.added == (WaitlistSlot(application_id=40, position=3),)
        assert diff.removed == (WaitlistSlot(application_id=20, position=2),)
        assert diff.changes == (
            WaitlistPositionChange(application_id=30, old_position=3, new_position=1),
            WaitlistPositionChange(application_id=10, old_position=1, new_position=2),
        )
        assert diff.previous_total == 3
        assert diff.new_total == 3
        assert diff.exceeds_live_update_threshold is True
        assert diff.live_thread_updates == ()

        unchanged = calculate_waitlist_diff(before=before, after=before)
        assert unchanged.added == ()
        assert unchanged.removed == ()
        assert unchanged.changes == ()
        assert unchanged.should_update_threads is False

    def test_dtos_reject_invalid_runtime_values(self) -> None:
        for bad_id in (0, -1, True, False):
            with pytest.raises(ValueError, match="application_id"):
                WaitlistSlot(application_id=bad_id, position=1)
        for bad_pos in (0, -1, True, False):
            with pytest.raises(ValueError, match="position"):
                WaitlistSlot(application_id=1, position=bad_pos)

        with pytest.raises(ValueError, match="must differ"):
            WaitlistPositionChange(application_id=1, old_position=2, new_position=2)
        with pytest.raises(ValueError, match="old_position"):
            WaitlistPositionChange(application_id=1, old_position=False, new_position=2)

        with pytest.raises(ValueError, match="previous_total"):
            WaitlistDiff(changes=(), added=(), removed=(), previous_total=-1, new_total=0)
        with pytest.raises(ValueError, match="live_update_threshold"):
            WaitlistDiff(
                changes=(),
                added=(),
                removed=(),
                previous_total=0,
                new_total=0,
                live_update_threshold=True,
            )

    def test_snapshot_validation_rejects_duplicates_and_gaps(self) -> None:
        dup_app = (
            WaitlistSlot(application_id=1, position=1),
            WaitlistSlot(application_id=1, position=2),
        )
        with pytest.raises(ValueError, match="duplicate application_id"):
            calculate_waitlist_diff(before=dup_app, after=())

        dup_pos = (
            WaitlistSlot(application_id=1, position=1),
            WaitlistSlot(application_id=2, position=1),
        )
        with pytest.raises(ValueError, match="duplicate position"):
            calculate_waitlist_diff(before=dup_pos, after=())

        gapped = (
            WaitlistSlot(application_id=1, position=1),
            WaitlistSlot(application_id=2, position=3),
        )
        with pytest.raises(ValueError, match="contiguous"):
            append_to_waitlist(entries=gapped, application_id=3)
        with pytest.raises(ValueError, match="contiguous"):
            reorder_waitlist(entries=gapped, application_id=1, target_position=2)
        with pytest.raises(ValueError, match="contiguous"):
            remove_from_waitlist(entries=gapped, application_id=1)

    def test_select_live_thread_updates_filters_before_threshold(self) -> None:
        # Total shift of 40 exceeds the 25-row threshold, yet only 25 rows are eligible (WAITLIST_PENDING).
        entries = _make_entries(*range(1, 51))
        result = reorder_waitlist(entries=entries, application_id=1, target_position=40)
        assert result.diff.affected_count == 40
        assert result.diff.exceeds_live_update_threshold is True
        assert result.diff.live_thread_updates == ()

        eligible_25 = [change.application_id for change in result.diff.changes[:25]]
        selected_25 = result.diff.select_live_thread_updates(eligible_application_ids=eligible_25)
        assert selected_25 == result.diff.changes[:25]

        # Crossing 26 eligible rows suppresses live thread updates.
        eligible_26 = [change.application_id for change in result.diff.changes[:26]]
        assert result.diff.select_live_thread_updates(eligible_application_ids=eligible_26) == ()

        # Empty eligible set and IDs absent from diff both return ().
        assert result.diff.select_live_thread_updates(eligible_application_ids=()) == ()
        assert result.diff.select_live_thread_updates(eligible_application_ids={999}) == ()

        # Zero threshold suppresses even 1 eligible change.
        zero_diff = calculate_waitlist_diff(
            before=_make_entries(1, 2),
            after=_make_entries(2, 1),
            live_update_threshold=0,
        )
        assert zero_diff.select_live_thread_updates(eligible_application_ids={1}) == ()

        # Invalid IDs fail fast even when no changes exist.
        empty_diff = calculate_waitlist_diff(before=(), after=())
        for bad_id in (0, -1, True, "1"):
            with pytest.raises(ValueError, match="eligible_application_ids"):
                empty_diff.select_live_thread_updates(eligible_application_ids=(bad_id,))  # type: ignore[arg-type]


class TestSelectPendingWaitlistThreadUpdates:
    def test_filters_pending_in_order_before_threshold(self) -> None:
        offered_at = datetime(2026, 12, 31, 12, 0, 0, tzinfo=UTC)
        # 26 total shifts (13 waitlisted + 13 pending) -> filtered count is 13 <= 25 so all 13 return in order.
        shifts = tuple(
            WaitlistPositionShift(
                application_id=i,
                status=(GuildApplicationStatus.WAITLIST_PENDING if i % 2 == 0 else GuildApplicationStatus.WAITLISTED),
                old_position=i + 1,
                new_position=i,
            )
            for i in range(1, 27)
        )
        selected_shifts = select_pending_waitlist_thread_updates(rows=shifts)
        assert [row.application_id for row in selected_shifts] == list(range(2, 27, 2))

        # Verify WaitlistEntry rows preserve order and filter to WAITLIST_PENDING.
        entries = (
            WaitlistEntry(
                application_id=50,
                server_id=100,
                world="windia",
                normalized_guild_name="windia",
                guild_name_snapshot="Windia",
                applicant_user_id=1,
                status=GuildApplicationStatus.WAITLIST_PENDING,
                waitlist_position=2,
                waitlist_offered_at=offered_at,
            ),
            WaitlistEntry(
                application_id=40,
                server_id=100,
                world="windia",
                normalized_guild_name="windia",
                guild_name_snapshot="Windia",
                applicant_user_id=2,
                status=GuildApplicationStatus.WAITLISTED,
                waitlist_position=1,
                waitlist_offered_at=offered_at,
            ),
            WaitlistEntry(
                application_id=60,
                server_id=100,
                world="windia",
                normalized_guild_name="windia",
                guild_name_snapshot="Windia",
                applicant_user_id=3,
                status=GuildApplicationStatus.WAITLIST_PENDING,
                waitlist_position=3,
                waitlist_offered_at=offered_at,
            ),
        )
        selected_entries = select_pending_waitlist_thread_updates(rows=entries)
        assert [row.application_id for row in selected_entries] == [50, 60]

        # Verify WaitlistPositionRow rows preserve order and filter to WAITLIST_PENDING.
        pos_rows = (
            WaitlistPositionRow(application_id=9, status=GuildApplicationStatus.WAITLIST_PENDING, waitlist_position=3),
            WaitlistPositionRow(application_id=7, status=GuildApplicationStatus.WAITLISTED, waitlist_position=1),
            WaitlistPositionRow(application_id=8, status=GuildApplicationStatus.WAITLIST_PENDING, waitlist_position=2),
        )
        selected_pos_rows = select_pending_waitlist_thread_updates(rows=pos_rows)
        assert [row.application_id for row in selected_pos_rows] == [9, 8]

    def test_threshold_boundaries_and_empty_results(self) -> None:
        rows_25 = tuple(
            WaitlistPositionRow(
                application_id=i,
                status=GuildApplicationStatus.WAITLIST_PENDING,
                waitlist_position=i,
            )
            for i in range(1, 26)
        )
        rows_26 = (
            *rows_25,
            WaitlistPositionRow(
                application_id=26,
                status=GuildApplicationStatus.WAITLIST_PENDING,
                waitlist_position=26,
            ),
        )
        assert len(select_pending_waitlist_thread_updates(rows=rows_25)) == 25
        assert select_pending_waitlist_thread_updates(rows=rows_26) == ()
        assert select_pending_waitlist_thread_updates(rows=rows_25, live_update_threshold=0) == ()
        assert select_pending_waitlist_thread_updates(rows=()) == ()

        only_waitlisted = (
            WaitlistPositionRow(application_id=1, status=GuildApplicationStatus.WAITLISTED, waitlist_position=1),
        )
        assert select_pending_waitlist_thread_updates(rows=only_waitlisted) == ()

    def test_rejects_invalid_thresholds_containers_elements_and_duplicates(self) -> None:
        for bad_threshold in (-1, True, False, "25"):
            with pytest.raises(ValueError, match="live_update_threshold"):
                select_pending_waitlist_thread_updates(
                    rows=(),
                    live_update_threshold=bad_threshold,  # type: ignore[arg-type]
                )

        for bad_rows in ("abc", b"abc", bytearray(b"abc"), memoryview(b"abc"), None, set(), (r for r in ())):
            with pytest.raises(ValueError, match="rows must be a sequence"):
                select_pending_waitlist_thread_updates(rows=bad_rows)  # type: ignore[arg-type]

        with pytest.raises(ValueError, match="rows entries must be"):
            select_pending_waitlist_thread_updates(
                rows=(WaitlistSlot(application_id=1, position=1),),  # type: ignore[arg-type]
            )

        duplicate_rows = (
            WaitlistPositionRow(application_id=5, status=GuildApplicationStatus.WAITLIST_PENDING, waitlist_position=1),
            WaitlistPositionRow(application_id=5, status=GuildApplicationStatus.WAITLISTED, waitlist_position=2),
        )
        with pytest.raises(ValueError, match="duplicate application_id 5"):
            select_pending_waitlist_thread_updates(rows=duplicate_rows)

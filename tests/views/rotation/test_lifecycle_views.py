from datetime import UTC, datetime
from uuid import uuid4

import discord
import pytest

import views.rotation.formatting.lifecycle as lifecycle_formatting
from data.rotation.constants import RotationStatus
from services.rotation.types import (
    InitialSlotAssignment,
    RotationPrerequisiteFailure,
    SkippedSeedWarning,
    StartRotationOutcome,
    StopRotationOutcome,
)
from tests.factories import make_rotation
from views.common import MAX_DISCORD_ALLOWED_USER_MENTIONS
from views.rotation.formatting.common import MAX_LAYOUT_VIEW_TEXT_CHARS
from views.rotation.lifecycle_views import (
    RotationStartedView,
    RotationStoppedView,
    build_rotation_started_view,
    build_rotation_stopped_view,
)


def _collect_text(item: object) -> str:
    if isinstance(item, discord.ui.TextDisplay):
        return item.content
    parts = [_collect_text(child) for child in getattr(item, "children", ())]
    return "\n".join(part for part in parts if part)


def _assert_no_em_dash(text: str) -> None:
    assert "—" not in text


def test_build_rotation_started_view_inline_mentions_and_warnings() -> None:
    started_at = datetime(2026, 12, 16, 14, 12, tzinfo=UTC)
    horizon_end = datetime(2026, 12, 17, 14, 30, tzinfo=UTC)
    rot = make_rotation(name="Henesys Map", alias="hene", status=RotationStatus.RUNNING)
    t1_id = uuid4()
    t2_id = uuid4()

    outcome = StartRotationOutcome(
        rotation=rot,
        started_at=started_at,
        horizon_end_utc=horizon_end,
        initial_assignments=(
            InitialSlotAssignment(
                team_id=t1_id,
                team_name="ch19",
                team_sort_order=1,
                slot_id=uuid4(),
                slot_name="Main",
                slot_sort_order=1,
                user_id=101,
                start_utc=started_at,
                end_utc=datetime(2026, 12, 16, 18, 0, tzinfo=UTC),
                is_imminent=False,
                was_seeded=True,
            ),
            InitialSlotAssignment(
                team_id=t1_id,
                team_name="ch19",
                team_sort_order=1,
                slot_id=uuid4(),
                slot_name="Support",
                slot_sort_order=2,
                user_id=202,
                start_utc=datetime(2026, 12, 16, 14, 20, tzinfo=UTC),
                end_utc=datetime(2026, 12, 16, 16, 0, tzinfo=UTC),
                is_imminent=True,
                was_seeded=False,
            ),
            InitialSlotAssignment(
                team_id=t2_id,
                team_name="ch20",
                team_sort_order=2,
                slot_id=uuid4(),
                slot_name="Flex",
                slot_sort_order=1,
            ),
        ),
        mention_user_ids=(101, 202),
        skipped_seeds=(
            SkippedSeedWarning(team_name="ch19", slot_name="A", user_id=901, reason="not_member"),
            SkippedSeedWarning(team_name="ch19", slot_name="B", user_id=902, reason="departed"),
            SkippedSeedWarning(team_name="ch19", slot_name="C", user_id=903, reason="restricted"),
            SkippedSeedWarning(
                team_name="ch20",
                slot_name="D",
                user_id=904,
                reason="prerequisites_not_met",
                missing_prerequisites=(RotationPrerequisiteFailure.MISSING_TIMEZONE,),
            ),
            SkippedSeedWarning(team_name="ch20", slot_name="E", user_id=905, reason="already_booked"),
        ),
    )

    view, allowed_mentions = build_rotation_started_view(outcome=outcome, embed_color=0x112233)
    try:
        assert isinstance(view, RotationStartedView)
        assert view.timeout is None
        assert view.container.accent_color == 0x112233
        assert view.content_length() < MAX_LAYOUT_VIEW_TEXT_CHARS

        rendered = _collect_text(view.container)
        _assert_no_em_dash(rendered)
        assert "## Rotation Started - [hene] Henesys Map `Running`" in rendered
        assert "**Main** - <@101>" in rendered
        assert "(assigned)" in rendered
        assert "**Support** - <@202>" in rendered
        assert "**Flex** - OPEN" in rendered
        assert "### Skipped Assignments" in rendered
        assert "<@901> skipped (not on the roster)" in rendered
        assert "<@902> skipped (left server)" in rendered
        assert "<@903> skipped (restricted)" in rendered
        assert "<@904> skipped (missing prerequisites: missing timezone)" in rendered
        assert "<@905> skipped (already booked on another shift)" in rendered

        assert allowed_mentions.roles is False
        assert allowed_mentions.everyone is False
        assert allowed_mentions.replied_user is False
        assert isinstance(allowed_mentions.users, list)
        assert [obj.id for obj in allowed_mentions.users] == [101, 202]
    finally:
        view.stop()


def test_build_rotation_started_view_all_open_uses_allowed_mentions_none() -> None:
    started_at = datetime(2026, 12, 16, 14, 0, tzinfo=UTC)
    horizon_end = datetime(2026, 12, 17, 14, 0, tzinfo=UTC)
    rot = make_rotation(name="Henesys Map", alias="hene", status=RotationStatus.RUNNING)

    outcome = StartRotationOutcome(
        rotation=rot,
        started_at=started_at,
        horizon_end_utc=horizon_end,
        initial_assignments=(
            InitialSlotAssignment(
                team_id=uuid4(),
                team_name="ch19",
                team_sort_order=1,
                slot_id=uuid4(),
                slot_name="Top",
                slot_sort_order=1,
            ),
        ),
        mention_user_ids=(),
    )

    view, allowed_mentions = build_rotation_started_view(outcome=outcome)
    try:
        assert allowed_mentions.users is False
        assert allowed_mentions.roles is False
        assert allowed_mentions.everyone is False
        assert allowed_mentions.replied_user is False
        assert "### Skipped Seeds" not in _collect_text(view.container)
    finally:
        view.stop()


def test_build_rotation_started_view_adversarial_capacity_and_mention_limits() -> None:
    started_at = datetime(2026, 12, 16, 14, 12, tzinfo=UTC)
    horizon_end = datetime(2026, 12, 17, 14, 30, tzinfo=UTC)
    rot = make_rotation(name="*" * 50, alias="_" * 8, status=RotationStatus.RUNNING)

    # 1. 25 teams x 25 slots (625 slots), 625 unique 18-digit snowflakes, and 100 skipped seeds.
    assignments_625: list[InitialSlotAssignment] = []
    holder_ids_625: list[int] = []
    for team_idx in range(25):
        team_id = uuid4()
        for slot_idx in range(25):
            uid = 100_000_000_000_000_000 + (team_idx * 25 + slot_idx)
            holder_ids_625.append(uid)
            assignments_625.append(
                InitialSlotAssignment(
                    team_id=team_id,
                    team_name="*" * 50,
                    team_sort_order=team_idx + 1,
                    slot_id=uuid4(),
                    slot_name="[" * 30,
                    slot_sort_order=slot_idx + 1,
                    user_id=uid,
                    start_utc=started_at,
                    end_utc=horizon_end,
                    is_imminent=(slot_idx == 0),
                )
            )

    skipped_100 = tuple(
        SkippedSeedWarning(
            team_name="*" * 50,
            slot_name="[" * 30,
            user_id=200_000_000_000_000_000 + idx,
            reason="prerequisites_not_met",
            missing_prerequisites=(
                RotationPrerequisiteFailure.MISSING_TIMEZONE,
                RotationPrerequisiteFailure.MISSING_CHARACTER,
                RotationPrerequisiteFailure.AVAILABILITY_PAUSED,
                RotationPrerequisiteFailure.MISSING_AVAILABILITY,
            ),
        )
        for idx in range(100)
    )

    outcome_625 = StartRotationOutcome(
        rotation=rot,
        started_at=started_at,
        horizon_end_utc=horizon_end,
        initial_assignments=tuple(assignments_625),
        mention_user_ids=tuple(holder_ids_625),
        skipped_seeds=skipped_100,
    )
    view_625, mentions_625 = build_rotation_started_view(outcome=outcome_625)
    try:
        assert view_625.content_length() < MAX_LAYOUT_VIEW_TEXT_CHARS
        rendered_625 = _collect_text(view_625.container)
        _assert_no_em_dash(rendered_625)
        assert "more)" in rendered_625
        assert "more skipped assignment" in rendered_625
        assert mentions_625.roles is False
        assert mentions_625.everyone is False
        assert mentions_625.replied_user is False
        if isinstance(mentions_625.users, list):
            assert len(mentions_625.users) <= MAX_DISCORD_ALLOWED_USER_MENTIONS
            for obj in mentions_625.users:
                assert f"<@{obj.id}>" in rendered_625
    finally:
        view_625.stop()

    # 2. Max inline mode (25 teams x 1 slot) with markdown-heavy names, imminent timestamps, and 25 skipped seeds.
    assignments_25: list[InitialSlotAssignment] = []
    holder_ids_25: list[int] = []
    for idx in range(25):
        uid = 300_000_000_000_000_000 + idx
        holder_ids_25.append(uid)
        assignments_25.append(
            InitialSlotAssignment(
                team_id=uuid4(),
                team_name="*" * 50,
                team_sort_order=idx + 1,
                slot_id=uuid4(),
                slot_name="[" * 30,
                slot_sort_order=1,
                user_id=uid,
                start_utc=datetime(2026, 12, 16, 14, 20, tzinfo=UTC),
                end_utc=horizon_end,
                is_imminent=True,
            )
        )

    outcome_25 = StartRotationOutcome(
        rotation=rot,
        started_at=started_at,
        horizon_end_utc=horizon_end,
        initial_assignments=tuple(assignments_25),
        mention_user_ids=tuple(holder_ids_25),
        skipped_seeds=skipped_100[:25],
    )
    view_25, mentions_25 = build_rotation_started_view(outcome=outcome_25)
    try:
        assert view_25.content_length() < MAX_LAYOUT_VIEW_TEXT_CHARS
        rendered_25 = _collect_text(view_25.container)
        _assert_no_em_dash(rendered_25)
        assert isinstance(mentions_25.users, list)
        assert [obj.id for obj in mentions_25.users] == holder_ids_25
        for uid in holder_ids_25:
            assert f"<@{uid}>" in rendered_25
    finally:
        view_25.stop()

    # 3. Compact mode with 150 short-ID holders enforces Discord's 100-user AllowedMentions cap.
    team_ids_25 = [uuid4() for _ in range(25)]
    assignments_150 = tuple(
        InitialSlotAssignment(
            team_id=team_ids_25[idx // 6],
            team_name=f"T{idx // 6}",
            team_sort_order=idx // 6,
            slot_id=uuid4(),
            slot_name=f"S{idx}",
            slot_sort_order=idx,
            user_id=idx + 1,
            start_utc=started_at,
            end_utc=horizon_end,
        )
        for idx in range(150)
    )
    outcome_150 = StartRotationOutcome(
        rotation=make_rotation(name="Short", alias="short", status=RotationStatus.RUNNING),
        started_at=started_at,
        horizon_end_utc=horizon_end,
        initial_assignments=assignments_150,
        mention_user_ids=tuple(range(1, 151)),
    )
    view_150, mentions_150 = build_rotation_started_view(outcome=outcome_150)
    try:
        assert view_150.content_length() < MAX_LAYOUT_VIEW_TEXT_CHARS
        rendered_150 = _collect_text(view_150.container)
        assert "(+50 more)" in rendered_150
        assert isinstance(mentions_150.users, list)
        assert len(mentions_150.users) == MAX_DISCORD_ALLOWED_USER_MENTIONS
    finally:
        view_150.stop()


def test_build_rotation_stopped_view() -> None:
    stopped_at = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
    rot = make_rotation(name="Henesys Map", alias="hene", status=RotationStatus.STOPPED)
    outcome = StopRotationOutcome(
        rotation=rot,
        stopped_at=stopped_at,
        truncated_shift_count=2,
        deleted_future_shift_count=5,
        cancelled_fill_request_count=1,
        deleted_opt_out_count=3,
    )

    view = build_rotation_stopped_view(outcome=outcome, embed_color=0x334455)
    try:
        assert isinstance(view, RotationStoppedView)
        assert view.timeout is None
        assert view.container.accent_color == 0x334455
        assert view.content_length() < MAX_LAYOUT_VIEW_TEXT_CHARS
        rendered = _collect_text(view.container)
        _assert_no_em_dash(rendered)
        assert "## Rotation Stopped - [hene] Henesys Map `Stopped`" in rendered
        assert "Ended **2** active shifts and cleared **5** upcoming shifts." in rendered
        assert "Cancelled **1** active fill request." in rendered
        assert "Cleared **3** scheduled opt-outs." in rendered
    finally:
        view.stop()


def test_build_rotation_started_view_step3_safety_clamp(monkeypatch: pytest.MonkeyPatch) -> None:
    started_at = datetime(2026, 12, 16, 14, 12, tzinfo=UTC)
    horizon_end = datetime(2026, 12, 17, 14, 30, tzinfo=UTC)
    rot = make_rotation(name="Henesys Map", alias="hene", status=RotationStatus.RUNNING)

    assignments = tuple(
        InitialSlotAssignment(
            team_id=uuid4(),
            team_name=f"Team{idx}",
            team_sort_order=idx,
            slot_id=uuid4(),
            slot_name=f"Slot{idx}",
            slot_sort_order=1,
            user_id=400_000_000_000_000_000 + idx,
            start_utc=started_at,
            end_utc=horizon_end,
        )
        for idx in range(1, 7)
    )
    skipped = tuple(
        SkippedSeedWarning(
            team_name=f"Team{idx}",
            slot_name=f"Slot{idx}",
            user_id=500_000_000_000_000_000 + idx,
            reason="already_booked",
        )
        for idx in range(1, 5)
    )
    outcome = StartRotationOutcome(
        rotation=rot,
        started_at=started_at,
        horizon_end_utc=horizon_end,
        initial_assignments=assignments,
        mention_user_ids=tuple(item.user_id for item in assignments if item.user_id is not None),
        skipped_seeds=skipped,
    )

    # 1. Force Step 3 safety clamp where both assignments and warnings survive under a tight limit.
    tight_limit = 450
    monkeypatch.setattr(lifecycle_formatting, "MAX_LAYOUT_VIEW_TEXT_CHARS", tight_limit)
    view_tight, mentions_tight = build_rotation_started_view(outcome=outcome)
    try:
        assert view_tight.content_length() < tight_limit
        rendered_tight = _collect_text(view_tight.container)
        _assert_no_em_dash(rendered_tight)
        assert mentions_tight.roles is False
        assert mentions_tight.everyone is False
        assert mentions_tight.replied_user is False
        assignments_display = view_tight.container.children[2]
        assert isinstance(assignments_display, discord.ui.TextDisplay)
        if isinstance(mentions_tight.users, list):
            for obj in mentions_tight.users:
                assert f"<@{obj.id}>" in assignments_display.content
                assert obj.id < 500_000_000_000_000_000
    finally:
        view_tight.stop()

    # 2. Force ultra-tight limit where warnings are omitted cleanly without a dangling Separator.
    ultra_tight_limit = 180
    monkeypatch.setattr(lifecycle_formatting, "MAX_LAYOUT_VIEW_TEXT_CHARS", ultra_tight_limit)
    view_ultra, mentions_ultra = build_rotation_started_view(outcome=outcome)
    try:
        assert view_ultra.content_length() < ultra_tight_limit
        assert len(view_ultra.container.children) == 3
        for child in view_ultra.container.children:
            if isinstance(child, discord.ui.TextDisplay):
                assert child.content
        assert mentions_ultra.roles is False
        assert mentions_ultra.everyone is False
        assert mentions_ultra.replied_user is False
    finally:
        view_ultra.stop()

"""Unit tests for runtime-checkable protocols in `data.rotation_v2.protocols`."""

from data.rotation_v2.protocols import (
    RotationChannelCacheProtocol,
    RotationCheckinRepository,
    RotationFillRequestRepository,
    RotationPlaytimeRepository,
    RotationRepository,
    RotationRosterRepository,
    RotationScheduleRepository,
    RotationSchedulerWakeRepository,
    RotationStructureRepository,
    RotationUnitOfWork,
)


def test_protocols_are_runtime_checkable_with_minimal_fakes():
    class FakeRotationRepo:
        async def get(self, payload):
            return None

        async def lock_for_update(self, *, server_id, rotation_id):
            return None

        async def get_summary(self, *, server_id, rotation_id, member_user_id=None, as_of_utc=None):
            return None

        async def list_page(self, payload):
            raise NotImplementedError

        async def list_running(self, *, server_id=None):
            return ()

        async def list_channel_bindings(self, *, server_id=None):
            return ()

        async def create(self, payload):
            raise NotImplementedError

        async def update(self, payload):
            raise NotImplementedError

        async def delete(self, *, server_id, rotation_id):
            raise NotImplementedError

        async def set_status(self, payload):
            raise NotImplementedError

        async def set_horizon_end_utc(self, payload):
            raise NotImplementedError

        async def set_sticky_message_id(self, *, server_id, rotation_id, sticky_message_id, curr_time):
            raise NotImplementedError

    class FakeCache:
        def lookup_binding(self, *, server_id, channel_id):
            return False, None

        def put_binding(self, binding):
            return True

        def put_server_bindings(self, *, server_id, bindings):
            return True

        def set_status(self, *, server_id, rotation_id, status):
            return True

        def delete_binding(self, *, server_id, rotation_id=None, channel_id=None):
            return True

        def invalidate_server(self, *, server_id):
            return True

    class FakeScheduleRepo:
        async def get_blocks(self, payload):
            return ()

        async def get_user_server_blocks(self, *, server_id, user_id, start_utc, end_utc):
            return ()

        async def get_scheduling_snapshot(self, payload):
            raise NotImplementedError

        async def upsert_blocks(self, payload):
            return ()

        async def delete_blocks(self, payload):
            return ()

        async def delete_blocks_from(self, payload):
            return 0

        async def delete_user_blocks_from(self, payload):
            return ()

        async def update_blocks_state(self, payload):
            return ()

        async def list_opt_outs(self, *, rotation_id, start_utc, end_utc, user_id=None):
            return ()

        async def record_opt_outs(self, payload):
            return 0

        async def delete_opt_outs(self, payload):
            return 0

    class FakeFillRepo:
        async def get(self, *, fill_request_id):
            return None

        async def list_active_for_rotation(self, *, rotation_id):
            return ()

        async def list_due_pings(self, *, as_of_utc):
            return ()

        async def list_due_rollovers(self, *, as_of_utc):
            return ()

        async def list_expired_active(self, *, as_of_utc):
            return ()

        async def create(self, payload):
            raise NotImplementedError

        async def update_progress(self, payload):
            raise NotImplementedError

        async def close(self, payload):
            raise NotImplementedError

        async def cancel_all_for_rotation(self, *, rotation_id, curr_time):
            return ()

    class FakePlaytimeRepo:
        async def get_active_for_slot(self, *, slot_id):
            return None

        async def get_active_for_user(self, *, server_id, user_id):
            return None

        async def list_active_for_rotation(self, *, rotation_id):
            return ()

        async def start_session(self, payload):
            raise NotImplementedError

        async def close_session(self, payload):
            raise NotImplementedError

        async def close_all_for_rotation(self, *, rotation_id, ended_at, end_reason):
            return ()

        async def get_rolling_seconds(self, payload):
            return {}

        async def get_totals(self, *, rotation_id, user_ids=None):
            return ()

    class FakeRosterRepo:
        async def count_leaders(self, *, rotation_id):
            return 0

        async def list_leaders(self, *, rotation_id):
            return ()

        async def add_leaders(self, payload):
            raise NotImplementedError

        async def remove_leaders(self, payload):
            raise NotImplementedError

        async def count_members(self, *, rotation_id):
            return 0

        async def list_members_page(self, payload):
            raise NotImplementedError

        async def list_all_members(self, *, rotation_id):
            return ()

        async def add_members(self, payload):
            raise NotImplementedError

        async def remove_member(self, *, server_id, rotation_id, user_id):
            return False

        async def list_user_memberships(self, *, user_id, curr_time, server_id=None):
            return ()

    class FakeStructureRepo:
        async def count_teams(self, *, rotation_id):
            return 0

        async def count_slots(self, *, rotation_id, team_id=None):
            return 0

        async def list_teams(self, *, server_id, rotation_id):
            return ()

        async def list_slots(self, *, server_id, rotation_id, team_id=None):
            return ()

        async def get_slot(self, *, server_id, rotation_id, slot_id):
            return None

        async def search_teams(self, payload):
            return ()

        async def search_slots(self, payload):
            return ()

        async def create_team(self, payload):
            raise NotImplementedError

        async def rename_team(self, payload):
            raise NotImplementedError

        async def delete_team(self, *, server_id, rotation_id, team_id):
            return 0

        async def create_slot(self, payload):
            raise NotImplementedError

        async def rename_slot(self, payload):
            raise NotImplementedError

        async def delete_slot(self, *, server_id, rotation_id, slot_id):
            raise NotImplementedError

        async def set_slot_priorities(self, payload):
            return ()

        async def set_slot_seed(self, payload):
            raise NotImplementedError

        async def clear_slot_seed(self, *, server_id, rotation_id, slot_id, curr_time):
            return False

        async def clear_all_seeds(self, *, server_id, rotation_id, curr_time):
            return ()

        async def clear_user_seeds(self, *, server_id, rotation_id, user_id, curr_time):
            return ()

    class FakeCheckinRepo:
        async def get(self, *, checkin_id):
            return None

        async def list_due_deadlines(self, *, as_of_utc):
            return ()

        async def list_active_for_rotation(self, *, rotation_id):
            return ()

        async def create(self, payload):
            raise NotImplementedError

        async def set_message_id(self, *, checkin_id, message_id, curr_time):
            raise NotImplementedError

        async def resolve(self, payload):
            raise NotImplementedError

        async def cancel_all_for_rotation(self, *, rotation_id, resolved_at):
            return ()

    class FakeWakeRepo:
        async def get_next_wake(self, *, as_of_utc):
            return None

        async def prune_history(self, payload):
            raise NotImplementedError

    class FakeUnitOfWork:
        @property
        def rotations(self):
            return FakeRotationRepo()

        @property
        def roster(self):
            return FakeRosterRepo()

        @property
        def structure(self):
            return FakeStructureRepo()

        @property
        def schedule(self):
            return FakeScheduleRepo()

        @property
        def checkins(self):
            return FakeCheckinRepo()

        @property
        def fills(self):
            return FakeFillRepo()

        @property
        def playtime(self):
            return FakePlaytimeRepo()

        @property
        def wakes(self):
            return FakeWakeRepo()

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def commit(self):
            return None

        async def rollback(self):
            return None

    assert isinstance(FakeRotationRepo(), RotationRepository)
    assert isinstance(FakeRosterRepo(), RotationRosterRepository)
    assert isinstance(FakeStructureRepo(), RotationStructureRepository)
    assert isinstance(FakeScheduleRepo(), RotationScheduleRepository)
    assert isinstance(FakeCheckinRepo(), RotationCheckinRepository)
    assert isinstance(FakeFillRepo(), RotationFillRequestRepository)
    assert isinstance(FakePlaytimeRepo(), RotationPlaytimeRepository)
    assert isinstance(FakeWakeRepo(), RotationSchedulerWakeRepository)
    assert isinstance(FakeCache(), RotationChannelCacheProtocol)
    assert isinstance(FakeUnitOfWork(), RotationUnitOfWork)
    assert not isinstance(object(), RotationUnitOfWork)

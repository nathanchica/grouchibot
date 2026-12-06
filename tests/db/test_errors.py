import pytest
from pymongo.errors import BulkWriteError, DuplicateKeyError, PyMongoError, ServerSelectionTimeoutError

from db.errors import (
    AccessCheckLookupError,
    DatabaseUnavailableError,
    DuplicateRecordError,
    PartyCapacityError,
    RoleOverlapError,
    TimeoutLookupError,
    is_database_error,
    is_duplicate_key_error,
)


def test_error_hierarchy():
    assert issubclass(DatabaseUnavailableError, RuntimeError)
    assert issubclass(AccessCheckLookupError, DatabaseUnavailableError)
    assert issubclass(TimeoutLookupError, AccessCheckLookupError)
    assert issubclass(TimeoutLookupError, DatabaseUnavailableError)
    assert issubclass(DuplicateRecordError, Exception)
    assert not issubclass(DuplicateRecordError, DatabaseUnavailableError)
    assert issubclass(PartyCapacityError, ValueError)
    assert not issubclass(PartyCapacityError, DatabaseUnavailableError)
    assert issubclass(RoleOverlapError, ValueError)
    assert not issubclass(RoleOverlapError, DatabaseUnavailableError)

    overlap_err = RoleOverlapError(overlapping_role_ids=["111", "222"])
    assert overlap_err.overlapping_role_ids == ("111", "222")
    assert "111, 222" in str(overlap_err)

    empty_overlap_err = RoleOverlapError(overlapping_role_ids=[])
    assert empty_overlap_err.overlapping_role_ids == ()
    assert str(empty_overlap_err) == "admin_role_ids and blocked_role_ids cannot overlap"


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (DatabaseUnavailableError("down"), True),
        (AccessCheckLookupError("access failed"), True),
        (TimeoutLookupError("timed out"), True),
        (PyMongoError("mongo failure"), True),
        (ServerSelectionTimeoutError("unreachable"), True),
        (TimeoutError("timeout"), True),
        (ConnectionError("reset"), True),
        (DuplicateRecordError("dup"), False),
        (PartyCapacityError(max_members=1000, current_count=1000, requested_count=1), False),
        (RoleOverlapError(overlapping_role_ids=["111"]), False),
        (ValueError("bad input"), False),
        (RuntimeError("other"), False),
    ],
)
def test_is_database_error(exc: BaseException, expected: bool):
    assert is_database_error(exc=exc) is expected


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (DuplicateKeyError("E11000 duplicate key error"), True),
        (
            BulkWriteError(
                {
                    "writeErrors": [{"index": 0, "code": 11000, "errmsg": "E11000 duplicate key error"}],
                    "writeConcernErrors": [],
                }
            ),
            True,
        ),
        (
            BulkWriteError(
                {
                    "writeErrors": [{"index": 1, "code": 11001}, {"index": 2, "code": 12582}],
                    "writeConcernErrors": [],
                }
            ),
            True,
        ),
        (
            DuplicateKeyError(
                "E11000 duplicate key error",
                11000,
                {"code": 11000, "errorLabels": ["TransientTransactionError"]},
            ),
            False,
        ),
        (
            BulkWriteError(
                {
                    "writeErrors": [{"index": 0, "code": 11000}],
                    "writeConcernErrors": [],
                    "errorLabels": ["TransientTransactionError"],
                }
            ),
            False,
        ),
        (
            BulkWriteError(
                {
                    "writeErrors": [{"index": 0, "code": 11000}],
                    "writeConcernErrors": [{"code": 64, "errmsg": "wtimeout"}],
                }
            ),
            False,
        ),
        (
            BulkWriteError(
                {
                    "writeErrors": [{"index": 0, "code": 11000}, {"index": 1, "code": 121}],
                    "writeConcernErrors": [],
                }
            ),
            False,
        ),
        (BulkWriteError({"writeErrors": [], "writeConcernErrors": []}), False),
        (BulkWriteError({"writeErrors": "invalid"}), False),
        (BulkWriteError({"writeErrors": ["invalid"]}), False),
        (BulkWriteError({}), False),
        (BulkWriteError(None), False),  # type: ignore[arg-type]
        (PyMongoError("generic"), False),
        (RuntimeError("boom"), False),
    ],
)
def test_is_duplicate_key_error(exc: BaseException, expected: bool):
    assert is_duplicate_key_error(exc=exc) is expected

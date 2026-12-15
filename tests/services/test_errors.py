from dataclasses import dataclass
from enum import StrEnum

import pytest
from sqlalchemy.exc import OperationalError

from data.common.errors import DatabaseUnavailableError as DataDatabaseUnavailableError
from services.errors import (
    EMPTY_ERROR_CONTEXT,
    AdminPermissionError,
    CommonErrorCode,
    DatabaseUnavailableError,
    EmptyErrorContext,
    ServiceError,
    is_database_error,
)
from services.fame.errors import FameError
from services.party.errors import PartyError
from services.profile.errors import ProfileError
from services.server_config.errors import ServerConfigError
from services.timeout.errors import TimeoutServiceError
from services.user_characters.errors import UserCharactersError
from services.user_settings.errors import UserSettingsError


class _SampleCode(StrEnum):
    EXAMPLE = "example"


@dataclass(frozen=True, slots=True)
class _SampleContext:
    alias: str | None = None
    count: int = 0
    user_ids: tuple[str, ...] = ()
    active: bool = False


def test_service_error_requires_code_and_context_and_formats_debug_string() -> None:
    empty_err = ServiceError(code=_SampleCode.EXAMPLE, context=EMPTY_ERROR_CONTEXT)
    assert empty_err.code is _SampleCode.EXAMPLE
    assert empty_err.context == EmptyErrorContext()
    assert str(empty_err) == "example"

    default_ctx_err = ServiceError(code=_SampleCode.EXAMPLE, context=_SampleContext())
    assert str(default_ctx_err) == "example"

    populated_err = ServiceError(
        code=_SampleCode.EXAMPLE,
        context=_SampleContext(alias="zak", count=3, user_ids=("10",), active=True),
    )
    assert str(populated_err) == "example(alias='zak', count=3, user_ids=('10',), active=True)"

    with pytest.raises(TypeError):
        ServiceError("legacy positional message")  # type: ignore[call-arg,misc]

    with pytest.raises(TypeError):
        ServiceError(code=_SampleCode.EXAMPLE, context=EMPTY_ERROR_CONTEXT, message="nope")  # type: ignore[call-arg]


def test_admin_permission_error_uses_common_code_and_empty_context() -> None:
    err = AdminPermissionError()
    assert isinstance(err, ServiceError)
    assert err.code is CommonErrorCode.ADMIN_PERMISSION_REQUIRED
    assert err.context is EMPTY_ERROR_CONTEXT
    assert str(err) == "admin_permission_required"


def test_domain_error_classes_inherit_service_error_and_are_disjoint() -> None:
    domain_classes = (
        PartyError,
        FameError,
        TimeoutServiceError,
        ServerConfigError,
        ProfileError,
        UserCharactersError,
        UserSettingsError,
        AdminPermissionError,
    )
    for cls in domain_classes:
        assert issubclass(cls, ServiceError)

    party_err = PartyError.name_missing()
    for other_cls in (
        FameError,
        TimeoutServiceError,
        ServerConfigError,
        ProfileError,
        UserCharactersError,
        UserSettingsError,
        AdminPermissionError,
    ):
        assert not isinstance(party_err, other_cls)


def test_is_database_error_matches_data_and_sqlalchemy_errors() -> None:
    pg_exc = DataDatabaseUnavailableError("pg down")
    assert isinstance(pg_exc, DatabaseUnavailableError)
    assert is_database_error(exc=pg_exc) is True
    assert is_database_error(exc=OperationalError("SELECT 1", {}, Exception("down"))) is True
    assert is_database_error(exc=ValueError("not a db error")) is False

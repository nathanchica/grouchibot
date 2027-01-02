from dataclasses import dataclass
from enum import StrEnum

import pytest

from domain.errors import (
    EMPTY_ERROR_CONTEXT,
    AdminPermissionError,
    CommonErrorCode,
    DomainError,
    EmptyErrorContext,
)


class _SampleCode(StrEnum):
    EXAMPLE = "example"


@dataclass(frozen=True, slots=True)
class _SampleContext:
    alias: str | None = None
    count: int = 0
    user_ids: tuple[str, ...] = ()
    active: bool = False


def test_domain_error_requires_kw_only_code_and_context() -> None:
    empty_err = DomainError(code=_SampleCode.EXAMPLE, context=EMPTY_ERROR_CONTEXT)
    assert empty_err.code is _SampleCode.EXAMPLE
    assert empty_err.context == EmptyErrorContext()
    assert str(empty_err) == "example"

    with pytest.raises(TypeError):
        DomainError("legacy positional message")  # type: ignore[call-arg,misc]

    with pytest.raises(TypeError):
        DomainError(code=_SampleCode.EXAMPLE, context=EMPTY_ERROR_CONTEXT, message="nope")  # type: ignore[call-arg]


def test_domain_error_formats_debug_string_for_dataclass_and_non_dataclass_contexts() -> None:
    default_ctx_err = DomainError(code=_SampleCode.EXAMPLE, context=_SampleContext())
    assert str(default_ctx_err) == "example"

    none_and_empty_tuple_err = DomainError(
        code=_SampleCode.EXAMPLE,
        context=_SampleContext(alias=None, count=1, user_ids=(), active=False),
    )
    assert str(none_and_empty_tuple_err) == "example(count=1)"

    populated_err = DomainError(
        code=_SampleCode.EXAMPLE,
        context=_SampleContext(alias="zak", count=3, user_ids=("10",), active=True),
    )
    assert str(populated_err) == "example(alias='zak', count=3, user_ids=('10',), active=True)"

    # Non-dataclass contexts and dataclass types (not instances) fall back to the bare code string.
    non_dc_err = DomainError(code=_SampleCode.EXAMPLE, context={"alias": "zak"})
    assert str(non_dc_err) == "example"

    dc_type_err = DomainError(code=_SampleCode.EXAMPLE, context=_SampleContext)
    assert str(dc_type_err) == "example"


def test_admin_permission_error_uses_common_code_and_empty_context() -> None:
    err = AdminPermissionError()
    assert isinstance(err, DomainError)
    assert err.code is CommonErrorCode.ADMIN_PERMISSION_REQUIRED
    assert err.context is EMPTY_ERROR_CONTEXT
    assert str(err) == "admin_permission_required"

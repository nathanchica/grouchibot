from data.common.validators import validate_str_enum
from data.fame.constants import FameCardAction, FameSource, FameTransactionType


def validate_fame_source(value: object) -> FameSource:
    """Validates and normalizes a fame transaction source name or enum to `FameSource`."""
    return validate_str_enum(value, enum_cls=FameSource, field_name="source")


def validate_fame_transaction_type(value: object) -> FameTransactionType:
    """Validates and normalizes a fame transaction type name or enum to `FameTransactionType`."""
    return validate_str_enum(value, enum_cls=FameTransactionType, field_name="transaction_type")


def validate_fame_card_action(value: object) -> FameCardAction:
    """Validates and normalizes a fame card action name or enum to `FameCardAction`."""
    return validate_str_enum(value, enum_cls=FameCardAction, field_name="action")

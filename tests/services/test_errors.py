from data.common.errors import DatabaseUnavailableError, is_database_error
from domain.errors import AdminPermissionError, DomainError
from services.availability.errors import AvailabilityError
from services.classicrank.errors import ClassicRankError
from services.errors import (
    RestrictionVerificationError,
    ServerConfigLookupError,
    TimeoutLookupError,
)
from services.fame.errors import FameError
from services.guild_applications.parser_errors import AnswerParseError
from services.guild_applications.template_errors import PreferredNameError
from services.guild_applications.waitlist_errors import WaitlistError
from services.party.errors import PartyError
from services.profile.errors import ProfileError
from services.rotation_v2.errors import RotationV2ServiceError
from services.server_config.errors import ServerConfigError
from services.timeout.errors import TimeoutServiceError
from services.user_characters.errors import UserCharactersError
from services.user_settings.errors import UserSettingsError


def test_service_lookup_and_verification_error_inheritance() -> None:
    config_err = ServerConfigLookupError("config unavailable")
    timeout_err = TimeoutLookupError("timeout unavailable")
    for err in (config_err, timeout_err):
        assert isinstance(err, DatabaseUnavailableError)
        assert is_database_error(exc=err) is True

    restriction_err = RestrictionVerificationError("cannot verify roles")
    assert isinstance(restriction_err, RuntimeError)
    assert not isinstance(restriction_err, DatabaseUnavailableError)
    assert is_database_error(exc=restriction_err) is False


def test_all_feature_error_classes_inherit_domain_error_and_are_disjoint() -> None:
    domain_classes = (
        AvailabilityError,
        ClassicRankError,
        FameError,
        AnswerParseError,
        PreferredNameError,
        WaitlistError,
        PartyError,
        ProfileError,
        RotationV2ServiceError,
        ServerConfigError,
        TimeoutServiceError,
        UserCharactersError,
        UserSettingsError,
        AdminPermissionError,
    )
    for cls in domain_classes:
        assert issubclass(cls, DomainError)

    # Confirm no concrete error class subclasses another concrete error class in the hierarchy.
    for cls in domain_classes:
        for other_cls in domain_classes:
            if cls is not other_cls:
                assert not issubclass(cls, other_cls)

from data.common.errors import DatabaseUnavailableError, is_database_error
from domain.classicrank.errors import ClassicRankError
from domain.errors import AdminPermissionError, DomainError
from domain.fame.errors import FameError
from domain.guild_applications.parser_errors import AnswerParseError
from domain.guild_applications.template_errors import PreferredNameError
from domain.guild_applications.waitlist_errors import WaitlistError
from domain.profile.errors import ProfileError
from domain.server_config.errors import ServerConfigError
from domain.timeout.errors import TimeoutDomainError
from domain.user_characters.errors import UserCharactersError
from domain.user_settings.errors import UserSettingsError
from services.availability.errors import AvailabilityError
from services.errors import (
    RestrictionVerificationError,
    ServerConfigLookupError,
    TimeoutLookupError,
)
from services.party.errors import PartyError
from services.rotation_v2.errors import RotationV2ServiceError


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
        TimeoutDomainError,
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

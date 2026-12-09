import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Final

import discord

from data.party.constants import (
    PARTY_ALIAS_MAX_LENGTH,
    PARTY_BIO_MAX_LENGTH,
    PARTY_DESCRIPTION_MAX_LENGTH,
    PARTY_NAME_MAX_LENGTH,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from data.party.models import Party, PartyMember
from services.context import GuildContext
from services.party.errors import PartyError, PartyErrorCode, PartyErrorContext
from services.party.members import add_members_to_party, join_server_party, update_party_self_info
from services.party.mutations import create_server_party, edit_server_party
from services.party.types import (
    AddPartyMembersInput,
    AddPartyMembersOutcome,
    CreatePartyInput,
    CreatePartyResult,
    EditPartyInput,
    EditPartyResult,
    JoinPartyInput,
    JoinPartyResult,
    PartyId,
    PartyRef,
    UpdatePartySelfResult,
)
from utils.constants import GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from utils.user import is_bot_or_system_user
from views.common import (
    CALLER_ONLY_USER_CONTROL_ERROR,
    authorize_caller_interaction,
    authorize_guild_user_interaction,
    sanitize_db_error_message,
)
from views.party.formatting import (
    CATEGORY_DISPLAY_NAMES,
    PARTY_MODAL_TIMEOUT_SECONDS,
    format_party_created_message,
    format_party_display_update_failed_message,
    format_party_edited_message,
    format_party_error_message,
    format_party_joined_message,
    format_party_members_added_message,
    format_party_self_updated_note,
)

logger = logging.getLogger(__name__)

_PARTY_BIO_PLACEHOLDER: Final[str] = "e.g. Cleric Lv 70 / Top-platform"
_TEMP_DURATION_PLACEHOLDER: Final[str] = "e.g. 30m, 1h 30m, 2d (ignored if Permanent)"
_MAX_USER_SELECT_VALUES: Final[int] = 25

PartyDeletedModalCallback = Callable[[discord.Interaction], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class _ModalPostCommitAction:
    """Post-commit callback and fallback notices returned after a modal mutation succeeds."""

    fallback_message: str
    display_error_message: str
    on_success: Callable[[], Awaitable[None]] | None = None


def _selected_select_value(*, select: discord.ui.Select) -> str | None:
    if select.values:
        return select.values[0]
    return next((option.value for option in select.options if option.default), None)


def _selected_radio_value(*, radio: discord.ui.RadioGroup) -> str | None:
    if radio.value is not None:
        return radio.value
    return next((option.value for option in radio.options if option.default), None)


def _build_category_options(*, selected: PartyCategory | None = None) -> list[discord.SelectOption]:
    return [
        discord.SelectOption(
            label=label,
            value=category.value,
            default=(category == selected),
        )
        for category, label in CATEGORY_DISPLAY_NAMES.items()
    ]


def _build_access_options(*, selected: PartyAccess = PartyAccess.PUBLIC) -> list[discord.RadioGroupOption]:
    return [
        discord.RadioGroupOption(
            label="Public",
            value=PartyAccess.PUBLIC.value,
            description="Anyone in the server can join.",
            default=(selected == PartyAccess.PUBLIC),
        ),
        discord.RadioGroupOption(
            label="Private",
            value=PartyAccess.PRIVATE.value,
            description="Only party leaders or admins can invite members to this party.",
            default=(selected == PartyAccess.PRIVATE),
        ),
    ]


def _build_membership_type_options() -> list[discord.RadioGroupOption]:
    return [
        discord.RadioGroupOption(
            label="Permanent",
            value=PartyMembershipType.PERMANENT.value,
            default=True,
        ),
        discord.RadioGroupOption(
            label="Temporary (30m default)",
            value=PartyMembershipType.TEMPORARY.value,
            default=False,
        ),
    ]


async def _lookup_guild_member(
    *,
    guild: discord.Guild | None,
    user_id: int,
) -> discord.Member | None:
    if guild is None:
        return None
    get_member = getattr(guild, "get_member", None)
    if callable(get_member):
        cached = get_member(user_id)
        if isinstance(cached, discord.Member):
            return cached
    fetch_member = getattr(guild, "fetch_member", None)
    if callable(fetch_member):
        try:
            fetched = await fetch_member(user_id)
        except (discord.NotFound, discord.HTTPException):
            return None
        if isinstance(fetched, discord.Member):
            return fetched
    return None


async def _resolve_modal_selected_members(
    *,
    values: Sequence[object],
    guild: discord.Guild | None,
) -> list[discord.Member]:
    resolved: list[discord.Member] = []
    for item in values:
        if isinstance(item, discord.Member):
            resolved.append(item)
            continue
        if isinstance(item, discord.User):
            if is_bot_or_system_user(item):
                raise PartyError.bot_target(user=item, action="add")
            member = await _lookup_guild_member(guild=guild, user_id=item.id)
            if member is None:
                raise PartyError.member_not_found(user_id=item.id)
            resolved.append(member)
            continue
        if isinstance(item, str) and item.isdigit():
            uid = int(item)
            member = await _lookup_guild_member(guild=guild, user_id=uid)
            if member is None:
                raise PartyError.member_not_found(user_id=uid)
            resolved.append(member)
            continue
        raise TypeError(f"Unsupported UserSelect value: {type(item).__name__}")
    return resolved


class _BasePartyModal(discord.ui.Modal):
    """Shared base modal enforcing server presence, user restriction checks, and domain error handling."""

    def __init__(
        self,
        *,
        title: str,
        author_id: int | None = None,
        on_party_deleted: PartyDeletedModalCallback | None = None,
        timeout: float = PARTY_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(title=title, timeout=timeout)
        self.author_id = author_id
        self.on_party_deleted = on_party_deleted
        self._authorized_interaction_id: int | None = None

    async def _authorize_submission(self, *, interaction: discord.Interaction) -> bool:
        if self._authorized_interaction_id == id(interaction):
            return True

        if self.author_id is not None:
            allowed = await authorize_caller_interaction(
                interaction=interaction,
                author_id=self.author_id,
                caller_error=CALLER_ONLY_USER_CONTROL_ERROR,
            )
        else:
            allowed = await authorize_guild_user_interaction(interaction=interaction)
        if allowed:
            self._authorized_interaction_id = id(interaction)
        return allowed

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        return await self._authorize_submission(interaction=interaction)

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction | None:
        raise NotImplementedError

    def _build_post_commit_action[ResultT](
        self,
        *,
        interaction: discord.Interaction,
        result: ResultT,
        on_success: Callable[[discord.Interaction, ResultT], Awaitable[None]] | None,
        confirmation: str,
        changed: bool = True,
    ) -> _ModalPostCommitAction:
        callback = partial(on_success, interaction, result) if on_success is not None else None
        return _ModalPostCommitAction(
            fallback_message=confirmation,
            display_error_message=format_party_display_update_failed_message(
                confirmation=confirmation,
                changed=changed,
            ),
            on_success=callback,
        )

    async def on_submit(self, interaction: discord.Interaction, /) -> None:
        if not await self._authorize_submission(interaction=interaction):
            return

        try:
            post_commit = await self._execute_submission(interaction=interaction)
        except PartyError as err:
            if (
                err.code is PartyErrorCode.PARTY_NOT_FOUND
                and isinstance(err.context, PartyErrorContext)
                and err.context.alias is None
                and self.on_party_deleted is not None
            ):
                await self.on_party_deleted(interaction)
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_party_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception(
                "Unhandled error submitting modal %s in server %s",
                type(self).__name__,
                getattr(interaction.guild, "id", None),
            )
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        if post_commit is None:
            return

        if post_commit.on_success is None:
            await send_ephemeral_notice(
                interaction=interaction,
                message=post_commit.fallback_message,
            )
            return

        try:
            await post_commit.on_success()
        except Exception:
            logger.exception(
                "Post-commit callback failed for modal %s in server %s",
                type(self).__name__,
                getattr(interaction.guild, "id", None),
            )
            await send_ephemeral_notice(
                interaction=interaction,
                message=post_commit.display_error_message,
            )


class _PartyMetadataModalBase(_BasePartyModal):
    """5-item Label modal layout shared by Create Party and Edit Party."""

    def __init__(
        self,
        *,
        title: str,
        author_id: int | None = None,
        initial_party: Party | None = None,
        on_party_deleted: PartyDeletedModalCallback | None = None,
        timeout: float = PARTY_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            title=title,
            author_id=author_id,
            on_party_deleted=on_party_deleted,
            timeout=timeout,
        )
        initial_name = initial_party.name if initial_party is not None else None
        initial_alias = initial_party.alias if initial_party is not None else None
        initial_category = initial_party.category if initial_party is not None else None
        initial_access = initial_party.access if initial_party is not None else PartyAccess.PUBLIC
        initial_description = initial_party.description if initial_party is not None else None

        self.name_input = discord.ui.TextInput(
            placeholder="e.g. Kerning City Party Quest",
            default=initial_name,
            required=True,
            max_length=PARTY_NAME_MAX_LENGTH,
        )
        self.alias_input = discord.ui.TextInput(
            placeholder="e.g. kpq",
            default=initial_alias,
            required=True,
            max_length=PARTY_ALIAS_MAX_LENGTH,
        )
        self.category_select = discord.ui.Select(
            placeholder="Select a category...",
            required=True,
            options=_build_category_options(selected=initial_category),
        )
        self.access_radio = discord.ui.RadioGroup(
            required=True,
            options=_build_access_options(selected=initial_access),
        )
        self.description_input = discord.ui.TextInput(
            placeholder="Optional short note (max 50 characters)",
            default=initial_description,
            required=False,
            max_length=PARTY_DESCRIPTION_MAX_LENGTH,
        )

        self.name_label = discord.ui.Label(text="Name", component=self.name_input)
        self.alias_label = discord.ui.Label(
            text="Alias",
            description="1-8 chars (letters, numbers, - or _); saved in lowercase.",
            component=self.alias_input,
        )
        self.category_label = discord.ui.Label(text="Category", component=self.category_select)
        self.access_label = discord.ui.Label(text="Access", component=self.access_radio)
        self.description_label = discord.ui.Label(text="Description", component=self.description_input)

        self.add_item(self.name_label)
        self.add_item(self.alias_label)
        self.add_item(self.category_label)
        self.add_item(self.access_label)
        self.add_item(self.description_label)


class CreatePartyModal(_PartyMetadataModalBase):
    """All-in-one 5-item modal for creating a new party."""

    def __init__(
        self,
        *,
        author_id: int | None = None,
        on_success: Callable[[discord.Interaction, CreatePartyResult], Awaitable[None]] | None = None,
        timeout: float = PARTY_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            title="Create Party",
            author_id=author_id,
            timeout=timeout,
        )
        self.on_success = on_success

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction | None:
        category_value = _selected_select_value(select=self.category_select)
        if not category_value:
            await send_ephemeral_notice(
                interaction=interaction,
                message="Please select a party category.",
            )
            return None

        access_value = _selected_radio_value(radio=self.access_radio) or PartyAccess.PUBLIC.value
        ctx = GuildContext.from_interaction(interaction=interaction)
        result = await create_server_party(
            ctx=ctx,
            creator=interaction.user,
            data=CreatePartyInput(
                name=self.name_input.value,
                alias=self.alias_input.value,
                category=category_value,
                access=access_value,
                description=self.description_input.value or None,
            ),
        )
        return self._build_post_commit_action(
            interaction=interaction,
            result=result,
            on_success=self.on_success,
            confirmation=format_party_created_message(party=result.party, role_warnings=result.role_warnings),
        )


class EditPartyModal(_PartyMetadataModalBase):
    """Pre-populated 5-item modal for editing an existing party's metadata."""

    def __init__(
        self,
        *,
        party: Party,
        author_id: int | None = None,
        on_success: Callable[[discord.Interaction, EditPartyResult], Awaitable[None]] | None = None,
        on_party_deleted: PartyDeletedModalCallback | None = None,
        timeout: float = PARTY_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        if party.id is None:
            raise ValueError("party.id is required for EditPartyModal")
        super().__init__(
            title=f"[{party.alias}] Edit Party",
            author_id=author_id,
            initial_party=party,
            on_party_deleted=on_party_deleted,
            timeout=timeout,
        )
        self.party_id: PartyId = party.id
        self.on_success = on_success

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction | None:
        category_value = _selected_select_value(select=self.category_select)
        if not category_value:
            await send_ephemeral_notice(
                interaction=interaction,
                message="Please select a party category.",
            )
            return None

        access_value = _selected_radio_value(radio=self.access_radio) or PartyAccess.PUBLIC.value
        ctx = GuildContext.from_interaction(interaction=interaction)
        result = await edit_server_party(
            ctx=ctx,
            actor=interaction.user,
            party_id=self.party_id,
            changes=EditPartyInput(
                name=self.name_input.value,
                alias=self.alias_input.value,
                category=category_value,
                access=access_value,
                description=self.description_input.value or None,
            ),
        )
        return self._build_post_commit_action(
            interaction=interaction,
            result=result,
            on_success=self.on_success,
            confirmation=format_party_edited_message(result=result),
        )


class JoinPartyModal(_BasePartyModal):
    """3-item modal for joining a party as a permanent or temporary member."""

    def __init__(
        self,
        *,
        party_id: PartyId | str,
        party_alias: str,
        author_id: int | None = None,
        on_success: Callable[[discord.Interaction, JoinPartyResult], Awaitable[None]] | None = None,
        on_party_deleted: PartyDeletedModalCallback | None = None,
        timeout: float = PARTY_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            title=f"[{party_alias}] Join Party",
            author_id=author_id,
            on_party_deleted=on_party_deleted,
            timeout=timeout,
        )
        self.party_id = party_id
        self.party_alias = party_alias
        self.on_success = on_success

        self.membership_radio = discord.ui.RadioGroup(
            required=True,
            options=_build_membership_type_options(),
        )
        self.duration_input = discord.ui.TextInput(
            required=False,
            placeholder=_TEMP_DURATION_PLACEHOLDER,
        )
        self.bio_input = discord.ui.TextInput(
            required=False,
            max_length=PARTY_BIO_MAX_LENGTH,
            placeholder=_PARTY_BIO_PLACEHOLDER,
        )

        self.membership_label = discord.ui.Label(text="Membership Type", component=self.membership_radio)
        self.duration_label = discord.ui.Label(text="Temporary Duration", component=self.duration_input)
        self.bio_label = discord.ui.Label(text="Bio", component=self.bio_input)

        self.add_item(self.membership_label)
        self.add_item(self.duration_label)
        self.add_item(self.bio_label)

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction:
        membership_value = _selected_radio_value(radio=self.membership_radio) or PartyMembershipType.PERMANENT.value
        ctx = GuildContext.from_interaction(interaction=interaction)
        result = await join_server_party(
            ctx=ctx,
            actor=interaction.user,
            party=PartyRef.by_id(self.party_id),
            data=JoinPartyInput(
                membership_type=membership_value,
                raw_duration=self.duration_input.value or None,
                bio=self.bio_input.value or None,
            ),
        )
        return self._build_post_commit_action(
            interaction=interaction,
            result=result,
            on_success=self.on_success,
            confirmation=format_party_joined_message(result=result),
        )


class AddPartyMembersModal(_BasePartyModal):
    """3-item modal for selecting multiple server members and adding them as permanent or temporary members."""

    def __init__(
        self,
        *,
        party_id: PartyId | str,
        party_alias: str,
        author_id: int | None = None,
        on_success: Callable[[discord.Interaction, AddPartyMembersOutcome], Awaitable[None]] | None = None,
        on_party_deleted: PartyDeletedModalCallback | None = None,
        timeout: float = PARTY_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            title=f"[{party_alias}] Add members",
            author_id=author_id,
            on_party_deleted=on_party_deleted,
            timeout=timeout,
        )
        self.party_id = party_id
        self.party_alias = party_alias
        self.on_success = on_success

        self.members_select = discord.ui.UserSelect(
            placeholder="Search and select server members...",
            min_values=1,
            max_values=_MAX_USER_SELECT_VALUES,
            required=True,
        )
        self.membership_radio = discord.ui.RadioGroup(
            required=True,
            options=_build_membership_type_options(),
        )
        self.duration_input = discord.ui.TextInput(
            required=False,
            placeholder=_TEMP_DURATION_PLACEHOLDER,
        )

        self.members_label = discord.ui.Label(
            text="Members",
            description="Select up to 25 server members to add.",
            component=self.members_select,
        )
        self.membership_label = discord.ui.Label(text="Membership Type", component=self.membership_radio)
        self.duration_label = discord.ui.Label(text="Temporary Duration", component=self.duration_input)

        self.add_item(self.members_label)
        self.add_item(self.membership_label)
        self.add_item(self.duration_label)

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction | None:
        if not self.members_select.values:
            await send_ephemeral_notice(
                interaction=interaction,
                message="Please select at least one server member to add.",
            )
            return None

        resolved_targets = await _resolve_modal_selected_members(
            values=self.members_select.values,
            guild=interaction.guild,
        )
        membership_value = _selected_radio_value(radio=self.membership_radio) or PartyMembershipType.PERMANENT.value
        ctx = GuildContext.from_interaction(interaction=interaction)
        outcome = await add_members_to_party(
            ctx=ctx,
            actor=interaction.user,
            party=PartyRef.by_id(self.party_id),
            targets=resolved_targets,
            data=AddPartyMembersInput(
                membership_type=membership_value,
                raw_duration=self.duration_input.value or None,
            ),
        )
        return self._build_post_commit_action(
            interaction=interaction,
            result=outcome,
            on_success=self.on_success,
            confirmation=format_party_members_added_message(outcome=outcome),
            changed=bool(outcome.added_user_ids),
        )


class PartySelfModal(_BasePartyModal):
    """Upgrade-only 1-2 item modal for editing caller's bio and optionally upgrading to permanent."""

    def __init__(
        self,
        *,
        party_id: PartyId | str,
        party_alias: str,
        member: PartyMember,
        author_id: int | None = None,
        on_success: Callable[[discord.Interaction, UpdatePartySelfResult], Awaitable[None]] | None = None,
        on_party_deleted: PartyDeletedModalCallback | None = None,
        timeout: float = PARTY_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(
            title=f"[{party_alias}] Edit My Info",
            author_id=author_id,
            on_party_deleted=on_party_deleted,
            timeout=timeout,
        )
        self.party_id = party_id
        self.party_alias = party_alias
        self.is_temporary = member.membership_type == PartyMembershipType.TEMPORARY
        self.on_success = on_success

        self.upgrade_checkbox: discord.ui.Checkbox | None = None
        self.upgrade_label: discord.ui.Label | None = None
        if self.is_temporary:
            self.upgrade_checkbox = discord.ui.Checkbox(default=False)
            self.upgrade_label = discord.ui.Label(
                text="Upgrade to permanent membership",
                component=self.upgrade_checkbox,
            )
            self.add_item(self.upgrade_label)

        self.bio_input = discord.ui.TextInput(
            required=False,
            max_length=PARTY_BIO_MAX_LENGTH,
            default=member.bio,
            placeholder=_PARTY_BIO_PLACEHOLDER,
        )
        self.bio_label = discord.ui.Label(
            text="Bio",
            description="Optional note (max 50 chars).",
            component=self.bio_input,
        )
        self.add_item(self.bio_label)

    async def _execute_submission(
        self,
        *,
        interaction: discord.Interaction,
    ) -> _ModalPostCommitAction:
        upgrade = bool(self.upgrade_checkbox.value) if self.upgrade_checkbox is not None else False
        ctx = GuildContext.from_interaction(interaction=interaction)
        result = await update_party_self_info(
            ctx=ctx,
            actor=interaction.user,
            party_id=self.party_id,
            bio=self.bio_input.value or None,
            upgrade_to_permanent=upgrade,
        )
        return self._build_post_commit_action(
            interaction=interaction,
            result=result,
            on_success=self.on_success,
            confirmation=format_party_self_updated_note(result=result),
            changed=result.changed,
        )

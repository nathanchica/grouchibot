from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

import discord

from db.constants import (
    DEFAULT_EMBED_COLOR,
    PARTY_MAX_MEMBERS,
    PartyAccess,
    PartyCategory,
    PartyMembershipType,
)
from db.models import Party, PartyMember
from db.parties import DEFAULT_PARTY_PAGE_SIZE, PartyListEntry, PartyListPage, PartyMembersPage
from services.party.actions import (
    AddPartyMembersOutcome,
    EditPartyResult,
    JoinPartyResult,
    LeavePartyResult,
    PartySelfInfoResult,
    ReassignPartyHostResult,
    RemovePartyMemberResult,
    UpdatePartySelfResult,
)
from services.party.errors import (
    AlreadyPartyMemberError,
    InvalidPartyAliasError,
    InvalidPartyAnnouncementError,
    InvalidPartyBioError,
    InvalidPartyDescriptionError,
    InvalidPartyDurationError,
    InvalidPartyNameError,
    NotPartyMemberError,
    PartyAlreadyExistsError,
    PartyBotTargetError,
    PartyCapacityReachedError,
    PartyGuildOnlyError,
    PartyMemberNotFoundError,
    PartyNotFoundError,
    PartyParseError,
    PartyPermissionError,
    PartyServiceError,
    PartyTargetNotMemberError,
    PrivatePartyJoinError,
)
from utils.constants import GUILD_ONLY_ERROR
from utils.text import (
    escape_discord_text,
    format_code_preview,
    format_discord_timestamp,
    format_english_list,
    normalize_single_line,
)

PARTY_EMBED_COLOR: Final[int] = DEFAULT_EMBED_COLOR.hex_value
PARTY_VIEW_TIMEOUT_SECONDS: Final[float] = 300.0
PARTY_DELETE_TIMEOUT_SECONDS: Final[float] = 60.0
PARTY_MODAL_TIMEOUT_SECONDS: Final[float] = 300.0
PARTY_PAGE_SIZE: Final[int] = DEFAULT_PARTY_PAGE_SIZE
MAX_PARTY_MEMBER_NAME_LENGTH: Final[int] = 16
MAX_DISCORD_MESSAGE_LENGTH: Final[int] = 2000
MAX_DISCORD_ALLOWED_USER_MENTIONS: Final[int] = 100
MAX_ANNOUNCEMENT_USERS_PER_CHUNK: Final[int] = 80

PARTY_NO_LONGER_EXISTS_ERROR: Final[str] = "This party no longer exists."
PRIVATE_EMPTY_PARTY_NOTICE: Final[str] = (
    "Because this party is private and now empty, only a server admin can rejoin, add members, edit, or delete it."
)

CATEGORY_DISPLAY_NAMES: Final[dict[PartyCategory, str]] = {
    PartyCategory.TRAINING: "Training",
    PartyCategory.BOSS: "Boss",
    PartyCategory.QUEST: "Quest",
    PartyCategory.MOVIE: "Movie",
    PartyCategory.SERIES: "Series",
    PartyCategory.OTHER: "Other",
}


@dataclass(frozen=True, slots=True)
class PartyAnnouncementChunk:
    """Single Discord message payload and scoped user mentions for a party announcement."""

    content: str
    user_ids: tuple[int, ...]

    @property
    def allowed_mentions(self) -> discord.AllowedMentions:
        """Builds an explicit `AllowedMentions` scoped strictly to this chunk's member IDs."""
        return discord.AllowedMentions(
            users=[discord.Object(id=user_id) for user_id in self.user_ids],
            roles=False,
            everyone=False,
        )


def format_party_category_label(*, category: PartyCategory) -> str:
    """Returns the human-readable badge label for a party category."""
    return CATEGORY_DISPLAY_NAMES[category]


def format_party_access_label(*, access: PartyAccess) -> str:
    """Returns the human-readable access mode label (`Public` or `Private 🔒`)."""
    if access == PartyAccess.PRIVATE:
        return "Private 🔒"
    return "Public"


def format_party_member_name(
    *,
    user_id: str | int,
    display_name: str | None = None,
    max_length: int = MAX_PARTY_MEMBER_NAME_LENGTH,
) -> str:
    """Formats a compact, escaped single-line display name bounded by `max_length`."""
    if max_length <= 0:
        raise ValueError("max_length must be positive")
    normalized = normalize_single_line(text=display_name) if display_name is not None else None
    raw_label = normalized if normalized is not None else f"User {user_id}"
    truncated = (
        raw_label if len(raw_label) <= max_length else (f"{raw_label[: max_length - 1]}…" if max_length > 1 else "…")
    )
    escaped = escape_discord_text(text=truncated, escape_brackets=True)
    if len(escaped) <= max_length:
        return escaped
    for cut in range(len(truncated) - 1, 0, -1):
        candidate = f"{raw_label[:cut]}…" if max_length > 1 else "…"
        escaped_candidate = escape_discord_text(text=candidate, escape_brackets=True)
        if len(escaped_candidate) <= max_length:
            return escaped_candidate
    return "…"


def format_party_member_row(
    *,
    member: PartyMember,
    host_id: str | None,
    display_names: Mapping[str, str] | None = None,
) -> str:
    """Formats a single compact member roster entry safe within 25-row LayoutView budgets."""
    name_label = format_party_member_name(
        user_id=member.user_id,
        display_name=(display_names or {}).get(member.user_id),
    )
    host_badge = " **Host**" if host_id is not None and member.user_id == host_id else ""
    if member.membership_type == PartyMembershipType.TEMPORARY and member.expires_at is not None:
        membership_badge = f"(Temp {format_discord_timestamp(timestamp=member.expires_at, style='R')})"
    else:
        membership_badge = "(Permanent)"

    if member.bio:
        escaped_bio = escape_discord_text(text=member.bio, escape_brackets=True)
        return f"• {name_label}{host_badge} {membership_badge}: {escaped_bio}"
    return f"• {name_label}{host_badge} {membership_badge}"


def format_party_info_header(
    *,
    page: PartyMembersPage,
    display_names: Mapping[str, str] | None = None,
    note: str | None = None,
) -> str:
    """Formats the title, metadata, host, and optional description header for `PartyInfoView`."""
    escaped_name = escape_discord_text(text=page.name, escape_brackets=True)
    category_label = format_party_category_label(category=page.category)
    access_label = format_party_access_label(access=page.access)
    member_noun = "member" if page.total_count == 1 else "members"
    if page.host_id is not None:
        host_name = format_party_member_name(
            user_id=page.host_id,
            display_name=(display_names or {}).get(page.host_id),
        )
        host_display = f"**{host_name}**"
    else:
        host_display = "*None — empty*"

    lines: list[str] = [f"## {escaped_name} (`{page.alias}`)"]
    if note:
        lines.append(note)
    lines.append(f"{category_label} • {access_label} • {page.total_count} {member_noun} • Host: {host_display}")
    if page.description:
        lines.append(escape_discord_text(text=page.description, escape_brackets=True))
    return "\n".join(lines)


def format_party_info_roster(
    *,
    page: PartyMembersPage,
    display_names: Mapping[str, str] | None = None,
) -> str:
    """Formats the current 25-member roster slice for `PartyInfoView`."""
    if page.total_count <= 0 or not page.members:
        return "*No active members in this party.*"
    return "\n".join(
        format_party_member_row(
            member=member,
            host_id=page.host_id,
            display_names=display_names,
        )
        for member in page.members
    )


def format_party_pagination_footer(
    *,
    page: int,
    total_pages: int,
    total_count: int,
    singular: str,
    plural: str,
) -> str:
    """Formats the compact `-# Page X of Y` footer line for paginated party LayoutViews."""
    noun = singular if total_count == 1 else plural
    if total_pages > 1:
        return f"-# Page {page + 1} of {total_pages} • {total_count} {noun}"
    return f"-# {total_count} {noun}"


def format_party_list_row(*, entry: PartyListEntry) -> str:
    """Formats a compact single-line server party summary row for `PartyListView`."""
    lock = " 🔒" if entry.access == PartyAccess.PRIVATE else ""
    escaped_name = escape_discord_text(text=entry.name, escape_brackets=True)
    category_label = format_party_category_label(category=entry.category)
    noun = "member" if entry.member_count == 1 else "members"
    return f"• `{entry.alias}`{lock} — {escaped_name} ({category_label} • {entry.member_count} {noun})"


def format_party_list_body(*, list_page: PartyListPage) -> str:
    """Formats the body of `PartyListView` for the given alphabetical page."""
    if list_page.total_count <= 0 or not list_page.entries:
        return "No parties have been created in this server yet."
    return "\n".join(format_party_list_row(entry=entry) for entry in list_page.entries)


def format_party_self_body(
    *,
    self_info: PartySelfInfoResult,
    note: str | None = None,
) -> str:
    """Formats the caller's membership detail body for `PartySelfView`."""
    party = self_info.party
    member = self_info.member
    escaped_name = escape_discord_text(text=party.name, escape_brackets=True)
    role_text = "**Host**" if self_info.is_host else "Member"
    type_text = "Temporary" if member.membership_type == PartyMembershipType.TEMPORARY else "Permanent"
    joined_text = (
        f"{format_discord_timestamp(timestamp=member.joined_at, style='F')} "
        f"({format_discord_timestamp(timestamp=member.joined_at, style='R')})"
    )
    bio_text = escape_discord_text(text=member.bio, escape_brackets=True) if member.bio else "*Not set*"

    lines: list[str] = [f"## My Membership — {escaped_name} (`{party.alias}`)"]
    if note:
        lines.append(note)
    lines.append(f"- **Role:** {role_text}")
    lines.append(f"- **Membership:** {type_text}")
    if member.membership_type == PartyMembershipType.TEMPORARY and member.expires_at is not None:
        expires_text = (
            f"{format_discord_timestamp(timestamp=member.expires_at, style='F')} "
            f"({format_discord_timestamp(timestamp=member.expires_at, style='R')})"
        )
        lines.append(f"- **Expires:** {expires_text}")
    lines.append(f"- **Joined:** {joined_text}")
    lines.append(f"- **Bio:** {bio_text}")
    return "\n".join(lines)


def format_party_created_message(*, party: Party) -> str:
    """Formats confirmation text after creating a party."""
    escaped_name = escape_discord_text(text=party.name, escape_brackets=True)
    return f"Created party **{escaped_name}** (`{party.alias}`)."


def format_party_display_update_failed_message(*, confirmation: str, changed: bool = True) -> str:
    """Appends a notice that the submission succeeded even though the display could not be updated."""
    suffix = (
        "The change succeeded, but the display could not be updated."
        if changed
        else "The display could not be updated."
    )
    return f"{confirmation}\n{suffix}"


def format_party_joined_message(
    *,
    result: JoinPartyResult,
    actor_id: str | int | None = None,
) -> str:
    """Formats confirmation text after joining a party."""
    escaped_name = escape_discord_text(text=result.party.name, escape_brackets=True)
    subject = f"<@{actor_id}> joined" if actor_id is not None else "Joined"
    if result.member.membership_type == PartyMembershipType.TEMPORARY and result.member.expires_at is not None:
        expiry_rel = format_discord_timestamp(timestamp=result.member.expires_at, style="R")
        mode_text = f"as a **temporary** member (expires {expiry_rel})"
    else:
        mode_text = "as a **permanent** member"

    host_suffix = " and became the **party host**" if result.became_host else ""
    bio_suffix = (
        f"\n**Bio:** {escape_discord_text(text=result.member.bio, escape_brackets=True)}" if result.member.bio else ""
    )
    return f"{subject} **{escaped_name}** (`{result.party.alias}`) {mode_text}{host_suffix}.{bio_suffix}"


def format_party_edited_message(*, result: EditPartyResult) -> str:
    """Formats confirmation text after editing a party's metadata."""
    party = result.party
    previous = result.previous
    escaped_name = escape_discord_text(text=party.name, escape_brackets=True)
    alias_note = f" (renamed from `{previous.alias}`)" if previous.alias != party.alias else ""
    category_label = format_party_category_label(category=party.category)
    access_label = format_party_access_label(access=party.access)
    desc_line = (
        f"\n**Description:** {escape_discord_text(text=party.description, escape_brackets=True)}"
        if party.description
        else ""
    )
    return (
        f"Updated party **{escaped_name}** (`{party.alias}`){alias_note} — "
        f"{category_label} • {access_label}.{desc_line}"
    )


def format_party_self_updated_note(*, result: UpdatePartySelfResult) -> str:
    """Formats the inline confirmation note shown after submitting `Edit My Info`."""
    if result.upgraded and result.bio_changed:
        return "Upgraded your membership to **Permanent** and updated your bio."
    if result.upgraded:
        return "Upgraded your membership to **Permanent**."
    if result.bio_changed:
        return "Updated your bio."
    return "No changes were made."


def format_party_left_message(
    *,
    result: LeavePartyResult,
    actor_id: str | int | None = None,
) -> str:
    """Formats confirmation text after leaving a party."""
    escaped_name = escape_discord_text(text=result.party.name, escape_brackets=True)
    subject = f"<@{actor_id}> left" if actor_id is not None else "You left"
    parts: list[str] = [f"{subject} **{escaped_name}** (`{result.party.alias}`)."]
    if result.host_reassigned and result.new_host_id is not None:
        parts.append(f"<@{result.new_host_id}> is now the party host.")
    elif result.became_empty:
        parts.append("The party is now empty.")
        if result.is_private:
            parts.append(PRIVATE_EMPTY_PARTY_NOTICE)
    return " ".join(parts)


def format_party_members_added_message(*, outcome: AddPartyMembersOutcome) -> str:
    """Formats confirmation text after adding permanent members to a party."""
    escaped_name = escape_discord_text(text=outcome.party.name, escape_brackets=True)
    if not outcome.added_user_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.skipped_user_ids])
        verb = "is" if len(outcome.skipped_user_ids) == 1 else "are"
        return f"{skipped_mentions} {verb} already in **{escaped_name}** (`{outcome.party.alias}`)."

    added_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.added_user_ids])
    parts: list[str] = [
        f"Added {added_mentions} to **{escaped_name}** (`{outcome.party.alias}`) as permanent member(s)."
    ]
    if outcome.host_assigned and outcome.new_host_id is not None:
        parts.append(f"<@{outcome.new_host_id}> is now the party host.")
    if outcome.skipped_user_ids:
        skipped_mentions = format_english_list(items=[f"<@{uid}>" for uid in outcome.skipped_user_ids])
        parts.append(f"(Skipped already-joined: {skipped_mentions}.)")
    return " ".join(parts)


def format_party_member_removed_message(*, result: RemovePartyMemberResult) -> str:
    """Formats confirmation text after removing a member from a party."""
    escaped_name = escape_discord_text(text=result.party.name, escape_brackets=True)
    parts: list[str] = [f"Removed <@{result.removed_user_id}> from **{escaped_name}** (`{result.party.alias}`)."]
    if result.host_reassigned and result.new_host_id is not None:
        parts.append(f"<@{result.new_host_id}> is now the party host.")
    elif result.became_empty:
        parts.append("The party is now empty.")
        if result.is_private:
            parts.append(PRIVATE_EMPTY_PARTY_NOTICE)
    return " ".join(parts)


def format_party_host_reassigned_message(*, result: ReassignPartyHostResult) -> str:
    """Formats confirmation text after reassigning party host."""
    escaped_name = escape_discord_text(text=result.party.name, escape_brackets=True)
    if not result.changed:
        return f"<@{result.new_host_id}> is already the host of **{escaped_name}** (`{result.party.alias}`)."
    return f"<@{result.new_host_id}> is now the host of **{escaped_name}** (`{result.party.alias}`)."


def format_party_deleted_message(*, party: Party) -> str:
    """Formats confirmation text after deleting a party."""
    escaped_name = escape_discord_text(text=party.name, escape_brackets=True)
    return f"Party **{escaped_name}** (`{party.alias}`) was deleted."


def build_party_notice_embed(
    *,
    description: str,
    embed_color: int = PARTY_EMBED_COLOR,
    title: str | None = None,
) -> discord.Embed:
    """Builds a themed Embed for party command confirmations and notices."""
    return discord.Embed(
        title=title,
        description=description,
        color=embed_color,
    )


def _format_party_duration_error(*, error: InvalidPartyDurationError) -> str:
    if error.reason == "missing":
        return "Please specify a temporary duration (e.g. `30m`, `1h 30m`, or `2d`)."
    if error.reason == "missing_unit":
        safe_preview = format_code_preview(text=error.raw_value or "")
        return f"Please include a time unit with `{safe_preview}` (e.g. `30m`, `1h 30m`, or `2d`)."
    if error.reason == "unparseable":
        safe_preview = format_code_preview(text=error.raw_value or "")
        return f"Could not understand duration `{safe_preview}`. Try something like `30m`, `1h 30m`, or `2d`."
    if error.reason == "non_positive":
        return "Temporary duration must be greater than zero."
    if error.reason == "too_short":
        return "Temporary duration must be at least 1 minute."
    if error.reason == "too_long":
        return "Temporary duration cannot exceed 5 years."
    raise ValueError(f"Unsupported party duration error reason: {error.reason!r}")


def _format_party_parse_error(*, error: PartyParseError) -> str:
    alias_placeholder = error.alias or "<alias>"
    if error.reason == "missing_alias":
        return f"Please provide a party alias (Usage: `party {error.action} <alias>`)."
    if error.reason == "alias_first_usage":
        if error.action == "add":
            return "Usage: `party <alias> add @user...`"
        if error.action == "remove":
            verb = error.token or "remove"
            return f"Usage: `party <alias> {verb} @user`"
        if error.action == "host":
            return "Usage: `party <alias> host @user`"
        if error.action == "announce":
            return "Usage: `party <alias> announce <message>`"
        return f"Usage: `party <alias> {error.action}`"
    if error.reason == "unexpected_args":
        if error.alias is not None:
            return f"Usage: `party {error.alias} {error.action}`"
        if error.action in {"view", "join", "leave"}:
            return f"Usage: `party {error.action} <alias>`"
        return f"Usage: `party {error.action}`"
    if error.reason == "unknown_action":
        safe_token = format_code_preview(text=error.token or "")
        return f"Unknown party action `{safe_token}` for `{alias_placeholder}`. Run `party help` for usage."
    if error.reason == "missing_targets":
        if error.action == "add":
            return f"Please mention at least one user to add (Usage: `party {alias_placeholder} add @user...`)."
        return f"Please mention a user (Usage: `party {alias_placeholder} {error.action} @user`)."
    if error.reason == "multiple_targets":
        return f"Please mention only one user (Usage: `party {alias_placeholder} {error.action} @user`)."
    if error.reason == "too_many_targets":
        max_targets = error.max_targets or PARTY_MAX_MEMBERS
        return f"You can only add up to {max_targets} users at once."
    if error.reason == "role_target":
        target_phrase = "individual users" if error.action == "add" else "a user"
        return f"You cannot {error.action} a role! Please mention {target_phrase} instead."
    if error.reason == "mass_mention_target":
        target_phrase = "individual users" if error.action == "add" else "a user"
        return f"You cannot {error.action} `@everyone` or `@here`! Please mention {target_phrase} instead."
    if error.reason == "invalid_target_usage":
        if error.action == "add":
            return f"Only `@user` mentions are allowed (Usage: `party {alias_placeholder} add @user...`)."
        return f"Only a single `@user` mention is allowed (Usage: `party {alias_placeholder} {error.action} @user`)."
    if error.reason == "missing_announcement":
        return f"Please provide an announcement message (Usage: `party {alias_placeholder} announce <message>`)."
    raise ValueError(f"Unsupported party parse error reason: {error.reason!r}")


def format_party_error_message(*, error: PartyServiceError) -> str:
    """Formats a user-facing error message for expected party domain, validation, and permission rejections."""
    if isinstance(error, PartyGuildOnlyError):
        return GUILD_ONLY_ERROR
    if isinstance(error, InvalidPartyNameError):
        if error.reason == "missing":
            return "Party name cannot be empty."
        if error.reason == "too_long":
            return f"Party name must be {error.max_length} characters or fewer."
        raise ValueError(f"Unsupported party name error reason: {error.reason!r}")
    if isinstance(error, InvalidPartyAliasError):
        if error.reason == "missing":
            return f"Please provide a party alias (1-{error.max_length} characters: letters, numbers, `-`, or `_`)."
        if error.reason == "invalid_format":
            safe_alias = format_code_preview(text=error.alias or "")
            return (
                f"Invalid party alias `{safe_alias}`. Aliases must be 1-{error.max_length} characters "
                "using only letters, numbers, `-`, or `_`."
            )
        if error.reason == "reserved":
            safe_alias = format_code_preview(text=error.alias or "")
            return f"`{safe_alias}` is a reserved party command keyword and cannot be used as an alias."
        raise ValueError(f"Unsupported party alias error reason: {error.reason!r}")
    if isinstance(error, InvalidPartyDescriptionError):
        return f"Party description must be {error.max_length} characters or fewer."
    if isinstance(error, InvalidPartyBioError):
        return f"Member bio must be {error.max_length} characters or fewer."
    if isinstance(error, InvalidPartyDurationError):
        return _format_party_duration_error(error=error)
    if isinstance(error, InvalidPartyAnnouncementError):
        if error.reason == "missing":
            return "Announcement message cannot be empty."
        return f"Announcement message must be {error.max_length} characters or fewer."
    if isinstance(error, PartyParseError):
        return _format_party_parse_error(error=error)
    if isinstance(error, PartyMemberNotFoundError):
        return f"Could not find server member <@{error.user_id}>."
    if isinstance(error, PartyBotTargetError):
        target_label = "a system account" if error.is_system else "a bot"
        return f"You cannot {error.action} {target_label} in a party."
    if isinstance(error, PartyNotFoundError):
        if error.alias is not None:
            safe_alias = format_code_preview(text=error.alias)
            return f"Could not find a party with alias `{safe_alias}`."
        return PARTY_NO_LONGER_EXISTS_ERROR
    if isinstance(error, PartyAlreadyExistsError):
        safe_alias = format_code_preview(text=error.alias)
        return f"A party with alias `{safe_alias}` already exists in this server."
    if isinstance(error, PartyPermissionError):
        if error.is_private_empty and error.alias is not None:
            return f"Party `{error.alias}` is private and currently empty — only a server admin can {error.action} it."
        if error.alias is not None:
            return f"Only the party host or a server admin can {error.action} `{error.alias}`."
        return f"Only the party host or a server admin can {error.action} this party."
    if isinstance(error, PrivatePartyJoinError):
        return f"Party `{error.alias}` is private. Ask the host or a server admin to add you."
    if isinstance(error, AlreadyPartyMemberError):
        return f"You are already a member of `{error.alias}`."
    if isinstance(error, NotPartyMemberError):
        return f"You are not a member of `{error.alias}`."
    if isinstance(error, PartyTargetNotMemberError):
        if error.action == "host":
            return f"<@{error.user_id}> must already be a member of `{error.alias}` to become host."
        return f"<@{error.user_id}> is not a member of `{error.alias}`."
    if isinstance(error, PartyCapacityReachedError):
        return f"This party cannot exceed {error.max_members} members."
    raise TypeError(f"Unsupported party error type: {type(error).__name__}")


def build_party_announcement_chunks(
    *,
    alias: str,
    actor_id: str | int,
    message: str,
    member_user_ids: Sequence[str | int],
    max_length: int = MAX_DISCORD_MESSAGE_LENGTH,
    max_users_per_chunk: int = MAX_ANNOUNCEMENT_USERS_PER_CHUNK,
) -> list[PartyAnnouncementChunk]:
    """Splits a party announcement and member mentions into `<=2000`-char, `<=80`-user chunks."""
    if max_length <= 0:
        raise ValueError("max_length must be positive")
    if max_users_per_chunk <= 0 or max_users_per_chunk > MAX_DISCORD_ALLOWED_USER_MENTIONS:
        raise ValueError(f"max_users_per_chunk must be between 1 and {MAX_DISCORD_ALLOWED_USER_MENTIONS}")

    actor_id_int = int(actor_id)
    deduped_ids = list(dict.fromkeys(int(uid) for uid in member_user_ids))
    base_content = f"**[{alias}] Announcement by <@{actor_id_int}>:**\n{message}"
    if len(base_content) > max_length:
        raise ValueError("Announcement header and message exceed max_length")

    if not deduped_ids:
        return [PartyAnnouncementChunk(content=base_content, user_ids=())]

    chunks: list[PartyAnnouncementChunk] = []
    index = 0
    first_ids: list[int] = []
    first_mentions: list[str] = []
    first_len = len(base_content)

    while index < len(deduped_ids) and len(first_ids) < max_users_per_chunk:
        uid = deduped_ids[index]
        mention = f"<@{uid}>"
        sep_len = 1 if first_mentions else len("\n-# ")
        if first_len + sep_len + len(mention) > max_length:
            break
        first_ids.append(uid)
        first_mentions.append(mention)
        first_len += sep_len + len(mention)
        index += 1

    first_content = f"{base_content}\n-# {' '.join(first_mentions)}" if first_mentions else base_content
    chunks.append(PartyAnnouncementChunk(content=first_content, user_ids=tuple(first_ids)))

    while index < len(deduped_ids):
        overflow_ids: list[int] = []
        overflow_mentions: list[str] = []
        overflow_len = len("^ ")
        while index < len(deduped_ids) and len(overflow_ids) < max_users_per_chunk:
            uid = deduped_ids[index]
            mention = f"<@{uid}>"
            sep_len = 1 if overflow_mentions else 0
            if overflow_mentions and overflow_len + sep_len + len(mention) > max_length:
                break
            if not overflow_mentions and overflow_len + len(mention) > max_length:
                raise ValueError("max_length is too small to fit a single overflow user mention")
            overflow_ids.append(uid)
            overflow_mentions.append(mention)
            overflow_len += sep_len + len(mention)
            index += 1
        chunks.append(
            PartyAnnouncementChunk(
                content=f"^ {' '.join(overflow_mentions)}",
                user_ids=tuple(overflow_ids),
            )
        )

    return chunks

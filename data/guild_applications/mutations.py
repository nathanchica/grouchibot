"""Public async mutation entrypoints for the guild applications data layer."""

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

from data.guild_applications.application_mutations.resolution import (
    handle_accept_guild_application,
    handle_cancel_guild_application,
    handle_create_bypassed_accepted_application,
    handle_reject_guild_application,
)
from data.guild_applications.application_mutations.submission import (
    handle_attach_draft_thread,
    handle_create_draft_application,
    handle_set_application_edit_prompt,
    handle_submit_draft_application,
    handle_update_draft_progress,
    handle_update_submitted_answers,
)
from data.guild_applications.application_mutations.threads import (
    handle_attach_decision_thread,
    handle_attach_waitlist_chat_thread,
    handle_clear_active_application_thread,
    handle_mark_application_thread_deleted,
    handle_recover_application_thread,
)
from data.guild_applications.application_mutations.tracking import (
    handle_clear_removal_card_cleanup,
    handle_clear_removal_thread_cleanup,
    handle_clear_removal_waitlist_role_cleanup,
    handle_extend_waitlist_thread_delete_after,
    handle_record_application_activity,
    handle_record_application_keepalive,
    handle_update_application_card_delivery,
    handle_update_application_thread_messages,
)
from data.guild_applications.application_mutations.waitlist import (
    handle_confirm_application_waitlist,
    handle_create_manual_waitlist_application,
    handle_offer_application_waitlist,
    handle_record_waitlist_reminder_sent,
    handle_reorder_guild_waitlist,
    handle_transition_application_to_manual_waitlist,
)
from data.guild_applications.config_mutations.guilds import (
    handle_register_application_guild,
    handle_update_application_guild,
)
from data.guild_applications.config_mutations.removal import (
    handle_remove_application_guild,
    handle_reset_server_application_config,
)
from data.guild_applications.config_mutations.roles_and_questions import (
    handle_replace_application_guild_questions,
    handle_update_application_guild_roles,
)
from data.guild_applications.config_mutations.server_config import (
    handle_update_server_application_config,
)
from data.guild_applications.models import (
    GuildApplication,
    ServerApplicationConfig,
    ServerApplicationGuild,
)
from data.guild_applications.types import (
    AttachDecisionThreadResult,
    ManualWaitlistResult,
    OfferWaitlistResult,
    RegisterApplicationGuildResult,
    RemoveApplicationGuildResult,
    ReorderWaitlistResult,
    ResetServerApplicationConfigResult,
    ResolveApplicationResult,
)
from domain.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from domain.classicrank.models import ClassicRankGuild
from domain.guild_applications.constants import (
    ACTIVE_GUILD_APPLICATION_STATUSES,
    SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES,
    GuildApplicationDraftStep,
    GuildApplicationResolutionReason,
    GuildApplicationStatus,
)
from utils.types import UNSET, UnsetType


async def update_server_application_config(
    *,
    server_id: int,
    curr_time: datetime,
    landing_channel_id: int | UnsetType | None = UNSET,
    waitlist_status_channel_id: int | UnsetType | None = UNSET,
    waitlist_status_message_id: int | UnsetType | None = UNSET,
    waitlist_role_id: int | UnsetType | None = UNSET,
) -> ServerApplicationConfig:
    """Creates or updates server-level guild applications settings.

    Args:
        server_id: Discord server snowflake ID.
        curr_time: Current UTC timestamp written to config timestamps.
        landing_channel_id: Immutable Landing Channel snowflake ID (`None -> id` only), or `UNSET`.
        waitlist_status_channel_id: Immutable Waitlist Status Channel ID (`None -> id` only), or `UNSET`.
        waitlist_status_message_id: Persistent Waitlist Status Card message ID, or `UNSET`.
        waitlist_role_id: Mutable/clearable server-wide Waitlist Role ID, or `UNSET`.

    Returns:
        The persisted `ServerApplicationConfig` with nested guilds, roles, and questions loaded.

    Raises:
        GuildApplicationChannelImmutableError: If a bound `landing_channel_id` or
            `waitlist_status_channel_id` is changed or cleared.
        GuildApplicationChannelConflictError: If `landing_channel_id` and `waitlist_status_channel_id`
            overlap each other or collide with any registered guild's stateful channel slot.
        GuildApplicationWaitlistRoleConflictError: If `waitlist_role_id` matches any registered guild's
            accept/reject role lists.
        ValueError: If `waitlist_status_message_id` is set without `waitlist_status_channel_id`.
    """
    return await handle_update_server_application_config(
        server_id=server_id,
        curr_time=curr_time,
        landing_channel_id=landing_channel_id,
        waitlist_status_channel_id=waitlist_status_channel_id,
        waitlist_status_message_id=waitlist_status_message_id,
        waitlist_role_id=waitlist_role_id,
    )


async def register_application_guild(
    *,
    server_id: int,
    guild: ClassicRankGuild,
    curr_time: datetime,
) -> RegisterApplicationGuildResult:
    """Upserts a ClassicRank guild record and registers it under a server's applications hub.

    Args:
        server_id: Discord server snowflake ID.
        guild: Verified ClassicRank guild metadata (and optional roster) to persist.
        curr_time: Current UTC timestamp written to guild and config timestamps.

    Returns:
        A `RegisterApplicationGuildResult` with the reloaded server config and created guild.

    Raises:
        DuplicateRecordError: If the guild is already registered for `server_id`.
        GuildApplicationsGuildCapacityError: If `server_id` already has the maximum number of guilds.
    """
    return await handle_register_application_guild(
        server_id=server_id,
        guild=guild,
        curr_time=curr_time,
    )


async def update_application_guild(
    *,
    server_id: int,
    guild_config_id: int,
    curr_time: datetime,
    is_paused: bool | UnsetType = UNSET,
    description: str | UnsetType | None = UNSET,
    open_channel_id: int | UnsetType | None = UNSET,
    waitlist_channel_id: int | UnsetType | None = UNSET,
    archive_channel_id: int | UnsetType | None = UNSET,
    threads_parent_channel_id: int | UnsetType | None = UNSET,
    welcome_channel_id: int | UnsetType | None = UNSET,
    show_waitlist_position: bool | UnsetType = UNSET,
    require_timezone: bool | UnsetType = UNSET,
    require_character: bool | UnsetType = UNSET,
    min_character_level: int | UnsetType | None = UNSET,
    require_preferred_name: bool | UnsetType = UNSET,
    welcome_message: str | UnsetType | None = UNSET,
    rejection_message: str | UnsetType | None = UNSET,
    launcher_message_id: int | UnsetType | None = UNSET,
    dashboard_message_id: int | UnsetType | None = UNSET,
    waitlist_index_message_id: int | UnsetType | None = UNSET,
) -> ServerApplicationGuild | None:
    """Partially updates settings on a registered guild config, enforcing channel immutability.

    Args:
        server_id: Discord server snowflake ID.
        guild_config_id: Surrogate ID of the guild config row.
        curr_time: Current UTC timestamp written to guild and parent config timestamps.
        is_paused: Whether recruitment is paused for this guild.
        description: Optional launcher description (`None` clears, `UNSET` preserves).
        open_channel_id: Immutable Open Applications channel ID (`None -> id` only).
        waitlist_channel_id: Immutable Waitlist channel ID (`None -> id` only).
        archive_channel_id: Immutable Archive channel ID (shareable across guilds, `None -> id` only).
        threads_parent_channel_id: Immutable dedicated Threads Parent channel ID (`None -> id` only).
        welcome_channel_id: Mutable/clearable Welcome Channel ID.
        show_waitlist_position: Whether waitlisted applicants see their numeric rank.
        require_timezone: Whether applicants must confirm a timezone.
        require_character: Whether applicants must verify a ClassicRank character.
        min_character_level: Optional positive minimum character level (cleared when character disabled).
        require_preferred_name: Whether applicants must confirm a preferred name.
        welcome_message: Optional Welcome template (`None` clears).
        rejection_message: Optional Rejection template (`None` clears).
        launcher_message_id: Tracked Landing Channel launcher message ID.
        dashboard_message_id: Tracked Open Applications dashboard message ID.
        waitlist_index_message_id: Tracked Waitlist Index Board message ID.

    Returns:
        The updated `ServerApplicationGuild`, or `None` if no matching guild exists.

    Raises:
        GuildApplicationChannelImmutableError: If a bound stateful channel slot is changed or cleared.
        GuildApplicationChannelConflictError: If a newly assigned stateful channel collides with a
            server-level channel, a sibling slot on the same guild, or another guild's non-shareable
            stateful channel.
        ValueError: If `min_character_level` is set when effective `require_character` is `False`.
    """
    return await handle_update_application_guild(
        server_id=server_id,
        guild_config_id=guild_config_id,
        curr_time=curr_time,
        is_paused=is_paused,
        description=description,
        open_channel_id=open_channel_id,
        waitlist_channel_id=waitlist_channel_id,
        archive_channel_id=archive_channel_id,
        threads_parent_channel_id=threads_parent_channel_id,
        welcome_channel_id=welcome_channel_id,
        show_waitlist_position=show_waitlist_position,
        require_timezone=require_timezone,
        require_character=require_character,
        min_character_level=min_character_level,
        require_preferred_name=require_preferred_name,
        welcome_message=welcome_message,
        rejection_message=rejection_message,
        launcher_message_id=launcher_message_id,
        dashboard_message_id=dashboard_message_id,
        waitlist_index_message_id=waitlist_index_message_id,
    )


async def update_application_guild_roles(
    *,
    server_id: int,
    guild_config_id: int,
    curr_time: datetime,
    accept_add_role_ids: Iterable[int] | UnsetType = UNSET,
    accept_remove_role_ids: Iterable[int] | UnsetType = UNSET,
    reject_add_role_ids: Iterable[int] | UnsetType = UNSET,
    reject_remove_role_ids: Iterable[int] | UnsetType = UNSET,
) -> ServerApplicationGuild | None:
    """Replaces one or more accept/reject role action lists for a guild.

    Args:
        server_id: Discord server snowflake ID.
        guild_config_id: Surrogate ID of the guild config row.
        curr_time: Current UTC timestamp written to role, guild, and config timestamps.
        accept_add_role_ids: Replacement role IDs added on accept (or `UNSET`).
        accept_remove_role_ids: Replacement role IDs removed on accept (or `UNSET`).
        reject_add_role_ids: Replacement role IDs added on reject (or `UNSET`).
        reject_remove_role_ids: Replacement role IDs removed on reject (or `UNSET`).

    Returns:
        The updated `ServerApplicationGuild`, or `None` if no matching guild exists.

    Raises:
        GuildApplicationRoleCapacityError: If any role action list exceeds the per-action limit.
        GuildApplicationRoleOverlapError: If the same role appears in both add and remove lists for
            either accept or reject outcomes.
        GuildApplicationWaitlistRoleConflictError: If any configured role matches the server-wide
            `waitlist_role_id`.
    """
    return await handle_update_application_guild_roles(
        server_id=server_id,
        guild_config_id=guild_config_id,
        curr_time=curr_time,
        accept_add_role_ids=accept_add_role_ids,
        accept_remove_role_ids=accept_remove_role_ids,
        reject_add_role_ids=reject_add_role_ids,
        reject_remove_role_ids=reject_remove_role_ids,
    )


async def replace_application_guild_questions(
    *,
    server_id: int,
    guild_config_id: int,
    prompts: Sequence[str],
    curr_time: datetime,
) -> ServerApplicationGuild | None:
    """Replaces a guild's ordered application prompts, bumping `questions_revision` when changed.

    Args:
        server_id: Discord server snowflake ID.
        guild_config_id: Surrogate ID of the guild config row.
        prompts: Ordered sequence of 0 to 50 prompt strings.
        curr_time: Current UTC timestamp written to question, guild, and config timestamps.

    Returns:
        The updated `ServerApplicationGuild`, or `None` if no matching guild exists.

    Raises:
        GuildApplicationQuestionCapacityError: If `prompts` exceeds the maximum allowed question count.
    """
    return await handle_replace_application_guild_questions(
        server_id=server_id,
        guild_config_id=guild_config_id,
        prompts=prompts,
        curr_time=curr_time,
    )


async def remove_application_guild(
    *,
    server_id: int,
    guild_config_id: int,
    curr_time: datetime,
) -> RemoveApplicationGuildResult | None:
    """Transitions active applications to `guild_removed`, removes the guild config, and syncs caches.

    Args:
        server_id: Discord server snowflake ID.
        guild_config_id: Surrogate ID of the guild config row to remove.
        curr_time: Current UTC timestamp written to transitioned rows and parent config.

    Returns:
        A `RemoveApplicationGuildResult` snapshot, or `None` if no matching guild exists.
    """
    return await handle_remove_application_guild(
        server_id=server_id,
        guild_config_id=guild_config_id,
        curr_time=curr_time,
    )


async def reset_server_application_config(
    *,
    server_id: int,
    curr_time: datetime,
) -> ResetServerApplicationConfigResult | None:
    """Transitions all active applications to `guild_removed`, deletes server config, and syncs caches.

    Args:
        server_id: Discord server snowflake ID.
        curr_time: Current UTC timestamp written to transitioned rows.

    Returns:
        A `ResetServerApplicationConfigResult` snapshot, or `None` if no config exists.
    """
    return await handle_reset_server_application_config(
        server_id=server_id,
        curr_time=curr_time,
    )


async def create_draft_application(
    *,
    guild_config_id: int,
    server_id: int,
    normalized_guild_name: str,
    guild_name_snapshot: str,
    applicant_user_id: int,
    curr_time: datetime,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    draft_step: GuildApplicationDraftStep | str | None = GuildApplicationDraftStep.AWAITING_PREREQS,
    req_timezone_snapshot: bool = False,
    req_character_snapshot: bool = False,
    min_character_level_snapshot: int | None = None,
    req_preferred_name_snapshot: bool = False,
    applicant_username_snapshot: str | None = None,
    applicant_display_name_snapshot: str | None = None,
) -> GuildApplication:
    """Reserves a new `draft` guild application and indexes it for member-leave lookups.

    Args:
        guild_config_id: Surrogate ID of the target guild config row.
        server_id: Discord server snowflake ID.
        normalized_guild_name: Case-insensitive NFC-normalized guild name key.
        guild_name_snapshot: Display guild name captured at application creation.
        applicant_user_id: Discord user snowflake ID of the applicant.
        curr_time: Current UTC timestamp written to activity and audit timestamps.
        world: ClassicRank world identifier (defaults to `windia`).
        draft_step: Initial draft workflow step (defaults to `AWAITING_PREREQS`).
        req_timezone_snapshot: Whether the guild required timezone confirmation at creation.
        req_character_snapshot: Whether the guild required character verification at creation.
        min_character_level_snapshot: Optional minimum character level captured at creation.
        req_preferred_name_snapshot: Whether the guild required a preferred name at creation.
        applicant_username_snapshot: Optional Discord username snapshot of the applicant.
        applicant_display_name_snapshot: Optional Discord display name snapshot of the applicant.

    Returns:
        The newly created `draft` `GuildApplication` row.

    Raises:
        GuildApplicationGuildConfigNotFoundError: If no guild config matches the given ID and key.
        ActiveGuildApplicationExistsError: If the applicant already has an active application
            for the same guild in `server_id`.
    """
    return await handle_create_draft_application(
        guild_config_id=guild_config_id,
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        guild_name_snapshot=guild_name_snapshot,
        applicant_user_id=applicant_user_id,
        curr_time=curr_time,
        world=world,
        draft_step=draft_step,
        req_timezone_snapshot=req_timezone_snapshot,
        req_character_snapshot=req_character_snapshot,
        min_character_level_snapshot=min_character_level_snapshot,
        req_preferred_name_snapshot=req_preferred_name_snapshot,
        applicant_username_snapshot=applicant_username_snapshot,
        applicant_display_name_snapshot=applicant_display_name_snapshot,
    )


async def attach_draft_thread(
    *,
    server_id: int,
    application_id: int,
    thread_id: int,
    curr_time: datetime,
    promote_to_open: bool = False,
    prereqs_launcher_message_id: int | None = None,
    questions_message_id: int | None = None,
    questions_revision_snapshot: int | None = None,
    questions_snapshot: Sequence[dict[str, Any]] | None = None,
    timezone_snapshot: str | None = None,
    transcript_filename: str | None = None,
    questions_answers_snapshot: Sequence[dict[str, Any]] | None = None,
    thread_status_message_id: int | None = None,
) -> GuildApplication | None:
    """Attaches a newly created Discord thread to a threadless `draft`, optionally promoting it to `open`.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        thread_id: Discord thread snowflake ID to attach.
        curr_time: Current UTC timestamp written to activity, submission (when promoted), and audit fields.
        promote_to_open: When `True`, transitions the row directly to `open`, clears `draft_step`,
            sets `submitted_at` and `last_keepalive_at`, and bumps `card_revision`.
        prereqs_launcher_message_id: Optional prerequisite launcher message ID inside the thread.
        questions_message_id: Optional questions message ID inside the thread.
        questions_revision_snapshot: Optional guild `questions_revision` captured for the snapshot.
        questions_snapshot: Optional list of question dictionaries presented to the applicant.
        timezone_snapshot: Optional confirmed timezone string snapshot.
        transcript_filename: Optional transcript filename generated on submission.
        questions_answers_snapshot: Optional list of question/answer dictionaries captured on submission.
        thread_status_message_id: Optional pinned status message ID inside the thread.

    Returns:
        The updated `GuildApplication` row, or `None` if the row does not exist, is not in `draft`,
        or already has a `thread_id`.

    Raises:
        GuildApplicationThreadAlreadyAssignedError: If `thread_id` is already linked to another application.
    """
    return await handle_attach_draft_thread(
        server_id=server_id,
        application_id=application_id,
        thread_id=thread_id,
        curr_time=curr_time,
        promote_to_open=promote_to_open,
        prereqs_launcher_message_id=prereqs_launcher_message_id,
        questions_message_id=questions_message_id,
        questions_revision_snapshot=questions_revision_snapshot,
        questions_snapshot=questions_snapshot,
        timezone_snapshot=timezone_snapshot,
        transcript_filename=transcript_filename,
        questions_answers_snapshot=questions_answers_snapshot,
        thread_status_message_id=thread_status_message_id,
    )


async def update_draft_progress(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
    touch_activity: bool = True,
    draft_step: GuildApplicationDraftStep | str | UnsetType | None = UNSET,
    timezone_confirmed: bool | UnsetType = UNSET,
    character_confirmed: bool | UnsetType = UNSET,
    preferred_name_confirmed: bool | UnsetType = UNSET,
    prereqs_launcher_message_id: int | UnsetType | None = UNSET,
    questions_revision_snapshot: int | UnsetType | None = UNSET,
    questions_snapshot: Sequence[dict[str, Any]] | UnsetType | None = UNSET,
    questions_message_id: int | UnsetType | None = UNSET,
    timezone_snapshot: str | UnsetType | None = UNSET,
    character_snapshot: dict[str, Any] | UnsetType | None = UNSET,
    preferred_name_snapshot: str | UnsetType | None = UNSET,
    applicant_username_snapshot: str | UnsetType | None = UNSET,
    applicant_display_name_snapshot: str | UnsetType | None = UNSET,
) -> GuildApplication | None:
    """Updates prerequisite flags, snapshots, or message pointers on a `draft` application.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        curr_time: Current UTC timestamp written to `updated_at` (and `last_activity_at` if enabled).
        touch_activity: When `True` (default), updates `last_activity_at` to `curr_time`.
        draft_step: New draft workflow step, `None` to clear, or `UNSET` to leave unchanged.
        timezone_confirmed: Updated timezone confirmation flag, or `UNSET`.
        character_confirmed: Updated character confirmation flag, or `UNSET`.
        preferred_name_confirmed: Updated preferred-name confirmation flag, or `UNSET`.
        prereqs_launcher_message_id: Prerequisite launcher message ID, `None` to clear, or `UNSET`.
        questions_revision_snapshot: Guild `questions_revision` snapshot, `None` to clear, or `UNSET`.
        questions_snapshot: Question list snapshot, `None` to clear, or `UNSET`.
        questions_message_id: Questions message ID, `None` to clear, or `UNSET`.
        timezone_snapshot: Timezone string snapshot, `None` to clear, or `UNSET`.
        character_snapshot: Verified character dictionary snapshot, `None` to clear, or `UNSET`.
        preferred_name_snapshot: Preferred name snapshot, `None` to clear, or `UNSET`.
        applicant_username_snapshot: Applicant Discord username snapshot, `None` to clear, or `UNSET`.
        applicant_display_name_snapshot: Applicant display name snapshot, `None` to clear, or `UNSET`.

    Returns:
        The updated `GuildApplication` row, or `None` if the row does not exist or is not in `draft`.
    """
    return await handle_update_draft_progress(
        server_id=server_id,
        application_id=application_id,
        curr_time=curr_time,
        touch_activity=touch_activity,
        draft_step=draft_step,
        timezone_confirmed=timezone_confirmed,
        character_confirmed=character_confirmed,
        preferred_name_confirmed=preferred_name_confirmed,
        prereqs_launcher_message_id=prereqs_launcher_message_id,
        questions_revision_snapshot=questions_revision_snapshot,
        questions_snapshot=questions_snapshot,
        questions_message_id=questions_message_id,
        timezone_snapshot=timezone_snapshot,
        character_snapshot=character_snapshot,
        preferred_name_snapshot=preferred_name_snapshot,
        applicant_username_snapshot=applicant_username_snapshot,
        applicant_display_name_snapshot=applicant_display_name_snapshot,
    )


async def submit_draft_application(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
    questions_answers_snapshot: Sequence[dict[str, Any]] | None = None,
    transcript_filename: str | None = None,
    timezone_snapshot: str | UnsetType | None = UNSET,
    character_snapshot: dict[str, Any] | UnsetType | None = UNSET,
    preferred_name_snapshot: str | UnsetType | None = UNSET,
    applicant_username_snapshot: str | UnsetType | None = UNSET,
    applicant_display_name_snapshot: str | UnsetType | None = UNSET,
    thread_status_message_id: int | UnsetType | None = UNSET,
) -> GuildApplication | None:
    """Promotes a `draft` application to `open`, initializing keepalive and bumping `card_revision`.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        curr_time: Current UTC timestamp written to `submitted_at`, `last_keepalive_at`,
            `last_activity_at`, and `updated_at`.
        questions_answers_snapshot: Optional list of submitted question/answer dictionaries.
        transcript_filename: Optional transcript filename recorded for the submission.
        timezone_snapshot: Optional timezone string snapshot (`UNSET` leaves existing value).
        character_snapshot: Optional verified character snapshot (`UNSET` leaves existing value).
        preferred_name_snapshot: Optional preferred name snapshot (`UNSET` leaves existing value).
        applicant_username_snapshot: Optional applicant username snapshot (`UNSET` leaves existing value).
        applicant_display_name_snapshot: Optional applicant display name snapshot (`UNSET` leaves existing value).
        thread_status_message_id: Optional thread status message ID (`UNSET` leaves existing value).

    Returns:
        The promoted `open` `GuildApplication` row, or `None` if the row does not exist or is not in `draft`.
    """
    return await handle_submit_draft_application(
        server_id=server_id,
        application_id=application_id,
        curr_time=curr_time,
        questions_answers_snapshot=questions_answers_snapshot,
        transcript_filename=transcript_filename,
        timezone_snapshot=timezone_snapshot,
        character_snapshot=character_snapshot,
        preferred_name_snapshot=preferred_name_snapshot,
        applicant_username_snapshot=applicant_username_snapshot,
        applicant_display_name_snapshot=applicant_display_name_snapshot,
        thread_status_message_id=thread_status_message_id,
    )


async def set_application_edit_prompt(
    *,
    server_id: int,
    application_id: int,
    edit_prompt_message_id: int | None,
    curr_time: datetime,
    expected_edit_prompt_message_id: int | UnsetType | None = UNSET,
) -> GuildApplication | None:
    """Sets or clears `edit_prompt_message_id` on an active submitted application.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        edit_prompt_message_id: Message ID of the active `Edit Answers` prompt, or `None` to clear it.
        curr_time: Current UTC timestamp written to `updated_at`.
        expected_edit_prompt_message_id: Optional optimistic guard requiring the current prompt ID
            to match before updating (`UNSET` skips the guard and makes the write retryable).

    Returns:
        The updated `GuildApplication` row, or `None` if the row is missing, is not in an active
        submitted status, fails the optimistic guard, or is an unsubmitted manual waitlist row
        (`submitted_at is None`) when setting a non-null prompt ID. Clearing (`None`) remains allowed
        on unsubmitted manual waitlist rows.
    """
    return await handle_set_application_edit_prompt(
        server_id=server_id,
        application_id=application_id,
        edit_prompt_message_id=edit_prompt_message_id,
        curr_time=curr_time,
        expected_edit_prompt_message_id=expected_edit_prompt_message_id,
    )


async def update_submitted_answers(
    *,
    server_id: int,
    application_id: int,
    expected_edit_prompt_message_id: int,
    questions_answers_snapshot: Sequence[dict[str, Any]],
    curr_time: datetime,
    require_open_thread: bool = True,
    transcript_filename: str | UnsetType | None = UNSET,
    applicant_username_snapshot: str | UnsetType | None = UNSET,
    applicant_display_name_snapshot: str | UnsetType | None = UNSET,
) -> GuildApplication | None:
    """Commits revised answers on an active submitted application and bumps `card_revision`.

    Clears `edit_prompt_message_id`, records `answers_edited_at`, updates `last_activity_at`,
    and sets `card_resend_pending = True`.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        expected_edit_prompt_message_id: Optimistic guard matching the active `Edit Answers` prompt ID.
        questions_answers_snapshot: Replacement list of submitted question/answer dictionaries.
        curr_time: Current UTC timestamp written to edit, activity, and audit timestamps.
        require_open_thread: When `True` (default), refuses the update if `thread_id` is `None`.
        transcript_filename: Replacement transcript filename, `None` to clear, or `UNSET`.
        applicant_username_snapshot: Updated applicant username snapshot, `None` to clear, or `UNSET`.
        applicant_display_name_snapshot: Updated applicant display name snapshot, `None` to clear, or `UNSET`.

    Returns:
        The updated `GuildApplication` row, or `None` if the row is missing, is not in an active
        submitted status, has `submitted_at is None`, does not match `expected_edit_prompt_message_id`,
        or lacks a thread when `require_open_thread` is `True`.
    """
    return await handle_update_submitted_answers(
        server_id=server_id,
        application_id=application_id,
        expected_edit_prompt_message_id=expected_edit_prompt_message_id,
        questions_answers_snapshot=questions_answers_snapshot,
        curr_time=curr_time,
        require_open_thread=require_open_thread,
        transcript_filename=transcript_filename,
        applicant_username_snapshot=applicant_username_snapshot,
        applicant_display_name_snapshot=applicant_display_name_snapshot,
    )


async def offer_application_waitlist(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
    waitlist_prompt_message_id: int | UnsetType | None = UNSET,
    thread_status_message_id: int | UnsetType | None = UNSET,
) -> OfferWaitlistResult | None:
    """Moves an `open` application into `waitlist_pending` at the end of the waitlist.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        curr_time: Current UTC timestamp written to offer, keepalive, activity, and audit timestamps.
        waitlist_prompt_message_id: Waitlist confirmation prompt message ID, `None` to clear, or `UNSET`.
        thread_status_message_id: Thread status message ID, `None` to clear, or `UNSET`.

    Returns:
        An `OfferWaitlistResult` containing the updated row and new waitlist total, or `None` if
        the row does not exist or is not in `open` status.

    Raises:
        GuildApplicationWaitlistCapacityError: If the guild waitlist is already at capacity.
    """
    return await handle_offer_application_waitlist(
        server_id=server_id,
        application_id=application_id,
        curr_time=curr_time,
        waitlist_prompt_message_id=waitlist_prompt_message_id,
        thread_status_message_id=thread_status_message_id,
    )


async def confirm_application_waitlist(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
    waitlist_prompt_message_id: int | UnsetType | None = UNSET,
    thread_status_message_id: int | UnsetType | None = UNSET,
    thread_delete_after: datetime | None = None,
    assigned_waitlist_role_id: int | None = None,
) -> GuildApplication | None:
    """Transitions a `waitlist_pending` application into confirmed `waitlisted` status.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        curr_time: Current UTC timestamp written to `last_activity_at` and `updated_at`.
        waitlist_prompt_message_id: Waitlist prompt message ID, `None` to clear, or `UNSET`.
        thread_status_message_id: Thread status message ID, `None` to clear, or `UNSET`.
        thread_delete_after: Optional thread auto-deletion timestamp, applied only when the row
            currently has a `thread_id`.
        assigned_waitlist_role_id: Optional Discord role ID recorded as assigned for waitlist tracking.

    Returns:
        The updated `waitlisted` `GuildApplication` row, or `None` if the row does not exist or is
        not in `waitlist_pending` status.
    """
    return await handle_confirm_application_waitlist(
        server_id=server_id,
        application_id=application_id,
        curr_time=curr_time,
        waitlist_prompt_message_id=waitlist_prompt_message_id,
        thread_status_message_id=thread_status_message_id,
        thread_delete_after=thread_delete_after,
        assigned_waitlist_role_id=assigned_waitlist_role_id,
    )


async def create_manual_waitlist_application(
    *,
    guild_config_id: int,
    server_id: int,
    normalized_guild_name: str,
    guild_name_snapshot: str,
    applicant_user_id: int,
    waitlist_added_by_user_id: int,
    curr_time: datetime,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    waitlist_note: str | None = None,
    assigned_waitlist_role_id: int | None = None,
    timezone_snapshot: str | None = None,
    character_snapshot: dict[str, Any] | None = None,
    preferred_name_snapshot: str | None = None,
    applicant_username_snapshot: str | None = None,
    applicant_display_name_snapshot: str | None = None,
) -> ManualWaitlistResult:
    """Creates a threadless manual `waitlisted` application record at the end of the waitlist.

    Checks duplicate active membership before waitlist capacity so full waitlists still report
    duplicate applicants. Persists `is_manual_waitlist = True`, `submitted_at = None`,
    `thread_id = None`, and `card_revision = 1`, then updates `ActiveApplicantIndex`.

    Args:
        guild_config_id: Surrogate ID of the target guild config row.
        server_id: Discord server snowflake ID.
        normalized_guild_name: Case-insensitive NFC-normalized guild name key.
        guild_name_snapshot: Display guild name captured at creation.
        applicant_user_id: Discord user snowflake ID of the waitlisted user.
        waitlist_added_by_user_id: Discord user snowflake ID of the admin who added the entry.
        curr_time: Current UTC timestamp written to waitlist, activity, and audit timestamps.
        world: ClassicRank world identifier (defaults to `windia`).
        waitlist_note: Optional internal note attached to the manual waitlist entry.
        assigned_waitlist_role_id: Optional Discord role ID recorded as assigned for waitlist tracking.
        timezone_snapshot: Optional timezone string snapshot for the applicant.
        character_snapshot: Optional character dictionary snapshot (verified ClassicRank or unverified manual snapshot).
        preferred_name_snapshot: Optional preferred name snapshot.
        applicant_username_snapshot: Optional applicant Discord username snapshot.
        applicant_display_name_snapshot: Optional applicant display name snapshot.

    Returns:
        A `ManualWaitlistResult` containing the created row, new waitlist total, and
        `previous_status = None`.

    Raises:
        GuildApplicationGuildConfigNotFoundError: If no guild config matches the given ID and key.
        ActiveGuildApplicationExistsError: If the user already has an active application for the guild.
        GuildApplicationWaitlistCapacityError: If the guild waitlist is already at capacity.
    """
    return await handle_create_manual_waitlist_application(
        guild_config_id=guild_config_id,
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        guild_name_snapshot=guild_name_snapshot,
        applicant_user_id=applicant_user_id,
        waitlist_added_by_user_id=waitlist_added_by_user_id,
        curr_time=curr_time,
        world=world,
        waitlist_note=waitlist_note,
        assigned_waitlist_role_id=assigned_waitlist_role_id,
        timezone_snapshot=timezone_snapshot,
        character_snapshot=character_snapshot,
        preferred_name_snapshot=preferred_name_snapshot,
        applicant_username_snapshot=applicant_username_snapshot,
        applicant_display_name_snapshot=applicant_display_name_snapshot,
    )


async def transition_application_to_manual_waitlist(
    *,
    server_id: int,
    application_id: int,
    waitlist_added_by_user_id: int,
    curr_time: datetime,
    waitlist_note: str | None = None,
    assigned_waitlist_role_id: int | None = None,
    thread_delete_after: datetime | None = None,
    timezone_snapshot: str | UnsetType | None = UNSET,
    character_snapshot: dict[str, Any] | UnsetType | None = UNSET,
    preferred_name_snapshot: str | UnsetType | None = UNSET,
    applicant_username_snapshot: str | UnsetType | None = UNSET,
    applicant_display_name_snapshot: str | UnsetType | None = UNSET,
) -> ManualWaitlistResult | None:
    """Transitions an existing `draft` or `open` application directly into confirmed `waitlisted` status.

    Marks `is_manual_waitlist = True`, clears `draft_step`, `edit_prompt_message_id`, and
    `waitlist_reminder_sent_at`, sets `thread_delete_after` only when a thread is attached, and
    bumps `card_revision`.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        waitlist_added_by_user_id: Discord user snowflake ID of the admin who moved the entry.
        curr_time: Current UTC timestamp written to waitlist, activity, and audit timestamps.
        waitlist_note: Optional internal note attached to the manual waitlist entry.
        assigned_waitlist_role_id: Optional Discord role ID recorded as assigned for waitlist tracking.
        thread_delete_after: Optional thread auto-deletion timestamp, applied only when the row
            currently has a `thread_id`.
        timezone_snapshot: Timezone string snapshot, `None` to clear, or `UNSET`.
        character_snapshot: Character dictionary snapshot, `None` to clear, or `UNSET`.
        preferred_name_snapshot: Preferred name snapshot, `None` to clear, or `UNSET`.
        applicant_username_snapshot: Applicant username snapshot, `None` to clear, or `UNSET`.
        applicant_display_name_snapshot: Applicant display name snapshot, `None` to clear, or `UNSET`.

    Returns:
        A `ManualWaitlistResult` with the updated row, new waitlist total, and prior status, or
        `None` if the row does not exist or is not in `draft` or `open` status.

    Raises:
        GuildApplicationWaitlistCapacityError: If the guild waitlist is already at capacity.
    """
    return await handle_transition_application_to_manual_waitlist(
        server_id=server_id,
        application_id=application_id,
        waitlist_added_by_user_id=waitlist_added_by_user_id,
        curr_time=curr_time,
        waitlist_note=waitlist_note,
        assigned_waitlist_role_id=assigned_waitlist_role_id,
        thread_delete_after=thread_delete_after,
        timezone_snapshot=timezone_snapshot,
        character_snapshot=character_snapshot,
        preferred_name_snapshot=preferred_name_snapshot,
        applicant_username_snapshot=applicant_username_snapshot,
        applicant_display_name_snapshot=applicant_display_name_snapshot,
    )


async def reorder_guild_waitlist(
    *,
    server_id: int,
    normalized_guild_name: str,
    application_id: int,
    new_position: int,
    curr_time: datetime,
    world: str = CLASSICRANK_DEFAULT_WORLD,
) -> ReorderWaitlistResult | None:
    """Moves a waitlisted application to `new_position` and shifts intermediate positions atomically.

    Args:
        server_id: Discord server snowflake ID.
        normalized_guild_name: Case-insensitive NFC-normalized guild name key.
        application_id: Primary key ID of the waitlisted application to move.
        new_position: Target 1-based position within the guild's current waitlist.
        curr_time: Current UTC timestamp written to updated rows.
        world: ClassicRank world identifier (defaults to `windia`).

    Returns:
        A `ReorderWaitlistResult` with the moved row, old/new positions, waitlist total, and
        all shifted entries (empty when `new_position` matches the existing position), or `None`
        if `application_id` is not currently waitlisted for the guild.

    Raises:
        GuildApplicationWaitlistPositionError: If `new_position` exceeds the current waitlist length.
    """
    return await handle_reorder_guild_waitlist(
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        application_id=application_id,
        new_position=new_position,
        curr_time=curr_time,
        world=world,
    )


async def accept_guild_application(
    *,
    server_id: int,
    application_id: int,
    resolved_by_user_id: int,
    curr_time: datetime,
    admin_note: str | None = None,
    is_bypassed: bool = False,
    resolution_reason: GuildApplicationResolutionReason | str | None = None,
    thread_delete_after: datetime | None = None,
    thread_deleted_at: datetime | None = None,
    allowed_statuses: Sequence[GuildApplicationStatus | str] = ACTIVE_GUILD_APPLICATION_STATUSES,
    applicant_username_snapshot: str | UnsetType | None = UNSET,
    applicant_display_name_snapshot: str | UnsetType | None = UNSET,
) -> ResolveApplicationResult | None:
    """Accepts an active application, compacting the waitlist and syncing lookup indexes.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        resolved_by_user_id: Discord user snowflake ID of the admin accepting the application.
        curr_time: Current UTC timestamp written to `resolved_at` and `updated_at`.
        admin_note: Optional internal note attached to the acceptance.
        is_bypassed: Whether the acceptance bypassed the normal application flow.
        resolution_reason: Optional explicit resolution reason; defaults to `BYPASSED` when
            `is_bypassed` is `True` and `resolution_reason` is `None`.
        thread_delete_after: Optional thread auto-deletion timestamp, applied only when the row
            currently has a `thread_id`.
        thread_deleted_at: Optional timestamp if the thread has already been deleted.
        allowed_statuses: Statuses eligible for acceptance (defaults to all active statuses).
        applicant_username_snapshot: Applicant username snapshot, `None` to clear, or `UNSET`.
        applicant_display_name_snapshot: Applicant display name snapshot, `None` to clear, or `UNSET`.

    Returns:
        A `ResolveApplicationResult` containing the accepted row, prior status/position, and any
        compacted waitlist shifts, or `None` if the row is missing or not in `allowed_statuses`.
    """
    return await handle_accept_guild_application(
        server_id=server_id,
        application_id=application_id,
        resolved_by_user_id=resolved_by_user_id,
        curr_time=curr_time,
        admin_note=admin_note,
        is_bypassed=is_bypassed,
        resolution_reason=resolution_reason,
        thread_delete_after=thread_delete_after,
        thread_deleted_at=thread_deleted_at,
        allowed_statuses=allowed_statuses,
        applicant_username_snapshot=applicant_username_snapshot,
        applicant_display_name_snapshot=applicant_display_name_snapshot,
    )


async def create_bypassed_accepted_application(
    *,
    guild_config_id: int,
    server_id: int,
    normalized_guild_name: str,
    guild_name_snapshot: str,
    applicant_user_id: int,
    resolved_by_user_id: int,
    curr_time: datetime,
    world: str = CLASSICRANK_DEFAULT_WORLD,
    admin_note: str | None = None,
    timezone_snapshot: str | None = None,
    applicant_username_snapshot: str | None = None,
    applicant_display_name_snapshot: str | None = None,
) -> GuildApplication:
    """Records a bypassed `accepted` application when the user has no active application.

    Inserts a terminal row with `is_bypassed = True`, `resolution_reason = BYPASSED`,
    `thread_id = None`, `thread_deleted_at = curr_time`, and `card_revision = 1`.

    Args:
        guild_config_id: Surrogate ID of the target guild config row.
        server_id: Discord server snowflake ID.
        normalized_guild_name: Case-insensitive NFC-normalized guild name key.
        guild_name_snapshot: Display guild name captured at resolution.
        applicant_user_id: Discord user snowflake ID of the accepted member.
        resolved_by_user_id: Discord user snowflake ID of the admin performing the bypass.
        curr_time: Current UTC timestamp written to resolution, activity, and audit fields.
        world: ClassicRank world identifier (defaults to `windia`).
        admin_note: Optional internal note explaining the bypassed acceptance.
        timezone_snapshot: Optional timezone string snapshot for the user.
        applicant_username_snapshot: Optional applicant Discord username snapshot.
        applicant_display_name_snapshot: Optional applicant display name snapshot.

    Returns:
        The newly created terminal `accepted` `GuildApplication` row.

    Raises:
        GuildApplicationGuildConfigNotFoundError: If no guild config matches the given ID and key.
        ActiveGuildApplicationExistsError: If the user already has an active application for the guild.
    """
    return await handle_create_bypassed_accepted_application(
        guild_config_id=guild_config_id,
        server_id=server_id,
        normalized_guild_name=normalized_guild_name,
        guild_name_snapshot=guild_name_snapshot,
        applicant_user_id=applicant_user_id,
        resolved_by_user_id=resolved_by_user_id,
        curr_time=curr_time,
        world=world,
        admin_note=admin_note,
        timezone_snapshot=timezone_snapshot,
        applicant_username_snapshot=applicant_username_snapshot,
        applicant_display_name_snapshot=applicant_display_name_snapshot,
    )


async def reject_guild_application(
    *,
    server_id: int,
    application_id: int,
    resolved_by_user_id: int,
    admin_note: str,
    curr_time: datetime,
    rejection_message_override: str | None = None,
    thread_delete_after: datetime | None = None,
    thread_deleted_at: datetime | None = None,
    allowed_statuses: Sequence[GuildApplicationStatus | str] = SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES,
) -> ResolveApplicationResult | None:
    """Rejects an active application with an internal `admin_note`, compacting waitlist if needed.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        resolved_by_user_id: Discord user snowflake ID of the admin rejecting the application.
        admin_note: Required internal reason recorded for the rejection.
        curr_time: Current UTC timestamp written to `resolved_at` and `updated_at`.
        rejection_message_override: Optional custom message sent to the applicant instead of the
            guild's default rejection template.
        thread_delete_after: Optional thread auto-deletion timestamp, applied only when the row
            currently has a `thread_id`.
        thread_deleted_at: Optional timestamp if the thread has already been deleted.
        allowed_statuses: Statuses eligible for rejection (defaults to submitted active statuses).

    Returns:
        A `ResolveApplicationResult` containing the rejected row, prior status/position, and any
        compacted waitlist shifts, or `None` if the row is missing or not in `allowed_statuses`.
    """
    return await handle_reject_guild_application(
        server_id=server_id,
        application_id=application_id,
        resolved_by_user_id=resolved_by_user_id,
        admin_note=admin_note,
        curr_time=curr_time,
        rejection_message_override=rejection_message_override,
        thread_delete_after=thread_delete_after,
        thread_deleted_at=thread_deleted_at,
        allowed_statuses=allowed_statuses,
    )


async def cancel_guild_application(
    *,
    server_id: int,
    application_id: int,
    resolution_reason: GuildApplicationResolutionReason | str,
    curr_time: datetime,
    resolved_by_user_id: int | None = None,
    thread_deleted_at: datetime | None = None,
    allowed_statuses: Sequence[GuildApplicationStatus | str] = ACTIVE_GUILD_APPLICATION_STATUSES,
) -> ResolveApplicationResult | None:
    """Cancels an active application, compacting waitlist if needed and evicting lookup indexes.

    Transitions the row to `user_cancelled`, clears `thread_delete_after`, and removes it from
    both lookup indexes after commit.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        resolution_reason: Reason recorded for the cancellation.
        curr_time: Current UTC timestamp written to `resolved_at` and `updated_at`.
        resolved_by_user_id: Optional Discord user ID if cancelled on behalf of or by a specific user.
        thread_deleted_at: Optional timestamp if the thread has already been deleted.
        allowed_statuses: Statuses eligible for cancellation (defaults to all active statuses).

    Returns:
        A `ResolveApplicationResult` containing the cancelled row, prior status/position, and any
        compacted waitlist shifts, or `None` if the row is missing or not in `allowed_statuses`.
    """
    return await handle_cancel_guild_application(
        server_id=server_id,
        application_id=application_id,
        resolution_reason=resolution_reason,
        curr_time=curr_time,
        resolved_by_user_id=resolved_by_user_id,
        thread_deleted_at=thread_deleted_at,
        allowed_statuses=allowed_statuses,
    )


async def recover_application_thread(
    *,
    server_id: int,
    application_id: int,
    expected_old_thread_id: int | None,
    new_thread_id: int,
    curr_time: datetime,
    allowed_statuses: Sequence[GuildApplicationStatus | str] = (
        GuildApplicationStatus.OPEN,
        GuildApplicationStatus.WAITLIST_PENDING,
    ),
    questions_message_id: int | UnsetType | None = UNSET,
    thread_status_message_id: int | UnsetType | None = UNSET,
    waitlist_prompt_message_id: int | UnsetType | None = UNSET,
) -> GuildApplication | None:
    """Replaces a deleted thread on an active application and updates `TrackedThreadIndex`.

    Clears all message pointers belonging to the old thread before applying any newly provided
    message IDs, refreshes `last_keepalive_at` and `last_activity_at`, and bumps `card_revision`.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        expected_old_thread_id: Optimistic guard matching the current `thread_id` (or `None`).
        new_thread_id: Discord snowflake ID of the replacement thread.
        curr_time: Current UTC timestamp written to keepalive, activity, and audit fields.
        allowed_statuses: Statuses eligible for recovery (defaults to `open` and `waitlist_pending`).
        questions_message_id: Questions message ID in the new thread, `None`, or `UNSET`.
        thread_status_message_id: Status message ID in the new thread, `None`, or `UNSET`.
        waitlist_prompt_message_id: Waitlist prompt message ID in the new thread, `None`, or `UNSET`.

    Returns:
        The updated `GuildApplication` row, or `None` if the row is missing, is not in
        `allowed_statuses`, or does not match `expected_old_thread_id`.

    Raises:
        GuildApplicationThreadAlreadyAssignedError: If `new_thread_id` is already linked to another application.
    """
    return await handle_recover_application_thread(
        server_id=server_id,
        application_id=application_id,
        expected_old_thread_id=expected_old_thread_id,
        new_thread_id=new_thread_id,
        curr_time=curr_time,
        allowed_statuses=allowed_statuses,
        questions_message_id=questions_message_id,
        thread_status_message_id=thread_status_message_id,
        waitlist_prompt_message_id=waitlist_prompt_message_id,
    )


async def clear_active_application_thread(
    *,
    server_id: int,
    application_id: int,
    expected_thread_id: int,
    curr_time: datetime,
    allowed_statuses: Sequence[GuildApplicationStatus | str] = SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES,
    bump_card_revision: bool = False,
) -> GuildApplication | None:
    """Clears a missing `thread_id` from an active submitted application while keeping it active-indexed.

    Also clears `thread_delete_after` and all thread-scoped message pointers.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        expected_thread_id: Optimistic guard matching the currently stored `thread_id`.
        curr_time: Current UTC timestamp written to `updated_at`.
        allowed_statuses: Statuses eligible for clearing (defaults to submitted active statuses).
        bump_card_revision: When `True`, increments `card_revision` to trigger a card refresh.

    Returns:
        The updated `GuildApplication` row, or `None` if the row is missing, is not in
        `allowed_statuses`, or does not match `expected_thread_id`.
    """
    return await handle_clear_active_application_thread(
        server_id=server_id,
        application_id=application_id,
        expected_thread_id=expected_thread_id,
        curr_time=curr_time,
        allowed_statuses=allowed_statuses,
        bump_card_revision=bump_card_revision,
    )


async def mark_application_thread_deleted(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
    expected_thread_id: int | UnsetType | None = UNSET,
    bump_card_revision: bool = True,
) -> GuildApplication | None:
    """Marks a terminal application's thread deleted and removes it from both lookup indexes.

    Clears `thread_delete_after` and records `thread_deleted_at = curr_time`.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        curr_time: Current UTC timestamp written to `thread_deleted_at` and `updated_at`.
        expected_thread_id: Optional optimistic guard matching the current `thread_id`
            (`UNSET` skips the guard).
        bump_card_revision: When `True` (default), increments `card_revision`.

    Returns:
        The updated `GuildApplication` row, or `None` if the row is missing, is not in a terminal
        status, already has `thread_deleted_at` set, or fails `expected_thread_id`.
    """
    return await handle_mark_application_thread_deleted(
        server_id=server_id,
        application_id=application_id,
        curr_time=curr_time,
        expected_thread_id=expected_thread_id,
        bump_card_revision=bump_card_revision,
    )


async def attach_decision_thread(
    *,
    server_id: int,
    application_id: int,
    thread_id: int,
    thread_delete_after: datetime,
    curr_time: datetime,
) -> AttachDecisionThreadResult | None:
    """Attaches a decision thread to an `accepted`/`rejected` row unless the applicant re-applied.

    If an active application now exists for the same user and guild, marks `thread_deleted_at`
    without attaching the stale thread.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the resolved application.
        thread_id: Discord snowflake ID of the decision thread to attach.
        thread_delete_after: Scheduled UTC auto-deletion timestamp for the decision thread.
        curr_time: Current UTC timestamp written to `updated_at` (or `thread_deleted_at` if blocked).

    Returns:
        An `AttachDecisionThreadResult` indicating whether the thread was attached or blocked by
        re-application, or `None` if the row is missing, is not in `accepted`/`rejected`, already
        has a `thread_id`, or already has `thread_deleted_at` set.

    Raises:
        GuildApplicationThreadAlreadyAssignedError: If `thread_id` is already linked to another application.
    """
    return await handle_attach_decision_thread(
        server_id=server_id,
        application_id=application_id,
        thread_id=thread_id,
        thread_delete_after=thread_delete_after,
        curr_time=curr_time,
    )


async def attach_waitlist_chat_thread(
    *,
    server_id: int,
    application_id: int,
    thread_id: int,
    thread_delete_after: datetime,
    curr_time: datetime,
) -> GuildApplication | None:
    """Attaches an on-demand `Chat` thread to a threadless `waitlisted` application.

    Updates `last_activity_at`, bumps `card_revision`, and registers the thread in lookup indexes.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the waitlisted application.
        thread_id: Discord snowflake ID of the chat thread to attach.
        thread_delete_after: Scheduled UTC auto-deletion timestamp for the chat thread.
        curr_time: Current UTC timestamp written to `last_activity_at` and `updated_at`.

    Returns:
        The updated `GuildApplication` row, or `None` if the row is missing, is not in `waitlisted`
        status, or already has a `thread_id`.

    Raises:
        GuildApplicationThreadAlreadyAssignedError: If `thread_id` is already linked to another application.
    """
    return await handle_attach_waitlist_chat_thread(
        server_id=server_id,
        application_id=application_id,
        thread_id=thread_id,
        thread_delete_after=thread_delete_after,
        curr_time=curr_time,
    )


async def update_application_card_delivery(
    *,
    server_id: int,
    application_id: int,
    expected_card_revision: int,
    card_channel_id: int | None,
    card_message_id: int | None,
    curr_time: datetime,
    clear_removal_card_cleanup_pending: bool = False,
    clear_card_resend_pending: bool = False,
) -> GuildApplication | None:
    """Persists delivered card pointers guarded by `card_revision`.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        expected_card_revision: Optimistic compare-and-swap guard matching `card_revision`.
        card_channel_id: Discord channel ID where the card message resides, or `None`.
        card_message_id: Discord message ID of the delivered card, or `None`.
        curr_time: Current UTC timestamp written to `updated_at`.
        clear_removal_card_cleanup_pending: When `True` and `status` is `guild_removed`, clears
            `removal_card_cleanup_pending`.
        clear_card_resend_pending: When `True`, clears `card_resend_pending`.

    Returns:
        The updated `GuildApplication` row, or `None` if the row does not exist or its
        `card_revision` no longer matches `expected_card_revision`.
    """
    return await handle_update_application_card_delivery(
        server_id=server_id,
        application_id=application_id,
        expected_card_revision=expected_card_revision,
        card_channel_id=card_channel_id,
        card_message_id=card_message_id,
        curr_time=curr_time,
        clear_removal_card_cleanup_pending=clear_removal_card_cleanup_pending,
        clear_card_resend_pending=clear_card_resend_pending,
    )


async def update_application_thread_messages(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
    expected_status: GuildApplicationStatus | str | None = None,
    expected_thread_id: int | UnsetType | None = UNSET,
    prereqs_launcher_message_id: int | UnsetType | None = UNSET,
    questions_message_id: int | UnsetType | None = UNSET,
    edit_prompt_message_id: int | UnsetType | None = UNSET,
    thread_status_message_id: int | UnsetType | None = UNSET,
    waitlist_prompt_message_id: int | UnsetType | None = UNSET,
) -> GuildApplication | None:
    """Updates tracked message pointers inside an application's thread with optional state guards.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        curr_time: Current UTC timestamp written to `updated_at`.
        expected_status: Optional status guard; when provided, row status must match.
        expected_thread_id: Optional thread ID guard (`UNSET` skips the guard).
        prereqs_launcher_message_id: Prerequisite launcher message ID, `None` to clear, or `UNSET`.
        questions_message_id: Questions message ID, `None` to clear, or `UNSET`.
        edit_prompt_message_id: Active `Edit Answers` prompt message ID, `None` to clear, or `UNSET`.
        thread_status_message_id: Thread status message ID, `None` to clear, or `UNSET`.
        waitlist_prompt_message_id: Waitlist prompt message ID, `None` to clear, or `UNSET`.

    Returns:
        The updated `GuildApplication` row, or `None` if the row is missing or fails either guard.
    """
    return await handle_update_application_thread_messages(
        server_id=server_id,
        application_id=application_id,
        curr_time=curr_time,
        expected_status=expected_status,
        expected_thread_id=expected_thread_id,
        prereqs_launcher_message_id=prereqs_launcher_message_id,
        questions_message_id=questions_message_id,
        edit_prompt_message_id=edit_prompt_message_id,
        thread_status_message_id=thread_status_message_id,
        waitlist_prompt_message_id=waitlist_prompt_message_id,
    )


async def record_application_activity(
    *,
    server_id: int,
    application_id: int,
    activity_at: datetime,
    curr_time: datetime,
) -> GuildApplication | None:
    """Monotonically advances `last_activity_at` to `max(existing, activity_at)`.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        activity_at: Candidate UTC activity timestamp.
        curr_time: Current UTC timestamp written to `updated_at` when `last_activity_at` advances.

    Returns:
        The `GuildApplication` row (unchanged if `activity_at <= last_activity_at`), or `None`
        if the row does not exist.
    """
    return await handle_record_application_activity(
        server_id=server_id,
        application_id=application_id,
        activity_at=activity_at,
        curr_time=curr_time,
    )


async def extend_waitlist_thread_delete_after(
    *,
    server_id: int,
    application_id: int,
    expected_thread_id: int,
    last_activity_at: datetime,
    thread_delete_after: datetime,
    curr_time: datetime,
) -> GuildApplication | None:
    """Monotonically advances `last_activity_at` and `thread_delete_after` on a `waitlisted` thread.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the waitlisted application.
        expected_thread_id: Optimistic guard matching the current `thread_id`.
        last_activity_at: Candidate UTC activity timestamp; applied only if newer than current.
        thread_delete_after: Candidate UTC auto-deletion timestamp; applied only if unset or newer.
        curr_time: Current UTC timestamp written to `updated_at` when either timestamp advances.

    Returns:
        The `GuildApplication` row (unchanged if neither timestamp advanced), or `None` if the row
        is missing, is not in `waitlisted` status, or does not match `expected_thread_id`.
    """
    return await handle_extend_waitlist_thread_delete_after(
        server_id=server_id,
        application_id=application_id,
        expected_thread_id=expected_thread_id,
        last_activity_at=last_activity_at,
        thread_delete_after=thread_delete_after,
        curr_time=curr_time,
    )


async def record_application_keepalive(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
) -> GuildApplication | None:
    """Updates `last_keepalive_at` on an `open` application.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        curr_time: Current UTC timestamp written to `last_keepalive_at` and `updated_at`.

    Returns:
        The updated `GuildApplication` row, or `None` if the row does not exist or is not in
        `open` status.
    """
    return await handle_record_application_keepalive(
        server_id=server_id,
        application_id=application_id,
        curr_time=curr_time,
    )


async def record_waitlist_reminder_sent(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
) -> GuildApplication | None:
    """Marks a `waitlist_pending` Day-5 reminder as sent once and refreshes `last_keepalive_at`.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the target application.
        curr_time: Current UTC timestamp written to `waitlist_reminder_sent_at`,
            `last_keepalive_at`, and `updated_at`.

    Returns:
        The updated `GuildApplication` row, or `None` if the row is missing, is not in
        `waitlist_pending` status, or already has `waitlist_reminder_sent_at` set.
    """
    return await handle_record_waitlist_reminder_sent(
        server_id=server_id,
        application_id=application_id,
        curr_time=curr_time,
    )


async def clear_removal_card_cleanup(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
    card_channel_id: int | UnsetType | None = UNSET,
    card_message_id: int | UnsetType | None = UNSET,
) -> GuildApplication | None:
    """Clears `removal_card_cleanup_pending` on a `guild_removed` row.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the removed application.
        curr_time: Current UTC timestamp written to `updated_at`.
        card_channel_id: Updated card channel ID, `None` to clear, or `UNSET`.
        card_message_id: Updated card message ID, `None` to clear, or `UNSET`.

    Returns:
        The updated `GuildApplication` row, or `None` if the row is missing, is not in
        `guild_removed` status, or does not have `removal_card_cleanup_pending` set.
    """
    return await handle_clear_removal_card_cleanup(
        server_id=server_id,
        application_id=application_id,
        curr_time=curr_time,
        card_channel_id=card_channel_id,
        card_message_id=card_message_id,
    )


async def clear_removal_thread_cleanup(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
) -> GuildApplication | None:
    """Clears `removal_thread_cleanup_pending` on a `guild_removed` row.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the removed application.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        The updated `GuildApplication` row, or `None` if the row is missing, is not in
        `guild_removed` status, or does not have `removal_thread_cleanup_pending` set.
    """
    return await handle_clear_removal_thread_cleanup(
        server_id=server_id,
        application_id=application_id,
        curr_time=curr_time,
    )


async def clear_removal_waitlist_role_cleanup(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
) -> GuildApplication | None:
    """Clears `removal_waitlist_role_cleanup_pending` on a `guild_removed` row.

    Args:
        server_id: Discord server snowflake ID.
        application_id: Primary key ID of the removed application.
        curr_time: Current UTC timestamp written to `updated_at`.

    Returns:
        The updated `GuildApplication` row, or `None` if the row is missing, is not in
        `guild_removed` status, or does not have `removal_waitlist_role_cleanup_pending` set.
    """
    return await handle_clear_removal_waitlist_role_cleanup(
        server_id=server_id,
        application_id=application_id,
        curr_time=curr_time,
    )

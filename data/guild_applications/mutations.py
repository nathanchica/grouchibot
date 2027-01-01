"""Public async mutation entrypoints for the guild applications data layer."""

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

from data.classicrank.constants import CLASSICRANK_DEFAULT_WORLD
from data.classicrank.types import ClassicRankGuild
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
    handle_clear_active_application_thread,
    handle_mark_application_thread_deleted,
    handle_recover_application_thread,
)
from data.guild_applications.application_mutations.tracking import (
    handle_clear_removal_card_cleanup,
    handle_clear_removal_thread_cleanup,
    handle_record_application_activity,
    handle_record_application_keepalive,
    handle_update_application_card_delivery,
    handle_update_application_thread_messages,
)
from data.guild_applications.application_mutations.waitlist import (
    handle_confirm_application_waitlist,
    handle_offer_application_waitlist,
    handle_record_waitlist_reminder_sent,
    handle_reorder_guild_waitlist,
)
from data.guild_applications.config_mutation_handlers import (
    handle_register_application_guild,
    handle_remove_application_guild,
    handle_replace_application_guild_questions,
    handle_reset_server_application_config,
    handle_update_application_guild,
    handle_update_application_guild_roles,
    handle_update_server_application_config,
)
from data.guild_applications.constants import (
    ACTIVE_GUILD_APPLICATION_STATUSES,
    SUBMITTED_ACTIVE_GUILD_APPLICATION_STATUSES,
    GuildApplicationDraftStep,
    GuildApplicationResolutionReason,
    GuildApplicationStatus,
)
from data.guild_applications.models import (
    GuildApplication,
    ServerApplicationConfig,
    ServerApplicationGuild,
)
from data.guild_applications.types import (
    AttachDecisionThreadResult,
    OfferWaitlistResult,
    RegisterApplicationGuildResult,
    RemoveApplicationGuildResult,
    ReorderWaitlistResult,
    ResetServerApplicationConfigResult,
    ResolveApplicationResult,
)
from utils.types import UNSET, UnsetType


async def update_server_application_config(
    *,
    server_id: int,
    curr_time: datetime,
    landing_channel_id: int | UnsetType | None = UNSET,
) -> ServerApplicationConfig:
    """Creates or updates server-level guild applications settings.

    Args:
        server_id: Discord server snowflake ID.
        curr_time: Current UTC timestamp written to config timestamps.
        landing_channel_id: Immutable Landing Channel snowflake ID (`None -> id` only), or `UNSET`.

    Returns:
        The persisted `ServerApplicationConfig` with nested guilds, roles, and questions loaded.
    """
    return await handle_update_server_application_config(
        server_id=server_id,
        curr_time=curr_time,
        landing_channel_id=landing_channel_id,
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
    """Reserves a new `draft` guild application and indexes it for member-leave lookups."""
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
    """Attaches a newly created Discord thread to a threadless `draft` (optionally promoting to `open`)."""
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
    """Updates prerequisite flags, snapshots, or message pointers on a `draft` application."""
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
    """Promotes a `draft` application to `open`, initializing keepalive and bumping `card_revision`."""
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
    """Sets or clears `edit_prompt_message_id` on an active submitted application."""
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
    """Commits revised answers on an active submitted application and bumps `card_revision`."""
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
    """Moves an `open` application into `waitlist_pending` at the end of the waitlist."""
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
) -> GuildApplication | None:
    """Transitions a `waitlist_pending` application into confirmed `waitlisted` status."""
    return await handle_confirm_application_waitlist(
        server_id=server_id,
        application_id=application_id,
        curr_time=curr_time,
        waitlist_prompt_message_id=waitlist_prompt_message_id,
        thread_status_message_id=thread_status_message_id,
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
    """Moves a waitlisted application to `new_position` and shifts intermediate positions atomically."""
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
    """Accepts an active application, compacting the waitlist and syncing lookup indexes."""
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
    """Records a bypassed `accepted` application when the user has no active application."""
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
    """Rejects an active application with an internal `admin_note`, compacting waitlist if needed."""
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
    """Cancels an active application, compacting waitlist if needed and evicting lookup indexes."""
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
    """Replaces a deleted thread on an active submitted application and updates `TrackedThreadIndex`."""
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
    """Clears a missing `thread_id` from an active submitted application while keeping it active-indexed."""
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
    """Marks a terminal application's thread deleted and removes it from both lookup indexes."""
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
    """Attaches a decision thread to an `accepted`/`rejected` row unless the applicant re-applied."""
    return await handle_attach_decision_thread(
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
) -> GuildApplication | None:
    """Persists delivered card pointers guarded by `card_revision`."""
    return await handle_update_application_card_delivery(
        server_id=server_id,
        application_id=application_id,
        expected_card_revision=expected_card_revision,
        card_channel_id=card_channel_id,
        card_message_id=card_message_id,
        curr_time=curr_time,
        clear_removal_card_cleanup_pending=clear_removal_card_cleanup_pending,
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
    """Updates tracked message pointers inside an application's thread with optional state guards."""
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
    """Monotonically advances `last_activity_at` on an application row."""
    return await handle_record_application_activity(
        server_id=server_id,
        application_id=application_id,
        activity_at=activity_at,
        curr_time=curr_time,
    )


async def record_application_keepalive(
    *,
    server_id: int,
    application_id: int,
    curr_time: datetime,
) -> GuildApplication | None:
    """Updates `last_keepalive_at` on an `open` application."""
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
    """Marks a `waitlist_pending` Day-5 reminder as sent."""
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
    """Clears `removal_card_cleanup_pending` on a `guild_removed` row."""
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
    """Clears `removal_thread_cleanup_pending` on a `guild_removed` row."""
    return await handle_clear_removal_thread_cleanup(
        server_id=server_id,
        application_id=application_id,
        curr_time=curr_time,
    )

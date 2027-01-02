# Guild Applications: Implementation Milestones

> **Note (Loose Guideline Only):** This roadmap is a flexible implementation guide for the **Guild Applications** feature defined in [GuildApplicationsRequirements.md](GuildApplicationsRequirements.md) (with rough technical direction in [GuildApplicationsTechDesign.md](GuildApplicationsTechDesign.md)). **Prerequisite before M4A / M4B:** [DomainLayerMigration.md](DomainLayerMigration.md) completes before resuming Guild Applications from M4A onward (M1, M2, M3, M3B, and `services/guild_applications/locks.py` are already landed). Remaining milestones build pure errors, DTOs, and business rules natively in `domain/guild_applications/` while keeping async DB/lock orchestration in `services/guild_applications/`. Planners and implementers are encouraged to split, merge, reorder, or adjust milestone boundaries, file layouts, or internal designs whenever a cleaner or safer path makes sense during implementation (updating this doc if later milestones are affected).

Each milestone is intended to leave `main` green (`.venv/bin/pytest`, `.venv/bin/pyright`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .`) and avoid exposing unfinished user-facing Discord commands or buttons until **Milestone 8 (Cutover)**.

---

## Dependency Graph & Parallelization Map

Several early and mid-stage milestones touch disjoint packages and can be implemented **in complete isolation** (or in parallel on separate branches):

![Guild Applications: Dependency Graph & Parallelization Map](images/guild-applications-dependency-graph.jpg)

### Quick Isolation Summary

| Milestone | Depends On | Can Run In Isolation / Parallel With | Suggested Review Model |
| :--- | :--- | :--- | :--- |
| **M1** Shared Helpers & ClassicRank *(landed)* | None | **Fully isolated** (parallel with M2, M3) | Gemini Neon (High) |
| **M2** Pure Parsers, Templates & Waitlist Math *(landed; migrates to `domain/guild_applications/` in Phase 2A)* | None | **Fully isolated** (parallel with M1, M3) | Gemini Neon (High) |
| **M3** Data Layer, Migration & Startup Caches *(landed)* | None | **Fully isolated** (parallel with M1, M2) | Gemini Neon (XHigh) |
| **M3B** Waitlist Redesign Schema & Cache Follow-Up *(landed as migration `0020`)* | M3 | Small follow-up before M4A / M4B | Gemini Neon (High) |
| **M4A** Config Domain & Service (`domain/` + `services/`) | M3B, Domain Layer Migration | Parallel with **M4B** (`locks.py` already landed) | Gemini Neon (XHigh) |
| **M4B** Application Lifecycle Domain & Service (`domain/` + `services/`) | M1, M2, M3B, Domain Layer Migration | Parallel with **M4A** (and **M5A** once M4A lands) | Gemini Neon (XHigh) |
| **M5A** Config Editor & Persistent Board Views | M1, M4A | Parallel with **M4B**, **M5B** | Gemini Neon (High) |
| **M5B** Thread & Admin Card Views | M1, M2, M4B | Parallel with **M5A** | Gemini Neon (High) |
| **M6A** Delivery Runtime & Applicant Handlers | M4A, M4B, M5A, M5B | Sequential (core delivery spine) | Gemini Neon (XHigh) |
| **M6B** Admin Review, Bypass & Config Handlers | M6A | Sequential | Gemini Neon (XHigh) |
| **M7** Gateway Listeners & Daily Maintenance | M6B | Sequential | Gemini Neon (XHigh) |
| **M8** Cog Cutover & Public Docs | M7 | Final integration PR | Gemini Neon (High) |

> **Tip for parallel branches (M4A / M4B):** Keep shared error/DTO/rule modules cleanly separated by sub-domain (`domain/guild_applications/config_errors.py`, `config_models.py`, `config_rules.py` + `services/guild_applications/config_service.py` vs. `domain/guild_applications/application_errors.py`, `application_models.py`, `lifecycle_rules.py` + `services/guild_applications/application_service.py`, reusing the already-landed `services/guild_applications/locks.py`) so M4A and M4B have near-zero merge overlap.

---

## Milestone 1: Shared Helpers & ClassicRank Lookup Extensions

- **Dependencies:** None (**fully isolated**; can run in parallel with M2 and M3).
- **Goal:** Add the cross-cutting `services/`, `views/`, and `core/bot.py` primitives required by Guild Applications without introducing any feature-specific tables or user-facing commands.
- **Scope & Key Files:**
  - `services/classicrank/actions.py`:
    - Add `respect_negative_cache: bool | None = None` to `lookup_classicrank_character` (defaulting to `not force_refresh` so existing `force_refresh=True` callers and tests preserve current behavior, while Guild Applications can pass `force_refresh=True, respect_negative_cache=True, allow_stale_fallback=False`).
    - Add `allow_stale_fallback: bool = True` and include `allow_stale_fallback` in `inflight_single`'s `inflight_key` so concurrent `/characters` and application lookups never cross-contaminate.
  - `services/common.py`:
    - Add `check_user_timeout_only` (enforcing active `/timeout` moderation mutes while intentionally bypassing server **Blocked Roles**).
  - `views/interaction_auth.py`:
    - Add non-deferring `authorize_applicant_interaction` (for zero-DB modal buttons) and `defer_and_authorize_applicant_interaction` (for deferred applicant buttons/selects), preserving cold-start timeouts and UI metrics.
    - Add a shared-admin authorization helper (enforcing server Admin Roles / Moderate Members / Administrator without caller-only `author_id` enforcement, for shared `DynamicItem` cards and dashboards).
    - Add an attachment-aware Components V2 edit helper (supporting `attachments=[]` so replacing an ephemeral `IS_COMPONENTS_V2` view that previously held `discord.ui.File("attachment://...")` never fails with `400 Bad Request`).
  - `core/bot.py`:
    - Enable `intents.message_content = True`.
    - Add an early mention-prefix short-circuit in `GrouchiBot.on_message_edit` so normal chat edits across servers do not allocate `commands.Context`.
  - Tests: `tests/services/classicrank/test_actions.py`, `tests/services/test_common.py`, `tests/views/test_common.py`, `tests/core/test_bot.py`.
- **Key Invariants:**
  - Existing `test_actions.py` negative-cache bypass tests for `force_refresh=True` remain green unchanged.
  - Existing caller-owned admin views and `check_user_restriction` behavior remain completely unchanged.
- **Exit Criteria:**
  - Unit tests cover negative-cache decoupling, `inflight_single` isolation on `allow_stale_fallback`, Blocked Roles bypass vs. `/timeout` enforcement, shared-admin checks, `attachments=[]` edit path, and `on_message_edit` short-circuiting.
  - Full `.venv/bin/pytest`, `.venv/bin/pyright`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .` pass.

---

## Milestone 2: Pure Domain Utilities (Parsers, Templates, Transcripts & Waitlist Math)

- **Dependencies:** None (**fully isolated**; pure Python with zero DB or Discord API calls; can run in parallel with M1 and M3).
- **Goal:** Build and exhaustively unit-test all pure parsing, formatting, sanitization, transcript generation, and waitlist reordering logic.
- **Note:** In Phase 2A of [DomainLayerMigration.md](DomainLayerMigration.md), these pure modules and tests migrated from `services/guild_applications/` to `domain/guild_applications/` (and `tests/domain/guild_applications/`).
- **Scope & Key Files:**
  - `services/guild_applications/parser.py`:
    - Numbered answer parser (`^\s*(\d+)[.)](?:\s+(.*)|\s*)$`, accepting `1.\nAnswer`, or plain text when `N == 1`).
    - Continuation lines and follow-up messages attach to the preceding numbered answer; stray text before the first numbered entry is ignored when all `1..N` are present.
    - Attachment notation helper formatting attached files/images as `[Attachment: <filename>]` appended to the message's text.
    - Validation errors for missing questions, blank answers, out-of-range numbers, duplicate question numbers, `> 500` scanned messages, `> 4,000` chars/answer, and `> 100,000` chars total.
    - Post-submission revision parser + merge function (validating subset `1..N`, no duplicates or blank entries, enforcing the same length caps on merged results).
  - `services/guild_applications/templates.py`:
    - Single-pass non-recursive template renderer supporting `{user}`, `{guild}`, `{character}`, and `{preferred_name}` (collapsing absent optional placeholders without stray extra spaces, and falling back to the default message if a custom template collapses to empty whitespace).
    - Preferred name normalizer (`normalize_single_line`, `1..17` chars) and server nickname builder (`<character_name> | <preferred_name>` when both snapshots exist, else `<preferred_name>`, explicitly truncated to Discord's 32-character cap).
    - Thread name normalizer (`<username>-<guild>` / `<username>`, lowercase ASCII alphanumeric + hyphens, `<= 100` chars, `user-<id>` / `guild-<id>` fallbacks).
    - `.txt` transcript filename sanitizer (`[A-Za-z0-9._-]+`, UTC date) and in-memory UTF-8 `.txt` transcript builder (`io.BytesIO`, zero disk I/O).
  - `services/guild_applications/waitlist.py`:
    - Pure waitlist reorder (`Set Position` up/down shifts across `1..N`), compaction on removal, and affected-applicant diff calculation (for the `<= 25` live thread update threshold).
  - Tests: `tests/services/guild_applications/test_parser.py`, `test_templates.py`, `test_waitlist.py`.
- **Key Invariants:**
  - Zero imports from `cogs/`, `handlers/`, `views/`, `core/`, `data/`, or `discord.py`.
  - Template rendering is strictly single-pass (e.g. a character name containing `{user}` is never re-expanded).
- **Exit Criteria:**
  - Comprehensive unit tests covering multi-message answers, `1.\nAnswer`, sub-bullets, stray chat before `1.`, attachment-only messages, boundary lengths (`4,000` / `100,000` / `500` messages / `32`-char nicknames / `100`-char thread names), empty-template fallback, and every waitlist move/compaction edge case.
  - Full verification suite passes.

---

## Milestone 3: Data Layer, Alembic Migration & Startup Caches

- **Dependencies:** None (**fully isolated**; can run in parallel with M1 and M2).
- **Goal:** Create the PostgreSQL schema, Alembic migration, SQLAlchemy models, Pydantic validators, data queries/mutations, and startup-preloaded in-memory caches/indexes.
- **Scope & Key Files:**
  - `data/migrations/versions/YYYYMMDD_0018_guild_applications.py` *(verify next sequential 4-digit revision ID at implementation time)*:
    - Tables: `server_application_configs`, `server_application_guilds`, `server_application_guild_roles`, `server_application_guild_questions`, `guild_applications`.
    - FKs: `server_application_guilds` -> `classicrank_guilds(world, normalized_name)` (`ON DELETE RESTRICT`), `guild_applications.guild_config_id` -> `server_application_guilds.id` (`ON DELETE SET NULL`).
    - Constraints & indexes:
      - Partial unique indexes: at most 1 active application (`DRAFT`, `OPEN`, `WAITLIST_PENDING`, `WAITLISTED`) per `(server_id, world, normalized_guild_name, applicant_user_id)`; unique non-null `open_channel_id`, `waitlist_channel_id`, and `threads_parent_channel_id` per `server_id`.
      - Intra-row `CHECK` constraints preventing overlapping channel slots on the same guild row.
      - Standard deferrable `UniqueConstraint("server_id", "world", "normalized_guild_name", "waitlist_position", deferrable=True, initially="DEFERRED")` paired with the `CHECK` constraint enforcing `waitlist_position IS NOT NULL` iff `status IN ('WAITLIST_PENDING', 'WAITLISTED')` and `BETWEEN 1 AND 100`.
      - Columns for `card_revision`, `transcript_filename`, `applicant_username_snapshot`, `applicant_display_name_snapshot`, draft prereq snapshots (`req_timezone_snapshot`, `req_character_snapshot`, `min_character_level_snapshot`, `req_preferred_name_snapshot`), `questions_message_id`, `edit_prompt_message_id`, `preferred_name_snapshot`, `removal_card_cleanup_pending`, `removal_thread_cleanup_pending`, `removal_archive_channel_id`, and lifecycle timer indexes (`status`, `last_activity_at`, `waitlist_offered_at`, `last_keepalive_at`, `thread_delete_after`, cleanup flags, and `(server_id, applicant_user_id, status)`).
  - `data/guild_applications/` (`models.py`, `schemas.py`, `queries.py`, `mutations.py`, `cache/`):
    - Register ORM models in `data/models.py`.
    - Preloaded in-memory caches:
      1. `GuildApplicationsConfigCache` (`AuthoritativeCache` for server/guild configs).
      2. `TrackedThreadIndex` (`thread_id -> (server_id, application_id, applicant_user_id)` covering active + 7-day `ACCEPTED`/`REJECTED` threads).
      3. `ActiveApplicantIndex` (`(server_id, applicant_user_id) -> set[application_id]` covering active + 7-day `ACCEPTED`/`REJECTED` rows).
    - Synchronous cache invalidation/updates on commit.
  - `core/lifecycle.py`: preload caches in `init_database` and clear in `run_shutdown`.
  - `tests/conftest.py`: reset all new Guild Applications caches/indexes in an `autouse` fixture.
  - Tests: `tests/data/guild_applications/` (schema constraints, deferrable waitlist reorder, partial unique active constraint, `ON DELETE SET NULL` preservation, cache preload/invalidation, migration upgrade/downgrade).
- **Key Invariants:**
  - Zero imports of `discord.py` or other app layers from `data/`.
  - All stateful channel mutations enforce `None -> channel_id` only (`welcome_channel_id` freely reassignable/clearable).
- **Exit Criteria:**
  - Migration runs cleanly up/down; all DB constraint and cache tests pass; full verification suite passes.

---

## Milestone 3B: Waitlist Redesign Schema & Cache Follow-Up

- **Dependencies:** M3 (runs before M4A and M4B).
- **Goal:** Extend the landed `0018_guild_applications` schema, ORM models, and preloaded caches for the server-wide Waitlist Status Channel, server-wide Waitlist Role, manual waitlist migration metadata, 7-day waitlisted thread auto-deletion, and restart-safe Waitlist Role removal.
- **Note:** In Phase 2A of [DomainLayerMigration.md](DomainLayerMigration.md), the pure constants, models, and waitlist helpers (and their tests) migrated from `data/guild_applications/constants.py` and `services/guild_applications/` to `domain/guild_applications/` (and `tests/domain/guild_applications/`).
- **Scope & Key Files:**
  - `data/migrations/versions/YYYYMMDD_0019_guild_applications_waitlist_v2.py` (with full `downgrade()` restoring modified `0018` constraints and indexes):
    - `server_application_configs`: add `waitlist_status_channel_id`, `waitlist_status_message_id`, and `waitlist_role_id` with positive Snowflake checks, `landing_channel_id != waitlist_status_channel_id`, and `waitlist_status_message_id IS NULL OR waitlist_status_channel_id IS NOT NULL`.
    - `guild_applications`:
      - Add `card_resend_pending` (bool, default `False`) so an overtaking in-place card edit never swallows an undelivered `Edit Answers` `.txt` resend.
      - Add `is_manual_waitlist` (bool, default `False`), `waitlist_added_by_user_id` (nullable Snowflake), `waitlist_note` (nullable String `1,000`, distinct from terminal `admin_note`), and `assigned_waitlist_role_id` (nullable Snowflake recording the exact granted Waitlist Role ID), with peer `CHECK` constraints: `is_manual_waitlist = (waitlist_added_by_user_id IS NOT NULL)`, `waitlist_added_by_user_id IS NULL OR waitlist_added_by_user_id > 0`, `NOT is_manual_waitlist OR status IN ('waitlisted', 'accepted', 'rejected', 'user_cancelled', 'guild_removed')`, `waitlist_note IS NULL OR (is_manual_waitlist AND waitlist_note ~ '[^[:space:]]')`, and `assigned_waitlist_role_id IS NULL OR assigned_waitlist_role_id > 0`.
      - Update `ck_guild_applications_submitted_at_status` to allow nullable `submitted_at` on `(status = 'waitlisted' AND is_manual_waitlist)` (keeping `submitted_at IS NOT NULL` on `OPEN`, `WAITLIST_PENDING`, and non-manual `WAITLISTED`).
      - Add `removal_waitlist_role_cleanup_pending` (bool, default `False`) and `removal_waitlist_role_id` (nullable Snowflake) + partial index, with `CHECK` constraints `removal_waitlist_role_id IS NULL OR (removal_waitlist_role_id > 0 AND status = 'guild_removed')` and `NOT removal_waitlist_role_cleanup_pending OR (status = 'guild_removed' AND removal_waitlist_role_id IS NOT NULL)`.
      - Update `ck_guild_applications_removal_card_cleanup_valid` to `NOT removal_card_cleanup_pending OR (status = 'guild_removed' AND (submitted_at IS NOT NULL OR is_manual_waitlist))`.
      - Update `ck_guild_applications_thread_delete_after_status` to `thread_delete_after IS NULL OR status IN ('accepted', 'rejected') OR (status = 'waitlisted' AND thread_id IS NOT NULL)` and update partial index `ix_guild_apps_thread_delete_after` to cover `status IN ('waitlisted', 'accepted', 'rejected') AND thread_id IS NOT NULL AND thread_delete_after IS NOT NULL AND thread_deleted_at IS NULL` (keeping `thread_deleted_at` strictly terminal).
      - Narrow `ix_guild_apps_keepalive` to `status = 'open'` only.
  - `data/guild_applications/` (`models.py`, `constants.py`, `cache/`):
    - Add `GUILD_APPLICATION_WAITLIST_NOTE_MAX_LENGTH = 1_000` in `constants.py` and update `ServerApplicationConfig` / `GuildApplication` ORM models.
    - Update `data/guild_applications/cache/config.py` (`default_server_application_config`, `clone_server_application_config`, and `_require_consistent_config`) for `landing_channel_id > 0`, `waitlist_status_channel_id`, `waitlist_status_message_id`, and `waitlist_role_id` (positive IDs, distinct from `landing_channel_id`, message-requires-channel).
    - Ensure `TrackedThreadIndex` handles nullable `thread_id` on `WAITLISTED` rows (and re-registration on on-demand `Chat` thread creation) while `ActiveApplicantIndex` continues tracking `WAITLISTED` rows even when `thread_id IS NULL`.
  - `services/guild_applications/waitlist.py`:
    - Add `WaitlistDiff.select_live_thread_updates(*, eligible_application_ids: Collection[int]) -> tuple[WaitlistPositionChange, ...]` filtering `self.changes` to `WAITLIST_PENDING` rows *before* applying `self.live_update_threshold` (`<= 25`).
  - Tests: update `tests/data/guild_applications/` and `tests/services/guild_applications/test_waitlist.py` for all new and modified constraints, migration `0019` upgrade/downgrade, cache clone/validation updates, and `select_live_thread_updates`.
- **Exit Criteria:**
  - Migration `0019` upgrades and downgrades cleanly; all schema/cache tests and full verification suite pass.

---

## Milestone 4A: Guild Applications Configuration Domain & Service

- **Dependencies:** M3B, [DomainLayerMigration.md](DomainLayerMigration.md) (can run **in parallel with M4B**; `services/guild_applications/locks.py` is already landed).
- **Goal:** Implement all server-level and per-guild configuration business rules (`domain/guild_applications/`) and async DB/lock/ClassicRank orchestration (`services/guild_applications/`).
- **Scope & Key Files:**
  - **Pure domain (`domain/guild_applications/config_errors.py`, `config_models.py`, `config_rules.py`):**
    - Typed `GuildApplicationsConfigError(DomainError)` subclasses (`StrEnum` codes + frozen context DTOs + `@classmethod` constructors).
    - Pure frozen config input/spec DTOs and enums (such as `GuildActivationStatus` `StrEnum` for `ACTIVE`, `PAUSED`, `INCOMPLETE`, `DISABLED`).
    - Pure derived per-guild activation status rule (taking `feature_enabled: bool` as an explicit parameter since `utils/experimentation.py` is disallowed in `domain/`), pure **Waitlist Enablement** check (`waitlist_channel_id`, server `waitlist_status_channel_id`, and server `waitlist_role_id` all set, reporting enablement flips so handlers can refresh existing `OPEN` cards), and any pure channel/role/prerequisite validation helpers.
  - **Async orchestration (`services/guild_applications/config_dtos.py` for any ORM-wrapping results, `config_service.py`, consuming existing `services/guild_applications/locks.py`):**
    - Server **Landing Channel** and **Waitlist Status Channel** bindings (both immutable once set; reject collision with each other and with any guild Open/Waitlist/Archive/Threads Parent channel) plus reassignable/clearable server **Waitlist Role** binding (rejecting overlap with any guild's Accept/Reject role lists and returning confirmed `WAITLISTED` and `WAITLIST_PENDING` counts for Server Hub warning).
    - Two-step ClassicRank guild verification + registration (10-guild server cap, up to 5 close matches, upserts `ClassicRankGuildRecord`, locks `server_application_configs` row in DB transaction).
    - Per-guild settings mutations: pause/resume, launcher description (`<= 1,000` chars), `show_waitlist_position`, immutable stateful channel bindings (`open_channel_id`, `waitlist_channel_id`, `archive_channel_id`, `threads_parent_channel_id`) with cross-slot & per-guild uniqueness checks (including against server `waitlist_status_channel_id`), reassignable/clearable `welcome_channel_id`, prerequisite toggles (`require_timezone`, `require_character`, `min_character_level` cleared when character disabled, `require_preferred_name`), 0-50 question CRUD/bulk-add/reorder bumping `questions_revision`, Accept/Reject role lists (`<= 25` each, no add/remove overlap, rejecting server `waitlist_role_id`, Blocked Roles explicitly allowed), and Welcome/Rejection templates (`<= 1,000` chars).
    - `Remove Guild` and `Reset` atomic DB transitions: transition active rows to `GUILD_REMOVED`, clear `waitlist_position = NULL` and `thread_delete_after = NULL`, set `removal_card_cleanup_pending = (submitted_at IS NOT NULL OR is_manual_waitlist)`, `removal_thread_cleanup_pending = (thread_id IS NOT NULL)`, `removal_waitlist_role_id = assigned_waitlist_role_id` for confirmed `WAITLISTED` rows, `removal_waitlist_role_cleanup_pending = (previous_status == WAITLISTED and assigned_waitlist_role_id is not None)`, snapshot `removal_archive_channel_id` and persistent board/launcher/waitlist-status IDs, delete `server_application_guilds` (and `server_application_configs` on reset), and synchronously evict removed configs and `GUILD_REMOVED` rows from in-memory caches while keeping 7-day `ACCEPTED`/`REJECTED` rows indexed.
  - Tests: `tests/domain/guild_applications/` (pure config rules/errors) and `tests/services/guild_applications/test_config_service.py` (orchestration).
- **Key Invariants:**
  - `domain/guild_applications/` passes `tests/test_domain_boundaries.py` (zero `discord.py`, SQLAlchemy, Pydantic, `asyncio`, `io`, or `utils/experimentation.py` imports).
  - Authoritative pre-checks inside locks always re-read with `use_cache=False`.
  - Feature availability checks in `services/` respect `get_classicrank_api_key() is not None`.
- **Exit Criteria:**
  - Full unit test coverage for 10-guild cap, cross-slot collision matrix (including `waitlist_status_channel_id`), immutable channel rules vs. Welcome Channel / Waitlist Role reassignment, 3-part waitlist enablement check, question revision bumping, role overlap validation, and `Remove Guild` / `Reset` cache eviction + pending cleanup flags (including Waitlist Role cleanup).
  - Full verification suite passes.

---

## Milestone 4B: Application Lifecycle, Prerequisites & Review Domain & Service

- **Dependencies:** M1, M2, M3B, [DomainLayerMigration.md](DomainLayerMigration.md) (can run **in parallel with M4A**; also parallel with M5A).
- **Goal:** Implement all applicant workflow, prerequisite verification, admin review, waitlist status/leave, on-demand `Chat` thread, bypass/migration, cancellation, and maintenance-query contracts (`domain/guild_applications/`) and async services (`services/guild_applications/`).
- **Scope & Key Files:**
  - **Pure domain (`domain/guild_applications/application_errors.py`, `application_models.py`, `lifecycle_rules.py`):**
    - Typed `GuildApplicationsError(DomainError)` subclasses (`StrEnum` codes + frozen context DTOs + `@classmethod` constructors).
    - Pure frozen input and snapshot DTOs (such as typed `CharacterSnapshot` with `is_verified`, `QuestionSnapshot`, `QuestionAnswerSnapshot`, and `UserWaitlistStatusEntry`).
    - Pure lifecycle helpers (valid state-transition guards, prerequisite-completion / auto-submit checks, and deadline/grace-window calculations for `4d 18h`, `7d`, and 60s).
  - **Async orchestration (`services/guild_applications/application_dtos.py` for any ORM-wrapping results, `application_service.py`, consuming existing `services/guild_applications/locks.py`):**
    - Imports cross-feature errors, constants, and pure helpers from `domain/guild_applications/`, `domain/classicrank/`, `domain/user_characters/`, and `domain/user_settings/`, while calling async DB/API orchestrators in `services/classicrank/`, `services/user_characters/`, and `services/user_settings/`.
    - `Apply` reservation (`DRAFT` with snapshotted prereq requirements and username/display snapshots; duplicate active check distinguishing `WAITLISTED` redirect to `#waitlist-status` from `OPEN`/`WAITLIST_PENDING` thread recovery; prior 7-day `ACCEPTED`/`REJECTED` thread lookup for early cleanup; state-guarded `status == DRAFT AND thread_id IS NULL` `thread_id` attachment + 0-question/0-prereq promotion from `DRAFT` to `OPEN` initializing `last_keepalive_at = submitted_at`; compensating rollback on thread-creation failure).
    - Prerequisites confirmation:
      - Timezone via `services/user_settings/` (saves globally + invalidates availability cache).
      - Character via `lookup_classicrank_character(force_refresh=True, respect_negative_cache=True, allow_stale_fallback=False)` + per-applicant 5-10s in-memory cooldown + min-level check + idempotent `services/user_characters/` registration on confirm (handling `already_exists` for same user idempotently, plus `capacity_reached` / `already_registered_by_other` races, seeding `classicrank_snapshot`).
      - Preferred Name (`1..17` chars, single-line normalized, stored per-application).
      - Auto-advance to `AWAITING_ANSWERS` (freezing `questions_snapshot` + `questions_revision_snapshot`) or auto-submit to `OPEN` (initializing `last_keepalive_at = submitted_at`) when 0 questions.
    - Submission (`Confirm & Submit` saving previewed snapshot, initializing `last_keepalive_at = submitted_at`, persisting `transcript_filename` + username/display snapshots, incrementing `card_revision`), post-submission `Edit Answers` (`edit_prompt_message_id` single-active guard + `Confirm Changes` verifying active status, open thread, `bool(questions_answers_snapshot)`, & matching `edit_prompt_message_id`, bumping `card_revision`, and setting `card_resend_pending = True`).
    - Admin review & waitlist transitions:
      - `Accept` (optional `Note`, 7-day `thread_delete_after` or immediate `thread_deleted_at = now` + `thread_delete_after = NULL` + `ActiveApplicantIndex` removal when threadless with Welcome Channel, snapshot-driven nickname + templates supporting both verified and manual `character_snapshot`, returning `assigned_waitlist_role_id` for post-commit `(server_id, user_id)` role reconciliation, plus follow-up decision-thread attach check rejecting if a newer active application already exists).
      - `Reject` (required internal `Reason` + optional message override, 7-day timer or departed cleanup removing from `ActiveApplicantIndex`, returning `assigned_waitlist_role_id` for post-commit reconciliation, plus follow-up decision-thread attach check rejecting if a newer active application already exists).
      - `Waitlist` (requires 3-part waitlist enablement + `< 100` cap, `WAITLIST_PENDING` -> `Join Waitlist` setting `thread_delete_after = now + 7d` and persisting `assigned_waitlist_role_id = config.waitlist_role_id` for post-commit reconciliation, or `Decline`).
      - `Set Position` and waitlist removals/compaction (filtering shifted rows via `select_pending_waitlist_thread_updates` in `domain/guild_applications/waitlist.py` to `WAITLIST_PENDING` rows before applying the `<= 25` live thread update cap).
      - Waitlist Status query (`get_user_waitlist_status` returning live `WAITLISTED` and `WAITLIST_PENDING` entries with guild `show_waitlist_position` flags) and `Leave Waitlist` cancellation (clearing `thread_delete_after = NULL`, compacting positions, returning affected `WAITLIST_PENDING` rows and `assigned_waitlist_role_id` for post-commit reconciliation).
      - On-demand Waitlist `Chat` thread attachment (`attach_waitlist_chat_thread` under per-guild lock re-verifying `status == WAITLISTED AND thread_id IS NULL`, setting `thread_id`, `last_activity_at`, and `thread_delete_after = now + 7d`, and bumping `card_revision`) and `detach_waitlist_thread` (under per-guild lock re-verifying `status == WAITLISTED AND thread_id == expected_thread_id`, clearing `thread_id` / `thread_delete_after` / `thread_status_message_id` / `edit_prompt_message_id`, and bumping `card_revision` when a `WAITLISTED` thread deletes at Day 7 or manually).
      - `/application accept` bypass (handling `OPEN`/`WAITLIST_*`, `DRAFT`, and no-active-app cases, populating username/display snapshots, clearing `thread_delete_after = NULL` on threadless accepts) and `/application waitlist` manual/migration command (requiring 3-part waitlist enablement + `< 100` cap; validating optional `character_name`, `preferred_name`, and `note`; populating username/display snapshots; preserving verified `character_snapshot` when `character_name` matches case-insensitively; snapshotting existing global timezone; setting `waitlist_offered_at = now` and `assigned_waitlist_role_id = config.waitlist_role_id`; skipping opt-in directly into `WAITLISTED`; transitioning existing `OPEN` apps with `edit_prompt_message_id = None` and 7-day thread deletion, or `DRAFT` apps, or creating a manual waitlisted record without a thread).
    - `Cancel Application` & `Left Server` departure transitions (clearing `thread_delete_after = NULL` on exit from `WAITLISTED`), state-guarded deleted-thread recovery DB updates (`status IN (OPEN, WAITLIST_PENDING) AND thread_id == expected_old_thread_id`), `card_revision`-guarded follow-up message ID / `card_resend_pending = False` persistence, authoritative `has_active_waitlist_with_role(server_id, user_id, role_id)` query for `(server_id, user_id)` role reconciliation, and idempotent daily-maintenance query/mutation helpers (60s `thread_id IS NULL` grace window, `OPEN`-only 5-day keepalive using `last_keepalive_at`, `WAITLISTED` / `ACCEPTED` / `REJECTED` 7-day thread deletion pairing `ActiveApplicantIndex.remove_application(...)` on terminal `thread_deleted_at`, `removal_*_cleanup_pending` fetch/clear including Waitlist Role cleanup).
  - Tests: `tests/domain/guild_applications/` and `tests/services/guild_applications/test_application_service.py` (plus `autouse` reset for lookup cooldown map in `tests/conftest.py`).
- **Key Invariants:**
  - `domain/guild_applications/` passes `tests/test_domain_boundaries.py`.
  - Never holds a DB session across Discord HTTP calls; never imports `discord.py`, `cogs/`, `handlers/`, or `views/`.
  - All card rendering data, nicknames, and templates derive strictly from persisted snapshots.
  - Conditional Waitlist Role removal always checks whether the user still has any other confirmed `WAITLISTED` row in the same server before reporting removal.
- **Exit Criteria:**
  - Exhaustive state-machine and concurrency tests covering every transition, `card_revision` superseding, waitlist cap/compaction, Waitlist Role multi-guild removal safety, `/application waitlist` across all 3 prior-app states, on-demand `Chat` attach/detach, prereq snapshotting, and bypass paths.
  - Full verification suite passes.

---

## Milestone 5A: Config Editor & Persistent Board Views

- **Dependencies:** M1, M4A (can run **in parallel with M4B and M5B**).
- **Goal:** Build all Components V2 configuration views, persistent board cards (Landing Launcher, Waitlist Status Card, Open Admin Dashboard, Waitlist Index Board), and config error formatters.
- **Scope & Key Files:**
  - `views/guild_applications/config_formatting.py`: exhaustive `match` + `assert_never` error formatter for `GuildApplicationsConfigError` (imported directly from `domain/guild_applications/`), compact `@grouchibot config show` status line formatter, and `@grouchibot config applications show` summary card (including Waitlist Status Channel and Waitlist Role + warnings; using `utils/discord_text.py` for Discord escaping/timestamps).
  - `views/guild_applications/boards.py`:
    - **Landing Channel Launcher Card:** guild name, optional custom description, enabled `Apply to <Guild>` / disabled `Applications Paused` `DynamicItem` button (decoupled from ClassicRank display data; minimal card valid).
    - **Waitlist Status Channel Card:** server-wide persistent card with **`Check Waitlist Status`** `DynamicItem` button, plus 5-minute ephemeral status response view listing each waitlisted/pending guild (respecting live `show_waitlist_position`, with `WAITLIST_PENDING` entries status-only + thread link and excluded from `Leave Waitlist`) and **`Leave Waitlist`** flow (single button or multi-guild select + 60s `Confirm` / `Cancel`).
    - **Open Applications Admin Dashboard:** status, live `Open` and `Waitlisted: X (Y pending)` (`X` = total waitlist occupancy across `WAITLISTED + WAITLIST_PENDING`) counts, truncated description preview, `Pause` / `Resume` and zero-DB `Edit Description` `DynamicItem` buttons + modal (pre-filled via config cache `peek` with deferred fallback).
    - **Waitlist Index Board:** paginated (~20 entries/page, max 5 pages) sorted list using captured character name (verified or manual) / Discord display name, pending tag, card jump links, and persistent `Prev` / `Next` `DynamicItem` buttons.
  - `views/server_config/guild_applications_*.py`:
    - **Server Hub View** (within 40-component cap: single `TextDisplay` guild list + `Select` dropdown omitted or disabled with placeholder when 0 guilds are registered so Discord never rejects `options=[]`, Landing Channel selector locked once bound, Waitlist Status Channel selector locked once bound, Waitlist Role selector reassignable/clearable with `Manage Roles` / deleted / above-bot / confirmed+pending-waitlist-count warnings, `Register Guild` modal + 60s ClassicRank confirmation card with attribution/close matches, `Sync Cards`, `Reset` 60s confirmation with affected counts, `Done`).
    - **Per-Guild 5-Tab Editor** (`General & Channels`, `Pre-Application`, `Questions` 5/page + `Bulk Add`/edit/reorder/remove, `Accept` roles + Welcome Channel/Message + `Manage Roles` warnings, `Reject` roles + Rejection Message + `Manage Roles` warnings, `Remove Guild` 60s confirmation, `Back to Hub`, `Done`).
  - Tests: `tests/views/guild_applications/test_boards.py`, `tests/views/server_config/test_guild_applications_views.py`.
- **Key Invariants:**
  - Every Components V2 container stays strictly `<= 40` components and `<= 4,000` characters.
  - Zero-DB modal compliance and authorization-before-feature-gate ordering on every control.
  - No cogs/commands exposed yet.
- **Exit Criteria:**
  - View tests verify component counts (`<= 40`), text length budgets (`<= 4,000`), channel/role select types, tab navigation, Waitlist Status Card & ephemeral `Leave Waitlist` views, zero-DB modal opens, and exhaustive error formatting.
  - Full verification suite passes.

---

## Milestone 5B: Applicant Thread & Admin Application Card Views

- **Dependencies:** M1, M2, M4B (can run **in parallel with M5A**).
- **Goal:** Build all applicant-facing thread cards/modals/previews and Admin Application Cards with dynamic truncation, `.txt` attachments, and Link/Action `Chat` button switching.
- **Scope & Key Files:**
  - `views/guild_applications/formatting.py`: exhaustive `match` + `assert_never` error formatter for `GuildApplicationsError`, `AnswerParseError`, `PreferredNameError`, and `WaitlistError` (imported directly from `domain/guild_applications/`, with ClassicRank constants/types from `domain/classicrank/` and Discord escaping/timestamps from `utils/discord_text.py`), dynamic 4,000-char Q&A preview truncation budget calculator (measuring header, applicant info + preferred name snapshot + unverified manual character name when present, verified ClassicRank character snapshot + attribution when present, optional `Waitlist Note`, and archived `Note` / `Reason`), and `io.BytesIO` `discord.File` builder wrapping `encode_transcript_bytes` from `domain/guild_applications/templates.py`.
  - `views/guild_applications/thread_views.py`:
    - **Pre-Requisites Launcher Card:** `DynamicItem` buttons/selects encoding `applicant_user_id` (and bound character target on `Verify <CharName>`), zero-DB modals (`Set Timezone` / `Change Timezone`, `Set Character` / `Enter Different Character` / `Enter New Character`, `Set Preferred Name`), ephemeral confirmation previews (`Confirm` / `Try Again`, ClassicRank profile card + attribution with `Confirm Character` / `Try Another`), and `Cancel Application`.
    - **Questions Card:** numbered prompts (split across messages if needed) with formatting guidance (numbered answers, bullet sub-lists, attachments noted) + `Submit Application` and `Cancel Application` `DynamicItem` buttons.
    - **Ephemeral Submission & Edit Previews:** truncated inline Q&A + `.txt` preview attachment when `> ~3,500` chars, `Confirm & Submit` / `Confirm Changes` / `Cancel` buttons using attachment-aware `attachments=[]` edits on completion/cancel/timeout.
    - **Post-Submission `Edit Answers` Prompt:** `Review & Save Edits` and `Cancel Edit` `DynamicItem` buttons.
    - **Persistent Application Status Card:** current status (`Open`, `Waitlist Pending Confirmation` with `Check Position` when enabled, or `Waitlisted` pointing to `<#waitlist-status>` and noting 7-day auto-deletion), `Edit Answers` (when `>= 1` question), and `Cancel Application` (with ephemeral confirmation).
    - **Waitlist Opt-In Prompt:** conditional position phrasing (`"If you join the waitlist, you will be in position #X of N."`), `Join Waitlist`, and `Decline (Cancel Application)` (with ephemeral `Confirm` / `Cancel`).
  - `views/guild_applications/admin_card.py`:
    - **Admin Application Card** (Open, Waitlist Pending, Waitlisted, `Waitlisted (Manually Added by @admin)`, Archived `Accepted` / `Rejected` / `User Cancelled` / `Guild Removed` / `Bypassed`): snapshot-driven sections (keying ClassicRank stats/attribution off `character_snapshot.get("is_verified", True)` and gating Q&A/`.txt` strictly on `bool(questions_answers_snapshot)`, rendering `Waitlist Note` separately from Accept `Note` / Reject `Reason`), persisted `transcript_filename` `discord.ui.File("attachment://...")` when `bool(questions_answers_snapshot)`, `Chat` Link button when `thread_id is not None` or interactive `Chat` `DynamicItem` Action button when `thread_id is None` on Waitlist Cards, and zero-DB modal `DynamicItem` buttons (`Accept` modal with optional `Note`, `Reject` modal with required `Reason` + optional override, `Waitlist` 60s `Confirm` / `Cancel` disabled unless 3-part waitlist enablement holds, `Set Position` modal).
  - Tests: `tests/views/guild_applications/test_thread_views.py`, `test_admin_card.py`, `test_formatting.py`.
- **Key Invariants:**
  - All `DynamicItem` `custom_id`s stay well under 100 chars and verify caller + feature gate in the right order before opening modals.
  - ClassicRank attribution renders on applicant character verification cards and on admin cards only when a verified ClassicRank character snapshot is shown.
- **Exit Criteria:**
  - Unit tests cover all view states (including manual waitlist cards and Link vs. Action `Chat` button), 4,000-char dynamic truncation with 1,000-char `Waitlist Note` + `Note`/`Reason`, `attachments=[]` ephemeral edits, `custom_id` round-trips, and exhaustive error formatting.
  - Full verification suite passes.

---

## Milestone 6A: Delivery Runtime, Board Sync & Applicant Handlers

- **Dependencies:** M4A, M4B, M5A, M5B.
- **Goal:** Build the Guild Applications background runtime, card/thread Discord delivery orchestration, board sync helpers, and all applicant-facing handlers (including `#waitlist-status` controls).
- **Scope & Key Files:**
  - `handlers/guild_applications/runtime.py`: dedicated tracked background task manager (following `handlers/rotation_v2/runtime.py`, drained on `cog_unload` / `run_shutdown`, reset in `tests/conftest.py`).
  - `handlers/guild_applications/delivery.py`:
    - Per-application card delivery orchestration under `delivery_lock(application_id)` (never acquired inside `server_id` or `per-guild` locks): re-reads latest `GuildApplication` (`use_cache=False`), exits early if `card_revision` was superseded, derives full post/move/resend vs. in-place edit from `(card_channel_id, card_message_id)` and `card_resend_pending` (upgrading overtaking in-place edits so pending moves or `Edit Answers` `.txt` resends are never dropped, clearing `card_resend_pending = False` when delivered), deletes superseded/old cards best-effort, and logs silently on Archive/Welcome failure.
    - Thread creation + `add_user` + applicant ping + compensating `thread.delete()` on failure or mid-flight state mismatch (`Apply`, `OPEN`/`WAITLIST_PENDING` recovery, and on-demand Waitlist `Chat`); on-demand Waitlist `Chat` thread creation helper (adding clicking admin + applicant, posting intro message, updating Waitlist Card `Chat` button to Link); `WAITLISTED` thread detach helper (flipping Waitlist Card `Chat` button back to Action); ACK-before-delete helper for same-thread cancellations; pairing `ActiveApplicantIndex.remove_application(...)` whenever `thread_deleted_at` is set on `ACCEPTED` / `REJECTED`.
    - Board sync helpers (Landing Channel launcher cards, server Waitlist Status Card, Open Dashboard pin/edit, Waitlist Index Board pin/edit; routine refreshes edit existing boards, `Sync Cards` recreates deleted ones).
  - `handlers/guild_applications/applicant.py`:
    - `Apply` handler (timeout-only check, active duplicate redirect including `WAITLISTED` link to `<#waitlist-status>` without recreating deleted threads and calling `detach_waitlist_thread` if a still-referenced `WAITLISTED` thread returns `404`, 7-day old thread cleanup, 0-question auto-submit via `DRAFT` -> `OPEN` promotion).
    - Prerequisite handlers (Timezone, Character lookup + confirm, Preferred Name confirm, auto-advance / 0-question auto-submit).
    - `Submit Application` (`thread.history(after=..., limit=501)` + `[Attachment: <filename>]` extraction -> ephemeral preview -> `Confirm & Submit`).
    - Post-submission `Edit Answers` (single-active-prompt check -> `Review & Save Edits` -> `Confirm Changes` delete + resend Admin Card + Waitlist Index Board refresh for both `WAITLIST_PENDING` and `WAITLISTED`).
    - `Cancel Application`, `Join Waitlist` (granting server Waitlist Role, directing to `<#waitlist-status>`, scheduling 7-day thread deletion), `Decline (Cancel Application)` (with ephemeral confirm + ACK before `thread.delete()`), in-thread `Check Position` (`WAITLIST_PENDING`), and `#waitlist-status` **`Check Waitlist Status`** + **`Leave Waitlist`** (removing server Waitlist Role conditionally, compacting waitlist, updating boards/cards, deleting any open thread).
  - Tests: `tests/handlers/guild_applications/test_delivery.py`, `test_applicant.py`.
- **Key Invariants:**
  - Never holds a DB session across Discord HTTP calls.
  - Evicts `thread_id` from `TrackedThreadIndex` *before* every bot-initiated `thread.delete()`.
- **Exit Criteria:**
  - Tests cover concurrent `Apply`, `card_revision` superseding race, `OPEN`/`WAITLIST_PENDING` deleted-thread recovery vs. `WAITLISTED` `#waitlist-status` redirect, `Join Waitlist` role grant + 7-day timer, `Check Waitlist Status` / `Leave Waitlist` with multi-guild role retention, `Edit Answers` delete+resend, ACK-before-delete, and `thread.history()` 500-message cap + attachments.
  - Full verification suite passes.

---

## Milestone 6B: Admin Review, Bypass & Config Orchestration Handlers

- **Dependencies:** M6A.
- **Goal:** Implement all admin review, on-demand `Chat`, `/application accept`, `/application waitlist`, dashboard, and server-config orchestration handlers (including Waitlist/Accept/Reject role mutations, nickname updates, and restart-safe removal fan-out).
- **Scope & Key Files:**
  - `handlers/guild_applications/roles_and_nick.py`:
    - Partial-failure role mutation helper (pre-filtering assignable roles + per-role fallback on `Forbidden`/`NotFound`, returning warnings without rolling back) + post-commit `(server_id, user_id)`-locked server **Waitlist Role** reconciliation helper (re-reading authoritative DB state to add or remove `target_role_id`, reused across `Join Waitlist`, `/application waitlist`, `Accept`, `Reject`, `Leave Waitlist`, `Cancel`, and `Remove Guild` / `Reset`, excluding `target_role_id` from Accept/Reject remove lists when still waitlisted elsewhere and deduplicating otherwise).
    - Server nickname updater (`member.edit(nick=...)` from persisted snapshots, supporting both verified and manual `character_snapshot`, catching `Forbidden`/`HTTPException` for missing `Manage Nicknames`, server owner, or hierarchy and returning a warning with the intended nickname).
  - `handlers/guild_applications/admin.py`:
    - `Accept` modal submit handler (live membership check -> `User Cancelled (Left Server)` if departed, Accept roles + `(server_id, user_id)` Waitlist Role reconciliation, nickname, Welcome Channel post with safe `AllowedMentions`, thread unarchive/notice pinging only when Welcome Channel is unset + 7-day deletion, or creating a 7-day notice thread under the normal parent **before** posting Archive Card when no thread and no Welcome Channel exist, warning admin + marking `thread_deleted_at = now` + removing from `ActiveApplicantIndex` + omitting `Chat` if thread creation fails or if user re-applied mid-flight, Archive move/delete, Dashboard + Waitlist refresh + pending-row refresh if `<= 25`).
    - `Reject` modal submit handler (required internal `Reason`, Reject roles + `(server_id, user_id)` Waitlist Role reconciliation, thread unarchive or fresh private thread creation under normal parent **before** posting Archive Card + rejection message + 7-day deletion with failure/re-apply guard, or best-effort delete of existing thread + `ActiveApplicantIndex` removal if already departed, Archive move/delete, Dashboard + Waitlist refresh + pending-row refresh if `<= 25`).
    - `Waitlist` confirm handler (re-checks 3-part waitlist enablement, `< 100` cap, and live membership -> `User Cancelled (Left Server)` if departed, moves card, updates thread Status Card + posts pinging opt-in prompt, updates `last_keepalive_at`, Dashboard + Index Board).
    - On-demand Waitlist **`Chat`** Action button handler (verifies live membership, acquires delivery lock, returns existing link if already created concurrently, creates private thread under normal parent adding only clicking admin + applicant and posting brief intro message with compensating `thread.delete()` on `add_user`/intro failure, calls `attach_waitlist_chat_thread` with compensating `thread.delete()` if status changed mid-flight, delivers Waitlist Card update guarded by `card_revision` / `card_resend_pending` to swap `Chat` to Link button, replies ephemerally with `<#thread_id>`).
    - `Set Position` modal handler (reorders waitlist, refreshes Index Board, spawns `<= 25` live thread update background loop for filtered `WAITLIST_PENDING` rows via `select_pending_waitlist_thread_updates` in `domain/guild_applications/waitlist.py` with per-row live status re-check before each Discord edit).
    - `/application accept` and `/application waitlist` handlers (handling `404` missing thread on existing `Open`/`Draft` cleanly without recreating) + shared zero-DB preloaded-cache admin autocomplete (with `run_autocomplete_lookup` fallback).
    - Open Dashboard `Pause`/`Resume` and `Edit Description` handlers.
    - Self-healing fallback on orphaned `Apply` / Dashboard / Waitlist Index `DynamicItem` clicks after a `Remove Guild` / `Reset` crash (and Waitlist Status Card self-heal deleting only when `server_application_configs` or `waitlist_status_channel_id` is missing).
  - `handlers/guild_applications/config.py`:
    - Orchestrators for `@grouchibot config applications` (`show`, `edit`, `reset`), channel permission & empty-channel binding checks (requiring `Read Message History` on Landing and Threads Parent, empty check on Open/Waitlist/Threads Parent only, Waitlist Status Channel hard-checking only bot `View Channel`/`Send Messages`/`Embed Links` at bind time and surfacing readonly/role overwrites as non-blocking warnings, `Manage Roles` / `Manage Nicknames` / Waitlist Role warnings), automatic launcher / Waitlist Status Card / dashboard sync, background refresh of existing `OPEN` cards when 3-part waitlist enablement flips `False <-> True`, `show_waitlist_position` toggle background refresh (for `WAITLIST_PENDING` rows), `Sync Cards`, and restart-safe `Remove Guild` / `Reset` background fan-out (clearing all three `removal_*_cleanup_pending` flags independently on success or permanent Discord errors such as `NotFound`, `Forbidden`, missing guild/channel, or member left, retrying only transient `HTTPException`, and deleting the Waitlist Status Card on `Reset`).
  - Tests: `tests/handlers/guild_applications/test_admin.py`, `test_config.py`, `test_roles_and_nick.py`.
- **Key Invariants:**
  - Background thread refresh loops always re-check live application `status` and `show_waitlist_position` right before editing so terminal or already-confirmed cards are never overwritten.
  - Welcome and Archive channel failures log server-side and fail silently while still deleting old Open/Waitlist cards.
- **Exit Criteria:**
  - Tests cover modal-only `Accept`/`Reject`, on-demand `Chat` thread creation & Link swap, partial role & nickname failure warnings, Waitlist Role conditional removal, departed-member handling across `Accept`/`Reject`/`Waitlist`/`Chat`, `/application accept` and `/application waitlist` across all 3 prior-app states, self-healing orphaned buttons, and restart-safe staged removal cleanup (including Waitlist Role removal).
  - Full verification suite passes.

---

## Milestone 7: Gateway Listeners, Daily Maintenance & Startup Reconciliation

- **Dependencies:** M6B.
- **Goal:** Wire gateway event listeners (`on_member_remove`, `on_thread_delete`) and daily/startup maintenance sweeps with fail-closed guards and zero-DB fast paths.
- **Scope & Key Files:**
  - `handlers/guild_applications/events.py`:
    - `on_member_remove` / `on_raw_member_remove` (checks `ActiveApplicantIndex` first for zero DB queries on non-applicants; guards `isinstance(payload.user, discord.Member)` in raw listener; cleans up `DRAFT`, `OPEN`/`WAITLIST_*` including threadless `WAITLISTED` rows as `Left Server`, and 7-day `ACCEPTED`/`REJECTED` threads).
    - `on_thread_delete` / `on_raw_thread_delete` (checks `TrackedThreadIndex` first for zero DB queries on unrelated threads; guards `payload.thread is not None` in raw listener; marks `DRAFT` as `USER_CANCELLED (thread_deleted)`, clears `thread_id` for `OPEN`/`WAITLIST_PENDING`, detaches `thread_id`/`thread_delete_after` and flips `Chat` back to Action on early manual deletion of a `WAITLISTED` thread, and sets `thread_deleted_at` + removes from `ActiveApplicantIndex` + strips `Chat` on early manual deletion of 7-day `ACCEPTED`/`REJECTED` threads).
  - `handlers/guild_applications/maintenance.py` & `core/maintenance.py`:
    - Gate all sweeps on `get_classicrank_api_key() is not None` and guard with an in-flight sweep lock; spawn paced Discord delivery into the Guild Applications background runtime rather than blocking `MetricsCollector._snapshot_lock`.
    - Implement all 7 idempotent sweep tasks:
      1. Resume `removal_card_cleanup_pending` (`submitted_at IS NOT NULL OR is_manual_waitlist`), `removal_thread_cleanup_pending`, and `removal_waitlist_role_cleanup_pending` (reconciling `removal_waitlist_role_id` via the `(server_id, user_id)` lock), clearing all three flags on success or permanent Discord errors (`NotFound`, `Forbidden`, missing guild/channel, or member left, after best-effort old-card deletion) and retrying only transient `HTTPException`.
      2. Fail-closed offline departure reconciliation (skip missing/unavailable guilds, `lookup_guild_member(..., raise_on_http_error=True)`).
      3. Fail-closed active thread health check (skip 60s grace window for `thread_id IS NULL`; recover `OPEN` and `WAITLIST_PENDING` on confirmed `discord.NotFound` or `thread_id IS NULL` past the 60s grace window, detach + flip `Chat` to Action for `WAITLISTED` with missing thread, cancel `DRAFT`).
      4. 7-day abandoned `DRAFT` expiry (checks latest thread message timestamp and persists newer timestamps into `last_activity_at`).
      5. `WAITLIST_PENDING` Day-5 (`4d 18h`) pinging reminder & Day-7 auto-cancel.
      6. `OPEN`-only 5-day (`4d 18h`) non-pinging keepalive querying `last_keepalive_at <= now - 4d 18h` (initialized to `submitted_at` on submission).
      7. Day-7 `WAITLISTED` (inactivity-checked with `latest_msg_at + 7d > now`: spares active conversations by extending `thread_delete_after`, otherwise evicts index -> deletes thread -> calls `detach_waitlist_thread` -> delivers Waitlist Card `Chat` revert guarded by `card_revision` / `card_resend_pending`) and Day-7 `ACCEPTED` / `REJECTED` thread deletion (evict `TrackedThreadIndex` -> remove `ActiveApplicantIndex` -> delete thread -> strip `Chat` from archived card).
  - Tests: `tests/handlers/guild_applications/test_events.py`, `test_maintenance.py`, `tests/core/test_maintenance.py`.
- **Key Invariants:**
  - Zero DB queries for non-applicant departures and unrelated thread deletions.
  - Transient Discord HTTP errors or unavailable guilds never trigger false departures or thread cancellations.
- **Exit Criteria:**
  - Tests cover all 7 sweep stages, zero-DB fast paths, fail-closed HTTP/unavailable-guild handling, 60s `thread_id IS NULL` grace window, draft & waitlisted thread inactivity sparing, `OPEN`-only keepalive, and Waitlist Card `Chat` Action revert on Day-7 / manual thread deletion.
  - Full verification suite passes.

---

## Milestone 8: Cog Cutover, Command Registration & Public Documentation

- **Dependencies:** M7.
- **Goal:** Expose Guild Applications to Discord servers via thin cogs, register persistent `DynamicItem`s, update server config mention docs, and publish user-facing documentation.
- **Scope & Key Files:**
  - `cogs/guild_applications.py`:
    - Thin cog registering all persistent `DynamicItem` subclasses in `cog_load` (including `Check Waitlist Status` and on-demand Waitlist `Chat`), draining the Guild Applications background runtime in `cog_unload`, exposing `/application accept` and `/application waitlist` (`extras=slash_defer_extras(SlashDeferPolicy.EPHEMERAL)` + admin autocomplete), and delegating `on_member_remove` / `on_raw_member_remove` / `on_thread_delete` / `on_raw_thread_delete` to `handlers/guild_applications/events.py`.
  - `cogs/server_config.py` & `handlers/server_config.py`:
    - Add `@config_group.group(name="applications", aliases=["apps"])` (`show`/`view`, `edit`/`ui`, `reset`) and the compact Guild Applications status line in `@grouchibot config show`.
  - `core/bot.py`: register `cogs.guild_applications` in `COGS` and wire runtime drain on shutdown if needed.
  - `command_docs/server_config.py`: document `@grouchibot config applications` subcommands and aliases.
  - Docs:
    - Create `docs/GuildApplications.md` (user-facing setup, Waitlist Status Channel / Waitlist Role, `/application waitlist` migration, and applicant guide; run `humanizer` pass on prose; verify `scripts/build_public_docs.py`).
    - Update `docs/ServerConfig.md` and `docs/Architecture.md` (adding Guild Applications across `domain/guild_applications/`, `data/`, `services/`, `views/`, `handlers/`, and `cogs/`).
  - Tests: `tests/cogs/test_guild_applications.py`, `tests/cogs/test_server_config.py`, `tests/scripts/test_build_public_docs.py` (if present).
- **Post-Merge Deploy Reminders:**
  - Run Alembic migrations (`alembic upgrade head` against `DIRECT_DATABASE_URL` / `DATABASE_URL`).
  - Run `python sync.py` (or `python sync.py --global`) to sync `/application accept` and `/application waitlist`.
  - Verify `intents.message_content` is enabled in the Discord Developer Portal for the target bot application.
- **Exit Criteria:**
  - End-to-end cog/command registration, `DynamicItem` persistence across simulated restart, and public docs build all pass.
  - Full `.venv/bin/pytest`, `.venv/bin/pyright`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .` pass.

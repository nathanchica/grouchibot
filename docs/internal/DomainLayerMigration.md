<!-- public-docs: ignore -->
# Domain Layer (`domain/`): Architecture & Migration Plan

> **Note (Loose Guideline Only):** This document defines the repo-wide **`domain/`** top-level layer convention for `grouchibot` and provides a phased migration roadmap from existing `data/` and `services/` modules. Implementers may adjust phase boundaries or split large PRs as needed while preserving the import invariants below.

---

## 1. Motivation & Problem Statement

A codebase-wide audit of `grouchibot` identified recurring structural friction caused by lacking a neutral, zero-I/O layer below `data/`, `services/`, `views/`, `handlers/`, `cogs/`, and the upcoming `activity/` transport:

1. **Split and duplicated domain definitions:**
   - `rotation_v2` maintains parallel split files across `data/rotation_v2/{constants,types,grid}.py` and `services/rotation_v2/{constants,types,grid}.py`.
   - `availability` relies on 16 pass-through re-export shims in `services/availability/types.py` (9 from `data.availability.constants`, 7 from `data.availability.types`, alongside a stateful `DEFAULT_AVAILABILITY_LOCKS` runtime singleton).
   - `guild_applications` already has diverging duplicates (`WaitlistEntry` defined differently in `data/guild_applications/types.py` vs `services/guild_applications/waitlist.py`, and `GUILD_APPLICATIONS_MAX_WAITLIST_SIZE` vs `MAX_WAITLIST_SIZE`).
2. **Layer inversions and contamination:**
   - `services -> views` has 3 violations (`services/classicrank/daily_levelup_types.py` imports `DailyLevelUpRow` from `views/classicrank/levelup_image.py`, plus `daily_levelups.py` and `guild_roster_watch_delivery.py` importing `views.classicrank.*` embed/image renderers).
   - `data/common/validators.py` acts as a shared utility module imported by 84 source files (mainly for `ensure_utc_datetime` and `validate_positive_snowflake`) and duplicates text normalizers from `utils/text.py` only because `utils/text.py` imports `discord` at top level for a single call (`discord.utils.escape_mentions`).
   - `utils/` imports `data/` in 3 files (`utils/avatars.py`, `utils/metrics.py`, `utils/timezone.py`), creating a layer-level cycle between `utils/` and `data/`.
3. **Clean home for DB-less features and pure business rules:**
   - Features without PostgreSQL tables (such as `profile`, `activity`, and `songguesser`) and pure deterministic business engines (`rotation_v2` scheduling solver, `availability` interval math, `guild_applications` parsers/templates/waitlist math, `songguesser` title matching and scoring) belong in a dedicated pure domain layer independent of both Discord and PostgreSQL.

---

## 2. Target Architecture & Layer Rules

```text
Inbound Transports & UI:   cogs/   handlers/   views/   activity/   command_docs/
                                     │
Runtime & Orchestration:         services/      (DB/lock orchestration, Discord/API clients,
                                     │           schedulers, live in-memory rooms/tasks)
Discord / UI Utilities:    utils/{alerting,avatars,discord,discord_text,documentation,
                                  interactions,perms,user}.py
                                     │          (may import domain/ and lower utils/;
                                     │           never imported by data/ or domain/)
Persistence:                       data/        (SQLAlchemy ORM models, Alembic migrations,
                                     │           queries, mutations, DB caches, Pydantic DB inputs;
                                     │           may import domain/, Discord-free runtime utils/,
                                     │           and pure leaf utils/)
Discord-Free Runtime Utils: utils/{cache,experimentation,idempotency,lock,metrics}.py
                                     │          (may import domain/ and pure leaf utils/;
                                     │           never imports data/; never imported by domain/)
Pure Domain:                      domain/       (DomainError hierarchy, per-feature constants,
                                     │           enums, frozen DTOs/value objects, business rules)
Pure Leaf Utilities:       utils/{constants,duration,emoji,mentions,pagination,text,types,validation}.py
                                                (zero discord/DB/pydantic/asyncio/os/I/O; never
                                                 imports domain/, data/, or runtime utils/)
```

*(Note: `core/` sits alongside `bot.py` and `sync.py` as bot-runtime plumbing and may import any layer below it; no other package may import `core/`. The three-tier `utils/` split is strictly acyclic at the submodule level: `Discord/UI utils -> data -> Discord-free runtime utils -> domain -> pure leaf utils`, with zero `utils -> data` edges.)*

### 2.1 What Belongs in `domain/`

- **Base error framework (`domain/errors.py`):** `DomainError[CodeT, ContextT]` (renamed from `ServiceError`), `CommonErrorCode`, `EmptyErrorContext`, `EMPTY_ERROR_CONTEXT`, `AdminPermissionError`, and `_format_error_debug_string`.
- **Per-feature pure packages (`domain/<feature>/`):**
  - `constants.py`: Domain constants, caps, and `StrEnum` / `IntEnum` definitions.
  - `errors.py`: Feature `DomainError` subclasses, error-code `StrEnum`s, and frozen error context dataclasses (zero user-facing message formatting).
  - `models.py` (or `types.py`): Frozen `@dataclass(frozen=True, slots=True, kw_only=True)` DTOs, snapshots, and value objects (zero SQLAlchemy models, zero Pydantic `BaseModel`, zero `discord.py` types, zero `asyncio` primitives).
  - Pure business-rule modules (e.g. `rules.py`, `parser.py`, `templates.py`, `waitlist.py`, `intervals.py`, `grid.py`, `engine.py`, `policies.py`, `scoring.py`): Deterministic calculations, parsing, validation, and state-transition math with zero I/O.

### 2.2 What Must Stay Out of `domain/`

- **Stays in `utils/` (generic technical utilities, not domain rules):**
  - **Pure leaf `utils/` (zero `discord.py`/DB/`pydantic`/`os.environ`/I/O; importable by `domain/` and `data/`):**
    - `utils/validation.py`: runtime guards (`is_*` / `require_*`), plus generic `ensure_utc_datetime` and `require_positive_snowflake` (renamed from `validate_positive_snowflake`, returning `int` and aligning parameter `field_name` -> `name` to match `utils/validation.py` conventions).
    - `utils/types.py`: generic type aliases (including `SnowflakeInput`, `UUIDInput`).
    - `utils/text.py`: pure string/Unicode normalization (`strip_unsafe_chars`, `has_visible_chars`, `normalize_single_line`, `clean_multiline`, `normalize_multiline`, `normalize_nfc_name*`, `normalize_http_url`, `contains_url_or_invite`, `normalize_user_message`, `InvalidUserMessageError`, `UserMessageErrorCode`, `format_english_list`).
    - `utils/emoji.py`: pure emoji validation/normalization (zero `discord` imports).
    - `utils/pagination.py`: `PageBounds` and `compute_page_bounds` validated with pure `utils/validation.py` + `utils/constants.py` guards raising plain `ValueError` (replacing `_PageBoundsInput(DataInputModel)`).
    - `utils/constants.py`: numeric/technical bounds (`MIN_BIGINT`, `MAX_BIGINT`, etc.; note `domain/` must never import user-facing Discord error copy strings from `utils/constants.py`, and those copy strings may be split out later).
    - `utils/duration.py`: pure duration parsing (`pytimeparse2`).
    - `utils/mentions.py`: pure regex parsing for Discord user mention syntax (`UserMentionErrorReason`, `UserMentionParseError`, `ExtractedUserMentions`, `extract_user_id`, `extract_leading_user_mention_id`, `extract_user_mentions`).
  - **Discord-free runtime `utils/` (NOT importable by `domain/`; importable by `data/` and `services/`; may import `domain/` and pure leaf `utils/`, never `data/`):**
    - `utils/cache.py`, `utils/experimentation.py` (reads `os.getenv`; pass feature-flag booleans into `domain/` functions as parameters instead), `utils/idempotency.py`, `utils/lock.py`, `utils/metrics.py`.
  - **Discord/UI runtime `utils/` (NOT importable by `domain/` or `data/`; may import `domain/` and lower `utils/`):**
    - `utils/discord_text.py`: `DEFAULT_CODE_PREVIEW_LENGTH`, `escape_discord_mentions`, `escape_discord_text`, `format_bounded_discord_text`, `format_code_preview`, `format_discord_timestamp`.
    - `utils/discord.py` (including `extract_reaction_emoji`), `utils/alerting.py`, `utils/avatars.py`, `utils/documentation.py`, `utils/interactions.py`, `utils/perms.py`, and `utils/user.py`. *(Note: `utils/timezone.py` moved to `domain/timezone.py` in Phase 2B, leaving only 2 `utils -> data` edges: `utils/avatars.py` and `utils/metrics.py`.)*
- **Stays in `data/`:** SQLAlchemy ORM models (`Base`, `Mapped`), Alembic migrations, async engine/session client (`data/client.py`), DB/repository error and retry helpers (`data/common/errors.py`, `data/common/retry.py`, `data/rotation_v2/errors.py`'s `RotationV2DataError` SQL/FK exceptions), queries, mutations, executors, repositories, UoW, startup/TTL DB caches, and DB-operation Pydantic input models (`data/*/validators.py`, importing pure constants/normalizers from `domain/` and pure leaf `utils/`).
- **Stays in `services/`:** Async DB + lock orchestration, external HTTP clients (`ClassicRankClient`, `DiscordOAuthClient`), Discord member/role/permission/restriction orchestration (`services/context.py`, `services/common.py`), runtime singletons and locks (`KeyedAsyncLock`, schedulers, `InMemoryStickyBoardStore`, `ActivityRoomManager`), live mutable room/game runtime objects owning `asyncio.Lock` / `asyncio.Task` / `asyncio.Event`, JWT signing/verification, and runtime/DB exceptions (`ServerConfigLookupError`, `TimeoutLookupError`, `RestrictionVerificationError` in `services/errors.py`).
- **Stays in `views/`:** Embeds, plain-text/Markdown formatting, `match` + `assert_never` error formatters, Pillow image rendering, and `discord.ui` views/modals.

### 2.3 Strict Import Rules (Enforced via AST Allowlist Test)

`tests/test_domain_boundaries.py` uses **strict allowlists** (never relying on a fragile denylist) and scans **both** every `.py` file under `domain/` **and** every allowlisted pure leaf `utils/` module (so a future `import discord`, `data`, or `pydantic` in `utils/text.py` cannot transitively taint `domain/`):

- **Allowed imports inside `domain/`:**
  - **Explicit pure stdlib allowlist** (for example: `__future__`, `abc`, `bisect`, `calendar`, `collections`, `collections.abc`, `dataclasses`, `datetime`, `decimal`, `enum`, `fractions`, `functools`, `heapq`, `ipaddress`, `itertools`, `json`, `math`, `operator`, `re`, `string`, `types`, `typing`, `unicodedata`, `urllib.parse`, `uuid`, `zoneinfo`). Keep `io` out of this allowlist (since `io.open` enables file I/O); have `domain/guild_applications/templates.py` return raw `str` / `bytes` and wrap `io.BytesIO(...)` in `views/guild_applications/` when building `discord.File`. All unallowlisted stdlib modules (including `asyncio`, `io`, `os`, `sys`, `logging`, `subprocess`, `socket`, `http`, bare `urllib` and `urllib.request`/`urllib.error`/`urllib.robotparser`, `ssl`, `threading`, `multiprocessing`, `concurrent`, `sqlite3`, `importlib`, `pathlib`, `shutil`, `tempfile`, `signal`, `ctypes`, `pickle`, `glob`, `ftplib`, `smtplib`) are rejected automatically.
  - **Explicit third-party allowlist:** `portion`, `lark`, `rapidfuzz`, `babel`, `emoji`, `pytimeparse2`. (Third-party packages outside this list, including `sqlalchemy`, `alembic`, `psycopg`, `tenacity`, `pydantic`, `pydantic_core`, `discord`, `aiohttp`, `PIL`, `fontTools`, `cachetools`, `async_lru`, `jwt`, `dotenv`, `watchfiles`, are rejected automatically.)
  - **Explicit pure leaf `utils` submodule allowlist:** `utils.constants`, `utils.duration`, `utils.emoji`, `utils.mentions`, `utils.pagination`, `utils.text`, `utils.types`, `utils.validation` (rejecting bare `import utils`, `from utils import <non-leaf>`, and all runtime `utils.*` modules including `utils.experimentation`).
  - Other `domain.*` modules (acyclic internal DAG, with `domain.errors` at the bottom).
  - Zero imports of any higher app package (`data`, `services`, `views`, `handlers`, `cogs`, `core`, `activity`, `command_docs`, `bot`, `sync`, `dev`, `scripts`).
- **Allowed imports inside allowlisted pure leaf `utils/` modules:**
  - Same explicit pure stdlib allowlist + explicit third-party allowlist (`emoji`, `pytimeparse2`) + other allowlisted pure leaf `utils.*` modules only (never `domain`, `data`, `services`, `discord`, `pydantic`, `asyncio`, `os`, etc.).
- **AST checker edge cases covered:**
  - Walks the entire AST (`ast.walk`), so `if TYPE_CHECKING:` imports are checked with the same strict rules.
  - Resolves relative imports (`node.level > 0`, including `from . import foo` where `node.module is None`) before checking against the allowlist.
  - Rejects dynamic import calls (`__import__(...)`, `importlib.import_module(...)`).
- **No pass-through re-export shims:** Per repo rules, moving a symbol into `domain/` or pure leaf `utils/` updates all callers directly without leaving forwarding imports in `data/` or `services/`.
- **Tooling configuration (`pyproject.toml`):**
  - Add `"domain"` to `[tool.ruff.lint.isort].known-first-party` and `[tool.pyright].strict`.
  - Document `domain/` and `tests/domain/` in `AGENTS.md` and `docs/Architecture.md`.

---

## 3. Phased Migration Plan

Migration follows a **thin foundation -> pioneer on Activity/SongGuesser -> dependency-ordered incremental feature migrations** sequence so each PR stays focused, reviewable, and 100% green (`.venv/bin/pytest`, `.venv/bin/pyright`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .`).

```mermaid
flowchart TD
    P0["Phase 0: Foundation PR (domain/, DomainError, pure utils/ split, AST allowlist test)"]
    P1["Phase 1: Activity & SongGuesser Built Natively on domain/"]
    P2A["Phase 2A: classicrank pure core + guild_applications + daily_levelup + guild_roster_watch"]
    P2B["Phase 2B: Small Independent Features (profile, timeout, user_settings + timezone, user_characters, fame, server_config)"]
    P3["Phase 3: Medium Boundary Cleanups (metrics, classicrank delivery split, availability, party)"]
    P4["Phase 4: rotation_v2 Consolidation + Repo-Wide AST Guard"]

    P0 --> P1
    P0 --> P2A
    P2A --> P2B
    P2B --> P3
    P3 --> P4
```

*(Coordination note: `SongGuesser` M3 adds `ACTIVITY_*` keys to `data/metrics/constants.py`. If Phase 1 lands before Phase 3 `metrics`, Phase 3 migrates those keys alongside the rest of `metrics`; if Phase 3 lands before `SongGuesser` M3, M3 targets `domain/metrics/constants.py` directly.)*

### Phase 0: Thin Foundation PR (Run Before Activity / SongGuesser)

- **Goal:** Establish `domain/` repo-wide with enforced AST import boundaries, migrate the base error framework (`DomainError`), and decouple pure leaf `utils/` modules so `domain/activity/` and `domain/songguesser/` can build cleanly on day 1.
- **Scope:**
  1. **Tooling, package scaffold & docs:**
     - Create `domain/__init__.py`.
     - Add `"domain"` to `[tool.ruff.lint.isort].known-first-party` and `[tool.pyright].strict` in `pyproject.toml`.
     - Update `AGENTS.md` (adding `domain/` layer rules and `tests/domain/` mirrored test path) and `docs/Architecture.md`.
     - Add `tests/test_domain_boundaries.py` enforcing the strict AST allowlist over both `domain/` and pure leaf `utils/` modules.
  2. **Base error framework (`domain/errors.py`):**
     - Move `CommonErrorCode`, `EmptyErrorContext`, `EMPTY_ERROR_CONTEXT`, `AdminPermissionError`, `_format_error_debug_string`, and rename `ServiceError` -> `DomainError` in `domain/errors.py`.
     - Move unit tests from `tests/services/test_errors.py` -> `tests/domain/test_errors.py` (keeping DB lookup error tests in `tests/services/`).
     - Update all callers (~37 src + ~41 test files) to import directly from `domain.errors` (no re-export shims in `services/errors.py`).
     - Delete the `DatabaseUnavailableError` and `is_database_error` pass-through shims from `services/errors.py` (updating callers to import directly from `data.common.errors`), leaving only `ServerConfigLookupError`, `TimeoutLookupError`, and `RestrictionVerificationError` in `services/errors.py`.
  3. **Decouple pure `utils/text.py` & `utils/emoji.py`:**
     - Move Discord display/escaping helpers (`DEFAULT_CODE_PREVIEW_LENGTH`, `escape_discord_mentions`, `escape_discord_text`, `format_bounded_discord_text`, `format_code_preview`, `format_discord_timestamp`) out of `utils/text.py` into `utils/discord_text.py` so `utils/text.py` becomes a 100% pure leaf utility (`strip_unsafe_chars`, `has_visible_chars`, `normalize_single_line`, `clean_multiline`, `normalize_multiline`, `contains_url_or_invite`, `normalize_user_message`, `InvalidUserMessageError`, `UserMessageErrorCode`, `format_english_list`), and delete the duplicated copies in `data/common/validators.py`.
     - Move `extract_reaction_emoji` from `utils/emoji.py` to `utils/discord.py`, removing the `TYPE_CHECKING` `discord` import from `utils/emoji.py`.
  4. **Shared pure leaf `utils/` primitives (can split into Phase 0B if keeping Phase 0A smaller, though landing before Phase 1 lets `domain/activity/` reuse them directly):**
     - Move `ensure_utc_datetime` and `require_positive_snowflake` (renamed from `validate_positive_snowflake`, returning `int` with parameter `name: str` matching `utils/validation.py`) from `data/common/validators.py` into `utils/validation.py`.
     - Move `normalize_nfc_name*` and `normalize_http_url` from `data/common/validators.py` into `utils/text.py` (adjacent to `normalize_single_line` and `contains_url_or_invite`).
     - Move `SnowflakeInput` and `UUIDInput` from `data/common/types.py` into `utils/types.py` (deleting the emptied `data/common/types.py`).
     - Move `PageBounds` and `compute_page_bounds` from `data/common/pagination.py` into `utils/pagination.py` (deleting the emptied `data/common/pagination.py`), replacing `_PageBoundsInput(DataInputModel)` with pure `utils/validation.py` + `utils/constants.py` guards raising plain `ValueError`.
- **Exit Criteria:**
  - `tests/test_domain_boundaries.py` passes and proves `domain/` and pure leaf `utils/` have zero forbidden imports.
  - Zero re-export shims left in `services/errors.py`, `utils/text.py`, or `data/common/validators.py`, and emptied `data/common/types.py` / `data/common/pagination.py` removed.
  - Full `.venv/bin/pytest`, `.venv/bin/pyright`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .` pass.

---

### Phase 1: Pioneer `domain/` Natively on Activity & SongGuesser

- **Goal:** Implement [SongGuesserMilestones.md](SongGuesserMilestones.md) with pure contracts, constants, `DomainError` subclasses, and game rules placed directly in `domain/activity/` and `domain/songguesser/` from day 1, keeping live room/lock/task runtime in `services/activity/` and `services/songguesser/`.
- **Benefit:** Validates `domain/` conventions across two inbound transports (`cogs/` + `activity/` HTTP/WS) with zero migration churn.

---

### Phase 2: Dependency-Ordered Feature Migrations

#### Phase 2A: `classicrank` Pure Core -> `guild_applications`, `daily_levelup`, `guild_roster_watch`
Because `data/guild_applications/types.py`, `services/classicrank/daily_levelup_types.py`, and `services/classicrank/guild_roster_watch_types.py` all import `classicrank` constants/normalizers/errors, migrate `classicrank`'s pure domain core first (single PR covering all 4 sub-areas):

1. **`domain/classicrank/` pure core:**
   - Move `data/classicrank/{constants,types}.py` (keeping SQL batching `CLASSICRANK_UPSERT_BATCH_SIZE` in `data/classicrank/executors.py`), `services/classicrank/{errors,types}.py`, pure normalizers (`normalize_classicrank_*`, `ClassicRankGuildPathNameError`) from `data/classicrank/validators.py`, and `normalize_classicrank_lookup_name` / `normalize_classicrank_guild_lookup_name` from `services/classicrank/client.py` into `domain/classicrank/{constants,errors,models,normalization}.py`.
   - Move `CLASSICRANK_SITE_URL` and `CLASSICRANK_GUILD_CLOSE_MATCHES_MAX` to `domain/classicrank/constants.py`, and move `CLASSICRANK_LIST_SOURCE_FOOTER` from `services/classicrank/constants.py` to `views/classicrank/formatting.py`.
2. **`domain/guild_applications/` (~23 files):**
   - Move `data/guild_applications/constants.py`, the 7 pure value types from `data/guild_applications/types.py` (`GuildApplicationKey`, `GuildApplicationStatusCounts`, `ServerActiveApplicationCounts`, `WaitlistEntry`, `MaintenanceApplicationTarget`, `WaitlistPositionRow`, `WaitlistPositionShift`, plus `require_waitlist_position`), and all 6 pure modules in `services/guild_applications/{parser,parser_errors,templates,template_errors,waitlist,waitlist_errors}.py` into `domain/guild_applications/`.
   - Keep the 8 SQLAlchemy ORM-bearing mutation result dataclasses (`RegisterApplicationGuildResult`, `RemoveApplicationGuildResult`, `ResetServerApplicationConfigResult`, `OfferWaitlistResult`, `ManualWaitlistResult`, `ReorderWaitlistResult`, `ResolveApplicationResult`, `AttachDecisionThreadResult`) in `data/guild_applications/types.py`, keep `GuildApplicationsDataError` subclasses in `data/guild_applications/errors.py`, and keep `services/guild_applications/locks.py` in `services/` (updating its `GuildApplicationKey` import to `domain.guild_applications.models`).
   - Consolidate duplicated constants onto canonical names in `domain/guild_applications/constants.py` (`GUILD_APPLICATIONS_MAX_WAITLIST_SIZE`, `GUILD_APPLICATION_TEMPLATE_MAX_LENGTH`, `GUILD_APPLICATION_PREFERRED_NAME_MAX_LENGTH`, `GUILD_APPLICATION_TRANSCRIPT_FILENAME_MAX_LENGTH`, `MAX_LIVE_THREAD_POSITION_UPDATES`, `DISCORD_THREAD_NAME_MAX_LENGTH`), rename the 2-field waitlist math type from `WaitlistEntry` to `WaitlistSlot`, and add generic `select_pending_waitlist_thread_updates` covering `WaitlistPositionShift | WaitlistEntry | WaitlistPositionRow` so callers can filter `WAITLIST_PENDING` rows before enforcing the threshold.
   - Replace `build_transcript_buffer(...) -> io.BytesIO` in `templates.py` with `encode_transcript_bytes(...) -> bytes` (keeping `render_transcript_text(...) -> str`) so `io` stays out of `ALLOWED_STDLIB_MODULES`, and wrap `io.BytesIO(...)` in `views/guild_applications/` when building `discord.File`.
3. **`domain/daily_levelup/` & `domain/guild_roster_watch/` (~22 files total):**
   - Place `DailyLevelUpRow` in `domain/daily_levelup/models.py` (since it has zero ClassicRank fields or imports).
   - Move constants, field-error enums, pure config status enums (`DailyLevelupConfigStatus`, `GuildRosterWatchConfigStatus`), `GuildRosterWatchContext`, pure registration DTOs (`FoundWatchedGuildRegistration`, `NotFoundWatchedGuildRegistration`, `UnavailableWatchedGuildRegistration`, `PrepareRegisterWatchedGuildResult`), and pure status/diff/capture DTOs into `domain/daily_levelup/` and `domain/guild_roster_watch/`.
   - Keep ORM-bearing `*UpdateResult` / `RegisterWatchedGuildResult` in `services/server_config/`, and keep Discord-coupled preview and delivery result DTOs (`RenderedLevelupPage`, `DailyLevelupPreview`, `DailyLevelupPostResult`, `DailyLevelupPassResult`, `GuildRosterWatchPostResult`, `GuildRosterWatchPassResult`) in `services/classicrank/`. Remove all pass-through re-export shims from `services/classicrank/{constants,daily_levelups,scheduler}.py`.

#### Phase 2B: Small Independent Features (Completed)
- `utils/mentions.py` (pure leaf): Extracted the 6 pure regex user-mention helpers from `utils/user.py` and added `"utils.mentions"` to `ALLOWED_PURE_LEAF_UTILS` so `domain/user_characters/parser.py` and `domain/fame/parser.py` stay pure.
- `profile`: `domain/profile/{constants,errors,validation}.py` (keeping async `discord.Attachment` downloader `resolve_image_update` in `services/profile/validation.py`).
- `timeout`: `domain/timeout/{constants,errors,parser}.py` with `TimeoutServiceError` renamed to `TimeoutDomainError` (keeping `StringView`-based `split_first_token` in `services/timeout/parser.py` and ORM-wrapping result DTOs in `services/timeout/actions.py`).
- `user_settings` + `timezone`: `domain/user_settings/{constants,errors,models}.py` (strictly leaf `constants.py`) + `domain/timezone.py` (eliminating the `utils/timezone.py` <-> `data/user_settings/constants.py` cycle; keeping ORM-wrapping `UserSettingsSnapshot` / `UpdateTimezoneResult` in `services/user_settings/types.py`).
- `user_characters`: `domain/user_characters/{constants,errors,models,rules,parser}.py` (pure `require_character_name` guard replacing `_CHARACTER_NAME_ADAPTER` + `map_user_character_validation_error`, raising `TypeError` on non-`str | None` caller bugs; keeping ORM-wrapping snapshots and async `resolve_user_characters_mention_command` in `services/user_characters/`).
- `fame`: `domain/fame/{constants,errors,models,rules,parser}.py` (pure DTOs, action specs, idempotency key helpers using `utils.validation.require_positive_snowflake`, reaction emoji/delta/eligibility rules, and mention target parsing; keeping Discord/DB orchestration in `services/fame/`).
- `server_config`: `domain/server_config/{constants,errors,rules}.py` (pure role-ID, overlap, `@everyone`, and fame-emoji invariants reused by `data/server_config/validators.py` and `services/server_config/`; keeping Discord-member `utils.perms` checks in `services/server_config/common.py`).

---

### Phase 3: Medium Features with Layer Boundary Cleanups (1 PR Each)

- **`metrics` (~92 files):**
  - Move `data/metrics/{constants,types}.py` and pure report DTOs/aggregation math from `services/metrics.py` into `domain/metrics/`, converting the report DTOs from `pydantic.BaseModel` (`@field_serializer`) to frozen dataclasses (keeping JSON serialization/rounding in `services/metrics.py` or views/scripts).
  - Removes `utils/avatars.py`'s `data/` import; inject `is_commit_ambiguous_error` predicate into `utils/metrics.py` to eliminate the final `utils -> data` cycle.
- **`classicrank` delivery decoupling (completes `services -> views` elimination):**
  - Move Discord embed/image rendering and channel delivery out of `services/classicrank/daily_levelups.py` and `services/classicrank/guild_roster_watch_delivery.py` into `handlers/` (or inject renderer callbacks from `handlers/`/`cogs/`), eliminating the remaining 2 `services -> views` violations.
- **`availability` (~70 files):**
  - Move `data/availability/{constants,types}.py`, pure DTOs/enums/constants from `services/availability/types.py` (deleting all 16 re-export shims while moving `DEFAULT_AVAILABILITY_LOCKS` into `services/availability/actions.py`), `errors.py`, `intervals.py`, `lark` parsers (`_date_parsing`, `_time_parsing`, `parser`, `special_parser`, `find_parser`), and the pure math half of `projection.py` (lines 1-444) into `domain/availability/`.
- **`party` (~60 files; land after `availability` because `PartyAvailabilityResult` uses `AVAILABILITY_FIND_LOOKAHEAD_DAYS`):**
  - Move `data/party/constants.py`, `services/party/errors.py`, `PartyFieldErrorType`, a pure `parse_party_temp_duration` (keeping the thin `PydanticCustomError` wrapper `coerce_party_temp_duration` in `data/party/validators.py`), and pure non-ORM DTOs from `{data,services}/party/types.py` into `domain/party/` (keeping ORM-bearing returns, `ALLOWED_PARTY_CHANNEL_TYPES`, `PartyActionContext`, and `DEFAULT_PARTY_LOCKS` in `data/party/` and `services/party/`).

---

### Phase 4: `rotation_v2` Consolidation & Repo-Wide AST Guard (Dedicated PR, ~166 Files)

- **Goal:** Unify the split `constants`/`types`/`grid` files, extract pure scheduling/policy logic into `domain/rotation_v2/`, and extend AST boundary checks repo-wide while keeping strict Pyright green.
- **Scope:**
  - Unify `{data,services}/rotation_v2/{constants,types,grid}.py` into `domain/rotation_v2/` (moving pure `ClaimableGapDescriptor` out of stateful `services/rotation_v2/sticky.py`).
  - Move `RotationV2ServiceError` (renamed `RotationV2DomainError`) + error codes/contexts into `domain/rotation_v2/errors.py` while keeping `RotationV2DataError` and SQL/FK repository exceptions in `data/rotation_v2/errors.py` (moving only pure conflict-kind `StrEnum`s if needed).
  - Move `services/rotation_v2/engine.py` (974L pure scheduling & fill-ranking solver, updating it to return a pure frozen domain DTO mapped to Pydantic `RotationBlockWrite` in `services/rotation_v2/`), `policies.py` (154L), and the pure halves of `eligibility.py`, `playtime.py`, `shift_helpers.py`, `common.py`, and `effects.py` into `domain/rotation_v2/`.
  - Keep UoW/repositories/ORM models/caches in `data/rotation_v2/` and async orchestration/schedulers/sticky store in `services/rotation_v2/`.
  - Extend `tests/test_domain_boundaries.py` (or add `tests/test_layer_boundaries.py`) to enforce repo-wide layer invariants: zero `services -> views`, zero `utils -> data`, and `activity/` boundary rules from [SongGuesserTechDesign.md](SongGuesserTechDesign.md).

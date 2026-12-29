<!-- public-docs: ignore -->
# Architecture Guide

This guide outlines how **grouchibot** is structured, how commands and events flow through the codebase, and where new code belongs.

---

## Entrypoints & Lifecycle

- **`bot.py`**: Thin entrypoint that loads `.env`, configures logging, instantiates `GrouchiBot` (re-exporting it from `core.bot`), validates `DISCORD_TOKEN`, `DATABASE_URL`, and `ALERT_WEBHOOK_URL` in `main()`, and starts the bot (`bot.run(TOKEN)`).
- **`core/`**: Bot-runtime plumbing used only by `bot.py`, `sync.py`, and tests (see the layer table for the dependency rule). Contains `bot.py`, `command_errors.py`, `command_resolution.py`, `command_tree.py`, `lifecycle.py`, `maintenance.py`, and `metrics_hooks.py`.
  - **`core/bot.py`**: `GrouchiBot` (`MetricsHooksMixin` + `commands.Bot` using `GrouchiCommandTree`), enforcing global mention user restrictions (`_check_user_not_restricted`), re-running edited mention commands within 15 minutes (`on_message_edit`) while deduplicating already-succeeded messages for 20 minutes via `IdempotencyGuard` (`invoke`), scheduling `on_ready` metrics snapshots or fallback daily maintenance, and wiring `setup_hook`/`close` to `core/lifecycle.py`.
  - **`core/command_errors.py`**: Check-failure exceptions shared by mention commands and slash commands (each inherits both `commands.CheckFailure` and `app_commands.CheckFailure`): `UserRestrictedCheckFailure`, `DatabaseUnavailableCheckFailure`, and `RestrictionVerificationCheckFailure`.
  - **`core/command_resolution.py`**: Helpers that resolve command names and interaction timing keys from interaction payloads and contexts, and record actor activity for command metrics.
  - **`core/command_tree.py`**: `GrouchiCommandTree`, the application command tree installed via `tree_cls=`. It enforces server-scoped user restrictions (`AUTOCOMPLETE_RESTRICTION_LOOKUP_SECONDS = 0.75`s for autocomplete, `COLD_START_RESTRICTION_LOOKUP_SECONDS = 10.0`s after deferring slash commands) and early slash-command deferrals (`SlashDeferPolicy`: `PUBLIC`, `EPHEMERAL`, `NONE`, `EPHEMERAL_UNLESS_PUBLIC`, `PUBLIC_IF_USER`, `EPHEMERAL_IF_USER`, `PUBLIC_IN_BOUND_ROTATION`, `PUBLIC_IN_RUNNING_ROTATION`) in `interaction_check`, tracks per-command timings, and handles slash/autocomplete errors and metrics in `on_error` / `_call`.
  - **`core/lifecycle.py`**: Startup/shutdown sequencing for `GrouchiBot` (`run_startup` from `setup_hook`, `run_shutdown` from `close`). Startup validates the alert webhook, initialises the database and preloads caches (`init_database`), loads cogs (`load_cogs`), then starts error alerting and the metrics collector. Shutdown is a flat `AsyncExitStack` sequence in which every cleanup step runs even if an earlier one raises.
  - **`core/metrics_hooks.py`**: `MetricsHooksMixin` (mixed into `GrouchiBot` ahead of `commands.Bot`) with the `on_command_completion`, `on_app_command_completion`, and `on_command_error` hooks. It records outcome/latency/actor metrics and sends rejection replies (restriction notices, unknown-command handling via `_handle_unknown_command`); unclassified errors fall through to `commands.Bot.on_command_error`.
  - **`core/maintenance.py`**: Daily UTC housekeeping used by `core/bot.py` that sweeps expired special-date availability overrides (`run_availability_expiration_sweep`, DB-gated and failure-suppressed), prunes expired rotation v2 history (`run_rotation_history_prune` via `prune_rotation_history`, DB-gated and failure-suppressed), and prunes expired in-memory user timeouts (`run_daily_maintenance`). It runs piggybacked on the daily metrics snapshot wake, or via `run_daily_maintenance_loop` (startup + daily at 00:00:01 UTC, retrying hourly after a failed sweep) when `connect_db=True` and metrics are disabled.
- **`sync.py`**: Boots `GrouchiBot(connect_db=False)` to sync or clear slash commands (`--guild`, `--global`, `--clear`) on demand.
- **`dev.py`**: Runs `bot.py` under `watchfiles` for local hot reloading.

---

## Layer Responsibilities

| Layer | Responsibility |
| :--- | :--- |
| **`cogs/`** | Thin Discord entrypoints (`@app_commands.command`, `@commands.group`, `@commands.Cog.listener()`), argument descriptors, `cog_load` registration, and cog-scoped state; delegates immediately to `handlers/`. |
| **`command_docs/`** | Immutable `CommandDoc` metadata trees used for mention usage embeds. |
| **`handlers/`** | Discord orchestration (`handle_*`): guild/context checks, admin mention authorization, `defer()`, cache-first reads (`use_cache=True`), `1.25s` autocomplete lookup timeout guards (`run_autocomplete_lookup`), calling `services/`, mapping errors/outcomes to embeds or `views/`, and sending replies. |
| **`services/`** | Argument parsing, input validation, domain invariants and permissions (`ServiceError` subclasses including `PartyError`, `FameError`, `TimeoutServiceError`, `ServerConfigError`, `ProfileError`, `UserCharactersError`, `UserSettingsError`, `AvailabilityError`, and `AdminPermissionError`, carrying `StrEnum` error codes, frozen context dataclasses, and typed `@classmethod` constructors with zero user-facing message formatting), and database orchestration returning typed dataclasses or ORM models. Authoritative write pre-checks inside service locks re-read with `use_cache=False`. Guild-scoped services accept `GuildContext` (`services/context.py`, with `UserTarget` / `resolve_user_target_id`) and frozen domain input/spec DTOs (such as `PartyRef`, `CreatePartyInput`, `EditPartyInput`, `JoinPartyInput`, `FameActionSpec`) rather than loose `guild_id` or repeated action parameters. Never imports `cogs/`, `handlers/`, or `views/`, and never sends Discord messages. |
| **`views/`** | Embed builders, plain-text reply formatters, exhaustive `match` + `assert_never` error formatters (`views/*/formatting.py`, shared helpers in `views/common.py`), and `discord.ui` views/components. Caller-owned interactive views inherit `ViewContextMixin` and accept `ViewContext` (`views/common.py`), verify callers/admins/user restrictions via `views/common.py`, sync `GuildContext` from interactions via `sync_guild_context(...)`, and delegate mutations to `services/`. |
| **`data/`** | PostgreSQL 15+ persistence via SQLAlchemy async models, Alembic migrations (`data/migrations/`), Pydantic input validators, executors, query/mutation handlers, startup-preloaded authoritative in-memory caches (`AuthoritativeCache` in `data/common/cache.py`) with per-server locked write-through for server configs (`data/server_config/cache.py`), active user timeouts (`data/timeout/cache.py`), and rotation channel bindings (`data/rotation_v2/cache.py`), and `AsyncTTLCache` stores for user settings, availability, user characters, and ClassicRank. Because the bot runs as a single process, mutations in `data/availability/`, `data/user_settings/`, and `data/user_characters/` synchronously invalidate the affected user's cache entries on commit (and timezone changes also invalidate availability cache), keeping handler/view `use_cache=True` reads safe while keeping Neon free to scale to zero. Never imports `discord.py` or other app layers. |
| **`core/`** | Bot-runtime plumbing (`GrouchiBot`, command check-failure exceptions, command name/guild resolution, the slash command tree, startup/shutdown lifecycle, metrics/error hooks, daily maintenance) that supports `bot.py`. May import `services/`, `handlers/`, `data/`, `utils/`, and `views/`; none of those packages may import `core/`. Only `bot.py`, `sync.py`, and tests import it. |
| **`utils/`** | Shared reply helpers (`utils/interactions.py`), runtime error webhook alerting (`utils/alerting.py`), formatting, text/emoji utilities, locks, TTL idempotency cache/guards (`utils/idempotency.py`), avatar compositing, and Discord user/name resolution. |

---

## Request & Event Flows

### Commands (`cogs/` -> `handlers/` -> `services/` + `views/`)

```text
Cog method (decorator + parameters)
  └─▶ handle_* in handlers/
        1. Check Discord context (guild presence / admin auth)
        2. Optional pre-defer validation via services/ (fail fast ephemerally)
        3. Defer interaction (via `SlashDeferPolicy` in `GrouchiCommandTree.interaction_check` (`core/command_tree.py`) before restriction checks, or `ensure_interaction_deferred` in handlers; only `NONE` commands (`/time`, `/party create`, `/party join`, and `/party add` without `user` via `PUBLIC_IF_USER`) skip deferral so static embeds and optimistic zero-DB modals respond immediately; modal commands needing DB pre-fill or prechecks like `/party edit` use `EPHEMERAL`)
        4. Call service function (reads/previews use `use_cache=True`; service write paths re-read with `use_cache=False` under lock, parse args, enforce domain rules, and persist to DB)
        5. Map ServiceError or outcome status -> reply via views/*/formatting.py + utils/interactions.py
        6. Pick embed, modal, ephemeral launcher card (`AvailabilityEditLauncherView`, `PartyLauncherView.for_edit`), or interactive View from views/ and send reply
```

- **Optimistic zero-DB modals vs. deferred ephemeral launchers:** Slash commands and buttons that do not need DB state to build a form (`/party create`, `/party join`, `/party add` without `user`, `PartyInfoView` **Join**, `PartyListView` **Create**, `PartyLauncherView` buttons, `PartySelfView` **Edit My Info**, and `AvailabilityView` self-edit when `owner_state` is present) validate synchronously, verify in-memory restrictions, and open the `discord.ui.Modal` directly with zero DB calls (`Modal.on_submit` defers early before DB checks/mutations). Flows that require DB state to pre-fill fields or verify permissions before opening the modal (`AvailabilityView` self-edit fallback when `owner_state is None`, `/party edit`, and `PartyInfoView` **My info** → ephemeral `PartySelfView`) defer ephemerally first and reply with an ephemeral launcher view whose button opens the modal with zero additional DB calls.
- **Autocomplete cold-start guards:** Autocomplete reserves a `2.0s` total timeout split statically between `GrouchiCommandTree.interaction_check` (`AUTOCOMPLETE_RESTRICTION_LOOKUP_SECONDS = 0.75`s) and DB-backed slash autocomplete handlers (`handlers/party/slash.py`, `handlers/user_characters/slash.py` via `run_autocomplete_lookup` in `handlers/common.py` using `AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS = 1.25`s). On `TimeoutError`, handlers mark `MetricOutcome.DB_ERROR`, log a `WARNING` without a traceback (avoiding Discord error webhook alerts), and return `[]` inside Discord's 3-second autocomplete window. (`/settings timezone` autocomplete uses an in-memory catalog only with no DB I/O.)

Trivial commands with a single static embed and no service logic or branching (such as `TimeCog.time_command` in `cogs/time.py`) remain inline in their cog.

### Reactions (`on_raw_reaction_add` -> `handle_fame_reaction`)

Reaction fame handles both persistent join-in reactions on `@grouchibot fame` author messages and 24-hour general reaction fame on user messages:

1. **Payload & config fast-path (`handlers/fame/reactions.py`)**: Reject DMs, invalid emojis, reactions by the bot itself, reactions on bot-authored messages, self-reactions (when `message_author_id` is present), and bot/system reactors in `payload.member`, then load cached `ServerConfig` from `data/` and match against the active join-in emoji (`fame_emoji_id` or `👍` fallback) and configured general fame/defame emojis (returning early with zero DB queries for all unrelated emojis).
2. **Tracked `@grouchibot fame` messages (`resolve_fame_join_reaction` -> `record_fame_join_reaction`)**: When the reaction matches the active join-in emoji or the server's configured `fame_emoji_id`, wait for any in-flight mention command (`bot.mention_idempotency`) or per-message persistence lock (`FameCog._message_locks`), then check `fame_messages` in PostgreSQL (no 24-hour age limit, failing closed on DB errors). Eligible reactors (matching the stored emoji, excluding `@actor`, sole targets, bots/system accounts, and restricted users) atomically award `+1` fame to the tracked targets and increment `join_count`, then schedule a debounced `PartialMessage.edit` (`FameMessageEditDebouncer`) on the stored `reply_message_id` with `allowed_mentions=AllowedMentions.none()`.
3. **General 24-hour reaction fame (`services/fame/reactions.py`)**: For non-fame messages (and `defame_emoji_id` reactions on `@grouchibot fame` messages) within 24 hours, verify the configured fame/defame emoji and no user restriction (`check_user_restriction`), resolve uncached author info, and record the transaction (`record_reaction_fame`).

### Interactive Views (`views/`)

Component interactions (`FameBoardView`, `ServerConfigEditView`, `TimeoutListView`, `AvailabilityView`, party views) run directly inside `views/` callbacks: caller-owned views use `ViewContext` / `ViewContextMixin`, verify callers/admins/user restrictions via `views/common.py` (with DB-backed controls and modal submissions deferring early via `defer_and_authorize_*` after synchronous guild/caller prechecks, while zero-DB modal-opening buttons use `authorize_*` directly from preloaded restriction caches), sync `GuildContext` when needed, call `services/` for validation and persistence (using `use_cache=True` for read/preview refreshes), and update the message or reply ephemerally.

---

## Adding New Features

1. Add SQLAlchemy models, Alembic migrations, Pydantic validators, queries, and mutations under `data/<feature>/`.
2. Add domain `StrEnum` error codes, frozen context dataclasses, and a domain `ServiceError` subclass with typed `@classmethod` constructors in `services/<feature>/errors.py` (never formatting user-facing error messages in `services/`), plus parsers, domain validation, frozen input/spec DTOs where operations share options or validation rules, and `GuildContext`-accepting DB orchestration under `services/<feature>/`.
3. Add embeds, exhaustive `format_<feature>_error_message` formatters, and interactive views (using `ViewContextMixin` and `ViewContext` for caller-owned views) under `views/<feature>/`.
4. Add `CommandDoc` definitions in `command_docs/<feature>.py` and `handle_*` orchestrators in `handlers/<feature>.py` (or `handlers/<feature>/`).
5. Expose decorators and single-call delegations in `cogs/<feature>.py`.
6. Add any user-facing guide under `docs/<Feature>.md` (automatically picked up by `scripts/build_public_docs.py`; wrap internal DB/codebase sections with `<!-- public-docs: ignore-start -->` / `<!-- public-docs: ignore-end -->` or place internal-only docs in `docs/internal/`).
7. Follow `pyproject.toml` conventions: keyword-only parameters (`*`) when a function takes more than 2 arguments (`PLR0917`), top-level packages listed in `known-first-party`, and verify with `.venv/bin/pytest`, `.venv/bin/pyright`, `.venv/bin/ruff check .`, and `.venv/bin/ruff format --check .`.

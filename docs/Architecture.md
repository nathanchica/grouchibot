# Architecture Guide

This guide outlines how **grouchibot** is structured, how commands and events flow through the codebase, and where new code belongs.

---

## Entrypoints & Lifecycle

- **`bot.py`**: Validates `DISCORD_TOKEN`, `MONGODB_URI`, and `ALERT_WEBHOOK_URL` on startup, connects and initializes MongoDB (`init_db`), loads all extensions in `cogs/` (excluding files starting with `_`), attaches `DiscordErrorAlertHandler` for runtime `ERROR+` webhook alerts, enforces server-scoped user restrictions (blocked roles and user timeouts via `check_user_restriction`) globally (`interaction_check` and `_check_user_not_restricted`), re-runs edited mention commands within 15 minutes (`on_message_edit`) while deduplicating already-succeeded messages for 20 minutes via `IdempotencyGuard`, and handles top-level restriction, database, and unknown-command errors.
- **`sync.py`**: Boots `GrouchiBot(connect_db=False)` to sync or clear slash commands (`--guild`, `--global`, `--clear`) on demand.
- **`dev.py`**: Runs `bot.py` under `watchfiles` for local hot reloading.
- **`setup_db.py`**: Runs `db.setup.cli_main` to verify MongoDB connectivity and create collections and indexes.

---

## Layer Responsibilities

| Layer | Responsibility |
| :--- | :--- |
| **`cogs/`** | Thin Discord entrypoints (`@app_commands.command`, `@commands.group`, `@commands.Cog.listener()`), argument descriptors, `cog_load` registration, and cog-scoped state; delegates immediately to `handlers/`. |
| **`command_docs/`** | Immutable `CommandDoc` metadata trees used for mention usage embeds. |
| **`handlers/`** | Discord orchestration (`handle_*`): guild/context checks, admin mention authorization, `defer()`, calling `services/`, mapping errors/outcomes to embeds or `views/`, and sending replies. |
| **`services/`** | Argument parsing, input validation, domain invariants and permissions (`ServiceError` subclasses — `PartyError`, `FameError`, `TimeoutServiceError`, `ConfigError`, `ProfileError`, and `AdminPermissionError` — carrying `StrEnum` error codes, frozen context dataclasses, and typed `@classmethod` constructors with zero user-facing message formatting), and database orchestration returning typed dataclasses. Guild-scoped services accept `GuildContext` (`services/context.py`, with `UserTarget` / `resolve_user_target_id`) and frozen domain input/spec DTOs (such as `PartyRef`, `CreatePartyInput`, `EditPartyInput`, `JoinPartyInput`, `FameActionSpec`) rather than loose `(db, guild_id)` or repeated action parameters. Never imports `cogs/`, `handlers/`, or `views/`, and never sends Discord messages. |
| **`views/`** | Embed builders, exhaustive `match` + `assert_never` error formatters (`views/*/formatting.py`, shared helpers in `views/common.py`), and `discord.ui` views/components. Caller-owned interactive views inherit `ViewContextMixin` and accept `ViewContext` (`views/common.py`), verify callers/admins/user restrictions via `views/common.py`, sync `GuildContext` from interactions via `sync_guild_context(...)`, and delegate mutations to `services/`. |
| **`db/`** | Motor async persistence, Pydantic models, JSON schemas, indexes, atomic transactions, and TTL-cached server config/timeout lookups. Never imports `discord.py` or `GuildContext`. |
| **`utils/`** | Shared reply helpers (`utils/interactions.py`), runtime error webhook alerting (`utils/alerting.py`), formatting, text/emoji utilities, locks, TTL idempotency cache/guards (`utils/idempotency.py`), avatar compositing, and Discord user/name resolution. |

---

## Request & Event Flows

### Commands (`cogs/` -> `handlers/` -> `services/` + `views/`)

```text
Cog method (decorator + parameters)
  └─▶ handle_* in handlers/
        1. Check Discord context (guild presence / admin auth)
        2. Optional pre-defer validation via services/ (fail fast ephemerally)
        3. Defer interaction (slash commands doing DB/REST work)
        4. Call service function (parses args, enforces domain rules, persists to DB)
        5. Map ServiceError or outcome status -> reply via views/*/formatting.py + utils/interactions.py
        6. Pick embed or interactive View from views/ and send reply
```

Trivial commands with a single static embed and no service logic or branching (such as `TimeCog.time_command` in `cogs/time.py`) remain inline in their cog.

### Reactions (`on_raw_reaction_add` -> `handle_fame_reaction`)

Reaction fame interleaves cheap gateway checks with service calls to avoid unnecessary MongoDB reads and Discord REST lookups:

1. **Payload fast-path (`handlers/fame/reactions.py`)**: Reject DMs, messages older than 24 hours, invalid emojis, bot/system reactors in `payload.member`, and obvious self/bot reactions.
2. **Service authorization (`services/fame/reactions.py`)**: Load cached `ServerConfig`, match configured fame/defame emoji, and verify the reactor is not restricted (`check_user_restriction` via `resolve_reaction_fame_delta`).
3. **Discord author lookup (`handlers/fame/reactions.py`)**: Resolve uncached reactor/author info via cache or REST and reject bots, webhooks, or self-reactions.
4. **Service persistence (`services/fame/reactions.py`)**: Record the fame transaction (`record_reaction_fame`), silently ignoring expected duplicates or domain rejections.

### Interactive Views (`views/`)

Component interactions (`GiveFameButton`, `FameBoardView`, `ConfigEditView`, `TimeoutListView`) run directly inside `views/` callbacks: caller-owned views use `ViewContext` / `ViewContextMixin`, verify callers/admins/user restrictions via `views/common.py`, sync `GuildContext` when needed, call `services/` for validation and persistence (except `FameBoardView` pagination, which calls `db.fame.get_server_fame_board_page`), and update the message or reply ephemerally.

---

## Adding New Features

1. Add persistence models and queries under `db/`.
2. Add domain `StrEnum` error codes, frozen context dataclasses, and a domain `ServiceError` subclass with typed `@classmethod` constructors in `services/<feature>/errors.py` (never formatting user-facing error messages in `services/`), plus parsers, domain validation, frozen input/spec DTOs where operations share options or validation rules, and `GuildContext`-accepting DB orchestration under `services/<feature>/`.
3. Add embeds, exhaustive `format_<feature>_error_message` formatters, and interactive views (using `ViewContextMixin` and `ViewContext` for caller-owned views) under `views/<feature>/`.
4. Add `CommandDoc` definitions in `command_docs/<feature>.py` and `handle_*` orchestrators in `handlers/<feature>.py` (or `handlers/<feature>/`).
5. Expose decorators and single-call delegations in `cogs/<feature>.py`.
6. Follow `pyproject.toml` conventions: keyword-only parameters (`*`) when a function takes more than 2 arguments (`PLR0917`), top-level packages listed in `known-first-party`, and verify with `.venv/bin/pytest`, `.venv/bin/ruff check .`, and `.venv/bin/ruff format --check .`.

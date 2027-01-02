# grouchibot Project Guidelines

Repo-specific instructions for working on `grouchibot` (a Python 3.12 Discord bot backed by PostgreSQL 15+, SQLAlchemy async, and Alembic). Read `docs/Architecture.md` for detailed request/event flows and layer design before making structural changes.

## Environment & Verification

- Always run project tools through the repo virtualenv (`.venv/bin/...`), not system Python.
- Never read, print, modify, or commit `.env` secrets.
- Verify code changes before finishing with:
  - `.venv/bin/pytest`
  - `.venv/bin/pyright <changed-files>` (or full `.venv/bin/pyright` when modifying shared signatures/types or `pyproject.toml`; CI always runs full-repo `pyright`)
  - `.venv/bin/ruff check .`
  - `.venv/bin/ruff format --check .`

## Architecture & Layer Boundaries

Commands flow strictly through `cogs/` -> `handlers/` -> `services/` + `views/` -> `data/`, with shared pure logic in `domain/`.

- **`cogs/`**: Thin Discord entrypoints (`@app_commands.command`, `@commands.group`, listeners) that delegate immediately to `handlers/` (except trivial static embeds like `cogs/time.py`).
- **`handlers/`**: Discord orchestration (`handle_*`), guild/admin checks, deferrals, calling `services/`, and formatting/sending replies via `views/` and `utils/interactions.py`.
- **`services/`**: Parsing, validation, domain invariants, and DB orchestration. Never import `cogs/`, `handlers/`, or `views/`, and never format user-facing error messages here.
  - Raise typed `DomainError` subclasses (`domain/errors.py`) carrying `StrEnum` error codes, frozen context dataclasses, and typed `@classmethod` constructors. Runtime and DB lookup errors (`ServerConfigLookupError`, `TimeoutLookupError`, `RestrictionVerificationError`) stay in `services/errors.py`.
  - Guild-scoped services accept `GuildContext` (`services/context.py`) and frozen input/spec DTOs rather than loose `guild_id` or repeated parameters.
- **`views/`**: Embeds, reply formatters, exhaustive `match` + `assert_never` error formatters (`views/*/formatting.py`), and `discord.ui` views/modals. Caller-owned views inherit `ViewContextMixin` and accept `ViewContext` (`views/context.py`).
- **`data/`**: SQLAlchemy async models, Alembic migrations (`data/migrations/`), Pydantic validators, queries, mutations, and caches. May import `domain/`, never `discord.py` or higher app layers.
  - Follow the migration naming convention in `data/migrations/versions/`: `YYYYMMDD_NNNN_<short_slug>.py` with sequential 4-digit revision IDs.
- **`domain/`**: Pure zero-I/O base error hierarchy (`domain/errors.py`), constants, enums, frozen DTOs, and business rules shared below `data/` and `services/`. Enforced by AST boundary and DAG checks in `tests/test_domain_boundaries.py`.
- **`core/`**: Bot-runtime plumbing (`GrouchiBot`, command tree, lifecycle, metrics hooks, daily maintenance). Only `bot.py`, `sync.py`, and `tests/` may import `core/`.
- **`utils/`**: Shared cross-layer helpers (interaction replies, locks, TTL caches, idempotency, alerting, metrics, feature flags, avatars, Discord/timezone/duration/text/emoji utilities). Check `utils/` before adding new helpers; never import `cogs/`, `handlers/`, `services/`, `views/`, or `core/` from `utils/`. Allowlisted pure leaf `utils/` modules (tracked in `tests/test_domain_boundaries.py`) stay pure and never import `domain/`, `data/`, `discord.py`, `pydantic`, or I/O.

## Infrastructure & Runtime Constraints

- **Database**: PostgreSQL 15+ (configured via `DATABASE_URL`, with optional `DIRECT_DATABASE_URL` for migrations on pooled endpoints). Keep idle/hot-path DB queries minimal, avoid unnecessary background polling, and guard latency-sensitive Discord paths against cold-start delays so both always-on and scale-to-zero providers (such as Neon) work smoothly.
- **Host VM**: Designed to run comfortably on a small Linux VM (1 to 2 GB RAM, shared vCPU). Keep in-memory caches bounded, avoid large in-memory buffers or unbounded image/asset growth, and offload CPU-heavy work (such as Pillow rendering) off the asyncio event loop.
- **Single-Instance & Frequent Restarts**: The bot runs as a single systemd process and restarts frequently during active development deploys. Persist durable state/schedules in PostgreSQL rather than relying on in-memory state surviving restarts, and ensure startup/catch-up logic and shutdown cleanup are safe across restarts.

## Caching, Locking & Discord Interaction Invariants

- Handler and view reads use `use_cache=True`. Authoritative write pre-checks inside service locks must re-read with `use_cache=False`.
- Because the bot runs as a single process, mutations in cached `data/` modules must synchronously invalidate affected cache entries on commit (timezone updates must also invalidate availability cache).
- Slash command deferrals are managed by `SlashDeferPolicy` in `core/command_tree.py`:
  - Zero-DB modal commands/buttons validate synchronously and open `discord.ui.Modal` directly (deferring inside `Modal.on_submit`).
  - Modal flows that need DB state to pre-fill or authorize defer ephemerally first and reply with an ephemeral launcher view whose button opens the modal with zero additional DB calls.
- DB-backed slash autocomplete handlers must wrap lookups in `run_autocomplete_lookup` (`handlers/common.py`, `1.25s` guard) so cold-start timeouts return `[]` inside Discord's 3-second window without triggering error webhook alerts.

## Repo Lint & Code Conventions

- Enforced in `pyproject.toml`: Python 3.12 target, 120-char line length, and `PLR0917` (`max-positional-args = 2`) outside `tests/`. Use keyword-only `*` for functions taking more than 2 parameters.
- Prefer `@dataclass(frozen=True, slots=True, kw_only=True)` over positional tuples or `NamedTuple` for composite keys and multi-field return values (especially 3+ fields, repeated types, or values passed across functions). Keep plain `tuple` for immutable homogeneous sequences (`tuple[T, ...]`) and obvious local pairs.
- Reuse the runtime guards in `utils/validation.py` instead of writing local `_validate_*` helpers or inline `ValueError` checks (`is_*` for boolean `TypeGuard` predicates; `require_*` for raising guards that return the validated value, e.g. `require_strict_int`, `require_positive_int`, `require_non_negative_int`, `require_positive_float`, `require_non_negative_float`, `require_plain_date`, `require_positive_snowflake`, plus `ensure_utc_datetime`). Avoid ambiguous `validate_*` names for new helpers.
- If adding a new top-level package, add it to `[tool.ruff.lint.isort].known-first-party` in `pyproject.toml`.

## Testing Conventions

- Mirror source paths under `tests/` (`tests/cogs/`, `tests/handlers/`, `tests/services/`, `tests/views/`, `tests/data/`, `tests/domain/`, `tests/core/`, `tests/utils/`, `tests/scripts/`).
- `pytest-asyncio` uses `asyncio_mode = "auto"`, so `@pytest.mark.asyncio` decorators are unnecessary.
- Reuse shared builders in `tests/factories.py` where appropriate.
- Any new global cache, scheduler, hook registry, or singleton client must be reset in an `autouse` fixture in `tests/conftest.py`.

## Docs & Command Sync Hygiene

- User-facing guides in `docs/<Feature>.md` are published by `scripts/build_public_docs.py`. Wrap internal DB/codebase sections with `<!-- public-docs: ignore-start -->` / `<!-- public-docs: ignore-end -->`, add `<!-- public-docs: ignore -->` at the top of internal-only docs, or place them in `docs/internal/`.
- When adding or changing mention commands, update the matching `command_docs/<feature>.py`.
- When adding, deleting, or renaming slash commands, remind the user to run `python sync.py` (or `python sync.py --global`).

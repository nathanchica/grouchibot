# GitHub Copilot Review Instructions

This repository (`grouchibot`) is a Python 3.12 Discord bot using `discord.py`, SQLAlchemy async, Alembic, and PostgreSQL 15+, deployed as a single systemd process on a small Linux VM (1 to 2 GB RAM).

See `docs/Architecture.md` for system flows.

## Conventions & Intentional Tradeoffs (Do Not Flag)

- **Incremental milestone PRs (not-yet-wired code):** Features are often implemented bottom-up across sequential PRs (`data/` -> `services/` -> `views/` -> `handlers/` / `cogs/` / `core/`). Do not flag newly added modules, DTOs, models, migrations, services, formatters, or schedulers solely because they are not yet called by a Discord command or reachable by users in production. Only flag unreachable code when a branch, variable, or helper is demonstrably dead or miswired within the PR's own scope (or when the PR description claims it is already wired up).
- **Layering:** Commands flow strictly through `cogs/` -> `handlers/` -> `services/` + `views/` -> `data/`, with pure zero-I/O `domain/` below both `data/` and `services/`. `core/` is only imported by `bot.py`, `sync.py`, and `tests/`. `utils/` does not import any app layer (and allowlisted pure leaf `utils/` modules also stay free of `domain/`, `data/`, `discord.py`, `pydantic`, and I/O).
- **Keyword-only arguments:** Ruff enforces `PLR0917` (`max-positional-args = 2`) outside `tests/`. Functions taking more than 2 parameters intentionally use keyword-only `*`.
- **Single-process caching:** The bot runs as a single process, so bounded in-memory TTL caches in `data/` are intentionally invalidated synchronously on commit. Do not recommend Redis or distributed cache invalidation.
- **Cache read discipline:** Handlers and views use `use_cache=True`. Authoritative write pre-checks inside service locks intentionally re-read with `use_cache=False`.
- **Scale-to-zero & latency guards:** Minimal background polling and the `1.25s` `run_autocomplete_lookup` guard are intentional to stay compatible with scale-to-zero PostgreSQL providers (such as Neon) and within Discord's 3-second autocomplete window.
- **Typed domain errors & exhaustive formatters:** `services/` raises typed `DomainError` subclasses (`domain/errors.py`) with `StrEnum` error codes (never user-facing message strings). `views/*/formatting.py` formats them with exhaustive `match` + `assert_never`.
- **Direct imports only:** Avoid pass-through re-export shims (`from x import y as y`). Callers import directly from canonical defining modules.
- **Code ordering:** Files generally follow bottom-up order (docstring/imports, constants, types, helpers, public functions, public classes; inside classes: constants/attributes, `__init__`/dunders, private helpers, public methods).
- **Testing:** `pytest-asyncio` uses `asyncio_mode = "auto"`, so omitting `@pytest.mark.asyncio` is intentional.
- **Docs markers:** Files in `docs/internal/` and `<!-- public-docs: ignore -->` blocks are intentional for `scripts/build_public_docs.py`.
- **Plain-language comments & style:** Inline comments explaining non-trivial multi-step logic are encouraged.

## High-Value Review Focus

Prioritize flagging:
- Real logic bugs, edge cases, race conditions, or partial-state failures across restarts/reconnects.
- Contract asymmetries across ORM models, Alembic migrations, Pydantic validators, DTOs, `DomainError` codes, and view formatters.
- Missing synchronous cache invalidation on cached `data/` mutations, or missing `use_cache=False` re-reads inside locks.
- Runtime vs. static-type gaps (e.g., `Literal`/`StrEnum`/length/range annotations not enforced at runtime).
- Missing DB constraints, indexes, cascade behavior, or unsafe migration downgrades.
- Discord invariants: interaction deferral timing, `AllowedMentions.none()` on user/roster posts, Components V2 40-component limits, live permission/admin checks.
- Missing edge-case tests or missing `autouse` reset fixtures in `tests/conftest.py` for new global caches/schedulers/singletons.

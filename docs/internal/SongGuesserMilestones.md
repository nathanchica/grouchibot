<!-- public-docs: ignore -->
# SongGuesser: Implementation Milestones

> **Note (Loose Guideline Only):** This roadmap is a flexible implementation guide for the **shared Activity platform** and **SongGuesser** game backend defined in [SongGuesserRequirements.md](SongGuesserRequirements.md) and [SongGuesserTechDesign.md](SongGuesserTechDesign.md). **Prerequisite:** **Phase 0** of [DomainLayerMigration.md](DomainLayerMigration.md) (`domain/` package + `DomainError` + AST boundary test) should land first so pure Activity/SongGuesser types, constants, errors, and business rules start natively in `domain/`. Planners and implementers are encouraged to split, merge, reorder, or refine milestone boundaries whenever a cleaner or safer path makes sense during implementation (updating this doc if later milestones are affected).

Each milestone leaves `main` green (`.venv/bin/pytest`, `.venv/bin/pyright`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .`) and avoids exposing unfinished user-facing Discord commands or binding a live HTTP port until **Milestone 6 (Cutover)**.

---

## Dependency Graph & Parallelization Map

```mermaid
flowchart TD
    M1["M1: Shared Activity Platform (Rooms, Players, Event Batch, Host/TTLs, JWT, Runtime)"]
    M3["M3: sync.py Entry Point Support, Activity Config, Wire Schemas & Alerting (Isolated)"]
    M2["M2: SongGuesser Game Plugin (Title Matching, State Machine & Early Round-End)"]
    M4["M4: Discord OAuth Client & aiohttp HTTP Routes"]
    M5["M5: Native WebSocket Hub & ActivityServer"]
    M6["M6: Play GroupCog, DynamicItem Views, Lifecycle Cutover & Docs"]

    M1 --> M2
    M1 --> M4
    M2 --> M4
    M3 --> M4
    M4 --> M5
    M5 --> M6
```

### Quick Isolation Summary

| Milestone | Depends On | Can Run In Isolation / Parallel With | Suggested Review Model |
| :--- | :--- | :--- | :--- |
| **M1** Shared Activity Platform (`domain/activity/` + `services/activity/`) | Phase 0 (`domain/`) | **Fully isolated** (parallel with M3) | Gemini Neon (XHigh) |
| **M2** SongGuesser Game Plugin (`domain/songguesser/` + `services/songguesser/`) | M1 | Parallel with M3 | Gemini Neon (XHigh) |
| **M3** `sync.py` Entry Point, Config, Schemas & Alerting | None | **Fully isolated** (parallel with M1, M2) | Gemini Neon (High) |
| **M4** Discord OAuth & `aiohttp` HTTP Routes | M1, M2, M3 | Sequential | Gemini Neon (XHigh) |
| **M5** Native WebSocket Hub & `ActivityServer` | M4 | Sequential | Gemini Neon (XHigh) |
| **M6** Play Cog, Views, Lifecycle Cutover & Docs | M5 | Final integration PR | Gemini Neon (High) |

---

## Milestone 1: Shared Activity Platform (`domain/activity/` + `services/activity/`)

- **Dependencies:** Phase 0 of [DomainLayerMigration.md](DomainLayerMigration.md) (**fully isolated** from other SongGuesser milestones; can run in parallel with M3).
- **Goal:** Build and exhaustively unit-test the game-agnostic multiplayer Activity foundation: pure contracts/errors/constants in `domain/activity/` and live in-memory room/player/event-batch/TTL/JWT runtime in `services/activity/`.
- **Scope & Key Files:**
  - `requirements.txt`: add `PyJWT>=2.10.0`.
  - `pyproject.toml`: add `"activity"` to `[tool.ruff.lint.isort].known-first-party` and add `"activity"`, `"services/activity"`, and `"services/songguesser"` to `[tool.pyright].strict` (`"domain"` is already registered in Phase 0).
  - **Pure domain (`domain/activity/`):**
    - `domain/activity/constants.py`: platform TTLs (`PENDING_RESERVATION_TTL_SECONDS = 120`, `HOST_ARRIVAL_GRACE_SECONDS = 30`, `EMPTY_ROOM_GRACE_SECONDS = 90`, `WS_AUTH_TIMEOUT_SECONDS = 5`, `WS_HEARTBEAT_SECONDS = 25`), `MAX_ACTIVE_ROOMS = 500`, `MAX_WS_MESSAGE_BYTES = 16_384`, `MAX_WS_OUTBOUND_QUEUE_SIZE = 128`, `SESSION_TOKEN_TTL_SECONDS`, and WebSocket close codes (`1009`, `4000`-`4005`).
    - `domain/activity/errors.py`: `ActivityErrorCode` (`StrEnum`), frozen error context dataclasses, and `ActivityError(DomainError)` with typed `@classmethod` constructors.
    - `domain/activity/models.py`: `GameType` (`StrEnum` with `SONGGUESSER`), `ReservePendingRoomInput`, `JoinRoomInput`, `PendingRoomReservation`, `ActiveRoomSummary`, `ActionAck`, `SessionTokenPayload` (`user_id`, `instance_id`, `channel_id`, `guild_id`, `game_type`), `PlayerStateSnapshot` (including `connected: bool`), and shared `RoomStateSnapshot` shell.
  - **Live runtime (`services/activity/`):**
    - `services/activity/models.py`: live mutable `ActivityPlayer` (with `connected`, `has_connected`, and `connection_id`) and `ActivityRoom[GameStateT]` (with `created_at_monotonic`, `had_connected_player`, `is_closed`, `asyncio.Lock`, timer `asyncio.Task`s, and `prune_disconnected_players()`).
    - `services/activity/events.py`: synchronous `RoomEventBatch` collector (`broadcast(..., exclude_connection_id=None)`, `send_to_player`, `close_connection`).
    - `services/activity/protocol.py`: synchronous `ActivityGameHandler[GameStateT]` (with `bind_transition_runner` and `on_room_closing` returning cancelled tasks), `RoomTransitionRunner[GameStateT]`, internal non-generic `_RoomSession` protocol (for 100% `Any`-free Pyright `strict` dispatch in `manager.py`), and non-blocking `RoomEventSink` (`flush_event_batch`) protocols.
    - `services/activity/rate_limit.py`: reusable `SlidingWindowRateLimiter` keyed by `(instance_id, player_id)` with `check_and_record`, `clear_player`, and `clear_room` methods.
    - `services/activity/runtime.py`: `get_activity_room_manager` / `set_activity_room_manager` singleton accessor.
    - `services/activity/token.py`: `sign_session_token` and `verify_session_token` (HS256 via `PyJWT`, returning `SessionTokenPayload`).
    - `services/activity/manager.py`: `ActivityRoomManager(default_game_type=..., ...)` with typed `register_handler` returning/binding `RoomTransitionRunner[GameStateT]`, `reserve_pending_room` (sweeping expired entries and returning `PendingRoomReservation`) + exact-match `release_pending_room(channel_id=..., reservation=...)`, multi-instance `channel_id -> set[str]` indexing (`get_active_room_summary_for_channel` ignoring 0-player rooms), `join_or_create_room` (checking `room.is_closed` under `room.lock`, reaping previously-connected or `> 5s` stale 0-player rooms on `channel_id` *before* checking `MAX_ACTIVE_ROOMS`, verifying `(guild_id, channel_id)` match on existing `instance_id`, arming both 30s `host_grace_task` and 90s `empty_cleanup_task` immediately on creation, idempotent player upsert refreshing `room.host_name`, `max_players` enforcement, pending-host consumption, 0-player host grace clearing both `host_id` and `host_name`), `on_player_connected` (re-verifying `not is_shutting_down`, `not room.is_closed`, context match, and `max_players` inside `room.lock`, pruning on `4004` only when `not player.has_connected`, setting `player.has_connected = True`, accepting synchronous `on_admitted` callback inside `room.lock`, running `handler.on_player_joined` *before* building `room_state`, flushing `4002` -> `room_state` -> `player_joined` excluding joining `connection_id` + post-join events), `on_player_disconnected` (`connection_id`-scoped no-op guard, join-order host promotion, 90s empty-room cleanup), `dispatch_client_event`, `build_room_state`, and `async shutdown()` awaiting all cancelled platform + game tasks (`4001`).
  - `tests/conftest.py`: add `autouse` fixture resetting `set_activity_room_manager(None)`.
  - Tests: `tests/services/activity/test_token.py`, `test_rate_limit.py`, `test_manager.py` (tested with a minimal dummy `ActivityGameHandler` to prove game independence).
- **Key Invariants:**
  - `domain/activity/` passes `tests/test_domain_boundaries.py` (zero `asyncio`, `PyJWT`, `aiohttp`, `discord.py`, or higher-layer imports).
  - `services/activity/` never imports `aiohttp`, `discord.py`, `cogs/`, `handlers/`, `views/`, `activity/`, `domain/songguesser/`, or `services/songguesser/`.
  - `ActivityRoom.lock` is never held across network `await`s; `RoomEventBatch` flushes synchronously into `RoomEventSink` before releasing the lock.
  - All functions with `> 2` parameters use keyword-only `*` args / frozen DTOs (`PLR0917`).
- **Exit Criteria:**
  - Unit tests cover JWT sign/verify/tamper/expiration, rate limiter windows and cleanup, pending reservation expiry/consumption and exact-match rollback, room context mismatch rejection, immediate empty-room + host-grace arming on room creation, multi-instance `channel_id -> set[str]` indexing and safe 0-player reaping (not deleting freshly created rooms within `WS_AUTH_TIMEOUT_SECONDS`), host arrival grace (with connected players and with 0 connected players clearing both `host_id` and `host_name`), `on_player_joined` running before `room_state` build, `connection_id`-scoped `4002` replacement with stale disconnect no-op, host disconnect promotion, `MAX_ACTIVE_ROOMS` guard, typed `RoomTransitionRunner` on closed rooms, and `async shutdown()` awaiting all cancelled tasks.
  - Full `.venv/bin/pytest`, `.venv/bin/pyright`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .` pass.

---

## Milestone 2: SongGuesser Game Plugin (`domain/songguesser/` + `services/songguesser/`)

- **Dependencies:** M1 (can run in parallel with M3).
- **Goal:** Implement and deterministically test the **SongGuesser** pure domain rules (`domain/songguesser/`) and `ActivityGameHandler` live runtime (`services/songguesser/`).
- **Scope & Key Files:**
  - **Pure domain (`domain/songguesser/`):**
    - `domain/songguesser/constants.py`: locked timing (`SUBMISSION_TIMER_MS = 90_000`, `GUESSING_LOADING_TIMEOUT_MS = 7_000`, `SCHEDULED_START_BUFFER_MS = 500`, `ROUND_DURATION_MS = 32_000`, `ROUND_END_DELAY_MS = 8_000`, `LOBBY_RESET_DELAY_MS = 12_000`), scoring (`POINTS_PER_SECOND = 10`, `MIN_GUESS_SCORE = 50`, `POINTS_PER_SUBMITTER_GUESS = 10`), `MAX_PLAYERS = 30`, `MIN_PLAYERS_TO_START = 2`, chat/song field limits, and `ALLOWED_MEDIA_HOSTNAMES`.
    - `domain/songguesser/errors.py`: `SongGuesserErrorCode` (`StrEnum`) and `SongGuesserError(DomainError)`.
    - `domain/songguesser/models.py`: `GamePhase` (`StrEnum`), `SubmittedSong`, `PlayerSubmissionState`, `SongSubmissionInput`, `RevealSummary`, and `ResultSongSnapshot`.
    - `domain/songguesser/rules.py`: `normalize_song_title` (exact parity with legacy `songTitle.ts`), `is_close_guess` (via `rapidfuzz.distance.Levenshtein.distance`), `is_allowed_media_url`, `calculate_guess_score`, and `calculate_submitter_bonus`.
  - **Live runtime (`services/songguesser/`):**
    - `services/songguesser/models.py`: live mutable `SongGuesserState` (per-player scores, submission flags, submitted songs, `round_id`, monotonic deadlines including `reveal_deadline_monotonic`, `phase_task`, `round_early_end_event`).
    - `services/songguesser/handler.py`: `SongGuesserGameHandler(ActivityGameHandler[SongGuesserState])` accepting configurable timer overrides for fast unit tests:
      - Owns its `SlidingWindowRateLimiter` instance (calling `clear_player` in `on_player_disconnected` and `clear_room` in `on_room_closing`).
      - Initializes late-joiner scores to `0` in `on_player_joined`.
      - Handles `game_start`, `submit_song` (length caps, allowlisted HTTPS URLs, non-empty normalized title, explicit error acks), `skip_submission`, `player_ready` (idempotent `ok: true` no-op during `guessing-playing`), and `chat_message` (rate-limited, non-spoiler `"{playerName} guessed the song!"` on exact guess, `asyncio.Event` early round-end, close-guess `system_message`).
      - Full phase loop using its typed `RoomTransitionRunner[SongGuesserState]`: `lobby` -> `submission` -> `guessing-loading` -> `guessing-playing` (`round_started_monotonic = now + 0.5s`, clamping `roundElapsedMs` to `[0, ROUND_DURATION_MS]`) -> `guessing-reveal` (evaluating `endedEarly = event.is_set()` inside the locked transition; non-null `submitterPlayerId`/`submitterName`; `guessCount = len(correct_guess_player_ids)`) -> next song / `results` (recording `ACTIVITY_GAME_COMPLETED`) -> `lobby` reset (using `room.prune_disconnected_players()` on both `results -> lobby` and 0-song `submission -> lobby`).
      - Requires `len(connected_players) > 0` before early advance in `submission`, `guessing-loading`, and `guessing-playing`; triggers immediate early end if `guessing-playing` starts with 0 connected eligible guessers.
      - `build_game_snapshot` returning `submitterPlayerId`, `songIndex`, relative `roundElapsedMs`, `hasGuessedCorrectly`, `reveal` (with `revealRemainingMs`), and `submissionRemainingMs`.
  - Tests: `tests/domain/songguesser/test_rules.py`, `tests/services/songguesser/test_handler.py`.
- **Key Invariants:**
  - `domain/songguesser/` passes `tests/test_domain_boundaries.py`.
  - `services/songguesser/` has zero imports of `aiohttp`, `discord.py`, `cogs/`, `handlers/`, `views/`, or `activity/`.
  - Every async phase timer checks `state.round_id == expected_round_id` inside `RoomTransitionRunner` so stale timers never corrupt a later round.
  - `is_allowed_media_url` rejects non-HTTPS schemes, userinfo tricks, and unapproved hostnames.
- **Exit Criteria:**
  - Deterministic tests (via `ActivityRoomManager` + fake `RoomEventSink`) cover title normalization, close-guess thresholds, URL validation, full multi-song gameplay, all-skip lobby reset, `len(connected) == 0` no-auto-advance guard in `submission`/`guessing-loading`, early round-end (last eligible guess, last eligible disconnect, and starting with 0 eligible guessers), non-spoiler correct-guess chat text, disconnected correct-guesser `guessCount` credit, late-joiner score init, `guessing-reveal` / `guessing-playing` reconnect snapshots, chat rate limits, and clean timer/rate-limiter cleanup on room close.
  - Full `.venv/bin/pytest`, `.venv/bin/pyright`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .` pass.

---

## Milestone 3: `sync.py` Entry Point Preservation, Activity Config, Wire Schemas & Alerting

- **Dependencies:** None (**fully isolated**; can run in parallel with M1 and M2).
- **Goal:** Prepare global slash-command syncing for Discord Activities (`type: 4` Primary Entry Point preservation), add `activity/` config and Pydantic wire envelopes, update alerting/secret redaction, and register Activity metrics (including passive keys for Neon scale-to-zero).
- **Scope & Key Files:**
  - `core/command_sync.py` + `sync.py`:
    - Fetch existing global commands (`bot.http.get_global_commands`), widen entries to `Sequence[Mapping[str, object]]` (`raw_type: object = cmd.get("type")`) to satisfy `reportUnnecessaryComparison = "error"`, filter `raw_type == 4` Primary Entry Point commands, sanitize via an explicit allowlist of writable fields (dropping `application_id`, `version`, and deprecated `dm_permission`), combine with public `bot.tree.get_commands(guild=None)` (empty on `--clear --global`), and submit via `bot.http.bulk_upsert_global_commands` (preventing Discord error `50240`).
    - Leave `--guild` sync behavior untouched.
  - `activity/__init__.py`
  - `activity/config.py`: `ActivityConfig` frozen dataclass and `load_activity_config()` parsing `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `ACTIVITY_JWT_SECRET` (requiring `>= 32` UTF-8 bytes to avoid `PyJWT` `InsecureKeyLengthWarning`), `ACTIVITY_HOST`, `ACTIVITY_PORT`, `ACTIVITY_REDIRECT_URI`, and `ACTIVITY_CORS_ORIGINS` (returns `None` when completely unconfigured; raises `ValueError` on partial/invalid config).
  - `activity/schemas.py`: Pydantic v2 HTTP request/response models and canonical WS envelopes (`{ type, payload, reqId? }`, `{ type: "ack", payload: { reqId, ok, code?, error? } }`, `auth`, `room_state`) matching Section 4 of [SongGuesserTechDesign.md](SongGuesserTechDesign.md).
  - `data/metrics/constants.py`: add `ACTIVITY_ROOM_CREATED`, `ACTIVITY_GAME_COMPLETED`, `ACTIVITY_AUTH_RESTRICTED`, and `ACTIVITY_AUTH_FAILED` to `MetricName`, and add `ACTIVITY_AUTH_FAILED` + `ACTIVITY_AUTH_RESTRICTED` to `PASSIVE_METRIC_KEYS`.
  - `utils/alerting.py`: add `"activity"` to `_ALLOWED_LOGGER_PREFIXES` and add `"DISCORD_CLIENT_SECRET"` and `"ACTIVITY_JWT_SECRET"` to `_extra_secrets()`.
  - `tests/conftest.py`: add `autouse` fixture clearing `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `ACTIVITY_JWT_SECRET`, `ACTIVITY_HOST`, `ACTIVITY_PORT`, `ACTIVITY_REDIRECT_URI`, and `ACTIVITY_CORS_ORIGINS`.
  - Tests: `tests/core/test_command_sync.py`, `tests/activity/test_config.py`, `tests/activity/test_schemas.py`, `tests/utils/test_alerting.py`.
- **Key Invariants:**
  - `sync.py` still boots `GrouchiBot(connect_db=False)` and works identically when no Entry Point command exists yet.
  - `load_activity_config()` fails fast on partial config so misconfigured deploys never silently run half-enabled.
  - Public auth failures/restrictions never trigger active DB metric flushes on idle days.
- **Exit Criteria:**
  - Unit tests verify sanitized `type == 4` preservation on global sync and global clear, config unset/partial/valid/invalid cases, Pydantic wire schemas, passive metric membership, and `activity` logger alerting + secret redaction.
  - Full `.venv/bin/pytest`, `.venv/bin/pyright`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .` pass.

---

## Milestone 4: Discord OAuth Client & `aiohttp.web` HTTP Routes

- **Dependencies:** M1, M2, M3.
- **Goal:** Implement the game-agnostic Discord OAuth2 code-exchange client and the `aiohttp.web` HTTP endpoints (`GET /api/health`, `POST /api/discord/auth`) with CORS middleware, guild membership + channel verification, member profile resolution, and plain-text restriction responses.
- **Scope & Key Files:**
  - `activity/discord_oauth.py`: `DiscordOAuthClient` backed by an `aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10.0))` posting `application/x-www-form-urlencoded` (`data=...`) to `https://discord.com/api/v10/oauth2/token` and fetching `/api/v10/users/@me`, handling `429` via JSON `retry_after` (with `Retry-After` header fallback, bounded retry up to `3.0s`).
  - `activity/member_resolver.py`: protocol + adapter resolving guild presence, channel existence (`guild.get_channel_or_thread` before OAuth), `discord.Member` (`get_member` + `is_guild_chunked(guild=guild)` guard + `3.0s` `fetch_member` fallback mapping `NotFound` -> `403`, `429` -> `429`, `TimeoutError`/other `HTTPException` -> `502`), `view_channel` check, server profile (`display_name`, `display_avatar.replace(size=128).url`), and calling `services.common.check_user_restriction` without importing `core/` or `views/`.
  - `activity/routes.py`:
    - CORS middleware honoring `ActivityConfig.cors_origins` (including `OPTIONS` preflight, catching `aiohttp.web.HTTPException` so error responses always include CORS headers, and skipping header mutation when `response.prepared` is `True`).
    - `GET /api/health` returning `{ "status": "ok", "activeRooms": ... }`.
    - `POST /api/discord/auth` implementing shutdown check (`503`), bounded validation (`code`/`instanceId <= 256`, snowflake regex `^[0-9]{15,22}$`, `400`), guild-only check (`403 guild_only`), guild + pre-OAuth channel existence check (`403 guild_not_found` / `channel_access_denied`), OAuth exchange (`401` / `429` / `502`), member + `view_channel` check (`403 not_guild_member` / `channel_access_denied`, `429`/`502` on transient `fetch_member` failures), restriction check (`403 user_restricted` with plain-text message + `restrictionType` + `expiresAt`, or `503 restriction_check_unavailable`), `room_manager.join_or_create_room(...)` (`403 room_context_mismatch`, `409 room_full`, `503 server_at_capacity`), JWT minting, and metrics recording.
  - Tests: `tests/activity/test_discord_oauth.py`, `tests/activity/test_routes.py` (using `aiohttp.test_utils.TestClient`).
- **Key Invariants:**
  - No `POST /api/discord/auth` path executes PostgreSQL queries on warm startup caches (restrictions read preloaded caches).
  - Plain-text restriction messages contain zero Discord `<t:...>` markdown and `activity/` never imports `views/`.
  - Client/user `4xx` responses log at `INFO`/`WARNING` without tracebacks to avoid Discord error webhook alert spam.
- **Exit Criteria:**
  - `aiohttp` integration tests cover happy-path auth (new room, pending reservation handoff, guest arrival before host, idempotent rejoin), DM rejection (`guild_only`), missing guild (`guild_not_found`), non-member (`not_guild_member`), wrong/inaccessible channel (`channel_access_denied`), cross-guild `instanceId` spoofing (`room_context_mismatch`), blocked role and active timeout (`user_restricted` plain text + structured fields), fail-closed restriction error (`503`), room full (`409`), server capacity (`503`), OAuth failure (`401`), Discord `429` JSON `retry_after` retry + exhaustion, and CORS on preflight + `404`/`405` errors.
  - Full `.venv/bin/pytest`, `.venv/bin/pyright`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .` pass.

---

## Milestone 5: Native WebSocket Hub & `ActivityServer`

- **Dependencies:** M4.
- **Goal:** Build the game-agnostic `aiohttp.web` native WebSocket handler (`GET /ws`) implementing `RoomEventSink` with bounded per-socket outbound queues, plus the `ActivityServer` lifecycle wrapper (`start()` / `aclose()`) that registers `SongGuesserGameHandler`.
- **Scope & Key Files:**
  - `activity/ws.py`:
    - `WebSocketHub` implementing synchronous `RoomEventSink.flush_event_batch(...)` via staged connection activation inside `room.lock`, bounded per-`(instance_id, player_id, connection_id)` `asyncio.Queue(maxsize=128)` drained by a dedicated per-socket writer task (preserving strict causal frame ordering, closing slow consumers with `4005`, ensuring `close_connection` unsubscribes immediately and never drops on a full queue), and tracking pre-auth `/ws` sockets for clean `close_all(4001)` shutdown.
    - `GET /ws` handler rejecting new upgrades with `4001` during shutdown, configuring `WebSocketResponse(heartbeat=25.0, max_msg_size=16_384, timeout=3.0)` (emitting RFC 6455 `1009` on oversized frames; encoding close `message=reason.encode("utf-8")`), 5-second initial `auth` frame timeout (no JWT in query string), JWT + live guild membership + restriction verification (`4000` / `4003`), staged admission inside `room.lock` (re-verifying shutdown/liveness/context/capacity after `await`s, `connection_id`-scoped `4002` replacement, and strict `4002` -> `room_state` -> `player_joined` flush ordering), `ping`/`pong`, routing of all game events through `room_manager.dispatch_client_event(...)` with Universal Ack Rule (`{ type: "ack", payload: ... }`), and `connection_id`-guarded disconnect teardown.
    - Close codes `1009` and `4000`-`4005` matching [SongGuesserTechDesign.md](SongGuesserTechDesign.md).
  - `activity/server.py`: `ActivityServer` assembling `aiohttp.web.Application`, `AppRunner(app, shutdown_timeout=5.0)`, `TCPSite`, `DiscordOAuthClient`, `WebSocketHub`, `ActivityRoomManager(default_game_type=GameType.SONGGUESSER)` (with `SongGuesserGameHandler` registered), plus clean `start()` (cleaning up `runner` and `DiscordOAuthClient` if `site.start()` raises) and idempotent `aclose()` (setting `_is_shutting_down`, stopping site, awaiting `room_manager.shutdown()`, closing any remaining pre-auth sockets via `ws_hub.close_all(4001)`, closing the OAuth session, and cleaning up the runner).
  - Tests: `tests/activity/test_ws.py`, `tests/activity/test_server.py`.
- **Key Invariants:**
  - Never accept JWTs in WebSocket query parameters.
  - Per-socket writer tasks guarantee strict causal ordering (`room_state` always precedes subsequent room events) and never allow a stalled client to block broadcasts.
  - `aclose()` is idempotent and leaves zero lingering `asyncio.Task`s or unclosed `aiohttp` sessions.
- **Exit Criteria:**
  - Full end-to-end WebSocket tests over `aiohttp.test_utils` exercise: auth timeout (`4000`), invalid/expired JWT (`4000`), kicked/restricted user (`4003`), room full (`4004` + player pruning), multi-device socket replacement (`4002` + stale socket disconnect no-op), reconnect `room_state` resync across phases, complete 2-player SongGuesser game loop (submit, ready, close guess, exact guess non-spoiler chat + early round-end, reveal, results, lobby reset), Universal Ack Rule (`reqId` present + error without `reqId`), and graceful shutdown (`4001`).
  - Full `.venv/bin/pytest`, `.venv/bin/pyright`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .` pass.

---

## Milestone 6: Play GroupCog, DynamicItem Views, Lifecycle Cutover & Docs

- **Dependencies:** M5.
- **Goal:** Wire `ActivityServer` into `GrouchiBot` startup/shutdown, expose `/play songguesser` and `@grouchibot play songguesser` backed by reusable play handlers and `DynamicItem` Launch/Join buttons, and update project documentation.
- **Scope & Key Files:**
  - `views/play/formatting.py` & `views/play/embeds.py`: exhaustive error formatters (`match` + `assert_never`), game-agnostic active-room status embed (game display name, host, connected player count, status label) and launch embed.
  - `views/play/views.py`: stateless `ActivityLaunchButton(discord.ui.DynamicItem[discord.ui.Button[Any]], template=r"^activity:launch:(?P<game_type>[a-z0-9_]+)$")` (wrapped in `discord.ui.View(timeout=None)`, validating `game_type` in `callback` rather than `from_custom_id`) running `authorize_guild_user_interaction(interaction=interaction)` first, looking up `get_activity_room_manager()` lazily, reserving a pending room for `(channel_id, game_type, clicker)` when no active room or unexpired reservation exists, and calling `interaction.response.launch_activity()` (rolling back our exact reservation on `discord.HTTPException`).
  - `handlers/play/common.py` & `handlers/play/songguesser.py`:
    - Reusable `handle_play_game_slash(*, interaction, game_type)` (guild check -> `get_activity_room_manager()` -> active room check yielding ephemeral status embed + Join button vs pending-room reservation + `interaction.response.launch_activity()` with exact-reservation rollback on `HTTPException`).
    - Reusable `handle_play_game_mention(*, ctx, game_type)` (active room status embed + Join button vs pending-room reservation + Launch button, calling `mark_mention_command_succeeded(context=ctx)`).
    - Thin SongGuesser entrypoints delegating with `GameType.SONGGUESSER`.
  - `command_docs/play.py` (and registration in help/command docs): usage docs for `@grouchibot play` and `@grouchibot play songguesser`.
  - `cogs/play.py`: `PlayCog(commands.GroupCog, group_name="play")` with `@app_commands.guild_only()`, `songguesser` subcommand using `extras=slash_defer_extras(SlashDeferPolicy.NONE)`, `@commands.group(name="play", invoke_without_command=True, case_insensitive=True)` (`play_mention_group`), and `cog_load` registering `bot.add_dynamic_items(ActivityLaunchButton)`.
  - `core/bot.py` & `core/lifecycle.py`:
    - Add `enable_activity_server: bool | None = None` and `bot.activity_server: ActivityServer | None = None` on `GrouchiBot`.
    - Validate `load_activity_config()` early in `run_startup` and start `ActivityServer` + `set_activity_room_manager(server.room_manager)` after `start_error_alerting` and `start_metrics_collector` when enabled and configured.
    - Stop `ActivityServer` before `super().close()` in `GrouchiBot.close()` (wrapped in `try/finally` so `super().close()` and `run_shutdown` always run), and register idempotent `_close_activity_server` last in `run_shutdown`'s `AsyncExitStack` (runs first).
  - Docs & config templates:
    - Update `docs/Architecture.md` to document the `activity/` top-level transport layer and `domain/{activity,songguesser}/` + `services/{activity,songguesser}/` boundaries.
    - Update `.env.example` with optional Activity env vars (`DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `ACTIVITY_JWT_SECRET`, `ACTIVITY_HOST`, `ACTIVITY_PORT`, `ACTIVITY_REDIRECT_URI`, `ACTIVITY_CORS_ORIGINS`).
    - Add user guide `docs/SongGuesser.md` and optional Cloudflare Tunnel + Activity setup notes in `docs/Deployment.md`.
  - Tests: `tests/views/play/test_views.py`, `tests/handlers/play/test_play.py`, `tests/cogs/test_play.py`, `tests/core/test_lifecycle.py` updates.
- **Key Invariants:**
  - `/play songguesser` uses `slash_defer_extras(SlashDeferPolicy.NONE)` so `interaction.response.launch_activity()` works without `InteractionResponded` errors while `GrouchiCommandTree` still enforces user restrictions.
  - `sync.py` (`connect_db=False`) never starts `ActivityServer`.
  - Clicking an older `activity:launch:<game_type>` button after a bot restart still enforces restrictions, preserves the intended game type, and launches cleanly.
- **Exit Criteria:**
  - Unit tests cover slash launch (new room vs active room ephemeral Join button vs `HTTPException` rollback vs unavailable server), mention launch/join, `DynamicItem` restriction-first enforcement and stale-button re-reservation, and `GrouchiBot.close()` / `run_startup` / `run_shutdown` ordering.
  - Full `.venv/bin/pytest`, `.venv/bin/pyright`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .` pass.
  - Ready for `python sync.py --guild <dev_guild_id>` / `!deploy --sync` once Discord Developer Portal Activities (`handler: 2`), URL Mappings, and Cloudflare Tunnel are configured.

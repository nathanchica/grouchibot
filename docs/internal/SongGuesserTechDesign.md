<!-- public-docs: ignore -->
# SongGuesser: Technical Design

Technical architecture and wire contract for hosting a **generalized multiplayer Discord Activity platform** inside `grouchibot` with **SongGuesser** as the first game plugin, implementing [SongGuesserRequirements.md](SongGuesserRequirements.md). Assumes **Phase 0** of [DomainLayerMigration.md](DomainLayerMigration.md) (`domain/` package + `DomainError`) is in place so pure contracts, constants, errors, and business rules live natively in `domain/`.

---

## 1. Layer Placement & Codebase Alignment

The design separates **pure domain contracts & rules** (`domain/activity/` + `domain/songguesser/`), **in-memory runtime & orchestration** (`services/activity/` + `services/songguesser/`), and **inbound transports** (`cogs/` + `handlers/` + `views/` and `activity/`), preserving `grouchibot`'s strict layer rules ([Architecture.md](../Architecture.md)):

```text
Discord Gateway                         Discord Activity Proxy (*.discordsays.com)
      │                                                 │
      ▼                                                 ▼
cogs/play.py                                    activity/  (new top-level transport pkg)
      │                                           ├── config.py          (env parsing)
      ▼                                           ├── discord_oauth.py   (OAuth2 + /users/@me)
handlers/play/                                    ├── member_resolver.py (guild profile + restrictions)
  ├── common.py      (shared launch/join flow)    ├── routes.py          (HTTP endpoints + CORS)
  └── songguesser.py (/play & mention entry)      ├── ws.py              (native WebSocket hub)
      │                                           ├── schemas.py         (Pydantic wire envelopes)
      ▼                                           └── server.py          (aiohttp.web runner)
views/play/                                             │
  ├── embeds.py      (game-agnostic status embeds)      │
  ├── formatting.py  (error formatters)                 │
  └── views.py       (DynamicItem ActivityLaunchButton) │
      │                                                 │
      └───────────────────────┬─────────────────────────┘
                              ▼
               services/activity/  (shared live room runtime & session orchestration)
                 ├── events.py      (RoomEventBatch synchronous event/close collector)
                 ├── models.py      (mutable ActivityPlayer, ActivityRoom[GameStateT])
                 ├── protocol.py    (ActivityGameHandler[GameStateT], RoomTransitionRunner,
                 │                   _RoomSession, RoomEventSink)
                 ├── rate_limit.py  (reusable sliding-window rate limiter)
                 ├── runtime.py     (get_activity_room_manager / set_activity_room_manager)
                 ├── token.py       (HS256 session JWT sign/verify via PyJWT)
                 └── manager.py     (ActivityRoomManager: rooms, players, host/TTL lifecycle,
                                     RoomTransitionRunner, event dispatch to registered handlers)
                              │
                              ▼ (registered plugin by GameType)
               services/songguesser/  (SongGuesser live game runtime)
                 ├── models.py      (mutable SongGuesserState with phase_task & asyncio.Event)
                 └── handler.py     (SongGuesserGameHandler implementing ActivityGameHandler)
                              │
                              ▼ (pure domain layer, imported by all layers above)
               domain/activity/                       domain/songguesser/
                 ├── constants.py (TTLs, caps, codes)   ├── constants.py (timers, scoring, URL allowlist)
                 ├── errors.py    (ActivityError)       ├── errors.py    (SongGuesserError)
                 └── models.py    (GameType, frozen     ├── models.py    (GamePhase, SubmittedSong,
                                   DTOs, snapshots)     │                 RevealSummary, frozen inputs)
                                                        └── rules.py     (normalize_song_title, rapidfuzz
                                                                          close match, URL allowlist, scoring)
```

### Dependency & Packaging Rules

- **Pure domain packages (`domain/activity/`, `domain/songguesser/`):**
  - Own all zero-I/O constants, enums (`GameType`, `GamePhase`, close codes), frozen DTOs/snapshots (`ReservePendingRoomInput`, `JoinRoomInput`, `PendingRoomReservation`, `ActiveRoomSummary`, `ActionAck`, `SessionTokenPayload`, `SubmittedSong`, `RevealSummary`, etc.), `DomainError` subclasses (`ActivityError`, `SongGuesserError`), and pure SongGuesser rules (`normalize_song_title`, `is_close_guess`, `is_allowed_media_url`, `calculate_guess_score`, `calculate_submitter_bonus`).
  - Zero `asyncio`, `aiohttp`, `PyJWT`, `discord.py`, or `sqlalchemy` imports (enforced by `tests/test_domain_boundaries.py`).
  - Imported directly by `services/`, `activity/`, `views/`, `handlers/`, and `cogs/`.
- **New top-level package `activity/`:** Acts as an inbound HTTP/WS transport layer parallel to `cogs/` + `handlers/`.
  - Must be added to `[tool.ruff.lint.isort].known-first-party` in [pyproject.toml](../../pyproject.toml).
  - Documented in [Architecture.md](../Architecture.md) alongside existing layers.
  - May import `domain/`, `services/`, `utils/`, `data/metrics/` (receives a minimal guild/member resolver protocol from `core/lifecycle.py` rather than importing `core/`).
  - Must **never** import `cogs/`, `handlers/`, `views/`, or `core/`, and must **never** be imported by `domain/`, `services/`, `views/`, `data/`, `handlers/`, `cogs/`, or `utils/`.
- **Runtime lookup without layer leaks (`services/activity/runtime.py`):**
  - Mirror `services/party/scheduler.py` (`get_party_expiration_scheduler` / `set_party_expiration_scheduler`): expose `get_activity_room_manager() -> ActivityRoomManager | None` and `set_activity_room_manager(manager: ActivityRoomManager | None) -> None`.
  - `cogs/play.py`, `handlers/play/`, and `views/play/` look up `get_activity_room_manager()` lazily on command/button invocation, avoiding both `core/`/`activity/` imports and startup-ordering bugs (`load_cogs` runs before `ActivityServer.start()`).
- **Shared runtime `services/activity/`:**
  - Never imports `aiohttp`, `discord.py`, `cogs/`, `handlers/`, `views/`, `activity/`, or any specific game package (`services/songguesser/` or `domain/songguesser/`).
  - Owns live mutable room/player runtime objects (`ActivityPlayer`, `ActivityRoom[GameStateT]` holding `asyncio.Lock` and `asyncio.Task`s), `RoomEventBatch`, `SlidingWindowRateLimiter`, `PyJWT` session signing/verification, and `ActivityRoomManager`.
  - `ActivityRoomManager` receives `default_game_type: GameType` via `__init__` (never hardcodes `GameType.SONGGUESSER` inside `services/activity/`).
  - All functions with more than 2 parameters use keyword-only `*` arguments and frozen input DTOs (`ReservePendingRoomInput`, `JoinRoomInput`, etc.) to satisfy `PLR0917`.
- **Game runtime plugin `services/songguesser/`:**
  - Implements `ActivityGameHandler[SongGuesserState]` from `services/activity/protocol.py` using pure rules/types from `domain/songguesser/` and registers itself with `ActivityRoomManager` for `GameType.SONGGUESSER` during server assembly.
  - Never imports `aiohttp`, `discord.py`, `cogs/`, `handlers/`, `views/`, or `activity/`.
- **Strict Pyright coverage:** `"domain"` is already in `[tool.pyright].strict` (Phase 0); add `"activity"`, `"services/activity"`, and `"services/songguesser"` to `[tool.pyright].strict` in [pyproject.toml](../../pyproject.toml).
- **No database layer changes:** Zero models or Alembic migrations under `data/`; restriction checks reuse `services.common.check_user_restriction` (reading preloaded `ServerConfig` and `UserTimeout` caches).

---

## 2. Runtime Lifecycle, Configuration & Dependencies

### 2.1 Dependencies

- **HTTP + WebSocket server:** `aiohttp.web` (already installed via `discord.py>=2.7.0`, zero new web frameworks).
- **JWT signing/verification:** Add `PyJWT>=2.10.0` (tiny pure-Python dependency) to [requirements.txt](../../requirements.txt) for HS256 session JWTs with standard `exp`/`iat` validation.

### 2.2 Environment Configuration (`activity/config.py`)

| Env Var | Required | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `DISCORD_CLIENT_ID` | Yes (to enable server) | `None` | Discord Application ID (also used for default CORS origin `https://<id>.discordsays.com`). |
| `DISCORD_CLIENT_SECRET` | Yes (to enable server) | `None` | OAuth2 client secret for exchanging Embedded App SDK auth codes. |
| `ACTIVITY_JWT_SECRET` | Yes (to enable server) | `None` | HMAC-SHA256 signing secret (min 32 chars recommended) for player session JWTs. |
| `ACTIVITY_HOST` | No | `127.0.0.1` | Bind address for `aiohttp.web.TCPSite` (loopback only when behind `cloudflared`). |
| `ACTIVITY_PORT` | No | `8080` | Local TCP port for the Activity HTTP/WS server. |
| `ACTIVITY_REDIRECT_URI` | No | `None` | Optional OAuth2 `redirect_uri` if configured in Discord Developer Portal (omitted from token exchange payload when unset, matching Embedded App SDK defaults). |
| `ACTIVITY_CORS_ORIGINS` | No | `https://<CLIENT_ID>.discordsays.com` | Comma-separated allowed CORS origins (add local tunnel URL in dev if needed). |

**Activation behavior:**
- `load_activity_config()` returns an `ActivityConfig` dataclass if all three required vars (`DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `ACTIVITY_JWT_SECRET`) are set; returns `None` if all three are unset (Activity server disabled cleanly); raises a clear startup `ValueError` if only partially configured, invalid (e.g. non-integer port), or if `len(ACTIVITY_JWT_SECRET.encode("utf-8")) < 32` (preventing `PyJWT >= 2.10` `InsecureKeyLengthWarning`).
- `GrouchiBot.__init__` accepts `enable_activity_server: bool | None = None` (defaulting to `connect_db` when `None`, mirroring `enable_metrics` and `enable_error_alerts`).
  - `sync.py` instantiates `GrouchiBot(connect_db=False)`, so it **never** binds a TCP port.
  - Tests pass `enable_activity_server=False` (and `tests/conftest.py` clears `DISCORD_CLIENT_*` / `ACTIVITY_*` env vars).

### 2.3 Startup & Shutdown Wiring (`core/bot.py` & `core/lifecycle.py`)

- **Startup (`run_startup`):**
  1. Validate `load_activity_config()` early alongside `require_alert_webhook_url()` (when `bot.enable_activity_server` is true) so misconfigured partial env vars fail fast before DB/cog work.
  2. After `load_cogs(bot)`, `start_error_alerting`, and `start_metrics_collector` are running (so startup/runtime errors alert properly and metrics are live before the first HTTP request), assemble `ActivityRoomManager(default_game_type=GameType.SONGGUESSER, ...)`, register `SongGuesserGameHandler` for `GameType.SONGGUESSER`, and start `ActivityServer` (`aiohttp.web.AppRunner(app, shutdown_timeout=5.0)` + `TCPSite` bound to `ACTIVITY_HOST:ACTIVITY_PORT`) on the bot's active `asyncio` event loop.
  3. Register the manager via `set_activity_room_manager(server.room_manager)` and attach `bot.activity_server = server`.
- **Shutdown ordering (`GrouchiBot.close()` + `run_shutdown`):**
  1. In `GrouchiBot.close()`, stop `ActivityServer` **before** awaiting `super().close()` wrapped in `try/finally` (or catching/logging inside `_close_activity_server`) so in-flight `POST /api/discord/auth` member lookups never hit a closed `bot.http` session AND a failure closing `ActivityServer` can never skip `super().close()` or `run_shutdown(self)`. Also register an idempotent `_close_activity_server(bot)` callback **last** in `run_shutdown`'s LIFO `AsyncExitStack` (so it runs first before metrics drain and caches clear if `run_shutdown` is called directly).
  2. `ActivityServer.aclose()` sequence (idempotent):
     - Set `_is_shutting_down = True` (causes `POST /api/discord/auth` to return `503 server_shutting_down` and new `GET /ws` upgrades to close immediately with `4001`) and clear `set_activity_room_manager(None)`.
     - Call `site.stop()` to stop accepting new TCP connections.
     - `await room_manager.shutdown()` (invokes `on_room_closing` on every active room's game handler, cancels and awaits all platform and game `asyncio.Task`s via `asyncio.gather(..., return_exceptions=True)`, closes active room WebSockets with `4001 server_restarting`, and clears in-memory stores).
     - Call `await ws_hub.close_all(code=4001, reason="server_restarting")` to close any remaining pre-auth `/ws` sockets and drain writer tasks within a short bounded timeout.
     - Close the shared OAuth `aiohttp.ClientSession` and call `runner.cleanup()` (bounded by `shutdown_timeout=5.0` so systemd deploy restarts never stall for aiohttp's 60s default).

---

## 3. Shared Room, Event Batch & Game Plugin Abstractions (`domain/activity/` & `services/activity/`)

### 3.1 Core Models (`domain/activity/models.py` & `services/activity/models.py`)

Pure frozen models (`GameType`, `ReservePendingRoomInput`, `JoinRoomInput`, `PendingRoomReservation`, `ActiveRoomSummary`, `ActionAck`, `SessionTokenPayload`, `PlayerStateSnapshot`, `RoomStateSnapshot`) live in `domain/activity/models.py`; live mutable runtime state (`ActivityPlayer`, `ActivityRoom[GameStateT]` holding `asyncio.Lock` and `asyncio.Task`s) lives in `services/activity/models.py`:

```python
class GameType(StrEnum):
    SONGGUESSER = "songguesser"


@dataclass(slots=True)
class ActivityPlayer:
    id: str  # Discord user ID snowflake
    name: str  # Guild display name
    avatar_url: str  # Guild/global/default avatar URL
    connected: bool = False
    has_connected: bool = False
    connection_id: str | None = None
    joined_at_monotonic: float = 0.0


@dataclass(slots=True)
class ActivityRoom[GameStateT]:
    instance_id: str
    channel_id: int
    guild_id: int
    game_type: GameType
    max_players: int
    game_state: GameStateT
    created_at_monotonic: float
    had_connected_player: bool = False
    host_id: str | None = None
    host_name: str | None = None
    players: dict[str, ActivityPlayer] = field(default_factory=dict)  # join-ordered
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    is_closed: bool = False
    host_grace_task: asyncio.Task[None] | None = None
    empty_cleanup_task: asyncio.Task[None] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ReservePendingRoomInput:
    channel_id: int
    guild_id: int
    game_type: GameType
    host_id: str
    host_name: str


@dataclass(frozen=True, slots=True, kw_only=True)
class JoinRoomInput:
    instance_id: str
    channel_id: int
    guild_id: int
    user_id: str
    display_name: str
    avatar_url: str
    requested_game_type: GameType | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class PendingRoomReservation:
    channel_id: int
    guild_id: int
    game_type: GameType
    host_id: str
    host_name: str
    expires_at_monotonic: float


@dataclass(frozen=True, slots=True, kw_only=True)
class ActiveRoomSummary:
    instance_id: str
    channel_id: int
    game_type: GameType
    game_display_name: str
    host_name: str | None
    connected_player_count: int
    status_label: str  # e.g. "In Lobby", "Submitting Songs", "Guessing (2/5)"
```

### 3.2 Synchronous Event Batch, Staged Socket Activation & Causal Frame Ordering (`services/activity/events.py`)

To guarantee that `ActivityRoom.lock` is **never** held across network I/O while also preserving strict causal frame order and preventing broadcasts from leaking to unauthenticated/rejected sockets:

1. **Synchronous `RoomEventBatch` collector:** Every locked state transition (both in `ActivityRoomManager` and inside `ActivityGameHandler` hooks) receives a `RoomEventBatch` and synchronously appends outbound actions:
   - `event_batch.broadcast(event_type=..., payload=..., exclude_connection_id=None)`
   - `event_batch.send_to_player(player_id=..., connection_id=..., event_type=..., payload=...)`
   - `event_batch.close_connection(player_id=..., connection_id=..., code=..., reason=...)`
2. **Staged socket activation inside `room.lock`:** Before calling `room_manager.on_player_connected(...)`, `activity/ws.py` stages the socket in `WebSocketHub` (tracked for shutdown cleanup, but **not** subscribed to room broadcasts yet). `on_player_connected` accepts a synchronous `on_admitted: Callable[[], None]` callback (or calls `sink.activate_connection(...)`) that subscribes `(instance_id, player_id, connection_id)` inside `room.lock` only after admission succeeds and immediately before `sink.flush_event_batch(...)`. Rejected sockets (`4000` / `4004`) are never subscribed and never see room events, and accepted sockets are guaranteed to receive `room_state` before any subsequent room broadcast.
3. **Non-blocking per-connection queue & unfailing close:** `WebSocketHub` implements `RoomEventSink` with synchronous `flush_event_batch(instance_id=..., event_batch=...)` backed by a bounded `asyncio.Queue(maxsize=128)` per active `(instance_id, player_id, connection_id)` drained by a dedicated per-socket writer task.
   - If a regular event hits a full queue (slow consumer), the hub immediately unsubscribes the connection and triggers a close (`4005`) without blocking the room.
   - `close_connection` (`4001` / `4002` / `4005`) immediately removes the connection from broadcast delivery and **never** drops on a full queue (it drains/replaces pending queued items with a close sentinel or cancels the writer task and schedules `ws.close`).
4. **Typed timer transition runner (`RoomTransitionRunner[GameStateT]`):** `manager.register_handler(handler: ActivityGameHandler[GameStateT])` returns (or binds via `handler.bind_transition_runner(runner)`) a typed `RoomTransitionRunner[GameStateT]`. Game timer tasks call `await runner.run(instance_id=..., callback=...)`, which acquires `room.lock`, aborts cleanly if `room.is_closed`, the room was deleted, or `room.game_type != handler.game_type`, runs `callback(room: ActivityRoom[GameStateT], event_batch: RoomEventBatch)` with zero `Any` casts under Pyright `strict`, flushes `event_batch` onto `RoomEventSink`, and releases `room.lock`.

### 3.3 Game Plugin Protocol & Pyright Typing (`services/activity/protocol.py`)

Every multiplayer game registers an `ActivityGameHandler[GameStateT]` with `ActivityRoomManager`:

```python
class ActivityGameHandler[GameStateT](Protocol):
    @property
    def game_type(self) -> GameType: ...
    @property
    def display_name(self) -> str: ...
    @property
    def max_players(self) -> int: ...

    def bind_transition_runner(self, *, runner: RoomTransitionRunner[GameStateT]) -> None: ...
    def create_initial_state(self, *, instance_id: str) -> GameStateT: ...
    def describe_status(self, *, room: ActivityRoom[GameStateT]) -> str: ...
    def build_game_snapshot(
        self,
        *,
        room: ActivityRoom[GameStateT],
        player_id: str,
        now_monotonic: float,
    ) -> dict[str, object]: ...

    def on_player_joined(
        self,
        *,
        room: ActivityRoom[GameStateT],
        player: ActivityPlayer,
        is_rejoin: bool,
        event_batch: RoomEventBatch,
    ) -> None: ...

    def on_player_disconnected(
        self,
        *,
        room: ActivityRoom[GameStateT],
        player_id: str,
        event_batch: RoomEventBatch,
    ) -> None: ...

    def handle_client_event(
        self,
        *,
        room: ActivityRoom[GameStateT],
        player_id: str,
        event_type: str,
        payload: dict[str, object],
        event_batch: RoomEventBatch,
    ) -> ActionAck: ...

    def on_room_closing(self, *, room: ActivityRoom[GameStateT]) -> list[asyncio.Task[object]]: ...
```

(`on_room_closing` cancels any game-owned background tasks and returns them so `await room_manager.shutdown()` can await every cancelled task cleanly.)

Notice every hook is **synchronous** (mutating state under `room.lock`, scheduling any background `asyncio.Task`s via its typed `RoomTransitionRunner[GameStateT]`, and appending events to `event_batch`), which completely eliminates lock-reentrancy and awaiting-under-lock hazards! For `pyright` strict mode over heterogeneous registered games, `_ManagedRoom[GameStateT]` implements a non-generic internal `_RoomSession` protocol exposing non-generic forwarding methods (`describe_status`, `build_game_snapshot`, `on_player_joined`, `on_player_disconnected`, `handle_client_event`, `on_room_closing`), keeping `manager.py` 100% `Any`-free.

`ActivityRoom` also exposes a shared `prune_disconnected_players()` helper (used on both `results -> lobby` and 0-song `submission -> lobby` resets) that skips `room.host_id` while `host_grace_task` is active and clears `room.host_id = None` and `room.host_name = None` if `room.host_id` is pruned.

### 3.4 What `ActivityRoomManager` Owns vs What Each Game Owns

| Concern | Owned By |
| :--- | :--- |
| `instance_id` / `channel_id -> set[str]` multi-instance room indexing (ignoring 0-player rooms in channel summary; reaping only previously-connected or `> 5s` stale 0-player rooms on new `instance_id`) & `MAX_ACTIVE_ROOMS` cap | `ActivityRoomManager` (`services/activity/manager.py`) |
| `PendingRoomReservation` (`channel_id -> game_type, host_id`, 120s TTL, exact-reservation rollback via `release_pending_room(channel_id=..., reservation=...)`) | `ActivityRoomManager` |
| `ActivityPlayer` upsert, profile refresh (including `room.host_name`), `max_players` enforcement, pruning never-connected players on `4004 room_full` | `ActivityRoomManager` |
| Staged socket activation inside `room.lock`, `connection_id`-scoped single-device `4002` replacement without spurious leave/join, and `player_joined` / `player_left` broadcasts | `ActivityRoomManager` + `WebSocketHub` |
| Host pre-seeding, 30s host arrival grace armed on every room creation (clearing both `host_id` and `host_name` on 0-player expiry), host promotion on disconnect (`new_host`) | `ActivityRoomManager` |
| 90s empty-room cleanup (armed on room creation AND on last disconnect; cancelled on connect) & `async shutdown()` awaiting all cancelled tasks (`4001`) | `ActivityRoomManager` |
| Full `room_state` envelope (`{ instanceId, gameType, hostId, hostName, isHost, players, game }`) | `ActivityRoomManager` (delegates `game` dict to `handler.build_game_snapshot`) |
| Per-game state, phases, scores, game timers, domain validation, `SlidingWindowRateLimiter` ownership, `ACTIVITY_GAME_COMPLETED` metric, and game events | Game plugin (e.g. `SongGuesserGameHandler` in `services/songguesser/handler.py`) |

---

## 4. HTTP & Native WebSocket Contract (Frontend Interface)

All endpoints below are mounted under the paths Discord's URL Mappings forward to (remember Discord strips the mapped prefix, so map `/api -> https://<tunnel>/api` and `/ws -> https://<tunnel>/ws`).

### 4.1 HTTP Endpoints

#### `GET /api/health`
- Returns `200 OK`: `{ "status": "ok", "activeRooms": <int> }`.

#### `POST /api/discord/auth`

Authenticates a Discord Activity player, verifies guild membership and channel access, enforces grouchibot guild restrictions, joins/creates the room for `instanceId`, and issues a game session JWT.

**Discord SDK OAuth scope:** Frontend calls `discordSdk.commands.authorize({ ..., scope: ["identify"] })` only (never request `guilds` or `guilds.members.read`; `grouchibot` resolves guild membership locally).

**Request JSON:**
```json
{
  "code": "<oauth2_code_from_discord_sdk>",
  "instanceId": "<discord_activity_instance_id>",
  "channelId": "<discord_channel_id_snowflake>",
  "guildId": "<discord_guild_id_snowflake_or_null>",
  "gameType": "songguesser"
}
```
(`gameType` is optional; when omitted, an existing room's `gameType` or a consumed `PendingRoomReservation.game_type` wins, defaulting to `"songguesser"` in v1.)

**Validation & Auth Flow:**
1. Reject immediately with `503 server_shutting_down` if `ActivityServer` is shutting down.
2. Validate request JSON with Pydantic (non-empty `code` and `instanceId` bounded to `<= 256` chars; numeric snowflake `channelId` matching `^[0-9]{15,22}$`; optional numeric snowflake `guildId` matching `^[0-9]{15,22}$`; valid optional `gameType`).
3. Require non-empty `guildId`. If missing/null, return `403` `{ "error": "This Activity is only available in Discord servers.", "code": "guild_only" }`.
4. Resolve `guild = bot.get_guild(int(guild_id))` (else `403 guild_not_found`) and check `channel = guild.get_channel_or_thread(int(channel_id))` **before** exchanging the OAuth code (if `channel is None`, return `403 channel_access_denied` without burning an OAuth code or outbound HTTP call).
5. Exchange `code` at `POST https://discord.com/api/v10/oauth2/token` using `application/x-www-form-urlencoded` (`data={...}`, **not** JSON) with an explicit `aiohttp.ClientTimeout(total=10.0)` and `grant_type=authorization_code`, `client_id`, `client_secret`, `code` (plus `redirect_uri` only when `ACTIVITY_REDIRECT_URI` is configured). On `429`, read fractional JSON `retry_after` (falling back to `Retry-After` header) and retry once if `<= 3.0s`.
6. Fetch `GET https://discord.com/api/v10/users/@me` with `Authorization: Bearer <access_token>` (same timeout and `429` handling) to verify `user_id` server-side.
7. Resolve `discord.Member` in `guild`: check `guild.get_member(int(user_id))`. If `None`:
   - If `is_guild_chunked(guild=guild)` is `True`, return `403 not_guild_member` immediately (matching `utils/user.py` and avoiding wasted Discord REST calls).
   - Otherwise, call `await asyncio.wait_for(guild.fetch_member(int(user_id)), timeout=3.0)`, mapping `discord.NotFound` -> `403 not_guild_member`, HTTP `429` -> `429 discord_rate_limited`, and `TimeoutError` / other `discord.HTTPException` -> `502 discord_upstream_error`.
8. Verify member channel access: `if not channel.permissions_for(member).view_channel`, return `403 channel_access_denied`.
9. Enforce grouchibot restrictions via `check_user_restriction(guild_id=guild.id, user=member, guild=guild)`:
   - On `DatabaseUnavailableError` / `RestrictionVerificationError`: fail closed with `503 restriction_check_unavailable`.
   - If restricted: format a **plain-text** message directly inside `activity/` from `BlockedRoleRestriction` / `TimeoutRestriction` (no Discord `<t:...>` markdown, no import from `views/`), and return `403`:
     ```json
     {
       "error": "You are currently timed out from using Grouchibot in this server.",
       "code": "user_restricted",
       "restrictionType": "timeout",
       "expiresAt": "2027-01-01T12:00:00Z"
     }
     ```
     (`restrictionType` is `"blocked_role" | "timeout"`; `expiresAt` is ISO-8601 UTC or `null`.)
10. Resolve display profile strictly from `member`:
    - `displayName`: `member.display_name`
    - `avatarUrl`: `member.display_avatar.replace(size=128).url`
11. Call `room_manager.join_or_create_room(JoinRoomInput(...))`:
    - If room for `instanceId` exists: acquire `room.lock` and check `if room.is_closed:` (if just closed, fall through to room creation); **verify `room.guild_id == guild.id` and `room.channel_id == int(channel_id)`** (else return `403 room_context_mismatch`). Upsert `ActivityPlayer` (refreshing `name`, `avatarUrl`, and `room.host_name = display_name` when `user_id == room.host_id`), enforcing `room.max_players` for players not currently connected.
    - If room does not exist: first eagerly reap any 0-connected-player room on `channel_id` where `room.had_connected_player` is `True` or `now - room.created_at_monotonic > WS_AUTH_TIMEOUT_SECONDS`; then check `MAX_ACTIVE_ROOMS` (else `503 server_at_capacity`); add `instance_id` to `channel_instances[channel_id]` (`set[str]`); consume any non-expired `PendingRoomReservation` for `channel_id` (inheriting `game_type`, `host_id`, `host_name`), else set `host_id = user_id` and `host_name = display_name`; always arm both the 30s `host_grace_task` and the 90s `empty_cleanup_task` immediately on creation.
12. Mint HS256 JWT (`exp = now + 4h`) containing `{ "sub": user_id, "instanceId": instance_id, "channelId": channel_id, "guildId": guild_id, "gameType": room.game_type }`.

**Response `200 OK`:**
```json
{
  "accessToken": "<discord_oauth_access_token_for_sdk_authenticate>",
  "token": "<signed_game_session_jwt>",
  "playerId": "<discord_user_id>",
  "instanceId": "<instance_id>",
  "gameType": "songguesser",
  "roomState": { ... }
}
```

**Error Status Codes:**
| HTTP | `code` | Meaning |
| :--- | :--- | :--- |
| `400` | `validation_error` | Malformed request body, invalid snowflake IDs, or unsupported `gameType`. |
| `401` | `oauth_exchange_failed` | Discord rejected the OAuth2 code (expired/reused/invalid). |
| `403` | `guild_only` | Launched in DM or Group DM (no `guildId`). |
| `403` | `guild_not_found` | Bot is not present in the target guild. |
| `403` | `not_guild_member` | Authenticated user is not a member of `guildId`. |
| `403` | `channel_access_denied` | `channelId` does not belong to `guildId` or member lacks `view_channel`. |
| `403` | `room_context_mismatch` | Existing `instanceId` belongs to a different `(guildId, channelId)`. |
| `403` | `user_restricted` | User has a blocked role or active `/timeout` in this server (includes `restrictionType`, `expiresAt`). |
| `409` | `room_full` | Room already has `room.max_players` connected players. |
| `429` | `discord_rate_limited` | Discord OAuth/API returned 429 beyond retry budget. |
| `502` | `discord_upstream_error` | Unexpected 5xx or network error talking to Discord OAuth API. |
| `503` | `restriction_check_unavailable` | Cached restriction check failed closed. |
| `503` | `server_at_capacity` | Server reached `MAX_ACTIVE_ROOMS`. |
| `503` | `server_shutting_down` | Bot is shutting down/restarting. |

**CORS Middleware:** Allow configured `ACTIVITY_CORS_ORIGINS` (default `https://<DISCORD_CLIENT_ID>.discordsays.com`), methods `GET, POST, OPTIONS`, headers `Content-Type, Authorization`. Catch `aiohttp.web.HTTPException` inside the CORS middleware so `404`/`405` and error responses always carry CORS headers, and skip mutating headers when `response.prepared` is `True` (such as upgraded `WebSocketResponse` objects on `GET /ws`).

---

### 4.2 Native WebSocket Protocol (`GET /ws`)

#### Connection & Authentication Handshake

1. Client opens WebSocket to `wss://<origin>/.proxy/ws` (with **no** JWT in the query string). If `_is_shutting_down` is `True`, immediately accept/close with `4001 server_restarting`.
2. Server creates `aiohttp.web.WebSocketResponse(heartbeat=25.0, max_msg_size=16_384, timeout=3.0)`, generates a unique `connection_id` (UUID4 string), tracks this pre-auth socket in `WebSocketHub` (for graceful `4001` shutdown), and starts a **5-second** auth handshake timeout (`WS_AUTH_TIMEOUT_SECONDS = 5.0`).
3. Client sends the first JSON frame:
   ```json
   { "type": "auth", "payload": { "token": "<signed_game_session_jwt>" } }
   ```
4. Server verifies:
   - JWT signature, expiration, and claims (`user_id`, `instance_id`, `channel_id`, `guild_id`, `game_type`).
   - Guild still exists and user is still a member of `guild_id` (else close `4003`).
   - `check_user_restriction` passes (if restricted, close `4003`; if lookup fails closed, close `4000`).
5. On auth success (inside `room.lock` after all `await` boundaries, mutating state first and flushing `RoomEventBatch` onto `WebSocketHub` before lock release):
   - Re-verify `not is_shutting_down` (else close `4001`), room existence + `not room.is_closed` + `(room.guild_id, room.channel_id, room.game_type)` match + player existence (else close `4000`), and connected player count `< room.max_players` unless this player is already connected (if full, prune the player entry only when `not player.has_connected` and close `4004`).
   - Record `previous_connection_id = player.connection_id` if already connected, set `player.connected = True`, `player.has_connected = True`, `player.connection_id = connection_id`, and `room.had_connected_player = True`.
   - Cancel `room.empty_cleanup_task`; cancel `room.host_grace_task` if `player_id == room.host_id`.
   - Promote this player to host (`room.host_id = player_id`, `room.host_name = player.name`) **only** when `room.host_id is None` or `(room.host_grace_task is None and not is_player_connected(room.host_id))`.
   - If the player transitioned from `connected=False` -> `connected=True`, call `handler.on_player_joined(..., event_batch=post_join_events)` **before** building `room_state` so late-joiner state (e.g. initial score `0`) is included in their snapshot.
   - Build `room_state = build_room_state(...)`.
   - Activate `(instance_id, player_id, connection_id)` in `WebSocketHub` synchronously (subscribing to room broadcasts and starting its bounded per-socket writer task).
   - Flush in strict causal order before releasing `room.lock`:
     1. `close_connection(player_id, previous_connection_id, 4002, "replaced_by_new_connection")` (if replacing an older socket).
     2. `send_to_player(player_id, connection_id, "room_state", room_state)`.
     3. If newly connected (`connected: false -> true`): `broadcast("player_joined", ..., exclude_connection_id=connection_id)` plus any events collected in `post_join_events` (and `broadcast("new_host", ...)` if promoted above).
6. **Disconnect cleanup (`finally:`):** Call `on_player_disconnected(instance_id=..., player_id=..., connection_id=...)` and `hub.unregister(instance_id=..., player_id=..., connection_id=...)`. Both are guaranteed no-ops if the player's current `connection_id` has already been replaced by a newer socket.
7. **Heartbeats:** `aiohttp.web.WebSocketResponse(heartbeat=25.0, max_msg_size=16_384, timeout=3.0)` plus app-level `{ "type": "ping", "payload": {} }` -> `{ "type": "pong", "payload": {} }`.

#### Canonical JSON Envelope & Ack Rule

Every WebSocket message in **both** directions uses `{ "type": "<string>", "payload": { ... } }` (with optional `"reqId": "<string>"` on Client -> Server frames):

- **Client -> Server:**
  ```json
  { "type": "<event_name>", "payload": { ... }, "reqId": "<optional_client_uuid>" }
  ```
- **Server -> Client (broadcast or direct event):**
  ```json
  { "type": "<event_name>", "payload": { ... } }
  ```
- **Server -> Client (`ack`):**
  ```json
  { "type": "ack", "payload": { "reqId": "<client_reqId>", "ok": true } }
  ```
  ```json
  { "type": "ack", "payload": { "reqId": "<client_reqId_or_null>", "ok": false, "code": "rate_limited", "error": "You are sending messages too quickly." } }
  ```

**Universal Ack Rule:** For every authenticated Client -> Server game event (all events except `auth` and `ping`), the server sends an `ack` frame whenever:
- `reqId` was provided by the client (`ok: true` or `ok: false`), **or**
- the action failed (`ok: false`, with `reqId: null` if the client omitted `reqId`).

**Canonical `ack.payload.code` Values:**
`not_host`, `not_enough_players`, `invalid_phase`, `already_submitted`, `invalid_song_url`, `unplayable_title`, `invalid_payload`, `rate_limited`, `message_too_long`, `empty_message`, `unknown_event`.

#### `RoomState` Snapshot Schema (Shared Shell + Game Payload)

Sent in `POST /api/discord/auth` (`roomState`) and pushed on every WebSocket auth/reconnect (`room_state` event). The top-level shell is identical for every game; `game` is typed per `gameType` (giving the frontend a clean discriminated union on `gameType`):

```json
{
  "instanceId": "string",
  "gameType": "songguesser",
  "hostId": "string | null",
  "hostName": "string | null",
  "isHost": true,
  "players": [
    {
      "id": "string",
      "name": "string",
      "avatarUrl": "string",
      "connected": true
    }
  ],
  "game": {
    "phase": "lobby | submission | guessing-loading | guessing-playing | guessing-reveal | results",
    "scores": {
      "<playerId>": 0
    },
    "submittedPlayerIds": ["<playerId>"],
    "currentSong": {
      "id": "string",
      "title": "string",
      "normalizedTitle": "string",
      "artist": "string",
      "coverUrl": "https://...",
      "previewUrl": "https://...",
      "submitterPlayerId": "string",
      "submitterName": "string"
    },
    "songIndex": 0,
    "totalSongs": 0,
    "roundElapsedMs": 0,
    "roundDurationMs": 32000,
    "hasGuessedCorrectly": false,
    "reveal": {
      "submitterPlayerId": "string",
      "submitterName": "string",
      "submitterPoints": 0,
      "guessCount": 0,
      "endedEarly": false,
      "revealRemainingMs": 5200
    },
    "submissionRemainingMs": 90000,
    "submissionTimerMs": 90000,
    "songs": [
      {
        "id": "string",
        "title": "string",
        "artist": "string",
        "coverUrl": "https://...",
        "submitterName": "string"
      }
    ],
    "playerSubmission": {
      "type": "song",
      "id": "string",
      "title": "string",
      "artist": "string",
      "coverUrl": "https://...",
      "previewUrl": "https://..."
    }
  }
}
```
Notes:
- `players` includes all room players (both `connected: true` and `connected: false`, e.g. the caller immediately after HTTP auth before `/ws` connects, or disconnected players whose scores/submissions appear in the current game). Frontend renders active participants via `connected` while resolving names/avatars for scores and results from `players`.
- `currentSong` is `null` outside `guessing-*` phases (`songIndex` is `-1` outside `guessing-*`).
- `roundElapsedMs` is an integer `>= 0` during `guessing-playing` and `null` otherwise; `hasGuessedCorrectly` is `true` only if the requesting player already guessed correctly in the current `guessing-playing` round (`false` otherwise).
- `reveal` is populated during `guessing-reveal` (with server-computed `revealRemainingMs >= 0`) and `null` otherwise.
- `submissionRemainingMs` and `submissionTimerMs` are integers during `submission` and `null` otherwise.
- `songs` is populated during `results` and `null` otherwise.
- `playerSubmission` is `{ "type": "song", ... }`, `{ "type": "skipped" }`, or `null` (only populated during `submission`).

#### Platform-Level Events (Shared Across All Games)

| Direction | `type` | `payload` | Notes |
| :--- | :--- | :--- | :--- |
| C -> S | `auth` | `{ token: string }` | First frame only; authenticates socket. |
| C -> S | `ping` | `{}` | Optional app-level keepalive/RTT ping. |
| S -> C | `pong` | `{}` | Direct reply to `ping`. |
| S -> C | `room_state` | `<RoomState>` | Sent directly on WS auth/reconnect. |
| S -> C | `ack` | `{ reqId: string \| null, ok: boolean, code?: string, error?: string }` | Direct reply per Universal Ack Rule. |
| S -> C | `player_joined` | `{ eventId: string (UUID), playerId: string, playerName: string, avatarUrl: string, timestamp: int (Unix ms) }` | Player connects (`connected: false -> true`); broadcast excludes the joining `connection_id` (which just received `room_state`). |
| S -> C | `player_left` | `{ eventId: string (UUID), playerId: string, playerName: string, timestamp: int (Unix ms) }` | Player disconnects (not replaced by newer `connection_id`). |
| S -> C | `new_host` | `{ playerId: string, playerName: string }` | Host promoted on disconnect or arrival grace timeout. |

#### SongGuesser Game Events (`gameType == "songguesser"`)

**Client -> Server (all follow the Universal Ack Rule):**
| `type` | `payload` | Behavior |
| :--- | :--- | :--- |
| `game_start` | `{}` | Host-only (`not_host`) in `lobby` (`invalid_phase`) when connected players `>= 2` (`not_enough_players`). Transitions to `submission`. |
| `submit_song` | `{ id (<=128), title (<=200), artist (<=200), coverUrl (<=1000), previewUrl (<=1000) }` | Validates phase (`invalid_phase`), not already submitted (`already_submitted`), Apple/iTunes HTTPS URL allowlist (`invalid_song_url`), non-empty normalized title (`unplayable_title`). Emits `song_submitted`. |
| `skip_submission` | `{}` | Marks player submitted without song (`invalid_phase` / `already_submitted`); emits `song_submitted`. |
| `player_ready` | `{}` | Marks player ready in `guessing-loading`; starts playing if `len(connected) > 0` and all connected players ready. During `guessing-playing`, treated as an idempotent `ok: true` no-op (so slow clients arriving just after the 7s timeout never see an error toast). |
| `chat_message` | `{ text: string }` | Rate-limited (`rate_limited`), trimmed length `1..200` (`empty_message` / `message_too_long`). Checks exact guess -> awards points + checks early round-end; checks close guess -> `system_message`; else broadcasts `chat_message`. |

**Server -> Client:**
| `type` | `payload` | When |
| :--- | :--- | :--- |
| `song_submitted` | `{ playerId: string }` | Player submitted or skipped (or auto-skipped on timer). |
| `phase_change` | `{ phase: "lobby" }` or `{ phase: "submission", submissionRemainingMs: int, submissionTimerMs: int }` or `{ phase: "results", songs: [{ id, title, artist, coverUrl, submitterName }] }` | Phase transitions to `lobby`, `submission`, or `results`. |
| `guessing_round_start` | `{ song: { id, title, normalizedTitle, artist, coverUrl, previewUrl }, submitterPlayerId: string, submitterName: string, songIndex: int, totalSongs: int }` | Entering `guessing-loading`. |
| `guessing_round_playing` | `{ startInMs: 500, roundDurationMs: 32000 }` | Entering `guessing-playing`. |
| `guessing_round_end` | `{ submitterPlayerId: string, submitterName: string, submitterPoints: int, guessCount: int, endedEarly: bool }` | Entering `guessing-reveal` (timer or all eligible guessed). |
| `scores_update` | `{ scores: [{ playerId: string, score: int }] }` | After correct guess, round reveal bonus, or lobby reset. |
| `system_message` | `{ id: string (UUID), text: string, systemVariant: "info" \| "correct" \| "close", timestamp: int (Unix ms) }` | Close guess (`"{playerName} is close!"`) or room notices. |
| `chat_message` | `{ id: string (UUID), playerId: string, playerName: string, avatarUrl: string, text: string, isCorrectGuess: bool, pointsEarned: int, timestamp: int (Unix ms) }` | Regular chat (`pointsEarned: 0`) or correct guess (`text: "{playerName} guessed the song!"`, `pointsEarned >= 50`). |

### 4.3 WebSocket Close Codes

| Code | Reason | Client Action |
| :--- | :--- | :--- |
| `1009` | `MESSAGE_TOO_BIG` | Standard RFC 6455 close emitted automatically by `aiohttp` when a frame exceeds `max_msg_size` (`16 KB`). |
| `4000` | `auth_failed` | Invalid/expired JWT, auth timeout, room gone, or restriction lookup error; call `discordSdk.commands.authorize()` for a **fresh** OAuth code and re-run `POST /api/discord/auth`. |
| `4001` | `server_restarting` | Bot deploying/restarting; display friendly notice and allow retry. |
| `4002` | `replaced_by_new_connection` | Same Discord user opened another device/tab; do **not** auto-reconnect in a fight loop. |
| `4003` | `user_restricted` | User is restricted or no longer in the guild; display restriction screen. |
| `4004` | `room_full` | Room reached `max_players` while player was away. |
| `4005` | `invalid_message` | Slow consumer outbound queue overflow or repeated malformed payloads. |

(Note: `aiohttp.web.WebSocketResponse.close(code=..., message=...)` expects `bytes` for `message`, so always pass `reason.encode("utf-8")`.)

---

## 5. SongGuesser Game State, Concurrency & Pure Rules (`domain/songguesser/` & `services/songguesser/`)

### 5.1 Constants

**Platform constants (`domain/activity/constants.py`):**
```python
MAX_ACTIVE_ROOMS = 500  # hard memory guardrail for e2-small
MAX_WS_MESSAGE_BYTES = 16_384
MAX_WS_OUTBOUND_QUEUE_SIZE = 128
PENDING_RESERVATION_TTL_SECONDS = 120.0
HOST_ARRIVAL_GRACE_SECONDS = 30.0
EMPTY_ROOM_GRACE_SECONDS = 90.0
WS_AUTH_TIMEOUT_SECONDS = 5.0
WS_HEARTBEAT_SECONDS = 25.0
SESSION_TOKEN_TTL_SECONDS = 4 * 60 * 60
```

**SongGuesser constants (`domain/songguesser/constants.py`):**
```python
MAX_PLAYERS = 30
MIN_PLAYERS_TO_START = 2
MAX_MESSAGE_LENGTH = 200
MAX_SONG_ID_LENGTH = 128
MAX_SONG_TITLE_LENGTH = 200
MAX_SONG_ARTIST_LENGTH = 200
MAX_SONG_URL_LENGTH = 1000

SUBMISSION_TIMER_MS = 90_000
GUESSING_LOADING_TIMEOUT_MS = 7_000
SCHEDULED_START_BUFFER_MS = 500
ROUND_DURATION_MS = 32_000
ROUND_END_DELAY_MS = 8_000
LOBBY_RESET_DELAY_MS = 12_000

CHAT_RATE_LIMIT_WINDOW_SECONDS = 5.0
CHAT_RATE_LIMIT_MAX_MESSAGES = 20
CLOSE_GUESS_DIVISOR = 5

POINTS_PER_SECOND = 10
MIN_GUESS_SCORE = 50
POINTS_PER_SUBMITTER_GUESS = 10

ALLOWED_MEDIA_HOSTNAMES: frozenset[str] = frozenset(
    {
        "audio-ssl.itunes.apple.com",
        "audio.itunes.apple.com",
        "is1-ssl.mzstatic.com",
        "is2-ssl.mzstatic.com",
        "is3-ssl.mzstatic.com",
        "is4-ssl.mzstatic.com",
        "is5-ssl.mzstatic.com",
    }
)
```

### 5.2 Concurrency & Timer Safety

- **Monotonic clocks for durations:** Store `round_started_monotonic = now + SCHEDULED_START_BUFFER_MS / 1000.0`, `reveal_deadline_monotonic`, and `submission_deadline_monotonic` using `time.monotonic()`; clamp `roundElapsedMs` to `[0, ROUND_DURATION_MS]`; use `int(time.time() * 1000)` only for display timestamps.
- **Generation counter (`round_id`) + tracked tasks:** `SongGuesserState` stores `round_id`, `phase_task`, and `round_early_end_event`. `on_room_closing` cancels `phase_task`, clears `SlidingWindowRateLimiter` entries for that room (`SongGuesserGameHandler` is the sole owner of its rate-limiter cleanup, also clearing a player's timestamps in `on_player_disconnected`), and returns cancelled tasks so `await room_manager.shutdown()` awaits them. Every async phase timer acquires `room.lock` via its typed `RoomTransitionRunner[SongGuesserState]` and verifies `state.round_id == expected_round_id` before mutating state.
- **Early completion guards across all phases:**
  - `submission` and `guessing-loading` early checks require `len(connected_players) > 0` before evaluating `all(...)`.
  - `guessing-playing` creates `state.round_early_end_event = asyncio.Event()`. If `len(connected_players) > 0` and 0 eligible guessers are connected when `guessing-playing` starts, immediately trigger `event.set()`. Otherwise, the round task awaits `asyncio.wait_for(event.wait(), timeout=(ROUND_DURATION_MS + SCHEDULED_START_BUFFER_MS) / 1000.0)` and ends early whenever the last connected eligible guesser guesses correctly or disconnects. Evaluate `ended_early = state.round_early_end_event.is_set()` **inside** the locked reveal transition so a timeout-vs-last-guess race can never report an inaccurate flag.
- **Scoring & late-joiner invariants:**
  - `on_player_joined` runs `state.scores.setdefault(player.id, 0)` so late joiners always appear in `scores` / `scores_update`.
  - `guessing-reveal` computes `guess_count = len(state.correct_guess_player_ids)` (preserving points for players who guessed right before disconnecting).
  - Transitioning to `results` records `increment_metric(server_id=room.guild_id, metric_key=MetricName.ACTIVITY_GAME_COMPLETED, user_type=MetricUserType.SYSTEM)`.

### 5.3 Pure SongGuesser Rules (`domain/songguesser/rules.py`)

Exact Python port of `songTitle.ts` plus scoring and URL allowlist guards (100% pure, zero I/O):
1. `normalize_song_title`:
   - Strip `\(.*?\)`, `\[.*?\]`, `"[^"]*"`, `『[^』]*』`, and `\s+-.*$`.
   - `unicodedata.normalize("NFD", s)` and drop characters where `unicodedata.category(ch) == "Mn"`.
   - Strip `[^a-zA-Z0-9\s]`, collapse `\s+` to single space, `.strip().lower()`.
2. `is_close_guess`: `rapidfuzz.distance.Levenshtein.distance(normalized_guess, target) <= max(1, len(target) // CLOSE_GUESS_DIVISOR)`.
3. `is_allowed_media_url`: validates `https://` scheme, no userinfo, and hostname in `ALLOWED_MEDIA_HOSTNAMES`.
4. `calculate_guess_score` and `calculate_submitter_bonus`: pure scoring math using `POINTS_PER_SECOND = 10`, `MIN_GUESS_SCORE = 50`, and `POINTS_PER_SUBMITTER_GUESS = 10`.

---

## 6. Discord Commands, Persistent Views & `sync.py`

### 6.1 Game-Agnostic Command & View Helpers

- **`cogs/play.py` (`PlayCog(commands.GroupCog, group_name="play")`):**
  - Inherits `commands.GroupCog` with `group_name="play"`, `group_description="Play a Discord Activity game."`, and `@app_commands.guild_only()` (matching `PartyCog`, `RotationCog`, `UserSettingsCog`).
  - Slash subcommand `@app_commands.command(name="songguesser", ...)` with `extras=slash_defer_extras(SlashDeferPolicy.NONE)` (required because `interaction.response.launch_activity()` cannot follow `defer()`).
  - Mention command group `@commands.group(name="play", invoke_without_command=True, case_insensitive=True)` (method name `play_mention_group` so it never collides with slash group attributes; bare `@grouchibot play` shows `command_docs/play.py` usage embed) with subcommand `@play_mention_group.command(name="songguesser")`.
  - In `cog_load()`, register `bot.add_dynamic_items(ActivityLaunchButton)` so Launch/Join buttons across all games survive bot restarts.
- **`handlers/play/common.py` (reusable for any future `/play <game>`):**
  - Note on pending reservations: `reserve_pending_room` sweeps expired entries from `_pending_reservations` on every call so the map stays strictly bounded; slash/mention commands overwrite any existing reservation in the channel, while `ActivityLaunchButton` reserves only when no active room and no unexpired reservation exists.
  - `handle_play_game_slash(*, interaction, game_type)`:
    1. Confirm guild + channel presence and look up `room_manager = get_activity_room_manager()` (if `None`, reply ephemerally with unavailable notice).
    2. Look up `summary = room_manager.get_active_room_summary_for_channel(channel_id=channel.id)` (ignores 0-connected-player rooms).
    3. **Active room exists:** Reply **ephemerally** with `build_active_room_status_embed(summary=summary)` and a `discord.ui.View(timeout=None)` containing `ActivityLaunchButton(game_type=summary.game_type, label=f"Join {summary.game_display_name}")`.
    4. **No active room:** Reserve pending room (`reservation = room_manager.reserve_pending_room(ReservePendingRoomInput(...))`), then `await interaction.response.launch_activity()`. If Discord raises `discord.HTTPException`, call `room_manager.release_pending_room(channel_id=channel.id, reservation=reservation)` (pops only if the stored reservation still matches `reservation`) and send an ephemeral error message.
  - `handle_play_game_mention(*, ctx, game_type)`:
    1. Confirm guild + channel presence and `get_activity_room_manager()`.
    2. Look up `get_active_room_summary_for_channel`.
    3. **Active room exists:** Reply with status embed + `discord.ui.View(timeout=None)` containing `ActivityLaunchButton(game_type=summary.game_type, label=f"Join {summary.game_display_name}")`.
    4. **No active room:** Reserve pending room and reply with launch embed + `discord.ui.View(timeout=None)` containing `ActivityLaunchButton(game_type=game_type, label=f"Launch {display_name}")`.
    5. Call `mark_mention_command_succeeded(context=ctx)` after replying (for `GrouchiBot.invoke` edit deduplication).
- **`views/play/views.py` (`ActivityLaunchButton(discord.ui.DynamicItem[discord.ui.Button[Any]], template=r"^activity:launch:(?P<game_type>[a-z0-9_]+)$")`):**
  - Store the raw `game_type: str` in `from_custom_id` (matching `views/rotation_v2/shift_views.py`) and validate against `GameType` inside `callback` so an unknown or retired `game_type` never raises in `from_custom_id`.
  - Callback order:
    1. Call `authorize_guild_user_interaction(interaction=interaction)` from `views/interaction_auth.py` first (enforces guild presence, preloaded user restrictions, and unified `UI_COMPONENT_INVOKED` / `UI_INTERACTION_RESTRICTED` metrics).
    2. Look up `room_manager = get_activity_room_manager()` (if `None`, reply ephemerally with unavailable notice).
    3. Validate `game_type` against `GameType` (else reply ephemerally with invalid-game notice).
    4. If no active room (with connected players) and no unexpired pending reservation exists in `interaction.channel_id`, reserve a pending room (`reservation = ...`) for `(channel_id, guild_id, game_type, clicker)` so stale buttons in channel history still launch the intended game with the clicker as host.
    5. Call `await interaction.response.launch_activity()` (calling `release_pending_room(channel_id=..., reservation=reservation)` if we created one and replying ephemerally on `discord.HTTPException`).

### 6.2 Preserving Discord's Primary Entry Point Command in `sync.py`

In `discord.py 2.7.1`, `CommandTree.sync()` calls `bulk_upsert_global_commands` with only `chat_input`/`user`/`message` commands, which causes Discord to return HTTP `400` (`code: 50240`) once an Activity Primary Entry Point command (`type: 4`) exists on the app.

Add a small helper in `core/command_sync.py` (used by [sync.py](../../sync.py)):
1. Before a global sync or global clear, fetch existing global commands via `await bot.http.get_global_commands(application_id)` and widen the result to `Sequence[Mapping[str, object]]` (reading `raw_type: object = cmd.get("type")`) so `raw_type == 4` satisfies Pyright's `reportUnnecessaryComparison = "error"` without casts or `type: ignore` (`discord.py 2.7.1` types `ApplicationCommand.type` as `Literal[1, 2, 3]`).
2. Filter any command dicts with `raw_type == 4` and sanitize them using an explicit allowlist of writable bulk-upsert fields (`id`, `type`, `name`, `description`, `handler`, `contexts`, `integration_types`, `default_member_permissions`, `nsfw`, `name_localizations`, `description_localizations`), dropping read-only and deprecated fields (`application_id`, `version`, `dm_permission`).
3. Build the bulk payload using public `bot.tree.get_commands(guild=None)` (empty list on `--clear --global`) **plus** the sanitized `type == 4` dict(s), and call `await bot.http.bulk_upsert_global_commands(application_id, payload=payload)`.
4. Guild-scoped syncs (`--guild`) are unaffected because Entry Point commands are global only.

---

## 7. Infrastructure, Discord Portal & Deployment Checklist

### 7.1 GCP `e2-small` Ingress (Cloudflare Tunnel)

- Run `cloudflared` as a systemd service on the GCP VM pointing `https://<activity-api-domain>` to `http://127.0.0.1:8080` (matching `ACTIVITY_HOST` / `ACTIVITY_PORT`).
- No GCP firewall ports need to be opened, TLS is automatic, and ephemeral VM IP changes do not break routing.
- Add `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, and `ACTIVITY_JWT_SECRET` to `.env` on the VM (never commit secrets; document optional keys in `.env.example`).

### 7.2 Discord Developer Portal Settings

- Enable **Activities** on the `grouchibot` Discord Application.
- Keep the auto-created Primary Entry Point command configured with **`DISCORD_LAUNCH_ACTIVITY` (`handler: 2`)** (not `APP_HANDLER` / `handler: 1`, because `discord.py 2.7.1` does not dispatch `type: 4` interactions through `CommandTree`).
- Configure **URL Mappings**:
  - `/` -> Cloudflare Pages frontend host
  - `/api` -> `<activity-api-domain>/api`
  - `/ws` -> `<activity-api-domain>/ws`
  - `/itunes` -> `itunes.apple.com`
  - Apple media hosts (for `<audio>` and `<img>` rewritten by frontend to `/.proxy/...`):
    - `audio-ssl.itunes.apple.com`
    - `audio.itunes.apple.com`
    - `is1-ssl.mzstatic.com` through `is5-ssl.mzstatic.com`
- Ensure the Cloudflare Pages frontend does **not** send `X-Frame-Options: DENY` or a restrictive `frame-ancestors` CSP header (must allow `https://discord.com` and `https://*.discordsays.com`).

---

## 8. Metrics, Alerting & Test Isolation

- **Metrics (`data/metrics/constants.py`):**
  - Slash/mention commands automatically record `cmd.slash.play.songguesser.*` / `cmd.mention.play.songguesser.*` and latencies via `GrouchiCommandTree` and `MetricsHooksMixin`.
  - Add reusable Activity platform metrics in `MetricName`:
    - `ACTIVITY_ROOM_CREATED = "activity.room.created"`
    - `ACTIVITY_GAME_COMPLETED = "activity.game.completed"`
    - `ACTIVITY_AUTH_RESTRICTED = "activity.auth.restricted"`
    - `ACTIVITY_AUTH_FAILED = "activity.auth.failed"`
  - Add `MetricName.ACTIVITY_AUTH_FAILED` and `MetricName.ACTIVITY_AUTH_RESTRICTED` to `PASSIVE_METRIC_KEYS` so unauthenticated internet scanners hitting the Cloudflare Tunnel never wake Neon PostgreSQL from scale-to-zero.
- **Error alerting & secret redaction (`utils/alerting.py`):**
  - Add `"activity"` to `_ALLOWED_LOGGER_PREFIXES` so unexpected `ERROR`/`CRITICAL` exceptions in `activity/*` reach the alert webhook.
  - Add `"DISCORD_CLIENT_SECRET"` and `"ACTIVITY_JWT_SECRET"` to `_extra_secrets()` so secrets are always redacted from alert messages.
  - Expected client/user errors (`4xx` HTTP responses, expired JWTs, normal WebSocket disconnects, Discord `429`s) log at `INFO`/`WARNING` without tracebacks.
- **Testing strategy:**
  - Pure unit tests for `services/activity/` (with a minimal dummy `ActivityGameHandler` verifying room/player/host/TTL/event-batch/`connection_id` behavior independent of SongGuesser) and `services/songguesser/` (testing SongGuesser gameplay deterministically via `ActivityRoomManager` + fake `RoomEventSink`).
  - HTTP + WebSocket integration tests using `aiohttp.test_utils.TestClient` + `TestServer` against the real `aiohttp.web.Application` with mocked Discord OAuth responses and fake bot guild/member/channel/restriction fixtures (no real ports or network calls).
  - Command, handler, `DynamicItem` view, lifecycle, alerting, and `sync.py` Entry Point preservation unit tests.
  - `tests/conftest.py` `autouse` fixtures: reset `set_activity_room_manager(None)` (added in M1) and clear `DISCORD_CLIENT_*` / `ACTIVITY_*` env overrides (added in M3).

<!-- public-docs: ignore -->
# SongGuesser: User Requirements

## 1. Overview & Goals

**SongGuesser** (formerly *Paws & Play*) is a real-time multiplayer song-guessing game built as a **Discord Activity** whose game backend runs directly inside `grouchibot`.

Players launch SongGuesser in a Discord server channel, submit songs from iTunes previews, listen to 30-second previews together, and race to guess the song title in chat as cover art unblurs and title letters reveal.

### Primary Goals

- **Zero-friction Discord launch:** Users launch or join a room straight from Discord via `/play songguesser`, `@grouchibot play songguesser`, or Discord's Activity Shelf. Players are automatically signed in with their Discord server display name and avatar (no home screen, room code typing, or nickname entry).
- **Reusable multiplayer Activity foundation:** Generalize the game-agnostic Activity concepts (rooms, players, host assignment/promotion, pending launch reservations, OAuth2/JWT auth, guild restrictions, WebSocket hub, and room lifecycle TTLs) into a shared Activity platform inside `grouchibot` so future multiplayer games can plug in cleanly under `/play <game>` without duplicating room/session infrastructure.
- **Single-process backend in `grouchibot`:** Host the Activity HTTP + WebSocket backend inside `grouchibot`'s existing Python 3.12 `asyncio` process using `aiohttp.web` and native WebSockets, sharing the bot's guild member cache and restriction caches in memory with zero extra server processes or bot-to-backend bridge secrets.
- **Ephemeral, low-overhead v1:** Keep all room state in memory with zero PostgreSQL tables, zero database writes on hot paths, and bounded memory suitable for the GCP `e2-small` host VM.
- **Frontend repo separation:** The React/TypeScript frontend lives in a separate repository (deployed independently, e.g. on Cloudflare) and is out of scope for implementation in this repository. This repository owns the Discord commands, shared Activity platform, SongGuesser game engine, and documented API contract.

---

## 2. Scope, Availability & Access Control

### 2.1 Guild-Only Scope & Membership Verification

- Activity games (starting with SongGuesser) are **guild-only** in v1.
- Running `/play songguesser` or `@grouchibot play songguesser` in a DM returns a clear guild-only error (matching grouchibot's standard `GUILD_ONLY_ERROR` behavior).
- Activity authentication (`POST /api/discord/auth`) requires a valid `guild_id` and `channel_id` in the Discord Activity context and rejects:
  - DM / Group DM launches (`guild_only`).
  - Guilds where `grouchibot` is not present (`guild_not_found`).
  - Users who are not current members of `guild_id` (`not_guild_member`).
  - Channels that do not belong to `guild_id` or that the member cannot view (`channel_access_denied`).
  - Attempts to join an existing `instance_id` using a mismatched `(guild_id, channel_id)` (`room_context_mismatch`).
- WebSocket authentication (`GET /ws`) re-verifies guild membership and restrictions so a user kicked, banned, or restricted after receiving a session JWT cannot reconnect.

### 2.2 Feature Availability

- Enabled by default across all guilds whenever the bot's Activity backend configuration is present (no per-guild `ServerConfig` toggle and no feature flag).
- If the Activity server is not configured (e.g. missing OAuth client secret in local dev), `/play songguesser` and `@grouchibot play songguesser` respond gracefully with a user-facing unavailable message rather than throwing an unhandled error.

### 2.3 User Restrictions

Grouchibot's existing server-scoped user restrictions (configured **Blocked Roles** and active `/timeout` entries) are enforced consistently across every entry point by the shared Activity platform:

1. **Slash commands (`/play <game>`):** Enforced automatically by `GrouchiCommandTree.interaction_check`.
2. **Mention commands (`@grouchibot play <game>`):** Enforced automatically by `GrouchiBot._check_user_not_restricted`.
3. **Launch / Join button clicks:** Enforced first by `views/interaction_auth.py` before checking Activity availability or calling `launch_activity()`.
4. **Activity authentication (`POST /api/discord/auth`) and WebSocket auth (`GET /ws`):** Enforced for all joins (including direct Activity Shelf launches that bypass bot commands) using the bot's preloaded server config and timeout caches (`check_user_restriction`). Restricted users receive HTTP `403` (`user_restricted`, with plain-text message and structured restriction details) or WebSocket close code `4003`. Restriction verification failures fail closed (`503 restriction_check_unavailable` / WebSocket close `4000`).

---

## 3. Discord Entry Points & Room Launch Flow

Commands live under a top-level `play` command group (`cogs/play.py`) with `songguesser` as the first subcommand, leaving room for future multiplayer games. Because Discord supports **one active Activity instance per channel**, channel-level active-room checks apply across all games and only consider rooms with at least one connected player.

### 3.1 Slash Command: `/play songguesser`

- **When no active room (with connected players) exists in the channel:**
  1. Reserve a short-lived pending room entry for `channel_id` with `game_type = "songguesser"`, `host_id = caller.id`, and `host_name`.
  2. Respond immediately with Discord's `LAUNCH_ACTIVITY` interaction response (`interaction.response.launch_activity()`). Discord opens the Activity for the caller and posts its native Activity launch card in the channel for other members to join.
- **When an active room (with connected players) already exists in the channel:**
  1. Do **not** overwrite the room's host or create a second room.
  2. Reply **ephemerally** to the caller with a compact status embed showing the active game name, current host, connected player count, and current status/phase, along with a **Join <Game>** button.
  3. Clicking the Join button verifies restrictions and calls `interaction.response.launch_activity()` to drop the caller into the existing channel Activity.
- **Channel / permission failures:** If Discord rejects `launch_activity()` (for example, unsupported channel type or caller missing `Use Embedded Activities`), catch the Discord HTTP error, release the pending reservation if we just created it, and send a clear ephemeral error message.

### 3.2 Mention Command: `@grouchibot play songguesser`

Because mention commands are message events rather than interactions, Discord does not allow calling `launch_activity()` directly from a message reply.

- **When no active room (with connected players) exists in the channel:**
  1. Reserve a short-lived pending room entry for `channel_id` with `game_type = "songguesser"` and `host_id = author.id`.
  2. Reply in the channel with a compact embed and a **Launch SongGuesser** button.
- **When an active room (with connected players) already exists in the channel:**
  1. Reply in the channel with the room status embed (active game, host, connected player count, status/phase) and a **Join <Game>** button.
- **Persistent button behavior:** Launch/Join buttons use a stateless dynamic `custom_id` encoding `game_type` (`activity:launch:<game_type>`) registered at bot startup so clicking an older button in channel history continues to work without "This interaction failed" even after a bot restart. Clicking the button verifies guild presence and user restrictions, reserves a pending room for that `game_type` with the clicker as host if no active room or unexpired reservation exists in the channel, and calls `interaction.response.launch_activity()` (rolling back any newly created reservation if Discord rejects the launch).

### 3.3 Direct Activity Shelf Launches

Users may also open the Activity directly from Discord's Activity Shelf without running a bot command:

- On `POST /api/discord/auth`, the shared Activity room manager looks up the room by Discord's `instance_id` (lazy get-or-create).
- When creating a room for a new `instance_id`:
  - Any 0-connected-player room on the same `channel_id` that previously had a connected player (in disconnect grace) or has been unconnected longer than `WS_AUTH_TIMEOUT_SECONDS` (5 seconds) is immediately reaped so abandoned rooms never squat on channel indices while freshly authenticated rooms in their HTTP-to-WS handoff window are left intact.
  - If a non-expired pending room reservation exists for that `channel_id` (created by `/play <game>` or `@grouchibot play <game>`), consume it to set both `room.game_type` and `room.host_id` (even if a guest connects a moment before the command caller).
  - Otherwise, resolve `game_type` from the optional request field (defaulting to `"songguesser"` in v1) and set the first authenticating player as `room.host_id`.

---

## 4. Shared Rooms, Players, Host Handoff & Lifecycle

These rules belong to the **shared Activity platform** so every future multiplayer game inherits them automatically.

### 4.1 Room Identity, Game Type & Capacity

- Each live room is keyed by Discord's `instance_id` (unique per active Activity session in a channel), tagged with `game_type`, and indexed by `channel_id` so bot commands can detect an active room in the channel.
- Room capacity (`max_players`) is declared per game type (for SongGuesser: `MAX_PLAYERS = 30`). If another player tries to authenticate or connect while the room is at capacity, reject with `room_full`.
- Players are keyed by their **Discord User ID** (string snowflake). Duplicate display-name rejections are removed because Discord users can share display names.
- Shared player records store only game-agnostic identity and presence (`id`, `name`, `avatarUrl`, `connected`, active `connection_id`, join order). Game-specific per-player state (such as SongGuesser scores and submission flags) lives inside that game's state object.

### 4.2 Player Profiles

- On `POST /api/discord/auth`:
  - Exchange the Discord Embedded App SDK OAuth2 `code` (`scope: ["identify"]`) server-side with `https://discord.com/api/v10/oauth2/token` (form-encoded).
  - Verify the user's identity server-side via Discord's `/api/v10/users/@me`.
  - Resolve the `discord.Member` in `guild_id` (cache lookup with short `fetch_member` fallback). Reject with `403 not_guild_member` if the user is not in the guild (never fall back to non-member `/users/@me` profiles).
  - Derive `name` (`member.display_name`) and `avatarUrl` (`member.display_avatar.replace(size=128).url`, which automatically handles guild avatar, global avatar, and default Discord avatar fallback).
  - Cache the resolved profile on the room's shared player record and issue a signed game session JWT (carrying `userId`, `instanceId`, `channelId`, `guildId`, and `gameType`) so WebSocket reconnects do not re-hit Discord's OAuth/REST API.

### 4.3 Reconnects & Multi-Device Behavior

- Authenticating for a room the player is already in is **idempotent**: reuse the existing player record (preserving all game-specific state for that player) and refresh their display name/avatar.
- If the same Discord user connects from a second device/tab (a second WebSocket for the same `(instance_id, user_id)`), bind the newer connection ID, cleanly close the older socket with close code `4002` (`replaced_by_new_connection`), and ignore the stale socket's disconnect callback so no spurious `player_left`, `player_joined`, or host change occurs.
- On every successful WebSocket auth/reconnect, the server immediately pushes a full `room_state` snapshot (shared room shell with `players` carrying `connected: bool`, plus the game-specific state snapshot) so mobile app-switching and brief network drops resync cleanly.

### 4.4 Host Arrival, Promotion & Room Cleanup TTLs

- **Pending reservation TTL (before room creation):** If a user runs `/play <game>` or `@grouchibot play <game>` and nobody opens the Activity within **2 minutes** (`PENDING_RESERVATION_TTL_SECONDS = 120`), expire the pending reservation.
- **Host arrival grace (armed on room creation):** Whenever a new room is created via `POST /api/discord/auth` (whether the reserved host or a guest authenticates first, since 0 players are connected to `/ws` yet), start the **30-second** arrival grace timer (`HOST_ARRIVAL_GRACE_SECONDS = 30`) and cancel it as soon as `room.host_id` connects to `/ws`. If `room.host_id` has not connected when the timer fires:
  - If at least one player is connected, promote the earliest-connected player to host and broadcast `new_host`.
  - If 0 players are connected when the timer fires, clear both `room.host_id = None` and `room.host_name = None` without broadcasting `new_host` (the next player who connects will be promoted to host).
- **Host disconnect promotion:** When the current host disconnects and other connected players remain, immediately promote the next connected player (in join order) to host and broadcast `new_host`.
- **Empty-room cleanup TTL (both on creation and on last disconnect):**
  - Arm the **90-second** empty-room cleanup timer (`EMPTY_ROOM_GRACE_SECONDS = 90`) immediately when a room is created via `POST /api/discord/auth` (so an aborted client that never opens `/ws` never leaks memory), cancel it when the first player connects to `/ws`, and re-arm it whenever the last connected player disconnects (so a solo host briefly switching apps on mobile does not lose the lobby).
  - If nobody connects/reconnects before the timer expires, notify the game handler to cancel its timers and delete the room (removing `room.instance_id` from the channel's active-instance set).
  - If a player connects/reconnects while no host is active (specifically when `room.host_id is None`, or when `host_grace_task` is not active and `room.host_id` is not connected), promote them to host. Otherwise (while the 30-second host arrival grace is still running), preserve the awaited `room.host_id`.
- **Never-connected player pruning:** If a player who has never connected (`has_connected == False`) fails `/ws` connection with `4004 room_full`, prune their orphaned player entry (preserving previously connected players so mid-game scores and results still resolve their names/avatars); on lobby reset (both `results -> lobby` and 0-song `submission -> lobby`), prune disconnected players safely without leaving a dangling `room.host_id`.
- **Graceful server shutdown:** On bot shutdown/deploy, reject new auth requests (`503 server_shutting_down`), notify every active room's game handler to cancel timers, close active WebSockets with close code `4001` (`server_restarting`), and clear in-memory room state.

---

## 5. SongGuesser Gameplay Rules & Phase Flow

These rules are specific to the **SongGuesser** game module (`game_type = "songguesser"`). Core gameplay preserves parity with Paws & Play, plus two explicit improvements: **early round completion** when all eligible players guess correctly, and **relative elapsed timing** to avoid client clock skew.

### 5.1 Phases & Limits

`lobby` -> `submission` -> `guessing-loading` -> `guessing-playing` -> `guessing-reveal` -> (`guessing-loading` for next song, or `results`) -> `lobby`

- Maximum connected players: **30** (`MAX_PLAYERS = 30`).
- Minimum connected players to start: **2** (`MIN_PLAYERS_TO_START = 2`).
- Late joiners arriving mid-game have their score initialized to `0` so scoreboard snapshots remain complete.

### 5.2 Lobby Phase

- Displays players (with Discord avatars and connection status), host indicator, and a **Start Game** button visible/actionable only by the host.
- Host may send `game_start` only when `phase == "lobby"` and at least `MIN_PLAYERS_TO_START` (`2`) players are connected.

### 5.3 Song Submission Phase

- Duration: **90 seconds** (`SUBMISSION_TIMER_MS = 90_000`).
- Each connected player may either:
  - **Submit one song** (`submit_song`) found via client-side iTunes search (`/.proxy/itunes`), or
  - **Skip submission** (`skip_submission`).
- **Song validation (server-side):**
  - Enforce reasonable field caps (`id <= 128`, `title <= 200`, `artist <= 200`, URLs `<= 1000` chars).
  - Both `coverUrl` and `previewUrl` must be valid `https://` URLs (no userinfo) whose hostname is in the Apple/iTunes allowlist (`audio-ssl.itunes.apple.com`, `audio.itunes.apple.com`, `is1-ssl.mzstatic.com` through `is5-ssl.mzstatic.com`).
  - Reject with an explicit error ack (`invalid_song_url` or `invalid_payload`) if URLs or fields fail validation (never drop silently without an ack).
  - Normalize `title` using the song title normalizer (Section 5.6). If the normalized title is empty, reject with an error ack (`unplayable_title`: `"Please select a different song"`).
  - Reject duplicate submissions from a player who has already submitted or skipped (`already_submitted`).
- When a player submits or skips, broadcast `song_submitted` (`{ playerId }`) without revealing the song.
- **Advancing out of submission:**
  - When the 90-second timer expires, auto-skip all connected players who have not yet submitted/skipped and emit `song_submitted` for each.
  - Whenever `len(connected_players) > 0` and all connected players have submitted/skipped (including after a disconnect of the last unsubmitted player):
    - If **0 songs** were submitted, reset the game back to `lobby` (clearing scores and submission flags) and broadcast `phase_change` (`lobby`).
    - Otherwise, transition to `guessing-loading` for song index `0` (preserving submitted order).
  - If `len(connected_players) == 0` (last player disconnected during submission), do **not** auto-advance early; let the 90-second timer or empty-room cleanup timer govern.

### 5.4 Guessing Phase (`guessing-loading` -> `guessing-playing` -> `guessing-reveal`)

1. **`guessing-loading`:**
   - Server broadcasts `guessing_round_start` with song metadata (including `normalizedTitle` for client-side `TitleHint` in v1), `submitterPlayerId`, `submitterName`, `songIndex`, and `totalSongs`.
   - Clients preload the 30s audio preview and send `player_ready`.
   - Transitions to `guessing-playing` as soon as `len(connected_players) > 0` and **all connected players** have reported `player_ready`, OR after `GUESSING_LOADING_TIMEOUT_MS = 7_000` (bumped from 3s to accommodate multi-region audio loading through Discord's proxy).
   - If the last unready player disconnects during `guessing-loading` while other players remain connected, re-check readiness immediately so the room never stalls. (If 0 players remain connected, do not advance early.)
2. **`guessing-playing`:**
   - Server schedules playback with a short buffer (`SCHEDULED_START_BUFFER_MS = 500`), sets `phase = "guessing-playing"`, records server-monotonic start time, and broadcasts `guessing_round_playing` (`{ startInMs: 500, roundDurationMs: 32000 }`).
   - Round duration is **32 seconds** (`ROUND_DURATION_MS = 32_000`: 30s preview + 2s leeway).
   - Players type guesses in the chatbox (`chat_message`).
   - **Eligible guessers:** Connected players whose `id != current_song.submitter_id` and who have not already guessed correctly in this round.
   - **Submitter chat:** The song's submitter cannot guess and earns no guess points, but their chat messages still appear as normal chat.
   - **Non-spoiler correct-guess chat:** When a player guesses correctly, the broadcast `chat_message` sets `isCorrectGuess: true` and replaces `text` with a server-generated non-spoiler string (`"<playerName> guessed the song!"`) so other players never see the raw answer in chat.
   - **Early round end:** The guessing round ends immediately (`endedEarly: true`) when `len(connected_players) > 0` and all connected eligible guessers have guessed correctly, including:
     - When the last remaining unguessed eligible player guesses correctly,
     - When the last remaining unguessed eligible player disconnects during `guessing-playing`, or
     - When `guessing-playing` starts with 0 connected eligible guessers (e.g. only the submitter remains connected), so the solo submitter is not forced to wait 32 seconds in silence.
   - Otherwise, the round ends when `ROUND_DURATION_MS + SCHEDULED_START_BUFFER_MS` elapses (`endedEarly: false`).
   - **Clock skew & reconnect safety:** Any `room_state` snapshot sent during `guessing-playing` includes server-computed `roundElapsedMs`, `roundDurationMs`, and `hasGuessedCorrectly` for the requesting player.
3. **`guessing-reveal`:**
   - `guessCount` counts total players in `correct_guess_player_ids` for this round (even if a player who guessed correctly disconnected before reveal).
   - Award submitter bonus: `guessCount * POINTS_PER_SUBMITTER_GUESS` (`guessCount * 10`).
   - Transition to `guessing-reveal`, store the reveal summary (including `revealRemainingMs` for reconnecting players), and broadcast `guessing_round_end` (`submitterPlayerId`, `submitterName`, `submitterPoints`, `guessCount`, `endedEarly`) and `scores_update`.
   - Wait `ROUND_END_DELAY_MS = 8_000` (8 seconds).
   - Advance to the next submitted song (`guessing-loading`), or if all songs have been played, transition to `results`.

### 5.5 Results Phase & Lobby Reset

- Broadcast `phase_change` (`results`) with the full list of submitted songs and submitter names.
- Record the `ACTIVITY_GAME_COMPLETED` usage metric for the guild.
- Wait `LOBBY_RESET_DELAY_MS = 12_000` (12 seconds), then reset game state back to `lobby` (reset all player scores to `0`, clear submitted songs and submission flags, prune disconnected players via the shared room helper without leaving a dangling `room.host_id`, do **not** clear client chat history) and broadcast `phase_change` (`lobby`) + `scores_update`.

### 5.6 Title Normalization, Fuzzy Matching & Scoring

- **Title normalization** (exact parity with legacy `songTitle.ts`):
  1. Strip parentheticals `(...)`, square brackets `[...]`, double-quoted sections `"..."`, Japanese quotes `『...』`, and dash suffixes `\s+-.*$`.
  2. Unicode NFD normalize and strip combining diacritical marks (`Mn`).
  3. Strip characters outside `[a-zA-Z0-9\s]`.
  4. Collapse whitespace, trim, and lowercase.
- **Correct guess:** `normalize_song_title(trimmed_text) == current_song.normalized_title` (for an eligible guesser during `guessing-playing`).
- **Close guess (suppressed from public chat to prevent spoilers):** When not exact, `normalized_guess` is non-empty, and Levenshtein distance (`rapidfuzz.distance.Levenshtein.distance`) satisfies:
  - `distance <= max(1, len(target) // 5)` (`CLOSE_GUESS_DIVISOR = 5`).
  - Emit a `system_message` (`"{playerName} is close!"`, `systemVariant: "close"`) instead of broadcasting the player's raw message text.
- **Scoring constants (locked):**
  - `POINTS_PER_SECOND = 10`
  - `MIN_GUESS_SCORE = 50`
  - `POINTS_PER_SUBMITTER_GUESS = 10`
  - Correct guess score: `max(MIN_GUESS_SCORE, floor(time_remaining_ms / 1000) * POINTS_PER_SECOND)` where `time_remaining_ms = max(0, ROUND_DURATION_MS - elapsed_ms)`.
  - Wrong or no guess: `0`.

### 5.7 Chat & Rate Limiting

- Chat works across all phases (`lobby`, `submission`, `guessing-*`, `results`).
- Message constraints: trimmed text must be `1..200` characters (`MAX_MESSAGE_LENGTH = 200`).
- Rate limit: max **20 messages per 5 seconds** (`CHAT_RATE_LIMIT_MAX_MESSAGES = 20`, `CHAT_RATE_LIMIT_WINDOW_SECONDS = 5.0`) keyed by `(instance_id, player_id)` using the shared Activity rate-limiter utility. Exceeding the limit returns an error ack (`rate_limited`) without broadcasting.

---

## 6. Non-Functional Requirements & Operational Constraints

- **Low RAM / CPU footprint:** Runs inside the single `grouchibot` process on a GCP `e2-small` (2 GB RAM). Bound all in-memory structures (global active-room cap, pending-reservation TTL eviction, rate-limit timestamp pruning, empty-room cleanup timers, bounded per-socket outbound queues).
- **Zero idle DB impact:** Activity gameplay makes zero PostgreSQL queries during normal play. Restriction checks read strictly from grouchibot's startup-preloaded `ServerConfig` and `UserTimeout` caches, and public auth failure/restriction metrics are marked passive so internet scanner traffic cannot wake serverless PostgreSQL (Neon) from scale-to-zero.
- **Command sync safety:** Updating [sync.py](../../sync.py) must preserve Discord's global Primary Entry Point command (`type: 4`, keeping `handler: 2` / `DISCORD_LAUNCH_ACTIVITY`) so `!deploy --sync` continues working once Activities are enabled on the Discord Application.
- **Observability & secret hygiene:** Register `"activity"` in `utils/alerting.py`'s allowed logger prefixes and redact `DISCORD_CLIENT_SECRET` and `ACTIVITY_JWT_SECRET` in error alert payloads. Expected client/user `4xx` errors log at `INFO`/`WARNING` without tracebacks so alert webhooks are not spammed.
- **Test isolation:** Activity env vars and runtime singletons must be cleanly reset in `autouse` fixtures in [tests/conftest.py](../../tests/conftest.py).

---

## 7. Explicit Non-Goals (Out of Scope for v1)

- **Frontend repository:** React/Vite UI, Discord Embedded App SDK bootstrap, CSS/layout tweaks, and Cloudflare Pages deployment live in a separate repository.
- **Second multiplayer game:** The shared Activity platform (`domain/activity/` + `services/activity/` + `activity/`) is designed for multiple games, but only **SongGuesser** is implemented in v1.
- **Persistent stats or leaderboards:** No PostgreSQL tables, Alembic migrations, or cross-session scores in v1.
- **Backend music search proxy / Deezer fallback:** v1 relies on client-side iTunes search via Discord URL Mappings; backend search proxying or alternate providers can be added later if iTunes rate limits become an issue.
- **Server-side hint masking (anti-cheat):** `TitleHint` remains client-side in v1 (friends-only trust model).
- **DM / Group DM play:** Guild-only in v1.
- **Extra room controls:** Host kick, custom timers, spectator mode, in-Activity game switching, or CJK/non-ASCII title matching changes are deferred past v1.

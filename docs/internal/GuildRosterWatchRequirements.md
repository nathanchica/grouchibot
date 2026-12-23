# Guild Roster Watch: Requirements

This document defines the functional requirements, workflows, rules, and edge cases for the **Guild Roster Watch** feature in **grouchibot**. It focuses strictly on behavior and product requirements (no implementation plan).

---

## 1. Overview & Goals

Every day shortly after **00:00 UTC** (4:00 PM PST / 5:00 PM PDT), **grouchibot** fetches the current **Windia** MapleStory guild roster for each server's registered guilds from the **ClassicRank API**, stores the guild metadata and full roster snapshot, compares it against the prior stored roster snapshot, and posts a message to the server's configured announcement channel listing any characters who left those guilds.

Stored guild metadata and roster snapshots also establish the dataset needed for a planned future public command that displays a guild's roster.

Guild Roster Watch is a per-server administrative feature under `@grouchibot config`, modeled after **Daily Level-Up** (`@grouchibot config dailylevelup`).

---

## 2. Feature Availability & ClassicRank API Key Gate

- **Read API key required:** ClassicRank's full guild endpoint (`GET /api/v1/guilds/{world}/{name}`) requires a read API key (`CLASSICRANK_API_KEY`; Partner tier or above, returning `401` without a key).
- **Behavior when API key is not configured:**
  - Running any `@grouchibot config guildrosterwatch` (`guildwatch`) command (including bare usage, `show`, `edit`, and `reset`) replies with `'This feature is currently disabled.'` (after standard guild-only and server-admin authorization checks).
  - On `@grouchibot config show`, the compact **Guild Roster Watch** status line displays as disabled (`Currently disabled.`).
  - The daily guild roster watch scheduler skips polling and posting cleanly without logging noisy errors or triggering false departures.
- **Runtime API key rejection (`401` / `403` / `X-Read-Key: ignored`):**
  - During interactive guild registration, display an ephemeral error explaining that ClassicRank could not verify the guild right now.
  - During the daily scheduled check, log/alert as an auth failure and never emit false departure announcements.
- **ClassicRank attribution requirement:** Per ClassicRank API terms, every announcement and confirmation card showing ClassicRank data must display a visible clickable link to `https://classicrank.com` (for example, `-# Source: [ClassicRank](https://classicrank.com) (YYYY-MM-DD HH:MM UTC)`).

---

## 3. Scope, Access Control & Commands

### Scope & Permissions
- **Server channels only:** All `@grouchibot config guildrosterwatch` commands must be run inside a Discord server channel (not Direct Messages).
- **Server admins only:** Uses the same admin authorization rules as all other `@grouchibot config` commands:
  - When custom **Admin Roles** are configured, the caller must hold at least one of those roles.
  - Otherwise, the caller must hold Discord's **Moderate Members** or **Administrator** permission.
- **Isolation from other config features:**
  - `@grouchibot config reset` does **not** clear Guild Roster Watch settings.
  - `@grouchibot config guildrosterwatch reset` clears **only** Guild Roster Watch settings (leaving core server settings and Daily Level-Up settings untouched).

### Command Tree
All mention commands are case-insensitive:

| Command | Aliases | Behavior |
| :--- | :--- | :--- |
| `@grouchibot config guildrosterwatch` | `guildwatch` | Shows the Guild Roster Watch subcommand usage embed (or replies `'This feature is currently disabled.'` when no ClassicRank API key is configured). |
| `@grouchibot config guildrosterwatch show` | `view` | Displays a summary embed of the server's Guild Roster Watch status, announcement channel, registered guilds (`N/10`), and any missing channel permission warnings (or replies `'This feature is currently disabled.'` when no ClassicRank API key is configured). |
| `@grouchibot config guildrosterwatch edit` | `ui` | Opens the interactive configuration card to manage the announcement channel, register/remove guilds, or reset settings (or replies `'This feature is currently disabled.'` when no ClassicRank API key is configured). |
| `@grouchibot config guildrosterwatch reset` | *(none)* | Prompts for confirmation (`Confirm Reset` / `Cancel`), then clears the server's announcement channel and all registered guilds (or replies `'This feature is currently disabled.'` when no ClassicRank API key is configured). |

### Integration with `@grouchibot config show`
- `@grouchibot config show` includes a compact one-line **Guild Roster Watch** status summary alongside the compact **Daily Level-Up** status line, showing activation status, configured channel, and number of registered guilds.

---

## 4. Configuration Settings & Activation Rules

| Setting | Rules & Limits |
| :--- | :--- |
| **Announcement Channel** | Single Discord text channel, announcement channel, or thread belonging to the server (clearable to unset). Typically an admin-only channel. The bot checks required permissions (View Channel, Send Messages or Send Messages in Threads, and Embed Links when using embeds) and displays a persistent warning if any are missing. |
| **Registered Guilds** | Up to **10** **Windia** MapleStory guilds per Discord server. Unique per Discord server (case-insensitive). Multiple Discord servers may independently register and watch the same MapleStory guild. |
| **Game World** | **Windia** (`windia`) only (consistent with `/characters` and Daily Level-Up). |

### Activation Status
A server's Guild Roster Watch status is derived automatically from its settings (when the ClassicRank API key is configured):

- **Active:** Announcement Channel is set **and** at least 1 guild is registered.
- **Incomplete (missing guilds):** Announcement Channel is set, but 0 guilds are registered.
- **Incomplete (missing channel):** At least 1 guild is registered, but no Announcement Channel is set.
- **Disabled:** Neither an Announcement Channel nor any registered guilds are configured.

---

## 5. Interactive Configuration UI (`@grouchibot config guildrosterwatch edit`)

### Config Card Layout
Running `@grouchibot config guildrosterwatch edit` (or `@grouchibot config guildwatch edit`) opens a caller-only vertical Components V2 configuration card themed with the server's **Embed Color**. It does not include a custom message editor or preview button.

The card displays:
1. **Header, Status & Announcement Channel:**
   - Title, recent action status note, persistent warnings (incomplete config or missing channel permissions), and setup hint.
   - Current activation **Status** (`Active`, `Incomplete`, or `Disabled`).
   - Current **Announcement Channel** (or `Not set`) paired with a single-channel dropdown (text channels, announcement channels, and threads; clearable to unset).
2. **Registered Guilds (`N/10`):**
   - When 1 to 10 guilds are registered: each guild is listed on its own row (`Section`) showing its canonical name paired with a **Remove** button accessory.
   - When 0 guilds are registered: displays `None`.
3. **Footer Action Row:**
   - **Register Guild** button (disabled once the server reaches 10 registered guilds).
   - **Reset** button (opens an ephemeral `Confirm Reset` / `Cancel` prompt showing current settings that will be cleared; on confirm, refreshes the main config card).
   - **Done** button (closes the editor and disables all controls).

> **Discord UI constraint note:** Discord Components V2 enforces a hard limit of **40 total child components** per message. With up to 10 per-row guild `Section` items (each using 3 components: `Section` + `TextDisplay` + `Button` = 30 components), the remaining card elements fit within the 40-component cap when header, status, and channel label text are grouped concisely (at most 10 remaining components across the container, text blocks, channel select row, separator, and footer button row). If the guild cap is ever raised above 10 or additional controls are added to the card, guild rows will need pagination or a dropdown selector.

### Register Guild Flow (Two-Step Confirmation)
1. Admin clicks the **Register Guild** button on the config card.
2. A Discord modal opens with a single textbox to enter a Windia MapleStory guild name (`Submit` / `Cancel`).
3. On modal submit:
   - Re-verify admin permission, server `< 10` guild cap, valid input (non-empty, bounded length, no control/unsafe/URL-breaking characters), and case-insensitive uniqueness against the server's currently registered guilds.
   - Query ClassicRank for the entered guild name in Windia (`GET /api/v1/guilds/windia/{name}`, URL-encoded).
   - **Found on ClassicRank:** Reply ephemerally with a caller-only confirmation card (60-second timeout) showing:
     - Canonical in-game `name` (and banner `display_name` if present and different)
     - Guild Master(s) and member count
     - Clickable ClassicRank guild URL and visible ClassicRank source attribution
     - **Register** and **Cancel** buttons
   - **Not found on ClassicRank (`404`):** Reject registration (do not allow registering unverified guild names). Query `GET /api/v1/guilds?name={name}&world=windia` and, if `meta.close_matches` is present, list up to 5 similar guild names as spelling suggestions (helpful for lookalike names such as `ChaneI` vs. `Chanel`).
   - **ClassicRank unavailable / rate-limited / auth failure:** Reply ephemerally explaining that ClassicRank could not be reached right now and ask the admin to try again later.
4. Clicking **Register**:
   - Re-check admin permission, server `<= 10` guild cap, and case-insensitive uniqueness.
   - Save the watched guild using ClassicRank's canonical in-game `name` (never `display_name`, since ClassicRank guild paths require `name`).
   - Persist the guild metadata and full roster from the lookup as the server's initial baseline snapshot so departures begin reporting on the next `00:00 UTC` run (no announcement is posted on registration).
   - Update the confirmation card to confirmed state (disabling buttons) and refresh the main config card with the new guild and updated status.
5. Clicking **Cancel**:
   - Updates the confirmation card to cancelled state (disabling buttons) with no changes saved.

### Removing a Registered Guild
- Clicking **Remove** on a guild row re-checks admin permissions and **immediately** removes that guild from the server's watched list (no extra confirmation prompt), refreshes the config card with a confirmation note, and updates status accordingly (`Incomplete` or `Disabled` if it was the last guild).
- If the same guild is re-registered later, a fresh baseline roster is captured at re-registration; members who left while unwatched are not retroactively announced.
- When no Discord server is watching a MapleStory guild anymore, the daily scheduler stops fetching that guild from ClassicRank.

### Safeguards & Timeouts (Consistent with `config edit`)
- **Caller-only controls:** Only the admin who opened the config card, registration confirmation, or reset prompt can interact with its controls.
- **Live permission checks:** Admin permissions are re-checked on every button click, channel dropdown change, and modal submission.
- **Timeouts:**
  - Config editor card: **5 minutes** of inactivity (disables controls and updates title to timed-out state).
  - Register confirmation and Reset confirmation prompts: **60 seconds** (disables buttons and makes no changes).

---

## 6. Stored Guild Metadata & Roster Snapshots

### Rich Storage for Departure Tracking & Future Public Roster Display
When fetching a guild from `GET /api/v1/guilds/windia/{name}` (on registration and on daily checks), store both guild-level metadata and full per-member roster data so the stored dataset can also power a future public guild roster display command:

- **Guild metadata:** `world` (`windia`), canonical in-game `name` (and case-insensitive NFC normalized key), `display_name`, ClassicRank `id`, `game_guild_id`, emblem image URL, `guild_masters`, `guild_type`, `capacity`, `members`, `active_7d`, `total_level`, `average_level`, `top15_average_level`, `levels_7d`, `guild_power` fields (`score`, `rank`, `world_rank`, `rank_yesterday`), ClassicRank `url`, `updated_at`, and fetch timestamp.
- **Roster member fields (`roster[]`):** character `name` (and case-insensitive NFC normalized key), `level`, `job`, `role`, `guild_master`, `joined_at`, `seen_in_game`, `last_seen`, `levels_7d`, and `probably_left`.

### Baseline & Multi-Server Isolation Rules
- **No retroactive alerts on registration:** Registering a guild captures its current roster as that server's starting baseline and does not trigger an immediate announcement.
- **Per-server registration baseline:** If Server A is already watching Guild X and Server B registers Guild X later (including later on the same UTC day), Server B's first daily check compares against the roster as of Server B's registration rather than alerting on members who already left before Server B subscribed.
- **Deduplicated daily ClassicRank fetches:** Across all active Discord servers watching the same Windia guild, the daily `00:00 UTC` check fetches that guild from ClassicRank **at most once** per daily pass, pacing requests to stay under ClassicRank's 60 requests/minute read limit (at least 1 second between consecutive requests).
- **Grace-window crash safety:** Storing today's daily snapshot must not overwrite or destroy the prior baseline snapshot needed by servers that have not yet finished posting for today, so a mid-run restart during the `00:00` to `01:00 UTC` grace window never loses departures.

---

## 7. Daily Departure Detection & Guild-Not-Found (`404`) Handling

### Departure Diff Rules
- Runs daily shortly after **00:00 UTC** (4:00 PM PST / 5:00 PM PDT).
- For each **Active** Discord server not yet processed for today's UTC day, evaluate each of its watched guilds that returned a valid roster snapshot today:
  - Compare today's `roster[]` against the server's most recent prior valid roster snapshot (strictly earlier than today's check, and on or after the server's registration baseline).
  - Match character names case-insensitively (NFC-normalized) so casing changes do not trigger false leave alerts.
  - **Actual disappearance only:** Only characters present in the prior snapshot and **completely absent** from today's `roster[]` are announced as having left.
  - **`probably_left` is ignored for alerts:** A character with `probably_left: true` who still appears in `roster[]` is **not** announced until they actually disappear from `roster[]`.
- **Leaves and re-joins:**
  - Leaving and re-joining between two consecutive `00:00 UTC` checks produces no announcement.
  - Leaving (announced on Day N), re-joining (captured in a later daily snapshot), and leaving again on Day M announces again on Day M.
- **Multi-day outages:** If ClassicRank or the bot is offline past the `00:00` to `01:00 UTC` grace window, the next successful daily check compares against the most recent earlier stored snapshot so departures during the outage are still caught.

### Watched Guild Returning `404` on ClassicRank
ClassicRank omits guilds with no members and no Guild Master and returns `404` when a guild no longer exists under that name (disbanded, renamed, or empty):
- Do **not** treat `404` as "all members left", and do **not** clear or overwrite the last known good roster snapshot.
- Post a clear notice in the server's configured announcement channel naming the affected guild(s), explaining that the guild could not be found on ClassicRank (it may have been renamed, disbanded, or become empty), and reminding admins they can remove it via `@grouchibot config guildrosterwatch edit` (or `guildwatch edit`).
- This notice posts **daily** on each `00:00 UTC` check for as long as the watched guild continues returning `404`, keeping admins aware until the guild is removed or recovers.
- If the guild later reappears on ClassicRank, normal diffing resumes against the last known good snapshot.

### Quiet Days
- If 0 characters left across all of a server's watched guilds **and** 0 watched guilds returned `404`, **grouchibot** stays quiet (posts nothing) and still records today's UTC day as completed for that server.

---

## 8. Announcement Format & Delivery

### Presentation
- Sent as a themed Discord **Embed** or **Components V2 Container** using the server's configured **Embed Color** (`@grouchibot config edit`).
- Fixed heading and intro text (for example, title `Guild Roster Update` with intro `The following players have left:`), with no customizable message setting.
- Includes a visible clickable ClassicRank attribution line with the UTC snapshot timestamp (for example, `-# Source: [ClassicRank](https://classicrank.com) (YYYY-MM-DD HH:MM UTC)`).

### Member-Left Entry Format
Each departed character is listed on its own line:

- **Registered character** (matched case-insensitively in `user_characters`):
  ```text
  [character_name] ([guild_name]) • [user_profile_masked_link]
  ```
  Example: `Lumi (ChaneI) • [nathan](https://discord.com/users/123456789012345678)`
- **Unregistered character** (not in `user_characters`):
  ```text
  [character_name] ([guild_name])
  ```
  Example: `Lumi (ChaneI)` (the `• [user_profile_masked_link]` suffix is omitted completely, with no trailing bullet).

### Formatting, Linking & Safety Rules
- **Always include user link when registered:** If the departed character is registered in `user_characters`, always include `• [display_name](https://discord.com/users/{user_id})` even if that Discord user has already left the Discord server.
  - Display name resolution order: server display name (if currently a member of the Discord server) -> Discord global display name / username (if resolvable) -> fallback `User <user_id>`.
- **Non-pinging guarantee:** Masked profile links never ping users, and announcement messages are always sent with `AllowedMentions.none()`.
- **Guild name displayed:** Uses ClassicRank's canonical in-game `name` (matching what was registered).
- **Markdown escaping:** Escape Discord markdown characters in character names, guild names, and user display names so special characters cannot break masked links or formatting.
- **Combined per-server post & sorting:** Departures from all watched guilds in the same Discord server combine into one daily announcement, sorted deterministically by `guild_name` ascending, then `character_name` ascending (case-insensitive). Any `404` guild-not-found notices are included in a clearly separated section of the same daily post (or posted on their own if no members left from other watched guilds).
- **Large departure lists (splitting):** If the message would exceed Discord's embed/container character limit, split cleanly across sequential messages (`Page 1/2`, `Page 2/2`, etc.) without dropping entries.

---

## 9. Schedule, Grace Window, Retries & Idempotency

Matches the operational guarantees of **Daily Level-Up**:

- **Scheduled time:** Shortly after **00:00 UTC** each day.
- **Idempotency (no double-posting):** Completion is recorded once per `(server_id, utc_day)` (including quiet days) so restarts never double-post the same day's departures.
- **1-hour startup catch-up window (`00:00` to `01:00 UTC`):**
  - Restarts or reconnects within `00:00` to `01:00 UTC` automatically catch up for any active server not yet processed today.
  - Restarts at `01:00 UTC` or later wait until the next `00:00 UTC` run so stale notices are never posted mid-day.
- **Transient retries:**
  - If ClassicRank is temporarily unavailable or rate-limited (`429` / `5xx`) or Discord has a transient guild/channel outage, retry every **10 minutes** within the `00:00` to `01:00 UTC` grace window.
  - While a retry still fits inside the grace window, defer posting for servers affected by transient guild fetch failures so complete data can be recovered. On the final attempt before `01:00 UTC`, skip failed guilds without generating false departures (they will diff cleanly on the next successful day).
- **Permanent channel failures:** If a server's configured channel is deleted or the bot lacks required channel permissions, skip that server cleanly with a warning log without blocking other servers.

---

## 10. ClassicRank Data Caveats

- **Scanner freshness:** Detection timing depends on when ClassicRank's scanners or user screenshot uploads reflect that a character left the guild.
- **Hidden characters & character renames:** ClassicRank omits hidden characters and identifies `roster[]` members by name without a numeric character ID. A character who hides their ClassicRank profile or renames in game will disappear under their old name and be reported as having left.
- **Guilds over 200 members:** Because `probably_left` is ignored until actual removal from `roster[]`, departures from >200-member guilds appear once ClassicRank removes them from `roster[]`.

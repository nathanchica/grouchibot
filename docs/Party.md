# Party Management System — Design Specification

> **Status:** Finalized Design Plan (ready for implementation)

This document defines the complete specification, Discord UI architecture, lifecycle rules, edge cases, and codebase mapping for **grouchibot**'s generic per-server party management system (for boss runs, training, watchparties, party games, etc.).

---

## 1. Core Rules & Constraints

- **Server-scoped:** All parties belong to a single Discord server (`server_id`), matching `fame`, `config`, and `timeout`. No DM support.
- **Name rules:**
  - Required display name of the party, **1–50 characters** (trimmed, single-line spaces allowed, newlines rejected/normalized; does **not** need to be unique).
- **Alias rules:**
  - Required short identifier, **1–8 characters**, no whitespace, alphanumeric plus hyphens and underscores.
  - **Normalized to lowercase in code:** User input is automatically stripped and lowercased (`.strip().lower()`, validated against `^[a-z0-9_-]{1,8}$`) on create, edit, and lookups — users do not need to type lowercase manually, and `alias` is stored and displayed in lowercase.
  - **Unique per server:** Enforced via unique `(server_id, alias)` index.
  - **Editable:** Host or server admins can rename `alias` via `edit` (keeping the same normalized alias is allowed; renaming to another active party's alias or a blocked keyword is rejected).
  - **Reserved/blocked alias blocklist:** All 14 party command and action keywords (`create`, `list`, `view`, `join`, `leave`, `help`, `self`, `add`, `remove`, `kick`, `edit`, `host`, `delete`, `announce`) are reserved and rejected as party aliases so `@grouchibot party ...` never collides with subcommands or action verbs.
- **Category (required):** `training`, `boss`, `quest`, `movie`, `series`, or `other`.
- **Access (`public` | `private`):**
  - Controls who can **self-join** (not visibility — all parties are visible in `list` and `<alias>`):
  - `public` *(default)*: Anyone in the server can view and self-join.
  - `private`: Visible in `list` and `<alias>` (marked with `*(Invite-only)*`, and `🔒` in slash autocomplete) to anyone in the server; regular non-admin users cannot self-join, while **server admins** (`is_server_admin`) can self-join directly and the **host** or **server admins** can `add` members.
- **Description:** Optional, max **50 characters** (whitespace-normalized single line).
- **Party & member limits:** Unlimited parties per server, max **1000** active members per party.
- **Empty party persistence:** Parties are **not** deleted when all members leave (`host_id = None`, `0` members). Parties are only removed when explicitly deleted by the host or a server admin. If a `private` party becomes empty, only a **server admin** can rejoin, `add` members, edit, or delete it (when the last member manually leaves a `private` party, the reply notes this).
- **Server theme styling:** All party `LayoutView` containers (`accent_color`) and embeds honor the server's configured `ServerConfig.embed_color` via `get_embed_color` (matching `fame`, `config`, and `timeout`).
- **Global timeout enforcement:** Timed-out users (via `@grouchibot timeout`) are blocked from all mention commands (`GrouchiBot._check_user_not_timed_out`), slash commands and autocomplete (`GrouchiCommandTree.interaction_check`), and interactive component clicks and `Modal` submissions (`Modal.interaction_check` / `on_submit` via `views/common.py`, including a non-caller-restricted guild + timeout check for shared buttons and modals).

---

## 2. Data Model & MongoDB Design

### Party Document (`parties` collection)

| Field | Type / Constraint | Notes |
| :--- | :--- | :--- |
| `_id` | `ObjectId` | Stable internal party ID used by interactive views/buttons (safe across alias renames). |
| `server_id` | `str` (Discord guild ID) | Normalized via `db/validators.py`. |
| `name` | `str` (`1–50` chars, single-line) | Required display name of the party (spaces allowed, non-unique). |
| `alias` | `str` (`1–8` chars, `[a-z0-9_-]`) | Required unique short identifier, normalized to lowercase in code. |
| `category` | Enum: `training \| boss \| quest \| movie \| series \| other` | Required. |
| `access` | Enum: `public \| private` | Join access mode; defaults to `public`. |
| `description` | `str \| None` | Optional, max **50** characters (single-line). |
| `host_id` | `str \| None` | Current host's Discord user ID (`None` when `0` members remain). Can be a permanent or temporary member. |
| `members` | `list[PartyMember]` | Ordered by `joined_at` ascending (max **1000** members; preserves join order for auto-reassignment). |
| `created_by` | `str` | Original creator's Discord user ID. |
| `created_at` | `datetime` (UTC) | Creation timestamp. |
| `updated_at` | `datetime` (UTC) | Last metadata or membership update timestamp. |

### `PartyMember` Subdocument

| Field | Type / Constraint | Notes |
| :--- | :--- | :--- |
| `user_id` | `str` (Discord user ID) | Unique within `party.members`. |
| `membership_type` | Enum: `permanent \| temporary` | Chosen on `join` (`permanent` or `temporary`). `self` edit only allows **upgrading** `temporary` → `permanent` (no in-place downgrade or duration editing; users leave & rejoin to set a new temp timer). Defaults to `permanent` on `create` and `add`. |
| `bio` | `str \| None` | Optional note (e.g., `Cleric Lv 70 / Top-platform`), max **50** characters (single-line normalized). |
| `joined_at` | `datetime` (UTC) | Preserves join order. |
| `expires_at` | `datetime \| None` | `None` when `permanent`; UTC expiration timestamp when `temporary` (`30 minutes` default, min `1 minute`, max `5 years`, set at join time). |

### Indexes

- Unique compound index: `(server_id, alias)` (`uniq_server_alias`) — backs per-server alias uniqueness, exact lookups, prefix autocomplete, and alphabetical `party list` pagination.
- Expiration sweep partial index: `members.expires_at` (`idx_member_expires_at`, `partialFilterExpression={"members.expires_at": {"$type": "date"}}`) — indexes only party documents containing at least one date-valued `expires_at` (avoiding `sparse=True` indexing BSON `null` on permanent members).

---

## 3. Command Surface (Mention + Slash)

All commands must run in a **server channel**. "Admin" follows `utils/perms.py` (`is_server_admin`: configured `Admin Roles`, or Discord `Moderate Members` / `Administrator` when unset).

### Mention Commands (`@grouchibot party ...` / `@grouchibot p ...`)

| Command | Who Can Run | Behavior |
| :--- | :--- | :--- |
| `@grouchibot party` *(or `party help`)* | Any member | Shows the `party` usage tree (`CommandDoc`). |
| `@grouchibot party create` | Any member | Posts a caller-only launcher card with a button opening the all-in-one Create Party modal. Creator becomes `host` + permanent member, and submitting transforms the launcher card into the full `PartyInfoView` card. |
| `@grouchibot party list` | Any member | Displays an alphabetically sorted (`alias` ascending), paginated list of **all** parties in the server (marking `private` parties with `*(Invite-only)*`). |
| `@grouchibot party <alias>` | Any member | Displays the full party card (alias, name, category, invite-only label if private, description, paginated members with host badge, temp timers & bios, total count, and quick-action buttons). |
| `@grouchibot party join <alias>` *(or `party <alias> join`)* | Any member *(admins for private)* | Posts a caller-only launcher card with a button opening the Join Party modal (`public` parties for anyone; `private` parties allowed for server admins, rejected for non-admins; rejects already-joined members). |
| `@grouchibot party leave <alias>` *(or `party <alias> leave`)* | Party members | Removes caller from `<alias>`; triggers host auto-reassignment if caller was `host`; keeps party alive with `host_id = None` if empty (noting admin-only recovery if `private`). |
| `@grouchibot party <alias> self` | Party members | Displays caller's current membership details (type, remaining time/expiry, bio, host badge) + a button opening the Edit My Info modal (bio edit + optional `temporary` → `permanent` upgrade). |
| `@grouchibot party <alias> add @user...` | Host or Server Admin | Adds one or more mentioned current server members as **permanent** members (works for both `public` and `private`). If the party was empty, the first newly added member becomes `host`. |
| `@grouchibot party <alias> remove @user` *(alias: `kick`)* | Host or Server Admin | Removes `@user` from `<alias>` (auto-reassigns host if `@user` was `host`). |
| `@grouchibot party <alias> edit` | Host or Server Admin | Posts a caller-only launcher card with a button opening the pre-populated Edit Party modal (allows changing name, alias, category, access, description). |
| `@grouchibot party <alias> host @user` | Host or Server Admin | Reassigns host to `@user` (**`@user` must already be a member of `<alias>`**). |
| `@grouchibot party <alias> delete` | Host or Server Admin | Prompts for confirmation, then deletes the party document. |
| `@grouchibot party <alias> announce <message>` | Party members | Sends `<message>` (max **1000** chars) while mentioning **all party members including the announcer** (no cooldown). |

### Slash Commands (`/party ...`)

Slash commands provide an `Interaction` directly, so modal-backed commands (`create`, `edit`, `join`) open their modal **immediately in one step** without needing a launcher card! Validation and permission failures always reply **ephemerally**.

All `<alias>` parameters support **context-aware Discord autocomplete** (max `25` choices, sorted alphabetically by `alias`, displaying e.g. `alias — Name`):
- `view`, `join`: Matching parties in the server.
- `leave`, `self`, `announce`: Filtered to parties where the caller is currently an active member.
- `edit`, `delete`, `add`, `remove`, `host`: Filtered to parties where the caller is `host` (or all server parties when `is_server_admin`).

| Slash Command | Who Can Run | Behavior |
| :--- | :--- | :--- |
| `/party create` | Any member | Immediately opens the **Create Party** modal; on submit, posts the public `PartyInfoView` card in the channel. |
| `/party list` | Any member | Displays the public paginated list of all server parties sorted alphabetically by alias. |
| `/party view <alias>` | Any member | Displays the public `PartyInfoView` card with quick-action buttons. |
| `/party join <alias>` | Any member *(admins for private)* | Validates `public` (or admin for `private`) + non-member, immediately opens the **Join Party** modal, and posts a public non-pinging join confirmation on submit. |
| `/party leave <alias>` | Party members | Removes caller from `<alias>` (with host auto-reassignment if applicable) and posts a public non-pinging confirmation (noting admin-only recovery if `private` is now empty). |
| `/party self <alias>` | Party members | Sends an **ephemeral** card showing caller's membership details for `<alias>` with the **Edit My Info** button. |
| `/party add <alias> <user>` | Host or Server Admin | Adds `user` (a `discord.Member`) as a permanent member and posts a public non-pinging confirmation (mention `@grouchibot party <alias> add @u1 @u2` also supports multiple mentions). |
| `/party remove <alias> <user>` | Host or Server Admin | Removes `user` (`discord.User`, works even if they left the server) from `<alias>` and posts a public non-pinging confirmation. |
| `/party edit <alias>` | Host or Server Admin | Validates host/admin, immediately opens the pre-populated **Edit Party** modal, and posts a public non-pinging update summary on submit. |
| `/party host <alias> <user>` | Host or Server Admin | Reassigns host to `user` (must already be a member) and posts a public non-pinging confirmation. |
| `/party delete <alias>` | Host or Server Admin | Prompts for **ephemeral** confirmation, then deletes `<alias>` and posts a public confirmation. |
| `/party announce <alias> <message>` | Party members | Sends `<message>` (up to 1000 chars) publicly in the channel mentioning all members including the announcer. |

### Strict `@user` Mention Rules (Mention Commands)

Consistent with `services/fame/parser.py`:
- **Mentions only:** Only explicit user mentions (`<@id>` / `<@!id>`) are accepted — plain usernames and raw IDs are rejected.
- **No roles or mass pings:** Role mentions (`<@&id>`), `@everyone`, and `@here` are explicitly rejected.
- **No bots or system accounts:** `is_bot_or_system_user` targets are rejected (in both mention and slash commands).

---

## 4. Interactive UI Design (`discord.py` 2.7.1)

### Modals (`discord.ui.Modal` + `discord.ui.Label`)

Discord prohibits `TextInput` on message views, and mention commands have no `Interaction` token to open modals directly. Using **`discord.py` 2.7.1**'s `Label` modal layout (max 5 items per modal, instantiating a fresh `Modal` per button click since `discord.py` stops a `Modal` instance on submit, and verifying guild + active timeout in `Modal.interaction_check` / `on_submit`):

1. **Create / Edit Party Modal (5 items — Discord's per-modal max):**
   - **Name** (`TextInput`, required, `max_length=50`, placeholder `e.g. Kerning City Party Quest`, pre-filled on `edit`)
   - **Alias** (`TextInput`, required, `max_length=8`, placeholder `e.g. kpq`, pre-filled on `edit`; normalized to lowercase in code)
   - **Category** (`Select`, required: `training`, `boss`, `quest`, `movie`, `series`, `other`, current value `default=True` on `edit`)
   - **Access** (`RadioGroup`, required: `Public` — *"Anyone in the server can join."* [`default=True` on `create`] / `Private` — *"Only host or admins can invite members to this party."*, current value `default=True` on `edit`)
   - **Description** (`TextInput`, optional, `max_length=50`, placeholder `Optional short note (max 50 characters)`, pre-filled on `edit`)
2. **Join Party Modal (3 items):**
   - **Membership Type** (`RadioGroup`, required: `Permanent` [`default=True`] / `Temporary (30m default)`)
   - **Temporary Duration** (`TextInput`, optional, placeholder `e.g. 30m, 1h 30m, 2d (ignored if Permanent)`)
   - **Bio** (`TextInput`, optional, `max_length=50`, placeholder `e.g. Cleric Lv 70 / Top-platform`)
3. **Edit My Info (`self`) Modal (1–2 items, upgrade-only):**
   - **For `permanent` members (1 item):**
     - **Bio** (`TextInput`, optional, `max_length=50`, placeholder `e.g. Cleric Lv 70 / Top-platform`, pre-filled; label description notes that switching to temporary requires leaving and rejoining).
   - **For `temporary` members (2 items):**
     - **Upgrade to Permanent** (`Checkbox`, `default=False`, label description notes this clears their expiration timer; temporary duration is not editable in-place).
     - **Bio** (`TextInput`, optional, `max_length=50`, placeholder `e.g. Cleric Lv 70 / Top-platform`, pre-filled).

### Launcher Cards (Mention Commands Only)

For `@grouchibot party create`, `@grouchibot party <alias> edit`, and `@grouchibot party join <alias>`:
- Bot replies with a caller-only `LayoutView` card (`timeout=300`) and a primary button (**Create Party** / **Edit Party** / **Join Party**) plus **Cancel**.
- Clicking the primary button instantiates and opens the corresponding `Modal`.
- Submitting the modal updates the launcher card in-place on success (for `create`, transforming directly into the live `PartyInfoView` card; for `edit` and `join`, rendering the confirmation summary), or sends an ephemeral error notice on validation failure so the user can fix and retry via the same button.

### Party View Card (`@grouchibot party <alias>` / `/party view <alias>`)

Displays a `LayoutView` card keyed by `party._id` (so alias renames during the card's lifetime stay consistent) with `accent_color` from `ServerConfig.embed_color` and a 5-minute timeout:
- **Header & metadata:** `## [alias] Name` title (with markdown-escaped `alias` and `name`), category pill (`` `Category` ``) with `*(Invite-only)*` appended only when `access == "private"` (public parties show only the category pill), and description (if set). Total member count appears in the `-#` footer, and the current host is marked with a **Host** badge in the member roster.
- **Member roster (25 per page, on-demand DB fetch):** Lists active members in join order (`25` per page, formatted compactly with truncated display names — matching `MAX_FAME_BOARD_NAME_LENGTH = 16` rather than duplicating display name + `<@id>` — so 25 max-length escaped bios + header always stay comfortably under Discord's 4000-char `LayoutView` total text budget), showing **Host** badge, `Permanent` vs. `Temporary` (`<t:...:R>` relative expiration timestamp), and `bio` if set. Each page click fetches `total_members` (`$size`) and that 25-member `$slice` from MongoDB (after lazy pruning) and resolves display names only for that page.
- **Quick-action buttons** *(authorize the clicking user via non-caller-restricted guild + active timeout check in `views/common.py` + current party permissions; if the party was deleted externally, reply ephemerally with `"This party no longer exists"` and disable controls)*:
  - **Join** — Validates party is `public` (or clicker is a server admin for `private`) and clicker is not already a member; opens **Join Party Modal**, and refreshes the `PartyInfoView` card in-place on submit.
  - **Leave** — Validates clicker is a member; removes them, clamps `page` if the last page shrank, and refreshes the card live (sending an ephemeral heads-up if a `private` party just became empty).
  - **My Info** — Validates clicker is a member; immediately opens the pre-populated **Edit My Info Modal** in 1 click, and refreshes the card in-place on submit.
  - **Edit** — Validates clicker is `host` or `is_server_admin`; opens the pre-populated **Edit Party Modal**, and refreshes the card in-place on submit.
  - **Delete** — Validates clicker is `host` or `is_server_admin`; sends an ephemeral confirmation prompt (`Confirm Delete` / `Cancel`), deletes the party on confirm, and updates/disables the `PartyInfoView` card in-place (*"Party `<alias>` was deleted"*).
- **Caller-only pagination buttons (`◀ Previous` / `Next ▶`):** Shown in a second `ActionRow` only when active members exceed `25`; strictly **caller-only** (`authorize_caller_interaction`, matching `FameBoardView`), clamping `page` whenever roster size shrinks.

### Party List View (`@grouchibot party list` / `/party list`)

- **Alphabetical (`alias` ascending), 25 parties per page, on-demand DB fetch:** Uses `get_server_parties_page` (`count_documents` + `.sort("alias", ASCENDING).skip(page * 25).limit(25)` backed by `uniq_server_alias`) so each page click loads at most 25 party documents from MongoDB. Under the `## Party List` heading, each row compactly renders `` • [alias] **Name** [*(Invite-only)*] `Category` `` (markdown-escaped `alias` and `name`, showing `*(Invite-only)*` only when `access == "private"` and omitting per-party member counts) — keeping full `description` on the individual party card so 25 rows always fit comfortably within the 4000-char `LayoutView` limit.
- **Caller-only pagination controls:** Shown only when total parties exceed `25`; `◀ Previous` / `Next ▶` buttons are strictly **caller-only** (`authorize_caller_interaction`, 5-minute timeout), clamp `page` if party count shrinks, and trigger an on-demand DB fetch for the target page.

### `@grouchibot party <alias> self` / `/party self <alias>` Card

- Verifies caller is an active member of `<alias>` (after lazy pruning).
- Posts a `LayoutView` card (caller-only channel reply for mention; **ephemeral** for slash) showing the caller's membership type, expiration timestamp (if temporary), join timestamp, host status, and bio, with an **Edit My Info** button that opens the upgrade-only **Edit My Info Modal** pre-populated with their current bio.

---

## 5. Temporary Membership, Expiration & Host Lifecycle

### Duration Parsing
- Extract `pytimeparse2` parsing out of `services/timeout/parser.py` into a shared duration parser helper (e.g., `utils/duration.py` or `services/common.py`) parameterized by `min_seconds` / `max_seconds`.
- Temporary party bounds: **minimum 1 minute (`60s`)**, **maximum 5 years (`5 * 365 * 24 * 60 * 60`s)**, **default `30 minutes`** when temporary is chosen with no duration provided.

### Silent Auto-Leave & Pruning
1. **Lazy pruning on every read/write:** Any command or UI interaction accessing a party first removes any members where `expires_at <= now` and persists the updated roster (including host reassignment if the host expired).
2. **Background sweep task:** A `discord.ext.tasks.loop(seconds=60)` task in `cogs/party.py` silently queries parties with `members.expires_at <= now`, prunes expired temporary members, and runs host reassignment so party state and `host_id` stay current even without command traffic. Only started in `cog_load` when `self.bot.connect_db` is `True` (so `sync.py`'s `GrouchiBot(connect_db=False)` does not run DB ticks) and waits for `self.bot.wait_until_ready()` in `before_loop`. No channel/DM notifications are sent on expiration.

### Host Auto-Reassignment
When the current `host` leaves (`leave`), is removed (`remove`/`kick`), or expires:
1. Prune all expired temporary members (`expires_at <= now`).
2. Select the next host from remaining `members` ordered by `joined_at` ascending:
   - **First choice:** Earliest-joined `permanent` member.
   - **Fallback:** Earliest-joined `temporary` member (temporary members **can** become host).
3. If `members` is empty, set `host_id = None` and keep the party document.

### Empty Party Recovery
- When `host_id` is `None` (`0` members):
  - For a `public` party (or a `private` party joined by a server admin), the next user to `join` automatically becomes `host`.
  - For a `public` or `private` party, when a server admin runs `add @user...`, the first newly added user automatically becomes `host`.
  - Empty `private` parties are intentionally recoverable/deletable **only by server admins** (keeping permissions stateless with `host_id = None`); when the last member manually leaves a `private` party, the confirmation notes this.

### Edge Cases, Concurrency & Security Safeguards
- **Departed server members (`intents.members` is off):** `GrouchiBot` runs with `discord.Intents.default()`, so `on_member_remove` does not fire when someone leaves Discord. `remove` / `kick` must match against `party.members` without requiring the target to still be in `guild.members` (and `/party remove` accepts `discord.User`) so hosts/admins can always remove departed members or reassign host away from a departed host. Conversely, mention `add @user...` resolves targets against the guild (`get_member` / `fetch_member`) so non-server users cannot be added.
- **Partial `add @u1 @u2` & self-targeting:** Deduplicate mentions; if some targets are already members, skip them cleanly (or notify if all are already members). `host @current_host` returns a friendly no-op notice; `remove @self` behaves like `leave` (or prompts to use `leave`). Timed-out users (`@grouchibot timeout`) can still be `add`ed by a host/admin, though they remain blocked from using commands/buttons until their timeout expires.
- **Message-edit idempotency (`on_message_edit`):** `GrouchiBot.on_message_edit` re-runs mention commands edited within 15 minutes (`COMMAND_EDIT_MAX_AGE`). `GrouchiBot.invoke` serializes and deduplicates mention commands via a shared 20-minute TTL `IdempotencyGuard` (`utils/idempotency.py`) keyed by `(server_id, message_id)` once a handler marks execution succeeded (`mark_mention_command_succeeded`), so `@grouchibot party` mention commands (including `announce` after successful Discord delivery) never double-execute on subsequent edits while failed validations or failed sends remain editable within 15 minutes.
- **Concurrency:** Serialize per-party mutations (`KeyedAsyncLock` + atomic MongoDB updates) so simultaneous button clicks, commands, and the 60s expiration sweep cannot overwrite `members` or `host_id`.
- **NoSQL & mention safety:** MongoDB queries receive validated scalar strings (`server_id`, `alias`, `user_id`) enforced by Pydantic (`_MongoModel`), `db/validators.py`, and JSON Schema validation (`db/schemas.py`) — never raw user dicts, `$where`, or unescaped `$regex`. User-supplied text (`name`, `alias`, `description`, `bio`, `announce`) is sanitized against Discord markdown/mention injection.

---

## 6. Announcements (`announce`) & Discord Message Limits

Because parties can hold up to **1000 members** and `<message>` allows up to **1000 characters**:
- **Authorization:** Only current members of `<alias>` (after lazy pruning) may run `announce`.
- **Mention scope:** Pings **all current members including the announcer**. No cooldown.
- **Sanitization:** Strip/escape `@everyone`, `@here`, and `<@&role_id>` tokens inside `<message>` (reusing `resolve_message_mentions` / `escape_discord_text` patterns) so announcement body text cannot trigger unintended role or mass pings.
- **Formatting style (Message first, mentions at the bottom):**
  - First message starts with the announcement header and sanitized `<message>` (`**[<alias>] Announcement by @user:**\n<message>`), followed by `-# @user1 @user2 ...` at the bottom of the **same** message so push notifications preview the announcement text first and typical parties stay in 1 message.
  - **Chunking for large parties (Discord API limits):** Discord caps a single message at **2000 characters** and **`allowed_mentions.users` at 100 users**. Any mentions that do not fit in the first message spill automatically into follow-up messages (`^ @user1 @user2 ...`, max **50–80 users** and within **2000 characters** per message), each sent with explicit `discord.AllowedMentions(users=[...chunk_users...], roles=False, everyone=False)`.

---

## 7. Planned Codebase Layout

Following `docs/Architecture.md`:

| Layer | Planned Files | Responsibility |
| :--- | :--- | :--- |
| **`utils/`** | `utils/duration.py` *(extracted from `services/timeout/parser.py`)* | Shared `pytimeparse2` natural-language duration parser & bounds validation for both `timeout` and `party`. |
| **`db/`** | `db/models.py`, `db/schemas.py`, `db/setup.py`, `db/constants.py`, `db/parties/` | `Party` & `PartyMember` Pydantic models, JSON schema validator, indexes, atomic create/edit/join/leave/add/remove/host/delete/expired-member CRUD and queries. |
| **`services/`** | `services/party/` (`errors.py`, `parser.py`, `validation.py`, `actions.py`) | Name/alias/blocklist/bio/description/mention validation, host/admin/member authorization, lazy pruning & host reassignment business logic. |
| **`views/`** | `views/common.py`, `views/party/` (`formatting.py`, `modals.py`, `launcher_view.py`, `info_view.py`, `self_view.py`, `list_view.py`, `delete_view.py`) | Shared non-caller-restricted guild+timeout interaction helper (`views/common.py`), launcher `LayoutView`s, `Create/Edit`, `Join`, and upgrade-only `Self` `Modal`s, live-refreshing paginated `PartyInfoView`, `PartySelfView`, alphabetical `PartyListView`, delete confirmation. |
| **`command_docs/`** | `command_docs/party.py`, `command_docs/help.py` | `PARTY_COMMAND_DOCS` usage tree and top-level help integration. |
| **`handlers/`** | `handlers/party/` (`mention.py`, `slash.py`, `common.py`) | Context/guild checks, `<alias>` vs. static subcommand routing, slash autocomplete, announcement chunked sending. |
| **`cogs/`** | `cogs/party.py` | `@commands.group(name="party")` + `@app_commands` `/party` commands + `discord.ext.tasks` 60s silent expiration sweep. |
| **`tests/`** | `tests/db/parties/`, `tests/services/party/`, `tests/views/party/`, `tests/handlers/party/`, `tests/cogs/test_party.py` | Full unit/async test coverage matching existing test suites. |

---

## 8. Implementation Milestones

Each milestone builds sequentially and ends with full `pytest`, `ruff check .`, and `ruff format --check .` verification.

### Milestone 1 — Shared Utilities, Models & Database Layer (`utils/`, `db/`)
- **Deliverables:**
  - Extract `pytimeparse2` duration parsing & bounds validation from `services/timeout/parser.py` into a shared `utils/duration.py` helper (keeping existing `timeout` behavior and tests green).
  - Add `PartyCategory`, `PartyAccess`, `PartyMembershipType`, `COLLECTION_PARTIES`, `PARTY_MAX_MEMBERS` (`1000`), and `DEFAULT_TEMP_PARTY_DURATION` (`30m`) to `db/constants.py`.
  - Add `Party` and `PartyMember` Pydantic models (`db/models.py`), field validators (`db/validators.py`), JSON Schema validator and indexes (`uniq_server_alias` and partial `idx_member_expires_at` with `partialFilterExpression={"members.expires_at": {"$type": "date"}}`) in `db/schemas.py`, and register the collection in `db/setup.py`.
  - Implement `db/parties/` (`types.py`, `common.py`, `mutations.py`, `members.py`, `queries.py`, `__init__.py`): atomic CRUD (`create_party`, `get_party_by_alias`, `get_party_by_id`, `update_party`, `delete_party`), member/host mutations (`create_party_member`, `add_party_members`, `delete_party_member`, `update_party_member` including `temporary` → `permanent` upgrade, `update_party_host`), silent expired-member cleanup (`delete_party_expired_members`, `delete_expired_members`) + host auto-reassignment, context-aware prefix autocomplete queries (`get_party_autocomplete_candidates`, capped at `25`, sorted by `alias`), and **25-per-page** on-demand queries (`get_server_parties_page` sorted alphabetically by `alias` ascending, `get_party_members_page` returning `$size` + `$slice`).
- **Exit Criteria:** `tests/utils/test_duration.py`, `tests/db/parties/`, and existing DB/timeout tests pass.

### Milestone 2 — Party Domain Services, Validation & Permissions (`services/party/`)
- **Deliverables:**
  - `services/party/errors.py`: Typed `PartyServiceError` subclasses for all domain rejections.
  - `services/party/validation.py`: `name` (`1–50` single-line chars), lowercase-normalized `alias` (`^[a-z0-9_-]{1,8}$`) + 14-keyword blocklist (`create`, `list`, `view`, `join`, `leave`, `help`, `self`, `add`, `remove`, `kick`, `edit`, `host`, `delete`, `announce`), `description` (`<=50`), `bio` (`<=50`), `announce` (`<=1000` + mass/role mention sanitization), and temporary duration validation (`1m`–`5y`, `30m` default).
  - `services/party/parser.py`: `@grouchibot party ...` argument routing (supporting both `party join/leave <alias>` and `party <alias> join/leave`, plus `party help`) and strict `@user`-only mention parsing (guild-member verification & multi-target for `add`, departed-member ID matching for `remove`, rejecting roles/`@everyone`/`@here`/bots).
  - `services/party/actions.py`: Per-party `KeyedAsyncLock` serialization and full business workflows (create, edit, join, upgrade-only `self` update, leave, add, remove, host reassignment, delete, empty-party recovery, private admin self-join, announcement prep, paginated lookups, context-aware autocomplete candidates, and silent expiration sweep).
- **Exit Criteria:** Unit tests under `tests/services/party/` cover all permissions, edge cases, and concurrency locks.

### Milestone 3 — Interactive UI Components (`views/common.py`, `views/party/`)
- **Deliverables:**
  - `views/common.py`: Add non-caller-restricted guild + active-timeout authorization helper for shared quick-action buttons and `Modal` submissions.
  - `views/party/formatting.py`: Card/embed formatters honoring `ServerConfig.embed_color`, compact 25-row page layouts guaranteed `<4000` chars even with worst-case escaped bios, and announcement chunk builder (`header + message + -# @mentions`, overflowing to `^ @mentions` chunks of `<=2000` chars / `<=80` users).
  - `views/party/modals.py`: `discord.py` 2.7.1 `Label`-based `Create/Edit` modal (5 items: `Name`, `Alias`, `Category`, `Access`, `Description`), `Join` modal (3 items), and upgrade-only `Self` modal (1 item `Bio` for permanent; 2 items `Upgrade to Permanent` `Checkbox` + `Bio` for temporary), instantiated fresh per click with modal timeout checks.
  - `views/party/launcher_view.py`, `self_view.py`, `delete_view.py`: Caller-only launcher cards for mention `create` (transforming into `PartyInfoView` on submit) / `edit` / `join`, `self` membership card, and ephemeral delete confirmation prompt.
  - `views/party/list_view.py` & `info_view.py`: Caller-only 25-per-page on-demand pagination (`◀ Previous` / `Next ▶` with page clamping), per-page display-name resolution (`utils/user.py`), and `PartyInfoView` quick-action buttons (**Join**, **Leave**, 1-click **My Info**, **Edit**, **Delete**) that live-refresh/disable the card in-place.
- **Exit Criteria:** Tests under `tests/views/party/` verify modals, timeout checks on modal submit, permissions, caller-only pagination, worst-case `<4000`-char rendering, and large-party announcement chunking.

### Milestone 4 — Commands, Documentation Tree & Background Sweep (`command_docs/`, `handlers/party/`, `cogs/party.py`)
- **Deliverables:**
  - `command_docs/party.py` and `command_docs/help.py` integration (`@grouchibot help` + `@grouchibot party` / `@grouchibot party help`).
  - `handlers/party/` (`common.py`, `mention.py`, `slash.py`): Guild/timeout checks, mention subcommand + `<alias>` routing, `mark_mention_command_succeeded` gating for bot-wide edit idempotency, `/party` slash handlers (opening modals directly, public `PartyInfoView` on `create`, ephemeral `self`/`delete`), context-aware `<alias>` autocomplete, and chunked `AllowedMentions(users=...)` delivery.
  - `cogs/party.py`: Thin `PartyCog` exposing both `@commands.group(name="party")` and `/party` slash commands, plus a 60s `discord.ext.tasks` silent expiration sweep guarded by `self.bot.connect_db` and `wait_until_ready()`.
- **Exit Criteria:** Full `tests/handlers/party/`, `tests/cogs/test_party.py`, `tests/handlers/test_help.py`, `pytest`, and Ruff checks pass.

### Milestone 5 — Docs, Schema Setup, Slash Sync & Live Smoke Test (`docs/`, `README.md`, `setup_db.py`, `sync.py`)
- **Deliverables:**
  - Update [README.md](../README.md), [Architecture.md](Architecture.md), and turn `docs/Party.md` into the user + architecture guide (matching [Fame.md](Fame.md) / [Timeout.md](Timeout.md)).
  - Run `python setup_db.py` to initialize MongoDB schemas/indexes and `python sync.py` to register `/party` slash commands in the dev server.
  - Live Discord smoke test across mention + slash commands, modals, 25-item pagination, silent temp auto-leave, host reassignment, empty-party recovery, announcement chunking, and timeout blocking.

<!-- public-docs: title: Party Guide -->
# Party Management System: Design Specification

> **Status:** Finalized Design Plan (implemented)

This document defines the complete specification, Discord UI architecture, lifecycle rules, edge cases, and codebase mapping for **grouchibot**'s generic per-server party management system (for boss runs, training, watchparties, party games, etc.).

---

## 1. Core Rules & Constraints

- **Server-scoped:** All parties belong to a single Discord server (`server_id`), matching `fame`, `config`, and `timeout`. No DM support.
- **Global user restriction enforcement:** Restricted users (configured blocked roles or active `@grouchibot timeout`) are blocked from all mention commands (`GrouchiBot._check_user_not_restricted`), slash commands and autocomplete (`GrouchiCommandTree.interaction_check`), and interactive component clicks and `Modal` submissions (`Modal.interaction_check` / `on_submit` via `views/common.py`, including a non-caller-restricted guild + restriction check for shared buttons and modals).

---

<!-- public-docs: ignore-start -->
## 2. Data Model & PostgreSQL Design

### `parties` Table

| Column | Type / Constraint | Notes |
| :--- | :--- | :--- |
| `id` | `UUID` (`PK`, `uuid4`) | Stable internal party ID used by interactive views/buttons (safe across alias renames). |
| `server_id` | `BIGINT` (`CHECK > 0`) | Discord guild snowflake ID. |
| `name` | `VARCHAR(50)` (`NOT NULL`) | Required display name of the party (single-line, non-whitespace). |
| `alias` | `VARCHAR(8)` (`COLLATE "C"`, `NOT NULL`) | Required unique short identifier, normalized to lowercase (`^[a-z0-9_-]{1,8}$`). |
| `category` | `VARCHAR` check enum (`training \| boss \| quest \| movie \| series \| other`) | Required. |
| `access` | `VARCHAR` check enum (`public \| private`, default `public`) | Join access mode. |
| `description` | `VARCHAR(50) \| NULL` | Optional single-line description. |
| `role_id` | `BIGINT \| NULL` (`CHECK > 0`) | Optional Discord role ID for the party's `Party-<alias>` role (`NULL` if unprovisioned or creation failed). |
| `channel_id` | `BIGINT \| NULL` (`CHECK > 0`) | Optional Discord text channel or thread ID attached to this party (1:1 per server). |
| `created_by` | `BIGINT` (`CHECK > 0`) | Original creator's Discord user ID. |
| `created_at` | `TIMESTAMPTZ` | Creation timestamp (UTC). |
| `updated_at` | `TIMESTAMPTZ` | Last metadata or membership update timestamp (UTC). |

### `party_leaders` Table

| Column | Type / Constraint | Notes |
| :--- | :--- | :--- |
| `party_id` | `UUID` (`PK`, `FK -> parties.id ON DELETE CASCADE`) | Owning party ID. |
| `user_id` | `BIGINT` (`PK`, `CHECK > 0`) | Discord user ID of a party leader (independent of `party_members`; max **25** leaders per party). |
| `promoted_at` | `TIMESTAMPTZ` | Promotion timestamp (UTC). |
| `sort_order` | `BIGINT` (`IDENTITY ALWAYS`) | Preserves promotion order when multiple leaders share the same `promoted_at`. |

### `party_members` Table

| Column | Type / Constraint | Notes |
| :--- | :--- | :--- |
| `party_id` | `UUID` (`PK`, `FK -> parties.id ON DELETE CASCADE`) | Owning party ID. |
| `user_id` | `BIGINT` (`PK`, `CHECK > 0`) | Discord user ID of the member (max **1000** active members per party). |
| `membership_type` | `VARCHAR` check enum (`permanent \| temporary`, default `permanent`) | Chosen on `join` or via the `add` form. `self` edit only allows **upgrading** `temporary` → `permanent` (no in-place downgrade or duration editing; users leave & rejoin to set a new temp timer). Defaults to `permanent` on `create` and inline `add @user...`. |
| `bio` | `VARCHAR(50) \| NULL` | Optional single-line note (e.g., `Cleric Lv 70 / Top-platform`). |
| `joined_at` | `TIMESTAMPTZ` | Join timestamp (UTC). |
| `expires_at` | `TIMESTAMPTZ \| NULL` | `NULL` when `permanent`; UTC expiration timestamp (`> joined_at`) when `temporary` (`30 minutes` default, min `1 minute`, max `5 years`). |

### Indexes & Constraints

- Unique constraint: `uq_parties_server_id_alias` on `(server_id, alias)`: backs per-server alias uniqueness, exact lookups, prefix autocomplete, and alphabetical `party list` pagination.
- Partial unique index: `uq_parties_server_role_id` on `(server_id, role_id) WHERE role_id IS NOT NULL`: prevents two parties in a server from referencing the same Discord role.
- Partial unique index: `uq_parties_server_channel_id` on `(server_id, channel_id) WHERE channel_id IS NOT NULL`: prevents two parties in a server from attaching the same Discord channel or thread.
- Membership & expiration indexes: `ix_party_members_user_party` (including `expires_at`), `ix_party_members_party_joined_at`, and partial index `ix_party_members_expires_at` (`WHERE expires_at IS NOT NULL`) for fast background expiration sweeps.
- Leader indexes: `ix_party_leaders_user_party` and `ix_party_leaders_party_order` (`party_id, promoted_at, sort_order, user_id`).
<!-- public-docs: ignore-end -->
  - Required display name of the party, **1–50 characters** (trimmed, single-line spaces allowed, newlines rejected/normalized; does **not** need to be unique).
- **Alias rules:**
  - Required short identifier, **1–8 characters**, no whitespace, alphanumeric plus hyphens and underscores.
  - **Normalized to lowercase in code:** User input is automatically stripped and lowercased (`.strip().lower()`, validated against `^[a-z0-9_-]{1,8}$`) on create, edit, and lookups; users do not need to type lowercase manually, and `alias` is stored and displayed in lowercase.
  - **Unique per server:** Enforced via unique `(server_id, alias)` index.
  - **Editable:** Party leaders or server admins can rename `alias` via `edit` (keeping the same normalized alias is allowed; renaming to another active party's alias or a blocked keyword is rejected).
  - **Reserved/blocked alias blocklist:** All 17 party command and action keywords (`create`, `list`, `view`, `join`, `leave`, `help`, `self`, `avail`, `add`, `remove`, `kick`, `move`, `mv`, `edit`, `promote`, `demote`, `delete`) are reserved and rejected as party aliases so `@grouchibot party ...` never collides with subcommands or action verbs (`availability` already exceeds the 8-character alias limit).
- **Category (required):** `training`, `boss`, `quest`, `movie`, `series`, or `other`.
- **Access (`public` | `private`):**
  - Controls who can **self-join** (not visibility; all parties are visible in `list` and `<alias>`):
  - `public` *(default)*: Anyone in the server can view and self-join.
  - `private`: Visible in `list` and `<alias>` (marked with `*(Invite-only)*`, and `🔒` in slash autocomplete) to anyone in the server; regular non-leader, non-admin users cannot self-join, while **party leaders** and **server admins** (`is_server_admin`) can self-join directly and **party leaders** or **server admins** can `add` members.
- **Description:** Optional, max **50 characters** (whitespace-normalized single line).
- **Party & member limits:** Unlimited parties per server, max **1000** active members per party, max **25** leaders per party.
- **Multi-leader permissions & leaderless persistence:**
  - A party can have **zero or more** leaders (up to **25**).
  - The party creator automatically starts as a permanent member and initial leader (`leader_ids = [creator_id]`).
  - **Leaders do not need to be party members:** Any current non-bot server member (non-member, permanent member, or temporary member) can be promoted to leader (`promote`). Leaving (`leave`), removing/kicking (`remove`/`kick`), moving out (`move`/`mv`), or temporary membership expiration does **not** remove leadership; a user only loses leadership via `demote`.
  - Leaders can promote server members (`promote`), demote any leader including themselves and other leaders (`demote`), add members (`add`), remove/kick any member including other leaders (`remove`/`kick`), move members into their party (`move`/`mv`), edit party metadata (`edit`), and delete the party (`delete`).
  - **Server admins** (`is_server_admin`) always retain full management privileges (`join` private parties, `add`, `remove`, `move`, `edit`, `promote`, `demote`, `delete`) regardless of whether they are in `leader_ids`. Server admins can still be promoted/demoted for the leader display title.
  - **No automatic leader reassignment or auto-promotion:** Only `demote` removes users from `leader_ids`. A party can remain **leaderless** (`leader_ids = []`) even while regular members remain, and empty parties are **not** deleted when all members leave. Joining or being added to an empty or leaderless party does **not** auto-promote anyone; a server admin must promote someone to assign a new leader (or manage/delete the party).
- **Server theme styling:** All party `LayoutView` containers (`accent_color`) and embeds honor the server's configured `ServerConfig.embed_color` via `get_embed_color` (matching `fame`, `config`, and `timeout`).
- **Global timeout enforcement:** Timed-out users (via `@grouchibot timeout`) are blocked from all mention commands (`GrouchiBot._check_user_not_timed_out`), slash commands and autocomplete (`GrouchiCommandTree.interaction_check`), and interactive component clicks and `Modal` submissions (`Modal.interaction_check` / `on_submit` via `views/common.py`, including a non-caller-restricted guild + timeout check for shared buttons and modals).

---

<!-- public-docs: ignore-start -->
## 2. Data Model & PostgreSQL Design

### Party Table (`parties`)

| Column | Type / Constraint | Notes |
| :--- | :--- | :--- |
| `id` | `UUID` (`primary_key`) | Stable internal party ID used by interactive views/buttons (safe across alias renames). |
| `server_id` | `BIGINT` (`server_id > 0`) | Discord guild snowflake ID validated via `data/common/validators.py`. |
| `name` | `VARCHAR(50)` (non-empty, single-line) | Required display name of the party (spaces allowed, non-unique). |
| `alias` | `VARCHAR(8)` (`[a-z0-9_-]`, `C` collation) | Required unique short identifier, normalized to lowercase in code. |
| `category` | Enum: `training \| boss \| quest \| movie \| series \| other` | Required. |
| `access` | Enum: `public \| private` | Join access mode; defaults to `public`. |
| `description` | `VARCHAR(50) \| None` | Optional, max **50** characters (single-line). |
| `role_id` | `BIGINT \| None` (`role_id > 0`) | Optional Discord role ID for the party's `Party-<alias>` role (`None` if unprovisioned or if role creation failed). |
| `channel_id` | `BIGINT \| None` (`channel_id > 0`) | Optional Discord text channel or thread ID attached to this party (1:1 per server). |
| `created_by` | `BIGINT` (`created_by > 0`) | Original creator's Discord user ID. |
| `created_at` | `TIMESTAMPTZ` (UTC) | Creation timestamp. |
| `updated_at` | `TIMESTAMPTZ` (UTC) | Last metadata or membership update timestamp. |

### Party Leaders (`party_leaders`) & Members (`party_members`)

- **`PartyLeader` (`party_leaders`):** `(party_id, user_id)` composite primary key with `promoted_at` (`TIMESTAMPTZ`) and `sort_order` (`IDENTITY`) preserving leader promotion order (max **25** leaders via `party.leader_ids`; `[]` when leaderless; leaders do not need to be in `members`).
- **`PartyMember` (`party_members`):** `(party_id, user_id)` composite primary key, `membership_type` (`permanent \| temporary`), optional `bio` (`VARCHAR(50)` single-line), `joined_at` (`TIMESTAMPTZ`), and `expires_at` (`TIMESTAMPTZ \| None`: `NULL` when `permanent`, UTC expiration timestamp when `temporary` with `30 minutes` default, min `1 minute`, max `5 years`; max **1000** members per party). Note: `self` edit only allows **upgrading** `temporary` → `permanent` (no in-place downgrade or duration editing; users leave & rejoin to set a new temp timer). Inline `add @user...` and `create` default to `permanent`, while the `add` form allows choosing `permanent` or `temporary` with an optional duration.

### Indexes & Constraints

- Unique constraint: `(server_id, alias)` (`uq_parties_server_id_alias`): backs per-server alias uniqueness, exact lookups, prefix autocomplete, and alphabetical `party list` pagination.
- Partial unique index: `(server_id, role_id)` (`uq_parties_server_role_id`, `WHERE role_id IS NOT NULL`): ensures at most one party per Discord role within a server.
- Partial unique index: `(server_id, channel_id)` (`uq_parties_server_channel_id`, `WHERE channel_id IS NOT NULL`): ensures at most one party per Discord channel or thread within a server.
- Expiration sweep partial index: `party_members(expires_at)` (`ix_party_members_expires_at`, `WHERE expires_at IS NOT NULL`): indexes only temporary memberships with a non-null `expires_at`.
- Ordered leader index: `party_leaders(party_id, promoted_at, sort_order, user_id)` (`ix_party_leaders_party_order`) and member roster index `party_members(party_id, joined_at, user_id)` (`ix_party_members_party_joined_at`).
<!-- public-docs: ignore-end -->

---

## 3. Command Surface (Mention + Slash)

All commands must run in a **server channel**. "Admin" follows `utils/perms.py` (`is_server_admin`: configured `Admin Roles`, or Discord `Moderate Members` / `Administrator` when unset).

### Mention Commands (`@grouchibot party ...` / `@grouchibot p ...`)

| Command | Who Can Run | Behavior |
| :--- | :--- | :--- |
| `@grouchibot party` *(or `party help`)* | Any member | Shows the `party` usage tree (`CommandDoc`). |
| `@grouchibot party create` | Any member | Posts a caller-only launcher card with a button opening the all-in-one Create Party modal. Creator becomes permanent member + initial leader, creates & assigns the `Party-<alias>` Discord role when permitted, and transforms the launcher card into the full `PartyInfoView` card. |
| `@grouchibot party list` | Any member | Displays an alphabetically sorted (`alias` ascending), paginated list of **all** parties in the server (marking `private` parties with `*(Invite-only)*`). |
| `@grouchibot party <alias>` | Any member | Displays the `PartyInfoView` card (alias, name, category, non-pinging `<@&role_id>` when present, member count, invite-only label if private, description, leader links in promotion order without bios, and `Join` / `View members` / `My info` / `Leave` buttons). |
| `@grouchibot party <alias> availability [when]` *(alias: `avail`)* | Any member *(timezone required)* | Lists active members of `<alias>` available at `<when>` (defaulting to `now`), ordered by character level descending (10 per page with continuous remaining duration). |
| `@grouchibot party join <alias>` *(or `party <alias> join`)* | Any member *(leaders/admins for private)* | Posts a caller-only launcher card with a button opening the Join Party modal (`public` parties for anyone; `private` parties allowed for party leaders and server admins, rejected for non-leaders/non-admins; rejects already-joined members; assigns the party role on join). |
| `@grouchibot party leave <alias>` *(or `party <alias> leave`)* | Party members | Removes caller from `<alias>` (and unassigns the party role) while preserving `leader_ids`; keeps empty parties alive (noting admin-only recovery if an empty `private` party is also leaderless). |
| `@grouchibot party <alias> self` | Party members | Displays caller's current membership details (type, remaining time/expiry, bio, leader status) + a button opening the Edit My Info modal (bio edit + optional `temporary` → `permanent` upgrade). |
| `@grouchibot party <alias> add [@user...]` | Leader or Server Admin | When `@user...` is omitted, posts a caller-only launcher card opening the **Add members** modal (searchable multi-user picker for up to 25 members, `Permanent` / `Temporary`, and optional duration). When `@user...` is provided, immediately adds one or more mentioned current server members as **permanent** members (works for both `public` and `private`) and assigns the party role. Does not auto-promote anyone if the party was empty or leaderless. |
| `@grouchibot party <alias> remove @user` *(alias: `kick`)* | Leader or Server Admin | Removes `@user` from `<alias>` and unassigns the party role without removing leadership (notes admin-only recovery if an empty `private` party is also leaderless). |
| `@grouchibot party move @user <from_alias> <to_alias>` *(alias: `mv`)* | Destination Leader or Server Admin | Atomically moves `@user` from `<from_alias>` to `<to_alias>` as a **permanent** member with an empty bio (even if temporary in `<from_alias>`) while preserving `leader_ids` and updating both party roles; if already in `<to_alias>`, keeps their existing `<to_alias>` membership as-is and removes them from `<from_alias>`; if absent from `<from_alias>`, treats as adding to `<to_alias>`. |
| `@grouchibot party <alias> edit` | Leader or Server Admin | Posts a caller-only launcher card with **Edit Party**, **Delete**, and **Cancel** buttons. **Edit Party** opens the pre-populated Edit Party modal (renaming `Party-<alias>` if `alias` changes); **Delete** opens an ephemeral delete confirmation prompt. |
| `@grouchibot party <alias> promote @user...` | Leader or Server Admin | Promotes one or more mentioned current server members (non-member, permanent, or temporary) to leader (up to 25 leaders total; skips already-leaders; does not add them to `members` or assign the party role). |
| `@grouchibot party <alias> demote @user...` | Leader or Server Admin | Removes party leader status from one or more mentioned users (allows demoting other leaders, non-member leaders, departed leaders, or self; skips non-leaders; notes if party becomes leaderless or requires admin-only recovery if empty and private). |
| `@grouchibot party <alias> delete` | Leader or Server Admin | Prompts for confirmation, then deletes the party record and its Discord role. |

### Slash Commands (`/party ...`)

Slash commands split modal flows into **zero-DB immediate modals** and **deferred ephemeral launchers** so database cold starts never break Discord's 3-second interaction response window. Validation and permission failures always reply **ephemerally**.
- **Immediate zero-DB modals (`SlashDeferPolicy.NONE` / `PUBLIC_IF_USER` without `user`):** `/party create`, `/party join`, and `/party add` (when `user` is omitted) perform zero DB queries before responding. `/party join` and `/party add` validate `<alias>` syntax/blocklist synchronously (`validate_party_alias`), then open their modal immediately in one step (`JoinPartyModal` / `AddPartyMembersModal` target `PartyRef.by_alias`). Access, permissions, and missing-party checks run after `Modal.on_submit` defers.
- **Deferred ephemeral launcher (`/party edit`, `SlashDeferPolicy.EPHEMERAL`):** Editing requires loading existing party metadata to pre-fill the modal and checking leader/admin access, so `/party edit <alias>` defers ephemerally, runs `prepare_party_edit`, and replies with an ephemeral `PartyLauncherView.for_edit` card (**Edit Party** / **Cancel**, without **Delete**). Clicking **Edit Party** opens the pre-populated `EditPartyModal` with **0 extra DB calls** and posts a public non-pinging summary embed on submit.

All `<alias>` parameters support **context-aware Discord autocomplete** (max `25` choices, sorted alphabetically by `alias`, displaying e.g. `alias - Name`, guarded by a **`1.25s` lookup timeout** via `run_autocomplete_lookup` / `AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS` paired with `0.75s` for `interaction_check` for a `2.0s` combined budget, logging a traceback-free `WARNING`, recording `MetricOutcome.DB_ERROR`, and returning `[]` on `TimeoutError`):
- `view`, `join`, `availability`: Matching parties in the server.
- `leave`, `self`: Filtered to parties where the caller is currently an active member.
- `edit`, `channel`, `delete`, `add`, `remove`, `promote`, `demote`, and `move` (`to_party`): Filtered to parties where the caller is in `leader_ids` (including non-member leaders; or all server parties when `is_server_admin`); `move` (`to_party`) also excludes the selected `from_party` alias when set.
- `move` (`from_party`): Filtered to parties where the selected `user` is currently an active member (falling back to all server parties if `user` is not yet selected), excluding the selected `to_party` alias when set.

| Slash Command | Who Can Run | Behavior |
| :--- | :--- | :--- |
| `/party create` | Any member | Immediately opens the **Create Party** modal; on submit, creates & assigns the `Party-<alias>` role (when permitted) and posts the public `PartyInfoView` card in the channel. |
| `/party list` | Any member | Displays the public paginated list of all server parties sorted alphabetically by alias. |
| `/party view <alias>` | Any member | Displays the public `PartyInfoView` card with leaders list and quick-action buttons. |
| `/party availability <alias> [when]` | Any member *(timezone required)* | Displays a public paginated list of active `<alias>` members available at `<when>` (defaulting to `now`), ordered by character level descending. |
| `/party join <alias>` | Any member *(leaders/admins for private)* | Validates `<alias>` syntax synchronously, immediately opens the **Join Party** modal (`0` DB calls; `public`/leader/admin access and existing membership are checked on submit), assigns the party role, and posts a public non-pinging join confirmation on submit. |
| `/party leave <alias>` | Party members | Removes caller from `<alias>`, unassigns the party role (preserving `leader_ids`), and posts a public non-pinging confirmation (noting empty private leaderless recovery if applicable). |
| `/party self <alias>` | Party members | Sends an **ephemeral** card showing caller's membership details for `<alias>` with the **Edit My Info** button. |
| `/party add <alias> [user]` | Leader or Server Admin | When `user` is omitted, validates `<alias>` syntax synchronously and immediately opens the **Add members** modal (`0` DB calls; leader/admin permission and capacity are checked on submit, allowing up to 25 server members to be selected as `Permanent` or `Temporary` with an optional duration) and posts a public non-pinging confirmation on submit. When `user` is provided, immediately adds `user` (`discord.Member`) as a permanent member, assigns the party role, and posts a public non-pinging confirmation. |
| `/party remove <alias> <user>` | Leader or Server Admin | Removes `user` (`discord.User`, works even if they left the server) from `<alias>`, unassigns the party role if present (preserving `leader_ids`), and posts a public non-pinging confirmation. |
| `/party move <user> <from_party> <to_party>` | Destination Leader or Server Admin | Moves `user` (`discord.Member`) from `from_party` to `to_party` as a permanent member (or adds to `to_party` if absent from `from_party`; keeps existing `to_party` membership as-is if already a member), preserves `leader_ids`, updates party roles, and posts a public non-pinging confirmation. |
| `/party edit <alias>` | Leader or Server Admin | Defers ephemerally, validates leader/admin access and loads party metadata, and presents an ephemeral **Edit Party** launcher card whose button opens the pre-populated **Edit Party** modal (`0` extra DB calls), renaming `Party-<alias>` if `alias` changed and posting a public non-pinging update summary on submit. |
| `/party channel <alias>` | Leader or Server Admin | Defers ephemerally, validates leader/admin access, and opens an ephemeral `PartyChannelEditView` to attach or clear a text channel, public thread, or private thread (1:1 per server, slash-only). |
| `/party promote <alias> <user>` | Leader or Server Admin | Promotes a server member (`discord.Member`) to leader and posts a public non-pinging confirmation (mention `promote @u1 @u2` also supports multiple mentions). |
| `/party demote <alias> <user>` | Leader or Server Admin | Removes party leader status from `user` (`discord.User`, works for non-member or departed leaders) and posts a public non-pinging confirmation, noting if the party becomes leaderless or requires admin-only recovery if empty and private (mention `demote @u1 @u2` also supports multiple mentions). |
| `/party delete <alias>` | Leader or Server Admin | Prompts for **ephemeral** confirmation, then deletes `<alias>` and its Discord role and posts a public confirmation. |

### Strict `@user` Mention Rules (Mention Commands)

Consistent with `services/fame/parser.py`:
- **Mentions only:** Only explicit user mentions (`<@id>` / `<@!id>`) are accepted; plain usernames and raw IDs are rejected.
- **No roles or mass pings:** Role mentions (`<@&id>`), `@everyone`, and `@here` are explicitly rejected.
- **No bots or system accounts:** `is_bot_or_system_user` targets are rejected (in both mention and slash commands).

---

## 4. Interactive UI Design (`discord.py` 2.7.1)

### Modals (`discord.ui.Modal` + `discord.ui.Label`)

Discord prohibits `TextInput` on message views, and mention commands have no `Interaction` token to open modals directly. Using **`discord.py` 2.7.1**'s `Label` modal layout (max 5 items per modal, instantiating a fresh `Modal` per button click since `discord.py` stops a `Modal` instance on submit, and verifying guild + active timeout in `Modal.interaction_check` / `on_submit`):

1. **Create / Edit Party Modal (5 items, Discord's per-modal max):**
   - **Name** (`TextInput`, required, `max_length=50`, placeholder `e.g. Kerning City Party Quest`, pre-filled on `edit`)
   - **Alias** (`TextInput`, required, `max_length=8`, placeholder `e.g. kpq`, pre-filled on `edit`; normalized to lowercase in code)
   - **Category** (`Select`, required: `training`, `boss`, `quest`, `movie`, `series`, `other`, current value `default=True` on `edit`)
   - **Access** (`RadioGroup`, required: `Public`: *"Anyone in the server can join."* [`default=True` on `create`] / `Private`: *"Only party leaders or admins can invite members to this party."*, current value `default=True` on `edit`)
   - **Description** (`TextInput`, optional, `max_length=50`, placeholder `Optional short note (max 50 characters)`, pre-filled on `edit`)
2. **Join Party Modal (3 items):**
   - **Membership Type** (`RadioGroup`, required: `Permanent` [`default=True`] / `Temporary (30m default)`)
   - **Temporary Duration** (`TextInput`, optional, placeholder `e.g. 30m, 1h 30m, 2d (ignored if Permanent)`)
   - **Bio** (`TextInput`, optional, `max_length=50`, placeholder `e.g. Cleric Lv 70 / Top-platform`)
3. **Edit My Info (`self`) Modal (1–2 items, upgrade-only):**
   - **For `permanent` members (1 item):**
     - **Bio** (`TextInput`, optional, `max_length=50`, placeholder `e.g. Cleric Lv 70 / Top-platform`, pre-filled; label description notes that switching to temporary requires leaving and rejoining).
   - **For `temporary` members (2 items):**
     - **Upgrade to permanent membership** (`Checkbox`, `default=False`).
     - **Bio** (`TextInput`, optional, `max_length=50`, placeholder `e.g. Cleric Lv 70 / Top-platform`, pre-filled).
4. **Add members Modal (3 items):**
   - **Members** (`UserSelect`, required, `min_values=1`, `max_values=25`, searchable multi-user picker)
   - **Membership Type** (`RadioGroup`, required: `Permanent` [`default=True`] / `Temporary (30m default)`)
   - **Temporary Duration** (`TextInput`, optional, placeholder `e.g. 30m, 1h 30m, 2d (ignored if Permanent)`)

### Launcher Cards (Mention Commands & `/party edit`)

For `@grouchibot party create`, `@grouchibot party <alias> edit`, `@grouchibot party join <alias>`, `@grouchibot party <alias> add` (without `@user...`), and `/party edit <alias>`:
- Bot replies with a caller-only `PartyLauncherView` (`LayoutView`, `timeout=300`; public channel reply for mention commands, or **ephemeral** with `show_delete_button=False` for `/party edit`):
  - `create`, `join`, `add`, and slash `edit`: `[Create Party]` / `[Join Party]` / `[Add members]` / `[Edit Party]` + `[Cancel]`
  - mention `edit`: `[Edit Party]` + `[Delete]` (danger/red) + `[Cancel]`
- Clicking the primary button authorizes the caller from preloaded restriction caches (`authorize_caller_interaction`) and instantiates/opens the corresponding `Modal` directly from `view.party` / `view.party_id` (**0 DB calls**).
- On mention `edit`, clicking **Delete** defers ephemerally (`EPHEMERAL_THINKING`), validates leader/admin access (`prepare_party_delete`), sends an ephemeral `PartyDeleteConfirmView` (`Confirm Delete` / `Cancel`), deletes the party on confirmation, and updates/disables the launcher card in-place (*"Party Deleted"*).
- Submitting the modal updates the launcher card in-place on success (for `create`, transforming directly into the live `PartyInfoView` card; for `edit`, `join`, and `add`, rendering the confirmation summary, with `/party edit` also posting a public summary embed via `on_edit_submitted`), transitions the launcher to `"Party Unavailable"` if the party was deleted concurrently (`on_party_deleted`), or sends an ephemeral error notice on validation failure so the user can fix and retry via the same button.

### Party View Card (`@grouchibot party <alias>` / `/party view <alias>`)

Displays a dual-mode `LayoutView` card keyed by `party.id` (so alias renames during the card's lifetime stay consistent) with `accent_color` from `ServerConfig.embed_color` and a 5-minute timeout:

1. **Party Info Mode *(default)*:**
   - **Header & metadata:** ``## [alias] Name `Category` `` title (with markdown-escaped `alias` and `name`, plus inline category pill), `-# [<@&role_id> • ]X member(s)` subtext line showing a non-pinging `<@&role_id>` pill on the left when the party's role exists (omitted for roleless or deleted-role parties; `*(Invite-only)*` appended only when `access == "private"`), and description (if set).
   - **Channel section (`### Channel`, optional):** When `channel_id` is set, displays `<#channel_id>` directly below the top separator and above `### Leaders` (omitted when unset).
   - **Leaders section (`### Leaders`):** Lists up to **25** party leaders in stored promotion order using clickable masked profile links (`[Name](https://discord.com/users/{id})`, truncated to `16` chars, **no bios** and no non-member tag). When the party has no leaders, displays `This party currently has no leaders.`.
   - **Action buttons (single `ActionRow`):**
     - **Join** *(shared)*: Verifies guild & user restriction from preloaded caches (`authorize_guild_user_interaction`) and immediately opens **Join Party Modal** (`0` DB calls); party access (`public` vs leader/admin for `private`), duplicate membership, and deleted-party checks run on submit, refreshing the card in-place on success (or disabling it on `PARTY_NOT_FOUND`).
     - **View members** *(caller-only)*: Loads the 15-member paginated roster (member leaders first, sorted oldest-first by join date; non-member leaders are omitted) and switches the card in-place to **Members Mode**.
     - **My info** *(shared)*: Defers ephemerally (`EPHEMERAL_THINKING`), verifies clicker is a member via `get_party_self_info`, and renders an ephemeral `PartySelfView` card (`0`-DB **Edit My Info** button, preserving role-warning notices and silently refreshing the parent `PartyInfoView` in-place via `handle_child_self_updated` when saved).
     - **Leave** *(shared)*: Validates clicker is a member; removes them (preserving leadership) and refreshes the card live (sending an ephemeral notice if an empty `private` party is also leaderless).
   - *(If the party was deleted externally, any button click replies ephemerally with `"This party no longer exists"` and updates/disables the card in-place.)*

2. **Members Mode *(when caller clicks `View members`)*:**
   - **DB-sliced paginated roster (15 per page):** Uses `get_party_members` (`LIMIT`/`OFFSET` over **leaders first, then regular members**, sorted by `joined_at` ascending within each group) so each page click fetches at most **15** member rows from PostgreSQL and resolves Discord display names **only for the active page**. Each row uses a clickable masked profile link (`[Name](https://discord.com/users/{id})`), `(Leader)` badge if applicable, and `bio` if set (omitting permanent/temporary membership type, staying strictly under Discord's 4000-char `LayoutView` total text budget).
   - **Caller-only navigation controls (single `ActionRow`):**
     - When `total_pages > 1`: `[◀ Previous]` | `[Party info]` | `[Next ▶]` (`page` clamps automatically if roster size shrinks).
     - When `total_pages <= 1`: `[Party info]` only.
     - Clicking **Party info** reloads the party summary and switches the card in-place back to **Party Info Mode**.

### Party List View (`@grouchibot party list` / `/party list`)

- **Alphabetical (`alias` ascending), 25 parties per page, on-demand DB fetch:** Uses `get_parties` (`COUNT(*)` + `ORDER BY alias ASC` + `LIMIT`/`OFFSET` backed by `uq_parties_server_id_alias`) so each page click loads at most 25 party entries from PostgreSQL. Under the `## Party List` heading, a caller-only multi-select dropdown sits above the list (`Member` for active memberships and `Leading` for leadership at the top, combined via union when both are selected, followed by all 6 party categories), and each row compactly renders `` • [alias] **Name** [*(Invite-only)*] `Category` `` (markdown-escaped `alias` and `name`, showing `*(Invite-only)*` only when `access == "private"` and omitting per-party member counts), keeping full `description` on the individual party card so 25 rows always fit comfortably within the 4000-char `LayoutView` limit.
- **Caller-only filter, create & pagination controls:** The filter dropdown (`authorize_caller_interaction`, 5-minute timeout) resets to page `0` when updated and preserves active filters across page changes. A caller-only **Create** button sits in the bottom `ActionRow` (centered as `[◀ Previous]` | `[Create]` | `[Next ▶]` when total matching parties exceed `25`, or `[Create]` alone on a single page); clicking **Create** opens the **Create Party** modal immediately and transforms the list card in-place into the new party's `PartyInfoView` on submit. `◀ Previous` / `Next ▶` pagination buttons clamp `page` if matching party count shrinks and trigger an on-demand DB fetch for the target page.

### `@grouchibot party <alias> self` / `/party self <alias>` Card

- Verifies caller is an active member of `<alias>` (after lazy pruning).
- Posts a `LayoutView` card (caller-only channel reply for mention; **ephemeral** for slash `/party self` and `PartyInfoView` **My info**) with the `## [alias] Name` title and a user passport `Section` containing the caller's masked Discord profile link, small avatar `Thumbnail`, membership type, expiration timestamp (if temporary), join date, leader status (`**Leader**` vs `Member`), and bio, plus an **Edit My Info** button that opens the upgrade-only **Edit My Info Modal** directly from `view.self_info` (`0` DB calls), forwards any `role_warnings` ephemerally, handles `NOT_MEMBER` (`on_not_member`) and `PARTY_NOT_FOUND` (`on_party_deleted`) safely on submit, and invokes `on_updated` to refresh any parent `PartyInfoView`.

### Party Availability View (`@grouchibot party <alias> availability [when]` / `/party availability <alias> [when]`)

- **Caller timezone & `<when>` parsing:** Requires the caller to have a timezone configured via `/settings timezone`. `<when>` defaults to `now` when omitted and accepts relative offsets (`in 2hrs`, `in 30m`), bare times (`6pm`, today or tomorrow if already passed), upcoming weekdays with a time (`fri 6pm`, `next fri 6pm`), relative/calendar dates with a time (`tomorrow 6pm`, `dec 12 3pm`, `2026-12-18 18:30`), or `<time> <date>`; date-only inputs without a time (e.g. `tomorrow`, `dec 12`, `friday`) are rejected.
- **Party member scoping & sorting:** Excludes non-member leaders, members whose availability is paused, and temporary members whose `expires_at <= target_utc` (after lazy expiration pruning and role reconciliation). Matches available members against their personal availability projections (up to a 7-day lookahead), enriches them with resolved server display names and first registered character ClassicRank data, and sorts by character level descending (ties broken by continuous remaining duration, display name, and user ID).
- **Card layout & pagination:** Renders the `## [alias] Name` title with localized `<t:epoch:F>` (`<t:epoch:R>` for future queries) subtitle, two-line entries (`**1.** [Display Name](https://discord.com/users/{id}) [(Job Lv. X)]` + `-# for <duration>`), and caller-only `◀ Previous` / `Next ▶` buttons (10 entries per page, automatically stopped when only 1 page exists).

---

## 5. Temporary Membership, Expiration & Leader Lifecycle

### Duration Parsing
- Shared `pytimeparse2` parsing in `utils/duration.py` parameterized by `min_seconds` / `max_seconds`.
- Temporary party bounds: **minimum 1 minute (`60s`)**, **maximum 5 years (`5 * 365 * 24 * 60 * 60`s)**, **default `30 minutes`** when temporary is chosen with no duration provided.

### Silent Auto-Leave & Pruning
1. **Lazy pruning on every read/write:** Any command or UI interaction accessing a party first removes any members where `expires_at <= now`, persists the updated roster (leaving `leader_ids` untouched), and best-effort unassigns the party role from those expired members.
2. **Event-driven background expiration scheduler:** `PartyExpirationScheduler` (`services/party/scheduler.py`) in `cogs/party.py` queries `get_next_party_member_expiration()` (`MIN(expires_at)` backed by the partial index `ix_party_members_expires_at`) once after startup, sleeps on an in-memory `asyncio.Event` until that timestamp (or indefinitely with zero DB queries when no temporary members exist), wakes early if `join_server_party` or `add_members_to_party` creates a temporary member with an earlier `expires_at`, invalidates and refreshes the cached deadline when `update_party_self_info`, `leave_server_party`, `remove_member_from_party`, `move_member_between_parties`, or `delete_server_party` clears or removes a temporary member matching or earlier than the currently scheduled expiration, prunes expired temporary members (`expires_at <= now`, leaving `leader_ids` untouched), unassigns their party roles, and refreshes the next `MIN(expires_at)` in the same DB wake (with exponential backoff on DB errors). Only started in `cog_load` when `self.bot.connect_db` is `True` (so `sync.py`'s `GrouchiBot(connect_db=False)` does not run DB ticks) and waits for `self.bot.wait_until_ready()` before querying. No channel/DM notifications are sent on expiration.

### Leader Lifecycle & Empty/Leaderless Recovery
- Creating a party makes the creator a permanent member and initial leader (`leader_ids = [creator_id]`).
- Any current non-bot server member (non-member, permanent member, or temporary member) can be promoted to leader; non-member leaders do not receive the party's Discord role.
- Leaving (`leave`), removing/kicking (`remove`/`kick`), moving out (`move`/`mv`), or temporary membership expiration never removes leadership; only `demote` removes users from `leader_ids`.
- A party with `0` leaders (`leader_ids = []`) remains active whether it has members or `0` members; joining or adding members to an empty or leaderless party does **not** promote anyone automatically.
- Server admins (`is_server_admin`) retain full privileges on all parties (including empty/leaderless/private parties) and can promote any server member to leader, add/remove members, edit metadata, or delete the party.

### Edge Cases, Concurrency & Security Safeguards
- **Departed server members:** `GrouchiBot` enables `intents.members = True` alongside `discord.Intents.default()`, while standard parties do not automatically remove members when someone leaves Discord. `remove`/`kick` and `demote` still match against `party.members`/`party.leader_ids` without requiring the target to still be in `guild.members` (and `/party remove` & `/party demote` accept `discord.User`) so leaders/admins can always remove or demote departed users (and if a leader leaves and rejoins the server, they retain `leader_ids` unless demoted). Conversely, mention `add @user...`, `promote @user...`, and `move @user ...` (plus `/party move`) resolve targets against the guild (`get_member` / `fetch_member`) so non-server users cannot be added, promoted, or moved.
- **Partial multi-target `add` / `promote` / `demote`:** Deduplicate mentions; if some targets are already in the desired state (already a member on `add`, already a leader on `promote`, or not a leader on `demote`), skip them cleanly (or notify if all are skipped). `remove @self` behaves like removing self; timed-out users (`@grouchibot timeout`) can still be `add`ed by a leader/admin, though they remain blocked from using commands/buttons until their timeout expires.
- **Message-edit idempotency (`on_message_edit`):** `GrouchiBot.on_message_edit` re-runs mention commands edited within 15 minutes (`COMMAND_EDIT_MAX_AGE`). `GrouchiBot.invoke` serializes and deduplicates mention commands via a shared 20-minute TTL `IdempotencyGuard` (`utils/idempotency.py`) keyed by `(server_id, message_id)` once a handler marks execution succeeded (`mark_mention_command_succeeded`), so `@grouchibot party` mention commands never double-execute on subsequent edits while failed validations or failed sends remain editable within 15 minutes.
- **Concurrency:** Serialize per-party mutations (`KeyedAsyncLock` + PostgreSQL row locks / serializable transactions) so simultaneous button clicks, commands, and the background expiration sweep cannot overwrite `party_members` or `party_leaders`. Discord role mutations run under separate per-party metadata (`role-meta`) and per-member (`role-member`) locks on `KeyedAsyncLock` with an authoritative DB snapshot re-read (`get_party_role_snapshot`) so role renames and role assignments/unassignments converge to current database state without holding DB transactions across network I/O.
- **SQL & mention safety:** Database queries receive Pydantic-validated inputs (`data/party/validators.py`) via parameterized SQLAlchemy statements, never raw interpolated SQL. User-supplied text (`name`, `alias`, `description`, `bio`) is sanitized against Discord markdown/mention injection, and `LayoutView` renders (`PartyInfoView`) send/edit with `allowed_mentions=discord.AllowedMentions.none()` so `<@&role_id>` never pings.

---

## 6. Discord Role Management

Each newly created party provisions a companion Discord role so members can mention `@Party-<alias>` directly instead of relying on a dedicated bot announcement command:

- **Role naming & defaults:** `Party-<alias>` with `mentionable=True`, default/no color (`discord.Colour.default()`), `hoist=False`, and `permissions=discord.Permissions.none()`.
- **Divider role positioning (`ServerConfig.party_divider_role_id`):** Server admins can configure an optional **Party Divider Role** via `@grouchibot config edit` (selecting `@everyone` or any role at or above the bot's highest role is rejected). Newly created party roles are positioned directly below the configured divider role when valid; if the divider role was later deleted or moved above the bot's highest role, the party role is still created at the default position with a non-blocking warning.
- **Role lifecycle:** (Roles are strictly attached to `members`, not `leader_ids`; promoting a non-member leader does not assign the role, and a leader who leaves/expires/is removed loses the role.)
  - **Create:** Creates `Party-<alias>`, persists `role_id` on the party record (rolling back the role if persistence fails or the party was concurrently deleted), and assigns the role to the creator.
  - **Join / Add:** Assigns the party role to joining or added members.
  - **Leave / Remove (`kick`) / Temp-member expiration:** Unassigns the party role on `leave`, `remove`, lazy expiration pruning, and the event-driven background expiration sweep.
  - **Move:** Unassigns `from_party`'s role when removed from `from_party` and assigns `to_party`'s role when added to `to_party`.
  - **Edit `alias`:** Renames the existing role to `Party-<new_alias>`.
  - **Delete:** Deletes the party role from Discord (automatically unassigning all remaining members).
- **Graceful fallback & permissions:** If the bot is missing **Manage Roles** (or encounters a role-hierarchy / Discord API failure), party creation still succeeds without a role (`role_id = None`) alongside a user-facing warning, and role sync/rename/delete/lazy-prune failures surface non-blocking warnings across party mutations and `PartyInfoView`/members views (while pre-modal lookups and the silent background expiration sweep log warnings) rather than aborting database mutations.
- **New-parties-only policy:** Roles are created only for **new** parties (existing DB parties are not backfilled). Changing **Party Divider Role** in server config only applies to **newly created** party roles.

---

<!-- public-docs: ignore-start -->
## 7. Codebase Layout

Following `docs/Architecture.md`:

| Layer | Files | Responsibility |
| :--- | :--- | :--- |
| **`utils/`** | `utils/duration.py` | Shared `pytimeparse2` natural-language duration parser & bounds validation for both `timeout` and `party`. |
| **`data/`** | `data/party/` (`constants.py`, `models.py`, `types.py`, `validators.py`, `queries.py`, `query_handlers.py`, `mutations.py`, `mutation_handlers.py`, `executors.py`) | `Party`, `PartyLeader`, & `PartyMember` SQLAlchemy ORM models, partial/unique indexes, transactional CRUD (including multi-party move in `mutation_handlers.py` and expired-member pruning), next-expiration query, and paginated summary/list/member-page queries. |
| **`services/`** | `services/context.py`, `services/party/` (`types.py`, `errors.py`, `parser.py`, `validation.py`, `roles.py`, `role_sync.py`, `common.py`, `mutations.py`, `members.py`, `move.py`, `queries.py`, `availability.py`, `scheduler.py`) | Shared `GuildContext` execution context, `PartyActionContext`/`PartyRef`/input/result DTOs, name/alias/blocklist/bio/description/mention validation, leader/admin/member authorization, two-party sorted locking, Discord role provisioning/positioning/sync/cleanup, per-page display-name resolution, lazy pruning, event-driven expiration scheduling, party availability lookup, and party business logic. |
| **`views/`** | `views/common.py`, `views/party/` (`formatting.py`, `modals.py`, `launcher_view.py`, `info_view.py`, `channel_view.py`, `availability_view.py`, `self_view.py`, `list_view.py`, `delete_view.py`) | Shared non-caller-restricted guild+restriction interaction helper (`views/common.py`), launcher `LayoutView`s (including `Delete` in edit mode and `Add members` in add mode), `Create/Edit`, `Join`, `Add members`, and upgrade-only `Self` `Modal`s, dual-mode `PartyInfoView` (Leaders Info ↔ 15-member paginated Roster with non-pinging role pill and masked profile links), ephemeral `PartyChannelEditView`, paginated `PartyAvailabilityView`, `PartySelfView`, alphabetical `PartyListView`, delete confirmation. |
| **`command_docs/`** | `command_docs/party.py`, `command_docs/help.py` | `PARTY_COMMAND_DOCS` usage tree and top-level help integration. |
| **`handlers/`** | `handlers/party/` (`mention.py`, `slash.py`, `common.py`) | Context/guild checks, `<alias>` vs. static subcommand routing, slash autocomplete, modal public embed delivery. |
| **`cogs/`** | `cogs/party.py` | `@commands.group(name="party")` + `@app_commands` `/party` commands + `PartyExpirationScheduler` silent event-driven expiration sweep. |
| **`tests/`** | `tests/data/`, `tests/services/party/`, `tests/views/party/`, `tests/handlers/party/`, `tests/cogs/test_party.py` | Full unit/async test coverage across persistence, services, views, handlers, and cogs. |
<!-- public-docs: ignore-end -->

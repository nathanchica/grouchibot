# Guild Applications: Requirements

This document defines the user and product requirements, workflows, rules, and edge cases for the **Guild Applications** feature in **grouchibot**. It focuses strictly on behavior and user experience (see [GuildApplicationsTechDesign.md](GuildApplicationsTechDesign.md) for loose technical direction).

---

## 1. Overview & Goals

When new users join a Discord server as guests with limited channel access, they can apply to join one or more configured **Windia** MapleStory guilds from a server-wide **Landing Channel** and gain access to the server upon acceptance.

Each guild application workflow includes:
- A per-guild launcher card in the server's **Landing Channel** displaying the guild's name, optional custom description, and an **Apply** button.
- A private application thread per `(guild, applicant)` featuring an interactive button/modal launcher for optional prerequisites (timezone, ClassicRank character + optional minimum level, and preferred name) followed by structured freeform responses to up to 50 guild-configured questions.
- A dedicated per-guild **Open Applications Channel** (with an **Admin Dashboard** pinned at the top), an optional waitlist workflow powered by a per-guild **Waitlist Channel** (up to **100** waitlisted users with a sorted **Waitlist Index Board** and position reordering) paired with a server-wide readonly **Waitlist Status Channel** and **Waitlist Role**, and an optional shareable **Archive Channel** for permanent application records and internal admin notes.
- Admin-only `/application accept` and `/application waitlist` bypass commands for accepting or manually waitlisting members (including migrating existing waitlists) without requiring them to complete prerequisites or application questions.

Guild Applications is a per-server administrative feature under `@grouchibot config`, alongside **Daily Level-Up** (`@grouchibot config dailylevelup`) and **Guild Roster Watch** (`@grouchibot config guildrosterwatch`). Guilds are verified against **ClassicRank** so a future unified guild registry can manage roster watch, applications, and roster management per registered guild.

---

## 2. Feature Availability, Permissions & ClassicRank Attribution

- **ClassicRank guild lookup access required:** Verifying Windia guilds requires ClassicRank read access configured on the bot host (same availability gate as **Guild Roster Watch**).
  - When unconfigured on the bot host, the **entire** Guild Applications feature is disabled:
    - All `@grouchibot config applications` (`apps`) commands, `/application accept`, `/application waitlist`, and all Guild Applications buttons/modals (launcher **Apply**, Waitlist Status Channel controls, in-thread applicant controls, Open Dashboard, Waitlist Index, and admin application cards) reply with `'This feature is currently disabled.'` (after standard guild-only and authorization checks where applicable).
    - Guild Applications scheduled cleanup/keepalive tasks do not run while unconfigured (once re-enabled, startup/daily reconciliation catches up automatically).
    - `@grouchibot config show` displays `Currently disabled.` on the compact Guild Applications status line.
- **ClassicRank attribution requirement:** Per ClassicRank API terms, every card displaying ClassicRank guild or character data (admin guild registration confirmation cards, applicant character verification cards, and admin application cards when verified ClassicRank character data is shown) must display a visible clickable link to `https://classicrank.com`. Public **Landing Channel launcher cards** and unverified manual waitlist character names do not display ClassicRank API data (no emblem photo, no ClassicRank banner `display_name`, and no attribution link).
- **Expected Server Channel & Role Setup:**
  - **Landing Channel (and any per-guild Threads Parent Channel):**
    - **Guests (and Waitlisted Users):** Need **View Channel** and **Send Messages in Threads**, with **Send Messages**, **Create Public Threads**, and **Create Private Threads** denied on the channel itself. Because the server **Waitlist Role** is an add-on role, waitlisted users keep their existing access to the Landing / Threads Parent Channel for on-demand admin `Chat` threads and post-waitlist decision threads.
    - **Server Admins:** Configured Admin Roles need **Manage Threads** (or **Administrator**) on the Landing Channel / Threads Parent Channel so clicking a card's no-join **`Chat`** link opens private application threads directly without joining.
    - **Bot:** Needs **View Channel**, **Read Message History** (for scanning applicant thread messages on `Submit Application`, `Review & Save Edits`, and draft/waitlist-thread inactivity checks on both the Landing Channel and any dedicated Threads Parent Channel, plus empty-channel binding checks on dedicated Threads Parent Channels), **Send Messages**, **Embed Links**, **Attach Files** (for long confirmation previews), **Create Private Threads**, **Manage Threads**, and **Send Messages in Threads**.
  - **Waitlist Status Channel:** Readonly server-wide channel visible to the server **Waitlist Role** (**View Channel** allowed; **Send Messages**, **Create Public Threads**, **Create Private Threads**, and **Send Messages in Threads** denied). Bot needs **View Channel**, **Send Messages**, and **Embed Links** (these bot permissions are required at bind time; missing readonly or Waitlist Role channel overwrites are surfaced as non-blocking warnings in `show` and `edit` so admins can bind the channel before finishing overwrites).
  - **Open Applications & Waitlist Channels:** Admin-visible channels where the bot can **View Channel**, **Read Message History** (to verify the channel is empty at binding time), **Send Messages**, **Embed Links**, **Attach Files**, and **Pin Messages** / **Manage Messages** (to pin and unpin dashboards and Waitlist Index Boards).
  - **Archive & Welcome Channels:** Channels where the bot can **View Channel**, **Send Messages**, **Embed Links**, and **Attach Files** (Archive).
  - **Role & Nickname Management:** The bot needs **Manage Roles** (with its highest role strictly above the server **Waitlist Role** and every configured accept/reject role) and **Manage Nicknames** when `Require Preferred Name` is enabled or when accepting manually waitlisted users with a preferred name (with its highest role strictly above applicants; Discord also prevents bots from renaming the server owner). Missing permissions are surfaced as warnings in `@grouchibot config applications show` and `edit`.

---

## 3. Scope, Access Control & Commands

### Scope & Permissions
- **Server channels only:** All `@grouchibot config applications` commands and `/application` slash commands must be run inside a Discord server channel (not Direct Messages).
- **Server admins only:** Configuration commands, admin application card controls (`Accept`, `Waitlist`, `Reject`, `Set Position`, on-demand `Chat`), Open Dashboard controls (`Pause` / `Resume`, `Edit Description`), `/application accept`, and `/application waitlist` use the server's existing **Admin Roles** rules from `@grouchibot config`:
  - When custom **Admin Roles** are configured, the caller must hold at least one of those roles.
  - Otherwise, the caller must hold Discord's **Moderate Members** or **Administrator** permission.
- **Blocked Roles exception for applicants:** Servers commonly include their `@Unverified` / `@Guest` role in **Blocked Roles** to block unverified users from using other bot commands.
  - **Applicant-facing Guild Applications interactions bypass Blocked Roles:** Users holding a Blocked Role can click **Apply**, complete the entire private-thread application workflow (timezone, character, preferred name, answers, editing, waitlist opt-in, position checks, cancellation), and use the **Waitlist Status Channel** controls (`Check Waitlist Status`, `Leave Waitlist`), while still remaining blocked from all other bot slash commands, mention commands, and fame reactions.
  - **Active server timeouts (`/timeout` admin moderation command):** Users currently under an admin `/timeout` are still blocked from starting or interacting with applications or waitlist status controls as applicants. Button clicks return the standard timeout notice.
  - **`/application accept` and `/application waitlist` targets:** Admins may target members who currently hold a **Blocked Role** or an active **`/timeout`** (since those restrictions exist to prevent users from invoking bot commands, not to stop admins from accepting or waitlisting them).
- **Isolation from other config features:**
  - `@grouchibot config reset` does **not** clear Guild Applications settings.
  - `@grouchibot config applications reset` clears **only** Guild Applications configuration (leaving core server settings, Daily Level-Up, and Guild Roster Watch untouched).

### Configuration Mention Commands
All mention commands are case-insensitive:

| Command | Aliases | Behavior |
| :--- | :--- | :--- |
| `@grouchibot config applications` | `apps` | Shows the Guild Applications subcommand usage embed (or `'This feature is currently disabled.'` when ClassicRank read access is unconfigured). |
| `@grouchibot config applications show` | `view` | Displays a summary of the server's Landing Channel, Waitlist Status Channel, Waitlist Role, configured guilds (`N/10`) with activation/pause status, configured channels, and any missing permission or deleted/above-bot role warnings. |
| `@grouchibot config applications edit` | `ui` | Opens the interactive Guild Applications editor (to manage the Landing Channel, Waitlist Status Channel, Waitlist Role, register/edit/remove guilds, sync launcher/status/dashboard cards, or reset settings). |
| `@grouchibot config applications reset` | *(none)* | Prompts for confirmation (`Confirm Reset` / `Cancel`, showing counts of active/waitlisted applications affected), then clears Guild Applications settings and marks active applications as `Guild Removed`. |

### Integration with `@grouchibot config show`
- `@grouchibot config show` includes a compact one-line **Guild Applications** status summary alongside Daily Level-Up and Guild Roster Watch, showing active/paused/total configured guilds and the Landing Channel.

### Slash Commands
Slash commands stay minimal for v1:

| Command | Who | Behavior |
| :--- | :--- | :--- |
| `/application accept <user> <guild> [note]` | Server admins | Accepts `user` into `guild` immediately, bypassing prerequisites and application questions (see [Section 10](#10-bypass-and-migration-commands-application-accept--application-waitlist)). `guild` provides admin-only autocomplete of the server's configured guilds. |
| `/application waitlist <user> <guild> [character_name] [preferred_name] [note]` | Server admins | Appends `user` directly to `guild`'s confirmed waitlist (assigning the server **Waitlist Role** and bypassing prerequisites, questions, and opt-in), transitioning any existing `Open` or `Draft` application or creating a migrated waitlist entry (see [Section 10](#10-bypass-and-migration-commands-application-accept--application-waitlist)). `guild` provides admin-only autocomplete of the server's configured guilds. |

---

## 4. Configuration Settings & Activation Rules

### Channel Binding Rules (v1)
- **Non-reassignable stateful channels once bound (including if deleted):** In v1, once a stateful channel is bound to a configuration slot (Landing Channel, Waitlist Status Channel, Open Applications Channel, Waitlist Channel, Archive Channel, or Threads Parent Channel), it **cannot be reassigned or cleared in place**, even if that Discord channel is later deleted (`404`).
  - To change one of these per-guild channels in v1, admins remove that guild and re-register it; to change the server's Landing Channel or Waitlist Status Channel, admins run `@grouchibot config applications reset` and reconfigure. Unset optional channels can still be bound once at any time. In-place reassignment for stateful channels is noted as a future enhancement.
  - **Exceptions (`Welcome Channel` and `Waitlist Role`):** Because **Welcome Channel** is write-only with no persistent cards or threads attached to it, admins **can reassign or clear** it in place at any time. Similarly, the server-level **Waitlist Role** can be reassigned or cleared in place at any time (clearing it disables new waitlisting until a role is set again).
- **Empty-channel requirement at binding time:**
  - Newly bound **Open Applications Channel**, **Waitlist Channel**, and dedicated **Threads Parent Channel** must be **completely empty** (contain zero messages) when selected so boards and cards start in a clean channel.
  - **Landing Channel**, **Waitlist Status Channel**, **Archive Channel**, and **Welcome Channel** are excluded from the empty-channel requirement.
- **Cross-slot collision protection:**
  - Guest/applicant-facing slots (**Landing Channel**, **Waitlist Status Channel**, **Threads Parent Channel**) can never overlap admin-only slots (**Open Applications Channel**, **Waitlist Channel**, **Archive Channel**), preventing accidental exposure of admin cards or internal notes to guests.
  - **Waitlist Status Channel** cannot overlap **Landing Channel** or any guild's **Threads Parent Channel**.
  - A dedicated **Threads Parent Channel** must be unique per guild and cannot be the server's **Landing Channel** or **Waitlist Status Channel** (leaving Threads Parent Channel unset already defaults to the Landing Channel).
  - **Open Applications Channel**, **Waitlist Channel**, and **Archive Channel** can never overlap one another (within the same guild or across guilds).

### Server-Level Settings

| Setting | Rules & Limits |
| :--- | :--- |
| **Landing Channel** | Single Discord text channel belonging to the server (non-reassignable once bound in v1; empty-channel rule does not apply). Hosts one launcher card per active/paused guild. |
| **Waitlist Status Channel** | Optional single readonly Discord text channel belonging to the server (non-reassignable once bound in v1; empty-channel rule does not apply). Hosts one persistent **Waitlist Status Card** where waitlisted members can check their live status/position and optionally leave the waitlist. Required (alongside **Waitlist Role** and a guild's **Waitlist Channel**) to enable waitlisting for a guild. |
| **Waitlist Role** | Optional single server role granted to confirmed `Waitlisted` applicants (add-on role allowing them to view the **Waitlist Status Channel** without stripping their existing roles) and automatically removed when they are no longer waitlisted in any guild sharing that role. Rejects `@everyone`, managed/bot/booster roles, roles at or above the bot's highest role, and roles already configured in any guild's Accept/Reject role lists (Blocked Roles allowed). Reassignable and clearable in place (showing a warning if confirmed `Waitlisted` users exist; each confirmed waitlisted application remembers the exact role ID it was granted so later exits still remove that role cleanly). Required (alongside **Waitlist Status Channel** and a guild's **Waitlist Channel**) to enable waitlisting for a guild. |
| **Registered Application Guilds** | Up to **10** verified **Windia** MapleStory guilds per Discord server (case-insensitive unique per server). Registered via a two-step ClassicRank verification lookup (offering up to 5 close guild name matches if not found, matching Guild Roster Watch). |

### Per-Guild Settings

| Setting | Required? | Rules & Limits |
| :--- | :--- | :--- |
| **Accepting Applications (Pause Toggle)** | Default: Active | Toggle between `Active` and `Paused`. Pausing disables the **Apply** button on the guild's launcher card (`Applications Paused`) without clearing questions or settings. Already-started `Draft` applications may still finish and submit, and existing `Open`/`Waitlisted` cards remain resolvable. |
| **Launcher Description** | Optional | Custom text displayed on the guild's launcher card in the Landing Channel (up to **1,000** characters). Admins can use this to describe level or other expectations; omitting it is valid (minimal card). Also editable from the Open Applications Admin Dashboard. |
| **Open Applications Channel** | Required to activate | Single empty text channel where unhandled application cards and the guild's Admin Dashboard live. **Must be unique per guild.** Non-reassignable once bound in v1. |
| **Waitlist Channel** | Optional | Single empty text channel where the Waitlist Index Board and waitlisted application cards live. **Must be unique per guild.** Non-reassignable once bound in v1. Waitlisting is enabled for the guild only when this channel, the server **Waitlist Status Channel**, and the server **Waitlist Role** are all configured; otherwise the **Waitlist** button on Open cards is disabled and `/application waitlist` rejects cleanly. |
| **Archive Channel** | Optional | Single text channel where terminal application cards (`Accepted`, `Rejected`, `User Cancelled`, `Guild Removed`, bypassed accepts) are moved. **May be shared** across multiple guilds (empty-channel rule does not apply). Non-reassignable once bound in v1. When unset, terminal cards are **deleted** from the Open Applications / Waitlist channels (no card history kept in Discord). |
| **Threads Parent Channel** | Optional | Optional override for which empty text channel hosts private application threads (and on-demand waitlist `Chat` / post-waitlist decision threads) for this guild. **Must be unique per guild** (and cannot overlap the Landing Channel or Waitlist Status Channel). When unset (default), threads are created under the server's **Landing Channel** (named `<username>-<guild>`). When set to a dedicated per-guild channel, threads are named `<username>`. Non-reassignable once bound in v1. |
| **Show Waitlist Position** | Default: `False` | Controls whether waitlisted applicants see their waitlist position (`#X of N`) in the waitlist opt-in prompt, pending thread status / `Check Position` button, and the **Waitlist Status Channel**'s ephemeral `Check Waitlist Status` reply. When `False`, applicants only see that they are waitlisted. Toggling this setting immediately triggers a background refresh of existing `Waitlist Pending Confirmation` threads for that guild; the Waitlist Status Channel always reads the live setting on click. |
| **Require Timezone** | Default: `False` | When `True`, applicants must confirm or provide a valid timezone before answering questions. |
| **Require ClassicRank Character** | Default: `False` | When `True`, applicants must select or enter a Windia character verified on ClassicRank before answering questions. |
| **Minimum Character Level** | Optional | Positive integer (e.g., `70`). Only configurable when **Require ClassicRank Character** is `True` (disabling the character requirement clears minimum level). |
| **Require Preferred Name** | Default: `False` | When `True`, applicants must provide and confirm a preferred name (1 to 17 characters, single-line normalized, stored per-application in v1). On acceptance, the bot updates the user's server nickname to `<character_name> \| <preferred_name>` when a confirmed character snapshot exists on the application, or `<preferred_name>` otherwise (truncated safely to Discord's 32-character cap if needed). |
| **Application Questions** | Optional (`0-50`) | Ordered list of **0 to 50** freeform text questions (1 to 500 characters per question). `0` questions is valid (the application auto-submits immediately once prerequisites are complete, or right away on `Apply` if no prerequisites are required). Editing questions only affects **new** applications; in-progress and submitted applications retain their original question set. |
| **Accept: Roles to Give** | Optional | Up to **25** server roles. Rejects `@everyone`, managed/bot/booster roles, roles at or above the bot's highest role, and the server **Waitlist Role**. Cannot overlap with Accept: Roles to Remove. Allowed to include server **Blocked Roles** (if desired). |
| **Accept: Roles to Remove** | Optional | Up to **25** server roles. Same Discord role-hierarchy/managed validation and rejects the server **Waitlist Role** (the bot manages Waitlist Role removal automatically). Cannot overlap with Accept: Roles to Give. Explicitly allowed to include **Blocked Roles** (commonly used to remove an `@Unverified` guest role on accept). |
| **Accept: Welcome Channel** | Optional | Single text/announcement channel or thread where welcome messages are posted. **May be shared** across guilds (empty-channel rule does not apply). Can be reassigned or cleared in place at any time. |
| **Accept: Welcome Message** | Optional | Up to **1,000** characters. Supports `{user}` (mentionable/pingable Discord tag for the accepted user), `{guild}` (canonical guild name), `{character}` (character name when available), and `{preferred_name}` (preferred name when available); absent optional placeholders collapse cleanly without stray extra whitespace (falling back to the default message if a custom template collapses to empty text). Defaults to `Welcome to {guild}, {user}!` when a Welcome Channel is set and no custom message is configured. |
| **Reject: Roles to Give** | Optional | Up to **25** server roles. Same Discord role-hierarchy/managed validation and rejects the server **Waitlist Role** (Blocked Roles allowed). Cannot overlap with Reject: Roles to Remove. |
| **Reject: Roles to Remove** | Optional | Up to **25** server roles. Same Discord role-hierarchy/managed validation and rejects the server **Waitlist Role** (the bot manages Waitlist Role removal automatically; Blocked Roles allowed). Cannot overlap with Reject: Roles to Give. |
| **Reject: Rejection Message** | Optional | Up to **1,000** characters. Supports `{user}` (mentionable/pingable tag), `{guild}`, `{character}`, and `{preferred_name}` (absent optional placeholders collapse cleanly, falling back to the default message if a custom template collapses to empty text). Defaults to `Thank you for applying to {guild}. Unfortunately, your application was not accepted at this time.` when unset. |

### Per-Guild Activation Status
Derived automatically when ClassicRank read access is configured:
- **Active:** Server Landing Channel is set, guild's Open Applications Channel is set, and guild is not paused.
- **Paused:** Server Landing Channel and guild's Open Applications Channel are set, and guild is paused.
- **Incomplete:** Missing Server Landing Channel or missing guild's Open Applications Channel.
- **Disabled:** ClassicRank read access is unconfigured on the host, or 0 guilds are registered.

### Per-Guild Waitlist Enablement
Waitlisting (the **Waitlist** button on Open cards and `/application waitlist`) is enabled for a guild only when all three are configured:
1. Server **Waitlist Status Channel**
2. Server **Waitlist Role**
3. Per-guild **Waitlist Channel**

If any of the three is unset, the **Waitlist** button on Open cards is disabled and `/application waitlist` returns a clear configuration error. When a guild's waitlist enablement flips between disabled and enabled (for example, finishing Waitlist Channel, Waitlist Status Channel, or Waitlist Role setup), the bot triggers a background refresh of that guild's existing `Open` cards so their **Waitlist** button updates automatically. Existing waitlisted cards remain resolvable (`Accept`, `Reject`, `Set Position`, `Chat`) even if the Waitlist Role is later cleared or the guild is paused.

---

## 5. Interactive Configuration UI (`@grouchibot config applications edit`)

Configuration is organized as a **Server Hub** paired with a **Per-Guild Tabbed Editor** (switching screens inside the same editor message):

### Server Hub View
1. **Header & Warnings:** Title, recent action status note, and persistent channel/permission/role warnings (noting that bound stateful channels cannot be reassigned in v1, even if deleted in Discord, and flagging missing `Manage Roles` or a deleted/above-bot **Waitlist Role**).
2. **Server Channels & Waitlist Role:**
   - **Landing Channel** selector (single-channel dropdown when unset; displays as bound/locked once set).
   - **Waitlist Status Channel** selector (single-channel dropdown when unset; displays as bound/locked once set).
   - **Waitlist Role** selector (single-role dropdown, reassignable and clearable in place; displays a note/warning if reassigned or cleared while confirmed `Waitlisted` or `Waitlist Pending Confirmation` users exist).
3. **Registered Guilds (`N/10`):** Displays a compact summary of registered guilds with status (`Active`, `Paused`, `Incomplete`) and a guild selector dropdown to open a guild's editor.
4. **Hub Footer Controls:**
   - **Register Guild** button (disabled at 10/10): opens a modal to enter an exact Windia guild name -> verifies on ClassicRank -> shows a 60-second confirmation card displaying canonical `name`, banner `display_name` (if different), guild master(s), member count, emblem photo, ClassicRank link, and **Register** / **Cancel** (or up to 5 close matches if not found).
   - **Sync Cards** button: posts or refreshes all Landing Channel launcher cards (using stored guild metadata; if a launcher card was manually deleted, it is reposted at the bottom of the Landing Channel), the server **Waitlist Status Card** (if Waitlist Status Channel is configured; reposted if manually deleted), Open Applications Admin Dashboards, and Waitlist Index Boards. Scoped to these persistent boards only (does not reconstruct manually deleted individual Open/Waitlist application cards).
   - **Reset** button: opens a 60-second confirmation prompt (showing active/waitlisted application counts across guilds) before clearing Guild Applications settings.
   - **Done** button: closes the editor and disables all controls.

### Per-Guild Tabbed Editor
Selecting a guild opens a **5-tab** view (plus **Remove Guild**, **Back to Hub**, and **Done**):
1. **General & Channels:** Pause/Resume toggle, Edit Launcher Description modal, Show Waitlist Position toggle, Open Applications Channel selector (unique, empty, locked once bound), Waitlist Channel selector (unique, empty, locked once bound), Archive Channel selector (shareable across guilds, no empty-channel check, locked once bound), Threads Parent Channel override selector (unique, empty, locked once bound), and permission warnings.
2. **Pre-Application:** Toggle Require Timezone, toggle Require ClassicRank Character, Set/Clear Minimum Level modal (disabled when character requirement is off), and toggle Require Preferred Name (showing a missing `Manage Nicknames` permission warning when enabled and the bot lacks that permission).
3. **Questions (`N/50`):** Paginated list of questions (5 per page) with **Add Question**, **Bulk Add** (newline-separated modal, repeatable in batches up to 50 total), **Edit Question**, **Reorder / Move**, and **Remove Question** controls.
4. **Accept:** Accept Roles to Give, Accept Roles to Remove (with missing `Manage Roles` and deleted/above-bot role warnings), Welcome Channel selector (reassignable and clearable), and Edit Welcome Message modal.
5. **Reject:** Reject Roles to Give, Reject Roles to Remove (with missing `Manage Roles` and deleted/above-bot role warnings), and Edit Rejection Message modal.

### Removing a Guild & Resetting Config
- Clicking **Remove Guild** (or running **Reset**) opens a **60-second confirmation prompt** displaying the counts of active (`Draft`, `Open`, `Waitlist Pending Confirmation`, `Waitlisted`) applications that will be affected.
- On confirm:
  - All active submitted applications (`Open`, `Waitlist Pending Confirmation`, `Waitlisted`) transition to **`Guild Removed`**, clear any waitlist rank, and move to the Archive Channel with review buttons removed (or are deleted from Open/Waitlist channels if no Archive Channel is configured).
  - All active `Draft` applications transition to **`Guild Removed`** (no archive card posted since they were never submitted).
  - For any user who was confirmed **`Waitlisted`** in the removed guild(s) and has no remaining `Waitlisted` applications in other guilds of that server, the bot removes the server **Waitlist Role** best-effort.
  - The removed guild's **Landing Channel launcher card** is deleted so new guests cannot apply, and its **Open Applications Admin Dashboard** and **Waitlist Index Board** are **unpinned, disabled, and kept** in their channel history as historical context. (Admins should manually clean up the channel or use a fresh empty channel if they later re-register.) On **Reset**, the server's **Waitlist Status Card** is also deleted so users are not left with dead buttons.
  - **Active threads are left open** (the bot disables active buttons on the thread cards and prompts, and posts a notice in each active thread that the guild application was removed and an admin may follow up to redirect them; no bot auto-deletion is scheduled). Pending card archiving, thread notices, and Waitlist Role removals are durably tracked in separate stages so cleanup resumes without duplicates if the bot restarts mid-run.
  - Previously archived cards remain untouched.

### Safeguards & Timeouts (Consistent with `config edit`)
- **Caller-only controls** and **live admin permission re-checks** on every button click, dropdown change, and modal submission.
- **Timeouts:** 5 minutes of inactivity on the config editor; 60 seconds on guild registration, guild removal, and reset confirmation prompts.
- **Automatic card sync:** Saving changes to a guild's pause status, description, or channels (or binding the server Waitlist Status Channel) automatically updates its Landing Channel launcher card, Waitlist Status Card, and Open Applications Admin Dashboard.

---

## 6. Landing Channel, Waitlist Status Channel & Open Applications Admin Dashboard

### Landing Channel Launcher Cards
- The server's **Landing Channel** displays **one launcher card per configured guild** (active or paused), themed with the server's **Embed Color**.
- Public launcher cards stay decoupled from ClassicRank display data (no emblem photo, no ClassicRank banner `display_name`, no attribution link, and no auto-generated requirements summary; admins can describe level or other expectations in the description). A minimal card with just the guild name and **Apply** button is valid when no description is configured.
- Each launcher card shows:
  - Guild `name`
  - Configured **Launcher Description** (if set)
  - **Apply** button:
    - Active: enabled (`Apply to <Guild>`)
    - Paused: disabled (`Applications Paused`)

### Waitlist Status Channel Card
- When configured, the server's readonly **Waitlist Status Channel** displays **one persistent Waitlist Status Card**, themed with the server's **Embed Color**.
- Explains that waitlisted members can check their current waitlist status here, with a **`Check Waitlist Status`** button.
- Clicking **`Check Waitlist Status`** (bypasses Blocked Roles; enforces active `/timeout` and feature availability):
  - Queries live waitlist state for the caller across all configured guilds in the server.
  - If the user is not currently `Waitlisted` (or `Waitlist Pending Confirmation`) for any guild, replies ephemerally that they are not currently on any guild waitlist.
  - Otherwise, replies ephemerally listing each guild they are currently waitlisted for:
    - When **`Show Waitlist Position`** is ON for that guild: shows `Position #X of N` (for `Waitlisted`) or `Pending Confirmation (if you join, position #X of N)` with a link to their thread (for `Waitlist Pending Confirmation`, if they already hold the Waitlist Role from another guild).
    - When **`Show Waitlist Position`** is OFF for that guild: confirms they are `Waitlisted` (or `Pending Confirmation` with a thread link) without displaying a position number.
  - When the user has at least one confirmed `Waitlisted` entry, includes a **`Leave Waitlist`** control inside the ephemeral reply (a direct **`Leave Waitlist`** button when waitlisted in 1 guild, or a guild selector + **`Leave Waitlist`** when waitlisted in multiple guilds; `Waitlist Pending Confirmation` entries appear as status-only with a thread link and are excluded from the `Leave Waitlist` selector). The ephemeral status view times out after 5 minutes; clicking **`Leave Waitlist`** prompts for a 60-second ephemeral confirmation (`Confirm` / `Cancel`, re-checking feature availability, `/timeout`, and live `Waitlisted` status on confirm) before removing them from that guild's waitlist (see [Section 11](#11-cancellation-member-departure--scheduled-cleanup)).

### Open Applications Admin Dashboard
- Each guild's **Open Applications Channel** has an **Admin Dashboard** card pinned at the top of the channel. Because Accept, Waitlist, Reject, and Cancel move application cards out of the Open channel, the dashboard stays at the top above unhandled applications.
- Displays: guild name, current recruitment status (`Accepting Applications` or `Paused`), live Open count, live Waitlisted count formatted as `Waitlisted: X (Y pending)` (where `X` is total waitlist occupancy across `Waitlisted` + `Waitlist Pending Confirmation`, matching the `1..N` Waitlist Index and 100-user cap, or `Waitlisted: X` when `Y == 0`), and current launcher description preview.
- Automatically refreshes its counts on every application state transition (including submits, accepts, rejects, waitlists, waitlist confirmations/declines, cancellations, member departures, bypass accepts, and Day-7 auto-cancels).
- Admin-only buttons:
  - **Pause Applications** / **Resume Applications:** Toggles the guild's pause state, updates the dashboard, and immediately updates the guild's launcher card in the Landing Channel.
  - **Edit Description:** Opens a modal pre-filled with the current launcher description (up to 1,000 characters, or blank to clear), immediately syncing both the dashboard and the Landing Channel launcher card.

---

## 7. Applicant Lifecycle & Private Thread Workflow

### Starting an Application (`Apply` Button)
When a user clicks **Apply** on a guild's launcher card:
1. Verify ClassicRank read access is enabled on the host (if disabled, reply privately `'This feature is currently disabled.'`).
2. Verify the user does not have an active server `/timeout` (**Blocked Roles are intentionally allowed** so unverified guests can apply).
3. Verify the guild is **Active** (not paused or incomplete). Pausing disables the **Apply** button on the launcher card; as a race-condition fallback, if a click arrives while paused, reply privately that applications for this guild are currently paused.
4. **One active application per `(server, guild, user)` & cross-guild independence:**
   - Users **may** apply to multiple different guilds in the same server at the same time (receiving one private thread per guild). Guild applications are completely independent across guilds: accepting, rejecting, or cancelling an applicant in Guild A leaves any active applications in Guild B untouched.
   - If the user already has an active application (`Draft`, `Open`, `Waitlist Pending Confirmation`, or `Waitlisted`) for **this guild**, do not create a duplicate application:
     - **If `Waitlisted`:** If their thread still exists (within its 7-day window or an active admin `Chat` thread), unarchive it if needed and reply privately with links to that thread and the server's **Waitlist Status Channel**. If their thread has already been deleted (including if a still-referenced thread returns `NotFound` in Discord, in which case the bot clears the stale thread link and flips the Waitlist Card's `Chat` button back to Action) or they were manually waitlisted without a thread, do **not** recreate an application thread; reply privately that they are already on the waitlist for this guild and link them to the **Waitlist Status Channel**.
     - **If `Draft`, `Open`, or `Waitlist Pending Confirmation`:**
       - If their existing thread still exists, unarchive it if needed and reply privately with a link to that thread.
       - **Deleted thread recovery (`Open` and `Waitlist Pending Confirmation` only):**
         - For `Open` and `Waitlist Pending Confirmation`: if the thread was manually deleted in Discord, recreate a fresh private thread, add the applicant, attach it to their existing application (preserving its current state, answers, and waitlist rank), clear any stale active edit prompt from the deleted thread, post their current status card (plus their snapshotted numbered questions if the application has `>= 1` question so they can still reference question numbers `1..N`, and re-post the `Join Waitlist` / `Decline` prompt if in `Waitlist Pending Confirmation`), update the Admin Card's `Chat` link button, and reply privately with the new thread link.
         - For unsubmitted `Draft` applications: if the `Draft` thread was manually deleted in Discord, cancel the `Draft` (`User Cancelled`, no archive card) and start a fresh application thread instead of recreating the old draft.
5. **Immediate re-apply after terminal states:**
   - Users may re-apply freely after `Rejected`, `User Cancelled`, `Guild Removed` (if re-registered), or a prior `Accepted` application (for example, if they left the guild and later returned).
   - If a previous `Accepted` or `Rejected` thread for the same `(server, guild, user)` is still within its 7-day window, delete that old thread (and remove `Chat` from that old archived card) before creating the new thread. Old archived cards are always preserved for historical records. Any prior open `Guild Removed` threads are left alone for admins.
6. **Private thread creation & naming:**
   - Create a private thread (non-invitable by guests) under the guild's effective parent channel (the server Landing Channel by default, or the guild's dedicated Threads Parent Channel if configured) and add the applicant to the thread.
   - Normalize the applicant's Discord username (and guild name when sharing the Landing Channel) to clean lowercase channel-safe characters (within Discord's 100-character limit):
     - Shared Landing Channel: `<normalized-username>-<normalized-guild>`
     - Dedicated per-guild Threads Parent Channel: `<normalized-username>`
   - Reply privately in the Landing Channel with a link to the newly created thread and start the onboarding flow inside the thread (mentioning/pinging the applicant in the opening thread message).

### Application States
- **Draft:** Applicant is completing prerequisites or application questions (`Awaiting Prerequisites` -> `Awaiting Answers`). Already-started drafts may still finish and submit even if an admin pauses the guild mid-draft. Required prerequisites (`Require Timezone`, `Require ClassicRank Character`, `Minimum Character Level`, `Require Preferred Name`) are snapshotted onto the `Draft` when it starts so toggling prerequisites later only affects **new** applications (never stalling or pushing an in-flight draft backward).
- **Open:** Submitted and awaiting admin review in the Open Applications channel.
- **Waitlist Pending Confirmation:** Admin placed the applicant on the waitlist; waiting for the applicant to accept or decline the waitlist offer.
- **Waitlisted:** Applicant confirmed they want to remain on the waitlist.
- **Terminal states:** `Accepted`, `Rejected`, `User Cancelled`, `Guild Removed`.

### Steps 1 & 2: Pre-Requisites Launcher (When Timezone, ClassicRank Character, and/or Preferred Name Are Required)
When at least one prerequisite (`Require Timezone`, `Require ClassicRank Character`, or `Require Preferred Name`) is enabled, the bot posts a **Pre-Requisites Launcher Card** inside the thread using buttons, modals, and (for multiple saved characters) a select dropdown. Confirmation previews after modal submission or character lookup are shown **ephemerally** so the thread stays uncluttered; if an applicant dismisses an ephemeral preview, they can click the launcher button again.
- **Timezone Section (when `Require Timezone` is enabled):**
  - **No saved timezone:** Displays **`Set Timezone`** button -> opens a modal to enter a timezone (supporting IANA names, cities, countries, and unambiguous abbreviations, consistent with `/settings timezone`). Submitting a valid timezone displays an **ephemeral** confirmation with the parsed timezone and current local time plus **`Confirm`** and **`Try Again`** buttons; invalid input explains accepted formats and lets them retry via the modal.
  - **Returning user (already has a saved timezone):** Displays their saved timezone and current local time directly on the Pre-Requisites Card with **`Confirm Timezone`** (confirms directly) and **`Change Timezone`** (opens the timezone modal + ephemeral preview) buttons so they can confirm individually.
  - Confirming a new timezone saves it immediately to the user's global personal settings (same as `/settings timezone`) and marks Timezone confirmed on the card.
  - When `Require Timezone` is disabled, this section is omitted. (If the user already happens to have a timezone saved, it is still shown on the admin application card.)
- **ClassicRank Character Section (when `Require ClassicRank Character` is enabled):**
  - **0 saved characters:** Displays **`Set Character`** button -> opens a modal to enter a **Windia** MapleStory character name.
  - **1 saved character:** Displays **`Verify <CharName>`** (bound specifically to that character so it runs live ClassicRank verification for `<CharName>` even if the user later adds another character) and **`Enter Different Character`** (opens the character modal) buttons so they can confirm individually.
  - **2+ saved characters:** Displays a **`Select Character`** dropdown of their existing registered characters alongside an **`Enter New Character`** button (opens the character modal; hidden/disabled if the user is already at the global 10-character limit).
  - **Live ClassicRank verification & anti-spam safeguards (applies to picked, verified, and newly entered characters):**
    - Enforces a short per-applicant lookup cooldown (5-10 seconds) and honors the negative cache for recently-checked nonexistent character names to prevent API rate-limit abuse.
    - Performs a **live** ClassicRank lookup for valid characters (stale cached fallbacks are not accepted so level-ups apply immediately and outages prompt a retry).
    - **ClassicRank temporarily unavailable:** Inform the user that ClassicRank could not be reached right now and ask them to try again shortly (unverified characters are not accepted).
    - **Not found:** Reject and ask the user to double-check the spelling.
    - **Already registered to another Discord user:** Reject without disclosing who owns the character and ask them to enter a different character (edge cases where a user cannot select/add a character are acknowledged for v1; a dedicated Contact an Admin flow is deferred to a future enhancement).
    - **Global 10-character limit reached:** If the user enters one of their *own* existing 10 registered characters via the modal, smoothly select it. If they try to add a new 11th character, reject and tell them to select one of their existing registered characters from the dropdown.
    - **Below `Minimum Character Level` (if configured):** Inform them of the character's current level vs. the guild's minimum level and let them enter/pick another character or cancel.
    - **Eligible:** Show the character's ClassicRank profile card **ephemerally** (photo, canonical name, job, level, guild, in-game fame, and ClassicRank attribution) with **`Confirm Character`** and **`Try Another`** buttons.
  - **Saving on confirm:** Clicking **`Confirm Character`** immediately registers the character to the user's global character list (if not already registered to them, handling concurrent multi-guild confirmations idempotently), snapshots the character's details for this application, and marks Character confirmed on the card.
  - When `Require ClassicRank Character` is disabled, this section is omitted and no character info is shown on the admin card.
- **Preferred Name Section (when `Require Preferred Name` is enabled):**
  - Displays **`Set Preferred Name`** button -> opens a modal to enter a preferred name (**1 to 17 characters**, trimmed; capped at 17 characters for consistency with Discord's 32-character server nickname limit alongside up to 12-character MapleStory IGNs).
  - Submitting a valid preferred name displays an **ephemeral** confirmation preview showing their entered preferred name with **`Confirm`** and **`Try Again`** buttons; invalid input (blank or > 17 characters) explains the limit and lets them retry via the modal.
  - Clicking **`Confirm`** saves the preferred name on this application (per-application in v1) and marks Preferred Name confirmed on the card.
  - When `Require Preferred Name` is disabled, this section is omitted and no preferred name is shown on the admin card or applied as a server nickname.
- **Auto-advance & Cancel:** The launcher card includes a **`Cancel Application`** button. As soon as all required prerequisites are confirmed, the application **auto-advances immediately** to Step 3 (Application Questions), or **auto-submits immediately** into `Open` if the guild has 0 questions.

### Step 3: Application Questions (0 to 50)
- **Question set snapshotting:** When an applicant enters the questions step, the guild's current question set is frozen onto the application (via question-set snapshot/revision). Any subsequent question edits by admins affect only **new** applications; if an admin wants to ask an existing applicant an additional question, they can join the thread and ask directly.
- **0 questions (auto-submit):** No confirmation step is required. The application transitions immediately to `Open` (right away on `Apply` if there are no prerequisites, or right after confirming the last prerequisite), posts the Admin Card, updates the Open Dashboard, and displays the **Application Status Card** in the thread.
- **1+ questions (button-driven scan on submit):**
  - The bot presents all numbered questions (`1.` through `N.`, split across messages if needed) with clear formatting instructions and **`Submit Application`** and **`Cancel Application`** buttons.
  - **No live message capture while drafting:** The bot does not intercept or reply to messages while the applicant is writing answers. Applicants can send their answers across as many messages as needed (to stay under Discord's 2,000-character per-message limit) and freely edit or delete their own Discord messages before clicking **`Submit Application`**.
  - **Validation on `Submit Application`:** When the applicant clicks **`Submit Application`**, the bot scans up to **500** messages sent in the thread after the Questions card (filtering to the applicant's messages and ignoring bot/admin messages; if more than 500 messages were sent since the prompt, replies ephemerally with a clear limit error):
    - **Required format:** Numbered answers (`1. ...`, `1) ...`, or `1.` followed by a newline) covering every question `1..N` (plain text is accepted when `N == 1`). Non-numbered continuation lines or follow-up messages remain attached to the preceding numbered answer (instructions advise using bullet sub-lists rather than numbered sub-lists inside an answer), and any stray text sent before `1.` is ignored as long as `1..N` are all present. File or image attachments on answer messages are noted inline as `[Attachment: <filename>]` in both the Q&A preview/Admin Card and the `.txt` transcript.
    - **Size & validation errors:** Enforces per-answer (**4,000** chars) and total response (**100,000** chars) limits. If any question is missing, blank, out of range, over the length limit, or duplicated across messages, the bot replies ephemerally explaining what needs fixing and reminding them of the expected format so they can edit/delete/add messages in the thread and click **`Submit Application`** again.
  - **Ephemeral confirmation preview:** Once all `1..N` answers parse cleanly, the bot shows an **ephemeral** numbered `Q -> A` confirmation preview (truncating inline and attaching a `.txt` preview transcript if too long for one card) with **`Confirm & Submit`** and **`Cancel`** buttons. If the applicant wants to tweak an answer before submitting, they cancel/dismiss the preview, edit their messages in the thread, and click **`Submit Application`** again.
  - Clicking **`Confirm & Submit`** saves the exact parsed snapshot shown in the preview, finalizes the application (`Open`), posts the Admin Card, updates the Open Dashboard, disables the Questions card buttons, and posts the **Application Status Card** in the thread.

### Step 4: Editing Answers (Post-Submission)
- Available only on submitted applications that have **>= 1 submitted question/answer** while an application thread is still open (hidden for 0-question applications and manually waitlisted entries without submitted questions, unavailable once a confirmed `Waitlisted` thread auto-deletes after 7 days or inside on-demand admin `Chat` threads, and disabled once `Accepted`, `Rejected`, `User Cancelled`, or `Guild Removed`).
- Applicants can click **`Edit Answers`** on their thread Status Card while the application is `Open`, `Waitlist Pending Confirmation`, or `Waitlisted` (during its 7-day application thread window), always editing against the exact snapshotted questions they were originally given.
- **Button-driven edit flow (no live message capture or edit timeout):**
  - Clicking **`Edit Answers`** checks if an edit prompt is already active: if so, replies ephemerally that they are already editing their answers and refers/links them to the existing edit prompt. Otherwise, posts a prompt message in the thread (acting as a message marker) instructing the applicant to reply below with **numbered entries for only the question numbers they want to revise** (for example, `3. New answer for Q3` and `7. New answer for Q7`; plain text accepted when `N == 1`), with **`Review & Save Edits`** and **`Cancel Edit`** buttons.
  - Applicants can write revisions across multiple messages and freely edit/delete their Discord messages before clicking **`Review & Save Edits`**.
  - Clicking **`Review & Save Edits`** scans up to **500** messages sent after that edit prompt (filtered to the applicant's messages), applies the same numbered format, `[Attachment: <filename>]` notation, and length caps (4,000 chars/answer, 100,000 chars total), verifies every question number is within `1..N` with no blank entries or duplicates (ignoring stray text before the first numbered item), merges the revised entries into the full answer list, and displays an **ephemeral** full updated answer preview (truncating inline + attaching a `.txt` preview if too long) with **`Confirm Changes`** and **`Cancel`** buttons.
  - Clicking **`Confirm Changes`** saves the exact merged snapshot shown in the preview, disables the edit prompt buttons, **deletes the old Admin Card and resends a fresh Admin Card** in the Open/Waitlist channel with the updated preview, replaced `.txt` transcript attachment, and `Edited` timestamp (so the channel shows an unread indicator; for both `Waitlist Pending Confirmation` and `Waitlisted` cards, also updates the Waitlist Index Board jump link), and confirms the update inside the applicant's thread.
- **Discord message edits after submission:** Editing a previously sent Discord message never automatically updates submitted answers; any post-submission change must go through **`Edit Answers`**.

### Submitted Thread Status & Free Chat
- Normal messages typed in the thread are never intercepted by live answer capture, so admins and applicants can chat freely without disturbing recorded answers.
- A persistent **Application Status Card** in the thread shows current status:
  - **`Open` / `Waitlist Pending Confirmation`:** Displays status (plus pending waitlist position when enabled) with **`Edit Answers`** (when application has >= 1 question), **`Check Position`** (during `Waitlist Pending Confirmation` when position visibility is enabled), and **`Cancel Application`** buttons.
  - **`Waitlisted` (during its 7-day thread window):** Confirms waitlist placement, directs the applicant to the server's **Waitlist Status Channel** to check their live status or leave the waitlist, notes that this thread will automatically delete in **7 days**, and keeps **`Edit Answers`** (when application has >= 1 question) and **`Cancel Application`** available until the thread closes.

---

## 8. Admin Application Cards, Attachments & Review Actions

### Admin Card Contents
Each submitted application appears as **one card** themed with the server's **Embed Color** containing:
- **Header & Status:** Guild name, application status (`Open`, `Waitlisted (Pending Confirmation)`, `Waitlisted`, `Waitlisted (Manually Added by @admin)`, `Accepted`, `Rejected`, `User Cancelled` with subtype, or `Guild Removed`), submission/waitlist timestamp, and `Edited` timestamp (if revised after submission).
- **Applicant Info:** Non-pinging masked Discord profile link (`[DisplayName](https://discord.com/users/...)`, using the persisted display-name snapshot when needed), Preferred Name (shown whenever a preferred name snapshot was captured on the application or via `/application waitlist`), and Timezone (shown whenever a timezone snapshot was captured or the applicant already had a timezone set). If an unverified plain `character_name` was provided via `/application waitlist` without a verified ClassicRank lookup, show `Character: <character_name>` here (without ClassicRank stats or attribution).
- **ClassicRank Character Section** *(shown whenever a verified ClassicRank character snapshot was captured on the application)*: Masked ClassicRank profile link, Job, Level, Current Guild (`N/A` if none), In-Game Fame, character photo, and visible ClassicRank source attribution.
- **Waitlist Note** *(when entered via `/application waitlist`)*: Internal admin note carried on the Waitlist Card and preserved on the Archived card (separate from Accept `Note` / Reject `Reason`).
- **Application Responses** *(shown whenever the application has >= 1 submitted question/answer)*:
  - Truncated inline Q&A preview (including any `[Attachment: <filename>]` notations) sized dynamically to leave room for all card sections (including any `Waitlist Note` and archived `Note` / `Reason`).
  - **Always-attached `.txt` transcript file** containing all full questions, complete answers, and `[Attachment: <filename>]` notations, named `<sanitized_username>-<sanitized_guild_name>-application-<YYYY-MM-DD>.txt` (UTC application date, sanitized and persisted at submission).
  - For 0-question applications and manually waitlisted entries without submitted questions, omit the Q&A preview and `.txt` file.
- **Decision & Note / Reason** *(on Archived cards)*: Acting admin (non-pinging reference), decision timestamp, and internal **`Note`** (when entered on Accept or `/application accept`) or **`Reason`** (required on Reject).

### Card Buttons by State
- **Open Card:** `Accept`, `Waitlist` (disabled when the guild Waitlist Channel, server Waitlist Status Channel, or server Waitlist Role is unset; if waitlist is full at 100/100, clicking rejects privately), `Reject`, `Chat` (Link).
- **Waitlist Card (`Waitlist Pending Confirmation` / `Waitlisted`):** `Accept`, `Reject`, `Set Position`, `Chat` (Link button while an active thread exists; interactive Action button when no thread exists).
- **Archived Card (`Accepted` / `Rejected` / `User Cancelled` / `Guild Removed`):** No review action buttons (`Chat` Link remains available on freshly `Accepted` and `Rejected` cards while their thread is still active during the 7-day window, and on `Guild Removed` cards whose threads remain open; it is omitted once a thread is deleted or if no thread existed).
- Existing Open and Waitlist cards remain resolvable by admins even if the guild is currently `Paused` or `Incomplete` (or if the server Waitlist Role was later cleared).

### `Chat` Button Behavior
- **When an active thread exists (Link button):** Clicking **`Chat`** opens the applicant's private thread directly **without adding/joining the admin to the thread** until the admin sends a message (requires Admin Roles to hold **Manage Threads** on the Landing / Threads Parent channel).
- **When no thread exists on a Waitlist Card (Action button):** After a confirmed `Waitlisted` application thread auto-deletes at Day 7 (or for a user manually added via `/application waitlist` without a thread), **`Chat`** renders as an interactive **Action** button. Clicking it:
  1. Verifies live server membership (if the applicant already left the server, auto-transitions to `User Cancelled (Left Server)` and informs the admin) and checks for any concurrently created thread.
  2. Creates a fresh private thread under the guild's normal thread parent (**Threads Parent Channel** if set, else **Landing Channel**), adds **only the clicking admin and the applicant** (`add_user`), posts a brief opening intro message mentioning both the clicking admin and the applicant (naming the guild and noting the thread will auto-delete after 7 days of inactivity, with no Status Card or `Edit Answers` controls), and schedules the thread to auto-delete after **7 days of inactivity**.
  3. Immediately edits the Waitlist Card in place to swap the Action **`Chat`** button for a direct **Link** **`Chat`** button pointing to the new thread (so subsequent clicks jump directly to the existing thread).
  4. Replies ephemerally to the clicking admin with a direct clickable `<#thread_id>` link.

### Moving Cards Across Channels
- Transitioning an application from `Open` -> `Waitlist`, `Open` -> `Archive`, or `Waitlist` -> `Archive` posts the updated card (with its current `.txt` attachment) in the destination channel and deletes the old card from the previous channel.
- If no Archive Channel is configured, terminal transitions **delete** the existing card from the Open Applications / Waitlist channel (no terminal card history is kept in Discord).
- If posting to a configured Archive Channel or Welcome Channel fails (e.g. deleted channel or missing permissions), the failure is handled silently (logged server-side) and the old card in the Open Applications / Waitlist channel is still deleted so no stale card with clickable buttons remains.

### `Accept` Flow
1. Admin clicks **`Accept`** -> modal opens with 1 optional field (submitting the modal executes the accept directly; no separate confirmation preview):
   - **`Note (optional)`** (up to 1,000 chars): internal only, displayed only on the archived card, never shown to the applicant.
2. On modal submit:
   - Verifies live server membership and active application state:
     - **If applicant has already left the server** (for example, while the bot was offline): blocks the accept cleanly, auto-transitions the application to `User Cancelled (Left Server)` (updating Archive, Waitlist Index, Dashboard counts, and deleting any thread), and informs the admin.
   - Applies configured Accept role additions and removals, and if the applicant was confirmed **`Waitlisted`** (and has no remaining `Waitlisted` applications in other guilds of the server), automatically removes the server **Waitlist Role** (if any role was deleted or sits at/above the bot's highest role, completes the accept and warns the admin which role(s) could not be changed).
   - If the application has a confirmed preferred name snapshot (including one set via `/application waitlist`), updates the applicant's server nickname to `<character_name> | <preferred_name>` (when a character snapshot also exists, whether verified on ClassicRank or entered via `/application waitlist`) or `<preferred_name>` (otherwise), truncating safely to Discord's 32-character cap if needed. If nickname update fails (for example, missing `Manage Nicknames`, server owner, or role hierarchy), completes the accept and warns the admin with the intended nickname so they can update it manually.
   - Posts the rendered Welcome message in the configured Welcome Channel (if set), pinging only the accepted user when `{user}` is included (never `@everyone`, `@here`, or arbitrary roles). If posting fails (e.g. deleted channel or missing permissions), fails silently (logged server-side) without blocking the accept.
   - **Thread notice & 7-day deletion:**
     - If an active thread exists: unarchives if archived, disables active buttons on thread cards/prompts, posts an acceptance notice in the thread (**pinging the applicant only when no Welcome Channel is configured**), leaves the thread **unlocked** so they can read or reply, and schedules thread deletion in **7 days** (or immediately if the user leaves the server or re-applies).
     - If no thread exists (for example, a `Waitlisted` thread already auto-deleted after 7 days, a manually waitlisted user, or a manually deleted thread):
       - When a **Welcome Channel** is configured: skips thread creation and omits `Chat` from the archived card immediately (Welcome Channel notifies the user).
       - When **no Welcome Channel** is configured (for card-based Accept on a waitlisted/submitted application): creates a fresh private thread under the guild's normal thread parent (**Threads Parent Channel** if set, else **Landing Channel**), adds the applicant, posts the acceptance notice (pinging them), leaves it unlocked, and schedules deletion in **7 days** (keeping `Chat` Link on the archived card while alive). If thread creation fails (e.g. missing permissions or max active threads), completes the accept, warns the admin that the notification thread could not be created, and omits `Chat` from the archived card.
   - Moves the card to the Archive Channel showing `Accepted`, acting admin, timestamp, `Note` (if entered), and `Chat` while the thread is alive (if Archive Channel is unset, or if posting to Archive fails silently, deletes the old card from Open/Waitlist without keeping a Discord card).
   - Refreshes the Open Applications Admin Dashboard counts; if the applicant was waitlisted, removes them from the waitlist, compacts remaining positions, and updates the Waitlist Index Board.

### `Reject` Flow
1. Admin clicks **`Reject`** -> modal opens with 2 fields (submitting the modal executes the reject directly; no separate confirmation preview):
   - **`Reason`** (**required**, up to 1,000 chars): internal only, displayed only on the archived card, never shown to the applicant.
   - **`Rejection Message Override (optional)`** (up to 1,000 chars): replaces the guild's default rejection message for this applicant when filled; uses the guild's configured default when left blank.
2. On modal submit:
   - If the applicant is still in the server:
     - Applies configured Reject role additions and removals, and if the applicant was confirmed **`Waitlisted`** (and has no remaining `Waitlisted` applications in other guilds of the server), automatically removes the server **Waitlist Role** (with warnings on partial role failures).
     - Ensures a private thread exists under the guild's normal thread parent (**Threads Parent Channel** if set, else **Landing Channel**): unarchiving the existing thread if alive, or creating a fresh private thread and adding the applicant if no thread currently exists (e.g. `Waitlisted` thread already deleted at Day 7, manually waitlisted user, or manually deleted thread). Disables active buttons on thread cards/prompts, posts the rendered rejection message, leaves the thread **unlocked** so the applicant can read or reply, and schedules thread deletion in **7 days** (or immediately if the user leaves the server or re-applies). If creating a fresh rejection thread fails (e.g. missing permissions or max active threads), completes the reject, warns the admin that the rejection thread could not be created, and omits `Chat` from the archived card.
   - If the applicant already left the server: skips role changes and thread recreation, deletes any still-existing private thread best-effort, marks the thread deleted immediately (omitting `Chat` from the archived card), and notes in the admin reply that the user had already left.
   - Moves the card to the Archive Channel showing `Rejected`, acting admin, timestamp, `Reason`, and `Chat` while the thread is alive (if Archive Channel is unset, or if posting to Archive fails silently, deletes the old card from Open/Waitlist; the rejected thread still remains open for 7 days if the applicant is still in the server).
   - Refreshes the Open Applications Admin Dashboard counts; if the applicant was waitlisted, removes them from the waitlist, compacts remaining positions, and updates the Waitlist Index Board.

### `Waitlist` Flow (With Applicant Opt-In)
1. Admin clicks **`Waitlist`** on an Open card -> verifies the guild **Waitlist Channel**, server **Waitlist Status Channel**, and server **Waitlist Role** are all configured and waitlist size `< 100` (rejecting privately if unconfigured or full at `100/100`) -> displays a private 60-second confirmation card (**`Confirm`** / **`Cancel`**) noting the applicant will be placed at `#(N + 1)` and prompted to confirm.
2. On **`Confirm`** (re-verifying waitlist enablement, `< 100` cap, and live server membership):
   - **If applicant has already left the server:** blocks waitlisting cleanly, auto-transitions the application to `User Cancelled (Left Server)` (updating Archive, Dashboard counts, and deleting any thread), and informs the admin.
   - Places the applicant at the end of the waitlist (`#(N + 1)`) in `Waitlist Pending Confirmation` state (Waitlist Role is **not** granted until they confirm).
   - Ensures the applicant's thread exists (unarchiving if archived, or recreating a fresh private thread if manually deleted so the applicant receives the opt-in prompt) and updates the thread's **Application Status Card** to `Waitlist Pending Confirmation` (including `Check Position` if enabled).
   - Moves the card from Open Applications to the Waitlist Channel showing `Status: Waitlisted (Pending Confirmation)` and Waitlist buttons (`Accept`, `Reject`, `Set Position`, `Chat` Link).
   - Updates the Waitlist Index Board and Open Applications Admin Dashboard counts.
   - Prompts the applicant inside their thread (mentioning them) asking if they are okay with being waitlisted:
     - When **Show Waitlist Position** is enabled, phrases the pending position clearly as **"If you join the waitlist, you will be in position `#X` of `N`."** (not *"you are in position"*).
     - Buttons: **`Join Waitlist`** and **`Decline (Cancel Application)`**.
3. **Applicant response to waitlist opt-in:**
   - **`Join Waitlist`:** Confirms waitlist placement (`Waitlisted`), grants the server **Waitlist Role** (logging/handling gracefully if the role is missing or above the bot's highest role without rolling back waitlist state), disables the opt-in prompt buttons, updates their Waitlist card status to `Waitlisted`, updates the Waitlist Index Board and Open Dashboard counts, updates their thread Status Card directing them to the server's **Waitlist Status Channel** (`<#waitlist-status>`) to check their live status or leave the waitlist and noting the thread will automatically delete in **7 days**, and schedules thread deletion in **7 days** (once deleted, the Waitlist Card's `Chat` Link button flips to the on-demand `Chat` Action button).
   - **`Decline (Cancel Application)`:** Prompts for a quick ephemeral confirmation (`Confirm` / `Cancel`, matching `Cancel Application` on submitted threads) to prevent accidental taps; on confirm, treated as **User Cancellation** (`User Cancelled - Declined Waitlist`), removing them from the waitlist, compacting remaining positions, updating the Waitlist Index Board and Open Dashboard counts, moving their card to Archive (or deleting it if Archive Channel is unset), and deleting the thread immediately.
   - **No response:** Reminder posted at **Day 5** (mentioning the applicant, noting 2 days remain before auto-cancel, and keeping the thread alive); automatically cancelled at **Day 7** (treated as **User Cancellation**, freeing the waitlist slot, updating the Index Board and Open Dashboard counts, archiving/deleting the card, and deleting the thread).
4. Admins can still click `Accept`, `Reject`, or `Set Position` on a card while it is in `Waitlist Pending Confirmation` (overriding with `Accept` or `Reject` disables the pending opt-in prompt buttons).

---

## 9. Waitlist Management (Up to 100 Users per Guild)

### Waitlist Index Board & In-Place Cards
- Each guild's **Waitlist Channel** has a pinned **Waitlist Index Board** listing all waitlisted applicants in exact sorted order `1..N`, paginated for up to **100** users.
- Each entry displays `#position`, character name (when captured on the application or via `/application waitlist`) / Discord display name, a pending tag if still awaiting applicant confirmation, and a direct jump link to that applicant's card in the channel.
- Individual Waitlist cards stay in place in the channel (showing `Status: Waitlisted` or `Waitlisted (Pending Confirmation)` without a stale position badge in the card body).

### Reordering (`Set Position` Button)
1. Admin clicks **`Set Position`** on a Waitlist card -> modal asks for a target position (`1` through `N`, where `N` is the current waitlist length).
2. Validates `1 <= new_position <= N` (rejecting invalid or out-of-range inputs privately).
3. Shifts intermediate applicants cleanly:
   - Moving up (e.g. `#4 -> #2`): shifts `#2` to `#3` and `#3` to `#4`, leaving `#1` unchanged.
   - Moving down (e.g. `#2 -> #4`): shifts `#3` to `#2` and `#4` to `#3`, leaving `#1` unchanged.
4. Immediately refreshes the Waitlist Index Board and confirms the move privately to the admin.

### Applicant Position Visibility, Thread Lifecycle & Waitlist Status Channel
- **Waitlist Status Channel (`#waitlist-status`):** Confirmed `Waitlisted` applicants check their live waitlist status and position on demand by clicking **`Check Waitlist Status`** in the server's readonly **Waitlist Status Channel** (always reflecting live DB positions and the guild's current **Show Waitlist Position** setting, with no stale thread edits needed).
- **7-Day Waitlist Thread Auto-Deletion:**
  - Confirmed `Waitlisted` application threads are scheduled for automatic deletion **7 days** after joining the waitlist (no 5-day keepalive is sent to confirmed `Waitlisted` threads).
  - On-demand admin **`Chat`** threads created from a Waitlist Card also auto-delete after **7 days of inactivity** (checking the latest thread message timestamp so active conversations are not deleted prematurely).
  - Whenever a `Waitlisted` thread is deleted (at Day 7 or manually in Discord), the Waitlist Card stays in the Waitlist Channel and its **`Chat`** button reverts from a Link button to the interactive on-demand **`Chat`** Action button.
- **`Waitlist Pending Confirmation` & `Open` threads:**
  - While in `Waitlist Pending Confirmation`, the applicant's thread stays open (Day 5 pinging reminder, Day 7 auto-cancel) and displays their pending position + **`Check Position`** button when **Show Waitlist Position** is enabled. Toggling **Show Waitlist Position** ON or OFF (as well as `Set Position` or waitlist removals when `<= 25` pending rows shift) triggers a background refresh of affected `Waitlist Pending Confirmation` threads for that guild.
  - Unreviewed **`Open`** applications continue receiving a **non-pinging** status update every **5 days** to confirm their application is still open and keep the thread alive before Discord's 7-day auto-archive limit.

---

## 10. Bypass and Migration Commands (`/application accept` & `/application waitlist`)

### `/application accept`
- **Command:** `/application accept user:<Member> guild:<GuildName> [note:<str>]`
- **Access & Validation:**
  - Admin-only, server channels only; `guild` offers admin-only autocomplete of the server's configured guilds.
  - Rejects bots/system accounts and users not currently in the server.
  - **Allows** running even if the guild is currently `Paused` or `Incomplete` (skipping Welcome/Archive if unset), and **allows** targeting users who currently hold a **Blocked Role**, an active **`/timeout`**, or a previous `Accepted` application.
- **Behavior (executes immediately, no confirmation preview):**
  - Skips all pre-application requirements (timezone, ClassicRank character, minimum level, preferred name) and application questions.
  - Runs the exact same Accept side effects: applies Accept add/remove roles (plus removes the server **Waitlist Role** if bypassing a confirmed `Waitlisted` user with no other active waitlists; partial-failure warnings if any role fails), applies the server nickname rename **if** bypassing an existing application that already has a preferred name snapshot (using `<character_name> | <preferred_name>` if a character snapshot also exists, or `<preferred_name>` otherwise; warns admin if nickname update fails, and skips renaming if no preferred name is on file), and posts the Welcome message in the Welcome Channel (if configured, failing silently if the channel post fails). If no character snapshot or preferred name is on file, `{character}` and `{preferred_name}` collapse cleanly (without looking up `/characters`); if bypassing an application that already has them, they render normally.
  - **Existing submitted application (`Open`, `Waitlist Pending Confirmation`, or `Waitlisted`) for that guild:** Transitions it to `Accepted`, compacts the waitlist and updates the Waitlist Index Board if waitlisted, updates Open Dashboard counts, handles thread notice/deletion identically to card-based `Accept` (unarchiving an existing thread for 7-day deletion, or creating a 7-day notice thread only when no thread and no Welcome Channel exist), and moves the card (preserving its submitted Q&A, `.txt` attachment, any `Waitlist Note`, and `Chat` while a thread is alive) to the Archive Channel marked `Accepted (Bypassed by @admin)` with optional `note` (or deletes the card if Archive Channel is unset).
  - **Existing unsubmitted `Draft` for that guild:** Transitions the `Draft` to `Accepted` (discarding partial draft answers), and if its thread still exists, disables thread buttons and posts an acceptance notice in the thread (pinging only if no Welcome Channel is configured; leaving thread unlocked for **7 days** before deletion; if the draft thread was manually deleted in Discord, skips thread recreation when Welcome Channel is configured or omits `Chat` on failure), and posts a compact `Accepted (Bypassed by @admin)` card (with Discord user link, optional timezone / confirmed character / preferred name if already set, acting admin, timestamp, optional `note`, and `Chat` while the thread is alive) to the Archive Channel if configured.
  - **No active application for that guild:** Records a bypassed acceptance and posts a compact `Accepted (Bypassed by @admin)` card (with Discord user link, optional timezone if already set, acting admin, timestamp, and optional `note`; no thread created and no `Chat` button) to the Archive Channel if configured.

### `/application waitlist` (Manual Waitlist / Migration)
- **Command:** `/application waitlist user:<Member> guild:<GuildName> [character_name:<str>] [preferred_name:<str>] [note:<str>]`
- **Access & Validation:**
  - Admin-only, server channels only; `guild` offers admin-only autocomplete of the server's configured guilds.
  - Rejects bots/system accounts and users not currently in the server.
  - Requires waitlisting to be enabled for that guild (guild **Waitlist Channel**, server **Waitlist Status Channel**, and server **Waitlist Role** all configured) and waitlist size `< 100`.
  - Rejects cleanly if the user already has a `Waitlist Pending Confirmation` or `Waitlisted` application for that guild (reporting their current waitlist position).
  - **Allows** running even if the guild is currently `Paused` or `Incomplete` (as long as the 3 waitlist settings are configured), and **allows** targeting users who currently hold a **Blocked Role** or an active **`/timeout`**.
- **Optional Fields:**
  - **`character_name`** *(optional, 1 to 25 chars, single-line normalized)*: Stored as an unverified character name snapshot (no ClassicRank lookup or `/characters` registration required, so bulk waitlist migrations are never blocked by ClassicRank availability or character ownership conflicts). If transitioning an existing `Open` or `Draft` application that already has a verified ClassicRank character snapshot matching `character_name` (case-insensitively), the verified ClassicRank snapshot is preserved rather than overwritten. Displayed on the Waitlist Index Board, Waitlist Card (without ClassicRank stats/attribution when unverified), Welcome/Rejection `{character}` placeholder, and `<character_name> | <preferred_name>` Accept nickname.
  - **`preferred_name`** *(optional, 1 to 17 chars, single-line normalized)*: Stored as the application's preferred name snapshot. Displayed on the Waitlist Card, Welcome/Rejection `{preferred_name}` placeholder, and Accept nickname.
  - **`note`** *(optional, up to 1,000 chars)*: Internal admin **Waitlist Note** displayed on the Waitlist Card and preserved on the Archived card (separate from Accept `Note` and Reject `Reason`).
- **Behavior (executes immediately, no confirmation preview):**
  - Appends the user directly to the end of the waitlist (`#(N + 1)`) in confirmed **`Waitlisted`** state (skipping prerequisites, questions, and waitlist opt-in confirmation), snapshots the user's existing global timezone if not already captured on the application, assigns the server **Waitlist Role** (recording the granted role ID on the application and warning the admin on partial role failure without rolling back), and updates the Waitlist Index Board and Open Applications Admin Dashboard counts.
  - **Existing `Open` application for that guild:** Transitions it directly to confirmed `Waitlisted` (preserving its submitted Q&A, `.txt` transcript, and existing snapshots, while filling/updating `character_name`, `preferred_name`, and `note` if supplied). If its thread still exists, disables any active edit prompt, updates the thread Status Card to `Waitlisted` (directing them to `<#waitlist-status>`, noting 7-day auto-deletion, and keeping `Edit Answers` when `>= 1` submitted question and `Cancel Application` while the thread is open), schedules the thread for deletion in **7 days**, and moves the card to the Waitlist Channel marked `Waitlisted (Manually Added by @admin)` with a `Chat` Link button. If the `Open` thread was manually deleted in Discord (`404`), skips thread recreation, clears the thread pointer, and renders the interactive on-demand `Chat` Action button on the Waitlist Card.
  - **Existing `Draft` application for that guild:** Transitions it directly to confirmed `Waitlisted` (discarding partial draft answers; preserving already-confirmed timezone/character/preferred name snapshots unless overridden by command options). If its thread still exists, disables draft controls in the thread, posts a waitlist confirmation notice pointing to `<#waitlist-status>`, schedules the thread for deletion in **7 days**, and posts a compact Waitlist Card (`Waitlisted (Manually Added by @admin)`, `Chat` Link button while the thread is alive) in the Waitlist Channel. If the `Draft` thread was manually deleted in Discord (`404`), skips thread recreation, clears the thread pointer, and renders the on-demand `Chat` Action button.
  - **No active application for that guild:** Creates a manually waitlisted record (`Waitlisted (Manually Added by @admin)`, no thread created, no Q&A / `.txt`, snapshotting existing global timezone if set), and posts a compact Waitlist Card in the Waitlist Channel with `Accept`, `Reject`, `Set Position`, and the interactive on-demand **`Chat`** Action button.

---

## 11. Cancellation, Member Departure & Scheduled Cleanup

### User Cancellation (`Cancel Application` & `Leave Waitlist` Buttons)
- **While in Draft:** Cancels immediately and deletes the private thread (no archive card posted).
- **While Open or Waitlist Pending Confirmation:** Prompts for confirmation, then transitions to `User Cancelled`, removes from waitlist and updates the Waitlist Index Board if pending, updates Open Dashboard counts, moves the card to the Archive Channel (or deletes it if Archive Channel is unset), and deletes the thread immediately.
- **While Confirmed `Waitlisted` (via thread `Cancel Application` or `#waitlist-status` `Leave Waitlist`):** Prompts for ephemeral confirmation, then transitions to `User Cancelled`, removes from waitlist and compacts remaining positions, removes the server **Waitlist Role** (if the user has no remaining `Waitlisted` applications in other guilds), updates the Waitlist Index Board and Open Dashboard counts, moves the Waitlist Card to the Archive Channel (or deletes it if Archive Channel is unset), and deletes any still-open thread immediately.

### Member Leaving the Discord Server
When an applicant leaves the server (detected live or reconciled on startup/daily maintenance if the bot was offline):
- **Draft:** Treated as `User Cancelled` and thread deleted (no archive card).
- **Open, Waitlist Pending Confirmation, or Waitlisted:** Treated as `User Cancelled (Left Server)`, waitlist compacted and Index Board updated if waitlisted, Open Dashboard counts updated, card moved to the Archive Channel (or deleted if Archive Channel is unset), and any open thread deleted immediately.
- **Accepted or Rejected (thread still alive within 7-day window):** Thread deleted immediately (and `Chat` removed from archived card); archived card remains intact.

### Scheduled Daily Cleanup & Health Checks
1. **Offline departure reconciliation:** Checks whether active / 7-day `Accepted` or `Rejected` applicants are still in the server and runs member-departure cleanup for any who left while the bot was offline.
2. **Active thread existence & cleanup (`Open`, `Waitlist Pending Confirmation`, `Waitlisted`):**
   - For **`Open`** and **`Waitlist Pending Confirmation`** applications of current server members: verifies each thread still exists in Discord; if manually deleted, recreates a fresh private thread, adds the applicant, posts their current status / opt-in card, updates the Admin Card's `Chat` link, and refreshes displayed pending waitlist position where enabled.
   - For **`Waitlisted`** applications: having no thread is normal once the 7-day window expires; if an open `Waitlisted` thread (or on-demand `Chat` thread) was manually deleted early in Discord, clears the thread link and reverts the Waitlist Card's `Chat` button to the on-demand Action button rather than recreating the thread.
   - For **`Draft`** applications whose thread was manually deleted in Discord: marks the `Draft` `User Cancelled` with no archive card rather than recreating it, so the applicant starts fresh if they apply again.
3. **Abandoned draft threads:** Unsubmitted `Draft` applications inactive for **7 days** are treated as `User Cancelled` and their threads are deleted (no archive card).
4. **Unanswered waitlist opt-in prompts:** Reminder sent at **Day 5** (mentioning the applicant, keeping the thread alive, and warning 2 days remain); auto-cancelled at **Day 7** as `User Cancelled` (freeing the waitlist slot, updating the Index Board and Open Dashboard counts, archiving/deleting the card, and deleting the thread).
5. **`Open` 5-day thread keepalive:** Every **5 days**, active **`Open`** threads receive a **non-pinging** status update confirming their application is still open and awaiting review and noting it also keeps the thread alive. (Confirmed `Waitlisted` threads do not receive 5-day keepalives because they auto-delete at Day 7.)
6. **`Waitlisted`, `Accepted`, and `Rejected` 7-day thread deletion:**
   - **Confirmed `Waitlisted` threads (initial application threads and on-demand admin `Chat` threads):** Deleted **7 days** after joining the waitlist (or **7 days of inactivity** based on the latest thread message timestamp, so active conversations are spared). Upon deletion, clears the thread pointer and edits the Waitlist Card in place to flip `Chat` from a Link button back to the on-demand Action button.
   - **`Accepted` and `Rejected` threads:** Deleted **7 days** after the decision (removing `Chat` from the archived card if archived) while keeping any archived card permanently.
7. **Guild Removed threads & role cleanup:** Active threads left open when a guild is removed or config is reset are **not** auto-deleted by the bot (allowing admins to follow up or redirect users manually). Any interrupted `Guild Removed` card archiving, thread notices, or Waitlist Role removals resume automatically on startup/daily maintenance.

---

## 12. Behavioral Guarantees & Edge Cases

- **Survives bot restarts:** Active drafts, submitted applications, waitlist order, interactive buttons, and scheduled 5-day/7-day timers continue working seamlessly across bot restarts.
- **Concurrent admin actions:** If two admins click Accept/Waitlist/Reject/Set Position on the same application simultaneously, only one succeeds and the second receives a clear notice that the application was already updated (no duplicate role changes, duplicate archive cards, or corrupted waitlist ranks).
- **Historical integrity:** Editing or deleting a guild's questions later (or a player renaming/hiding their character on ClassicRank, or removing a guild from applications) never alters or destroys existing archived application cards or `.txt` transcripts.
- **Mention safety:** Configured welcome and rejection templates only mention the applicant via `{user}` and never trigger `@everyone`, `@here`, or arbitrary role pings.
- **Graceful handling of missing channels/messages/permissions:** Manually deleted cards, threads, or channels and missing Discord permissions do not corrupt application state or block other guilds. Partial role failures warn the admin; Welcome Channel and Archive Channel delivery failures fail silently (logged server-side) while still deleting old Open/Waitlist cards cleanly. (Note: in v1, a deleted bound stateful channel cannot be rebound in place; admins remove the guild or reset applications config to rebind, while `Welcome Channel` and `Waitlist Role` can be reassigned or cleared in place.)

---

## 13. Deferred / Future Enhancements

- **Configurable nickname format template:** Allowing guilds to configure a custom nickname template applied on acceptance (v1 uses fixed `<character_name> | <preferred_name>`, or `<preferred_name>` when no character snapshot is present).
- **Global preferred name setting:** Storing a user's preferred name globally across servers and features so it can be reused in future applications and other bot features (such as Daily Level-Up announcements).
- **Custom launcher card image:** Allowing admins to attach an optional custom image/thumbnail to a guild's Landing Channel launcher card without relying on ClassicRank emblem assets.
- **Preventing existing/accepted members from re-applying:** Optionally blocking users who already hold a guild's Accept role(s) (or appear on the guild roster once Unified Guild Registry is available) from starting a new application for that guild.
- **In-place stateful channel reassignment:** Allowing admins to rebind Landing, Waitlist Status, Open, Waitlist, Archive, or Threads Parent channels (including recovering from deleted channels) without removing the guild or resetting applications config.
- **Contact an Admin flow:** Allowing servers to register a point-of-contact admin/role so applicants who run into issues during onboarding (such as a character ownership conflict) can reach an admin directly from their application thread.
- **Unified Guild Registry:** Registering a Windia ClassicRank guild once per server and attaching Guild Roster Watch, Guild Applications, and future roster management modules to that shared guild record.

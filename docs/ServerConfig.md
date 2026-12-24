# Server Configuration Guide

Server admins can view, customize, and reset **grouchibot**'s per-server settings directly inside Discord, with no terminal access or manual ID copying required.

---

## Who Can Configure the Bot?

All `@grouchibot config` commands must be run in a **server channel** (they cannot be used in Direct Messages).

Who counts as an admin depends on whether custom **Admin Roles** are configured:

- **Default (no Admin Roles set):** Anyone with Discord's **Moderate Members** (Timeout Members) or **Administrator** permission can configure the bot (and use admin commands like `/fame set` and `@grouchibot profile`).
- **When Admin Roles are set:** **Only** members who have at least one of the configured Admin Roles can run admin commands; even members with Discord's `Administrator` permission must hold one of those roles.

> **Tip:** If you change the bot's server nickname (via `@grouchibot profile set nick`), mention it by its current server name when running mention commands. Also, if you make a typo, editing your message within **15 minutes** automatically re-runs the command.

---

## Commands

Mention the bot followed by `config`. Commands are case-insensitive.

| Command | Aliases | What it does |
| :--- | :--- | :--- |
| `@grouchibot config` | *(none)* | Shows the command usage tree and brief descriptions. |
| `@grouchibot config show` | `view` | Displays a vertical summary of your server's current settings (plus compact Daily Level-Up and Guild Roster Watch status lines). |
| `@grouchibot config edit` | `ui` | Opens an interactive editor card to change core server settings. |
| `@grouchibot config reset` | *(none)* | Prompts for confirmation, then resets core server settings to defaults (does **not** touch Daily Level-Up or Guild Roster Watch settings). |
| `@grouchibot config dailylevelup` | `levelup` | Shows the Daily Level-Up configuration subcommand tree. |
| `@grouchibot config dailylevelup show` | `view` | Shows the server's Daily Level-Up status, channel, allowed roles, and message. |
| `@grouchibot config dailylevelup edit` | `ui` | Opens an interactive editor card for Daily Level-Up settings and card preview. |
| `@grouchibot config dailylevelup reset` | *(none)* | Prompts for confirmation, then clears only Daily Level-Up settings. |
| `@grouchibot config guildrosterwatch` | `guildwatch` | Shows the Guild Roster Watch configuration subcommand tree. |
| `@grouchibot config guildrosterwatch show` | `view` | Shows the server's Guild Roster Watch status, channel, and registered guilds (`N/10`). |
| `@grouchibot config guildrosterwatch edit` | `ui` | Opens an interactive editor card for Guild Roster Watch settings. |
| `@grouchibot config guildrosterwatch reset` | *(none)* | Prompts for confirmation, then clears only Guild Roster Watch settings. |

---

## Configurable Settings

| Setting | Default | Description |
| :--- | :--- | :--- |
| **Embed Color** | `aqua` (`#00FFFF`) | Accent color used on the bot's embeds, cards, leaderboards, and config panels. |
| **Admin Roles** | None *(uses Discord perms)* | Roles allowed to run admin commands (up to 25 roles). |
| **Blocked Roles** | None | Roles blocked from interacting with the bot across commands, interactive controls, and fame reactions (up to 25 roles). |
| **Party Divider Role** | Not set *(default position)* | Optional divider role under which newly created `Party-<alias>` roles are positioned (must sit below the bot's highest role). |
| **Fame Emoji (+1)** | Not set *(defaults to `👍` on `@grouchibot fame`; 24h general reactions disabled)* | Emoji used for reaction join-ins on `@grouchibot fame` messages (defaults to `👍` when unset) and for silently giving `+1` fame on user messages sent within the last 24 hours. |
| **Defame Emoji (-1)** | Not set *(disabled)* | Emoji that silently gives `-1` fame when someone reacts to a message sent within the last 24 hours. |

### Available Embed Colors

- `aqua` (`#00FFFF`) *(default)*
- `blue` (`#3498DB`)
- `blurple` (`#5865F2`)
- `gold` (`#F1C40F`)
- `green` (`#2ECC71`)
- `orange` (`#E67E22`)
- `pink` (`#EB459F`)
- `purple` (`#9B59B6`)
- `red` (`#ED4245`)
- `teal` (`#1ABC9C`)
- `yellow` (`#FEE75C`)
- `grey` (`#95A5A6`)
- `white` (`#FFFFFF`)
- `black` (`#000000`)

---

## Using the Interactive Editor (`@grouchibot config edit`)

Running `@grouchibot config edit` (or `@grouchibot config ui`) posts a vertical editor card displaying your current settings and controls:

1. **Embed Color dropdown:** Select any of the 14 preset colors. The setting saves immediately and updates the editor card's accent color right away.
2. **Admin Roles dropdown:** Search and select up to 25 server roles.
   - Selecting roles here **never pings** anyone in the server and works even if a role is not mentionable.
   - Deselecting all roles clears the custom list and falls back to Discord's `Moderate Members` / `Administrator` permission.
   - If a previously saved role was later deleted from Discord, `config show` labels it as `Deleted role (<id>)` and it is automatically excluded from the dropdown.
3. **Blocked Roles dropdown:** Search and select up to 25 server roles whose members cannot interact with **grouchibot**.
   - Selecting roles here **never pings** anyone in the server.
   - Members holding any Blocked Role are denied across slash commands, autocomplete, mention commands (auto-deleting generic reply after 10 seconds), interactive buttons/modals, and fame reactions (silently ignored), even if they have Discord admin permissions.
   - Deselecting all roles clears the blocklist (`None`).
   - If a previously saved role was later deleted from Discord, `config show` labels it as `Deleted role (<id>)` and it is automatically excluded from the dropdown.
4. **Party Divider Role dropdown:** Search and select a single server role under which **newly created** `Party-<alias>` roles will be placed.
   - Clearing the selection resets the setting to `Not set` (new party roles use Discord's default position).
   - `@everyone` and roles at or above the bot's highest role are rejected because Discord does not allow positioning roles there.
   - Existing party roles are not repositioned when this setting changes.
5. **Edit Fame Emoji / Edit Defame Emoji buttons:**
   - Clicking either button switches the card to **emoji-picking mode**, showing only the emoji field you are editing.
   - Click Discord's **Add Reaction** button on that card and pick any standard Unicode emoji or custom emoji from **this server** using Discord's full emoji picker.
   - Once you react, the bot saves the emoji, tries to remove your reaction from the card (if it has **Manage Messages** permission; if not, your setting still saves), and returns to the full editor.
   - Click **Clear Emoji** to unset that emoji (`Not set`), or **Cancel** to go back without making changes. *(**Clear Emoji** is disabled when the emoji is already unset.)*
6. **Reset All button:** Opens a private confirmation prompt (`Confirm Reset` / `Cancel`). Confirming resets all six settings to defaults and refreshes the editor card.
7. **Done button:** Closes the editor and disables all buttons and dropdowns.

---

## Resetting Configuration (`@grouchibot config reset`)

Running `@grouchibot config reset` shows a summary of your current core settings alongside the defaults they will revert to:

- Click **Confirm Reset** to reset Embed Color to `aqua`, Admin Roles to `None`, Blocked Roles to `None`, Party Divider Role to `Not set`, and both Fame/Defame Emojis to `Not set`.
- Click **Cancel** to abort without changing anything.
- **Daily Level-Up and Guild Roster Watch settings are kept separate:** `@grouchibot config reset` does not clear your Daily Level-Up or Guild Roster Watch settings. Use `@grouchibot config dailylevelup reset` or `@grouchibot config guildrosterwatch reset` (or **Reset** inside their respective editors) when you only want to reset one of those features.

---

## Daily Level-Up Announcements (`@grouchibot config dailylevelup`)

Server admins can configure daily `00:00 UTC` level-up summary posts using `@grouchibot config dailylevelup` (alias: `levelup`). See the [Daily Level-Up Announcements Guide](DailyLevelUp.md) for how character tracking, pagination, and scheduling work.

Running `@grouchibot config dailylevelup edit` (or `ui`) opens a dedicated interactive card with:

1. **Announcement Channel dropdown:** Select a text channel, announcement channel, or thread (or clear it to disable posting). The editor warns you if the bot lacks **Send Messages** (or **Send Messages in Threads**), **Embed Links**, or **Attach Files** in that channel.
2. **Allowed Roles dropdown:** Select up to **25** roles whose members are eligible for the daily post (including `@everyone` if you want all members included).
   - Both a channel **and** at least one allowed role are required for daily posts to be **Active**. If one is missing, the card displays an **Incomplete** status note.
3. **Edit Message button:** Opens a modal to set a custom greeting (up to 500 characters, supporting standard and server emojis) or clear it back to `"Gz to our guildies who've leveled up"`.
4. **Preview button:** Renders an ephemeral preview of today's live level-up card (or labeled sample rows if nobody leveled up yet today) using your server's embed color and custom message without posting to the channel or recording a daily post.
5. **Reset button:** Prompts for ephemeral confirmation and clears only Daily Level-Up settings (disabling daily posts without affecting core server settings).
6. **Done button:** Closes the editor and disables its controls.

---

## Guild Roster Watch (`@grouchibot config guildrosterwatch`)

Server admins can configure daily `00:00 UTC` Windia guild departure notices using `@grouchibot config guildrosterwatch` (alias: `guildwatch`). See the [Guild Roster Watch Guide](GuildRosterWatch.md) for how baseline capture, departure diffs, `404` guild notices, and scheduling work.

> **Note:** This feature requires ClassicRank API read access configured on the bot host. When unconfigured, all `@grouchibot config guildrosterwatch` commands reply with `This feature is currently disabled.` and `@grouchibot config show` displays `Currently disabled.`

Running `@grouchibot config guildrosterwatch edit` (or `ui`) opens a dedicated interactive card with:

1. **Announcement Channel dropdown:** Select a text channel, announcement channel, or thread (or clear it to disable posting). The editor warns you if the bot lacks **View Channel**, **Send Messages** (or **Send Messages in Threads**), or **Embed Links** in that channel.
2. **Registered Guilds (`N/10`):** Lists each watched Windia guild on its own row with a **Remove** button that immediately removes that guild and refreshes the card (no extra confirmation prompt).
3. **Register Guild button:** Opens a modal to enter an exact in-game Windia guild name (disabled once 10/10 guilds are registered). Found guilds open a 60-second ephemeral confirmation card showing guild details and ClassicRank attribution before saving the initial baseline roster; `404` lookups list up to 5 close-match suggestions.
4. **Reset button:** Prompts for ephemeral confirmation and clears only Guild Roster Watch settings (leaving core server settings and Daily Level-Up settings untouched).
5. **Done button:** Closes the editor and disables all controls.

---

## Validation & Safeguards

### Caller-Only Controls
Only the admin who ran `config edit` or `config reset` can interact with its buttons, dropdowns, or reaction picker. If someone else clicks a control, they receive a private error message and nothing changes.

### Live Permission Checks
Permissions are re-checked every time you click a button, change a dropdown, or add a reaction in the emoji picker, not just when you first ran the command.

### Self-Lockout Protection
The bot will block any **Admin Roles** change or **Reset** that would immediately remove your own admin access. Common examples:
- Removing or replacing custom Admin Roles so you no longer hold any remaining role **and** you lack Discord's `Moderate Members` / `Administrator` permission.
- Adding the **first** custom Admin Role when you do not hold that role yourself, even if you have Discord's `Administrator` permission (because setting any custom role turns off the Discord permission fallback).
- Clearing all roles or running **Reset** when you only had access through a custom Admin Role and do not have Discord `Moderate Members` / `Administrator` permission.

> **Tip:** Make sure you hold at least one of the Admin Roles you are adding (or grant yourself that role first) before saving!

### Blocked Roles Rules
- **No overlap with Admin Roles:** A role cannot appear in both **Admin Roles** and **Blocked Roles**. Remove it from the other list before adding it.
- **No self-blocking:** You cannot add a role to **Blocked Roles** if you currently hold that role yourself.
- **No `@everyone` or party roles:** `@everyone` and roles managed by server parties (`Party-<alias>`) cannot be added to **Blocked Roles**.

### Party Divider Role Hierarchy
- The selected divider role cannot be `@everyone` and must sit strictly **below** the bot's highest role in **Server Settings → Roles** so the bot can position newly created party roles underneath it.

### Emoji Rules
- **This server only:** Custom emojis must belong to the current server (external custom emojis from other servers, even with Discord Nitro, are rejected so all server members can react with them).
- **Must be distinct:** Your Fame (+1) and Defame (-1) emojis cannot be the same emoji (including visually identical variants like `⭐` and `⭐️`).
- **Inline retry:** If you react with an external or duplicate emoji during emoji picking, the bot removes that reaction, displays a warning on the card, and lets you immediately try another reaction without restarting.

---

## Timeouts

| Flow | Timeout | What happens on timeout |
| :--- | :--- | :--- |
| **Interactive Editor (`config edit`)** | **5 minutes** of inactivity | Controls are disabled and the card updates to **Server Configuration Editor (Timed Out)**. Interacting with controls resets the timer. |
| **Emoji Reaction Picker** | **60 seconds** | Returns to the main editor card with *"Timed out waiting for a reaction. No emoji changes were made."* Invalid reactions do **not** reset the 60-second clock. |
| **Reset Confirmation (`config reset`)** | **60 seconds** | Buttons are disabled and the card updates to **Reset Timed Out**. No changes are made. |
| **Guild Registration Confirmation (`config guildwatch edit`)** | **60 seconds** | Buttons are disabled and the card updates to **Registration Timed Out**. No guild is added. |

---

## Common Messages & Troubleshooting

| Message | Why it happened / What to do |
| :--- | :--- |
| `This command can only be used within a server.` | Run the command in a server text channel instead of Direct Messages. |
| `You do not have permission to use this command.` | You need a configured Admin Role, or (if none are set) Discord's `Moderate Members` or `Administrator` permission. |
| `Only the admin who ran this command can use these controls.` | You clicked someone else's editor or reset prompt. Run `@grouchibot config edit` or `@grouchibot config reset` yourself. |
| `Cannot apply this change because it would remove your own admin access...` | Ensure you hold at least one role in the new Admin Roles list (or have `Moderate Members` / `Administrator` when clearing roles or resetting). |
| `Cannot add <role> to admin roles because it is in the role blocklist...` / `Cannot add <role> to blocked roles because it is configured as an admin role...` | **Admin Roles** and **Blocked Roles** cannot overlap. Remove the role from the other list first. |
| `Cannot add <role> to blocked roles because you currently hold it...` | Remove that role from yourself first, or avoid blocking roles you hold. |
| `Cannot add @everyone to blocked roles...` / `Cannot add <role> to blocked roles because it is managed by a server party.` | Select a custom non-party role instead of `@everyone` or a `Party-<alias>` role. |
| `Cannot use @everyone as the party divider role...` | Pick a custom divider role instead of `@everyone`. |
| `Cannot set <role> as the party divider role because it is at or above my highest role...` | Move the bot's highest role above the divider role in **Server Settings → Roles**, then select the divider role again. |
| `Custom emoji ... is not from this server.` | Pick a standard Unicode emoji or a custom emoji uploaded to this server. |
| `fame_emoji_id and defame_emoji_id must be different` | Choose a different emoji than the one already used for Fame or Defame. |
| `This feature is currently disabled.` | Shown on `@grouchibot config guildrosterwatch` (`guildwatch`) commands when ClassicRank API access is not configured on the bot host. |
| `Unable to start the reaction picker here. Please run config edit again in a server text channel.` | The editor could not attach a reaction listener to the message. Run `@grouchibot config edit` again in a regular server text channel where reactions are enabled. |
| `Something went wrong...` / `Failed to verify...` / `Failed to save...` | The bot's database is unavailable or encountered a temporary error. Wait a moment and try again, or contact the bot host. |
| `No command called "..." found.` | Check the spelling after `@grouchibot`, or run `@grouchibot config` to see valid subcommands. |
| **Can't add reactions in the channel?** | Make sure both you and the bot have **Add Reactions** and **Read Message History** permissions in the channel, or run `@grouchibot config edit` in another channel where reactions are allowed. |

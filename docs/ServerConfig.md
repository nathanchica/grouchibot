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

Mention the bot followed by `config` (or its alias `settings`). Commands are case-insensitive.

| Command | Aliases | What it does |
| :--- | :--- | :--- |
| `@grouchibot config` | `settings` | Shows the command usage tree and brief descriptions. |
| `@grouchibot config show` | `view` | Displays a vertical summary of your server's current settings. |
| `@grouchibot config edit` | `ui` | Opens an interactive editor card to change settings. |
| `@grouchibot config reset` | *(none)* | Prompts for confirmation, then resets all settings to defaults. |

---

## Configurable Settings

| Setting | Default | Description |
| :--- | :--- | :--- |
| **Embed Color** | `aqua` (`#00FFFF`) | Accent color used on the bot's embeds, cards, leaderboards, and config panels. |
| **Admin Roles** | None *(uses Discord perms)* | Roles allowed to run admin commands (up to 25 roles). |
| **Blocked Roles** | None | Optional roles blocked from interacting with the bot across commands, autocomplete, buttons/modals, and reaction fame (up to 25 roles). |
| **Fame Emoji (+1)** | Not set *(disabled)* | Emoji that silently gives `+1` fame when someone reacts to a message sent within the last 24 hours. |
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
3. **Blocked Roles dropdown:** Search and select up to 25 server roles (for example, an `Unverified` role).
   - Selecting roles here **never pings** anyone in the server and works even if a role is not mentionable.
   - Deselecting all roles clears the blocked role list (`None`).
   - Any member holding at least one configured blocked role is prevented from interacting with **grouchibot** (slash commands, autocomplete, mention commands including edits, interactive buttons/modals, and reaction-based fame), matching [Bot Timeout](Timeout.md) enforcement.
   - Existing party memberships are left untouched if a role is later added to the blocklist, though the member cannot interact with the bot while holding the blocked role.
   - If a previously saved role was later deleted from Discord, `config show` labels it as `Deleted role (<id>)` and it is automatically excluded from the dropdown.
4. **Edit Fame Emoji / Edit Defame Emoji buttons:**
   - Clicking either button switches the card to **emoji-picking mode**, showing only the emoji field you are editing.
   - Click Discord's **Add Reaction** button on that card and pick any standard Unicode emoji or custom emoji from **this server** using Discord's full emoji picker.
   - Once you react, the bot saves the emoji, tries to remove your reaction from the card (if it has **Manage Messages** permission; if not, your setting still saves), and returns to the full editor.
   - Click **Clear Emoji** to unset that emoji (`Not set`), or **Cancel** to go back without making changes. *(**Clear Emoji** is disabled when the emoji is already unset.)*
5. **Reset All button:** Opens a private confirmation prompt (`Confirm Reset` / `Cancel`). Confirming resets all settings to defaults and refreshes the editor card.
6. **Done button:** Closes the editor and disables all buttons and dropdowns.

---

## Resetting Configuration (`@grouchibot config reset`)

Running `@grouchibot config reset` shows a summary of your current settings alongside the defaults they will revert to:

- Click **Confirm Reset** to reset Embed Color to `aqua`, Admin Roles to `None`, Blocked Roles to `None`, and both Fame/Defame Emojis to `Not set`.
- Click **Cancel** to abort without changing anything.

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

### Blocked Role Self-Lockout & Enforcement
- **No self-blocking:** The bot blocks any **Blocked Roles** update that includes a role you currently hold. `@everyone` is automatically ignored if selected.
- **No Admin/Blocked overlap:** A role cannot be in both **Admin Roles** and **Blocked Roles** at the same time; remove it from one list before adding it to the other.
- **Blocked roles take precedence over admin access:** If a member holds a configured blocked role alongside a separate Admin Role (or Discord's `Moderate Members` / `Administrator` permission), the blocked role takes precedence and blocks them from all bot interactions until the blocked role is removed (or another admin updates Blocked Roles), matching [Bot Timeout](Timeout.md) enforcement.
- **Global enforcement:** Members holding any configured blocked role receive *"You do not have permission to interact with the bot."* (ephemerally on slash commands, buttons, and modals; auto-deleted after 10 seconds on mention commands; empty choices on autocomplete; and silently ignored on reaction fame).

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

---

## Common Messages & Troubleshooting

| Message | Why it happened / What to do |
| :--- | :--- |
| `This command can only be used within a server.` | Run the command in a server text channel instead of Direct Messages. |
| `You do not have permission to use this command.` | You need a configured Admin Role, or (if none are set) Discord's `Moderate Members` or `Administrator` permission. |
| `Only the admin who ran this command can use these controls.` | You clicked someone else's editor or reset prompt. Run `@grouchibot config edit` or `@grouchibot config reset` yourself. |
| `Cannot apply this change because it would remove your own admin access...` | Ensure you hold at least one role in the new Admin Roles list (or have `Moderate Members` / `Administrator` when clearing roles or resetting). |
| `Cannot apply this change because you currently hold one or more of the selected blocked roles...` | Remove yourself from the selected blocked role (or exclude that role from Blocked Roles) before saving. |
| `Cannot apply this change because a role cannot be in both Admin Roles and Blocked Roles...` | Remove the overlapping role(s) from Admin Roles or Blocked Roles first before adding them to the other list. |
| `You do not have permission to interact with the bot.` | You currently hold a role configured in this server's **Blocked Roles** list. Ask a server admin or complete server verification to remove the role. |
| `Custom emoji ... is not from this server.` | Pick a standard Unicode emoji or a custom emoji uploaded to this server. |
| `fame_emoji_id and defame_emoji_id must be different` | Choose a different emoji than the one already used for Fame or Defame. |
| `Unable to start the reaction picker here. Please run config edit again in a server text channel.` | The editor could not attach a reaction listener to the message. Run `@grouchibot config edit` again in a regular server text channel where reactions are enabled. |
| `Something went wrong...` / `Failed to verify...` / `Failed to save...` | The bot's database is unavailable or encountered a temporary error. Wait a moment and try again, or contact the bot host. |
| `No command called "..." found.` | Check the spelling after `@grouchibot`, or run `@grouchibot config` to see valid subcommands. |
| **Can't add reactions in the channel?** | Make sure both you and the bot have **Add Reactions** and **Read Message History** permissions in the channel, or run `@grouchibot config edit` in another channel where reactions are allowed. |

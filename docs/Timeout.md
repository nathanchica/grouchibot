# Bot Timeout Guide

Server admins can temporarily block specific members from using **grouchibot**'s commands, buttons, and reaction fame directly inside Discord.

> **Note:** A **grouchibot timeout** only restricts interaction with **grouchibot**. It does **not** mute or time out the user in your Discord server itself — they can still chat in channels normally. To block everyone holding a specific role (such as an `Unverified` role), configure **Blocked Roles** in `@grouchibot config edit` instead (see the [Server Configuration Guide](ServerConfig.md)).

---

## Who Can Manage Timeouts?

All `@grouchibot timeout` commands must be run in a **server channel** (they cannot be used in Direct Messages).

Who counts as an admin follows your server's [Server Configuration](ServerConfig.md) settings:

- **Default (no Admin Roles set):** Anyone with Discord's **Moderate Members** (Timeout Members) or **Administrator** permission can run timeout commands.
- **When Admin Roles are set:** **Only** members who hold at least one configured Admin Role can run timeout commands; even members with Discord's `Administrator` permission must hold one of those roles.

> **Tip:** If you changed the bot's server nickname (via `@grouchibot profile set nick`), mention it by its current server name when running mention commands. Also, if you make a typo, editing your command message within **15 minutes** automatically re-runs it.

---

## Commands

Mention the bot followed by `timeout`. Commands are case-insensitive.

| Command | What it does |
| :--- | :--- |
| `@grouchibot timeout` | Shows the command usage tree and brief descriptions. |
| `@grouchibot timeout @user <time>` | Times out `@user` from using the bot for the given duration (1 minute to 5 years). |
| `@grouchibot timeout cancel @user` | Ends `@user`'s active timeout early. |
| `@grouchibot timeout list` | Shows a vertical list of all currently timed-out users and when their timeouts end. |

### Timing Out a User (`@grouchibot timeout @user <time>`)

Mention a server member followed by how long the timeout should last:

```text
@grouchibot timeout @Jake 15mins
@grouchibot timeout @Jake 3 days
@grouchibot timeout @Jake 1h 30m
```

- **Supported time formats:** Accepts shorthand and natural duration formats such as `15mins`, `3 days`, `1h 30m`, `2d4h`, `1.5 hours`, `1:30`, `2 weeks`, or `5 years`.
- **Duration limits:** Minimum **1 minute** (`1m`) and maximum **5 years** (`5y`).
- **Response:** The bot replies without pinging anyone:
  `@Jake has been timed out until <localized timestamp>.`
  *(Discord automatically displays the timestamp in each viewer's own local timezone.)*
- **Updating an existing timeout:** Running `@grouchibot timeout @user <new time>` while they are already timed out **overwrites** their current timeout with the new duration starting from now.
- **Mention or User ID recommended:** `@mention`ing the user or pasting their Discord user ID works reliably for any server member. Typing a plain username/nickname (wrapping names with spaces in quotes, e.g. `@grouchibot timeout "Jake Smith" 30m`) only checks cached members unless the **Server Members** intent is enabled.

### Canceling a Timeout Early (`@grouchibot timeout cancel @user`)

End someone's active timeout before it expires:

```text
@grouchibot timeout cancel @Jake
@grouchibot timeout cancel 123456789012345678
```

- You can `@mention` the user, type their username, or paste their Discord **user ID** (useful if the user already left the server).
- Replies `@Jake's timeout has been canceled.`, or `@Jake is not currently timed out.` if they do not have an active timeout.

### Viewing Active Timeouts (`@grouchibot timeout list`)

Displays an embed listing every currently timed-out user vertically, ordered from soonest to expire to latest:

- Shows each user's `@mention` (without pinging them) alongside the localized timestamp when their timeout ends, plus the total active count at the bottom.
- If nobody is timed out, displays `No users are currently timed out.`
- Shows up to **10 timeouts per page**:
  - **10 or fewer** active timeouts display cleanly with no pagination buttons.
  - **More than 10** active timeouts include **◀ Previous** and **Next ▶** buttons (showing `Page X of Y • N active timeouts` in the footer). Only the admin who ran `@grouchibot timeout list` can use those pagination controls, and the buttons disable automatically after **5 minutes** of inactivity.

---

## What Happens When a User Is Timed Out?

While a user's timeout is active, **grouchibot** blocks them across every bot feature in that server:

| Feature | What happens |
| :--- | :--- |
| **Slash commands** (`/time`, `/fame raise`, `/fame drop`, `/fame check`, `/fame board`, `/fame set`) | Blocked. The user sees a **private (ephemeral)** message visible only to them: *"You are timed out from using bot commands until \<localized timestamp\>."* |
| **Mention commands** (`@grouchibot fame`, `@grouchibot defame`, `@grouchibot config`, `@grouchibot profile`, `@grouchibot timeout`, including message edits within 15 minutes) | Blocked. Because Discord does not support private ephemeral replies on regular chat messages, the bot sends a non-pinging reply that **auto-deletes after 10 seconds**. |
| **Interactive buttons** (such as **Give fame** on `/fame raise` cards, or controls on open `config edit` / `config reset` panels) | Blocked. The user sees a **private (ephemeral)** timeout notice, and open config emoji pickers exit without saving changes. |
| **Reaction-based fame** (reacting with the server's configured Fame or Defame emoji) | Silently ignored — no fame points are added or removed. |

### Persistence & Expiration
- **Survives bot restarts:** Timeouts are saved with their exact end time, so bot restarts do not clear them.
- **Survives leaving and rejoining:** Leaving and rejoining the server does **not** remove a timeout.
- **Automatic expiration:** As soon as the timeout's end timestamp passes, the user can immediately use all bot features again without anyone needing to run `timeout cancel`.

---

## Rules & Safeguards

- **Bots cannot be timed out:** You cannot apply a bot timeout to **grouchibot** or any other bot account.
- **No self-timeout:** You cannot run `@grouchibot timeout` on yourself.
- **Admins can time out other admins:** Server admins *are* allowed to time out other admins. While timed out, that admin is blocked from all bot commands just like any other member — including **not** being able to run `@grouchibot timeout cancel` on themselves. Another admin must cancel their timeout early, or they must wait for it to expire.

---

## Common Messages & Troubleshooting

| Message | Why it happened / What to do |
| :--- | :--- |
| `This command can only be used within a server.` | Run timeout commands in a server text channel instead of Direct Messages. |
| `You do not have permission to use this command.` | You need a configured Admin Role, or (if none are set) Discord's `Moderate Members` or `Administrator` permission. |
| `Only the admin who ran this command can use these controls.` | You clicked someone else's `timeout list` pagination buttons. Run `@grouchibot timeout list` yourself. |
| `You are timed out from using bot commands until ...` | You currently have an active bot timeout. Wait until the shown timestamp or ask a server admin to cancel it. |
| `You cannot time out a bot.` | Bot accounts cannot be targeted by `@grouchibot timeout`. |
| `You cannot time out yourself.` | Target another server member instead of yourself. |
| `You cannot cancel your own timeout.` | Ask another server admin to run `@grouchibot timeout cancel @you`, or wait until it expires. |
| `Please specify a timeout duration (e.g. 15mins or 3 days).` | Include a duration after `@user`, such as `@grouchibot timeout @Jake 15mins`. |
| `Please include a time unit with ...` | Include a unit such as `m`, `mins`, `hours`, or `days` (for example, `15mins` instead of `15`). |
| `Timeout duration must be at least 1 minute.` / `Timeout duration cannot exceed 5 years.` | Choose a duration between `1 minute` and `5 years`. |
| `Could not understand duration ...` | Use a duration string like `15mins`, `3 days`, or `1h 30m` (calendar dates like `tomorrow` are not supported). |
| `Could not find server member ...` / `Unknown timeout subcommand or member ...` | Check the `@mention` or subcommand (`cancel`, `list`), or run `@grouchibot timeout` to view usage. |
| `... is not currently timed out.` | That user does not have an active timeout to cancel. |
| `Something went wrong. Please try again later.` | A temporary backend error occurred while verifying or updating timeout state. Wait a moment and try again. |

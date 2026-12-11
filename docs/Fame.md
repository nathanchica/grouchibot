# Fame System Guide

Server members can raise (`+1`) or drop (`-1`) fame for one another using **slash commands**, **mention commands**, **reaction join-ins** on `@grouchibot fame` messages, and **general message reactions**.

All fame commands must be run in a **server channel** (they cannot be used in Direct Messages). See the [Server Configuration Guide](ServerConfig.md) to customize Embed Color, Admin Roles, and Fame/Defame reaction emojis, and the [Bot Timeout Guide](Timeout.md) for timeout rules.

> **Tip:** If you changed the bot's server nickname (via `@grouchibot profile set nick`), mention it by its current server name when running mention commands. Also, if you make a typo on a mention command that failed validation, editing your message within **15 minutes** automatically re-runs it.

---

## Mention Commands (`@grouchibot fame` & `@grouchibot defame`)

Mention the bot followed by `fame` or `defame`. Commands are case-insensitive.

| Command | What it does |
| :--- | :--- |
| `@grouchibot fame` | Shows the usage embed for `@grouchibot fame`. |
| `@grouchibot fame @user...` | Raises fame by `+1` for 1–50 mentioned users, seeds the fame emoji reaction on your message, and replies with a plain non-pinging live-counter message. Any trailing text after the leading `@user` mentions is ignored. |
| `@grouchibot fame check @user` | Displays `@user`'s current fame profile embed (requires one explicit `@user` mention; bots/system accounts can also be checked, matching `/fame check`). |
| `@grouchibot fame board` | Displays the server's fame board graphic in descending order with each user's circular avatar, display name, current fame level, and past 7-day delta (takes no arguments). |
| `@grouchibot defame` | Shows the usage embed for `@grouchibot defame`. |
| `@grouchibot defame @user...` | Drops fame by `-1` for 1–50 mentioned users and replies with a plain non-pinging message. Any trailing text after the leading `@user` mentions is ignored. |

### Targeting Multiple Users

Mention one or more users right after `fame` or `defame`:

```text
@grouchibot fame @Bob for being awesome!
@grouchibot fame @Bob @Carol @Dave helping me learn a boss
@grouchibot fame @Bob, @Carol, @Dave
@grouchibot defame @Bob pulled the boss early
```

- **Target limit:** Up to **50** unique users per command. Duplicate mentions in the same command are automatically collapsed so each user is only updated once.
- **Explicit `@mention` required:** Targets must be Discord `@user` mentions (spaces, commas, newlines, or adjacent mentions like `@Bob@Carol` all work). Plain usernames, role mentions (`@role`), `@everyone`/`@here`, bot accounts, and Discord system accounts are rejected.
- **Trailing text ignored:** Anything written after the leading `@user` mentions (such as `@grouchibot fame @Bob for being awesome!`) is simply ignored so you can write natural shoutouts in chat without length or link restrictions.
- **Atomic batch updates:** All targets in the command are validated and updated together in one database transaction. If validation fails for any target (such as mentioning a bot or exceeding 50 users), no fame changes are saved.
- **Plain non-pinging replies:** The bot replies with a plain text message using `AllowedMentions.none()` (and `mention_author=False` on mention replies), so clickable `@user` mentions never trigger duplicate notifications when the bot posts or edits the message.

### Party Self-Inclusion (`@grouchibot fame`)

You cannot fame yourself **alone**, **but** you can include yourself alongside one or more other users in a `@grouchibot fame` command (useful for boss parties or raids):

```text
@grouchibot fame @Yourself @Bob @Carol cleared the raid!
```

- **Initial command:** You do **not** give yourself fame initially — only `@Bob` and `@Carol` receive `+1` fame right away, and the bot's reply lists those initial recipients (`"@Yourself has raised @Bob and @Carol's level of fame. React to @Yourself's message with ..."`).
- **When others react:** Both `@Bob`, `@Carol`, and bystanders can react to your `@grouchibot fame` message with the prompted emoji to support the party (skipping themselves if they are in the list — so `@Bob` gives `+1` to `@Yourself` and `@Carol`, and on a 2-person `@Yourself @Bob` command, `@Bob` gives `+1` to `@Yourself`).
- **Not allowed on `defame`:** Including yourself in `@grouchibot defame` is always rejected (`You cannot drop your own fame!`).

### Message Edits

- **Failed command edited to valid syntax:** Editing within **15 minutes** re-runs the command, updates fame, and posts the reply.
- **Already-succeeded command edited:** Editing within **15 minutes** (for example, changing targets or switching between `fame` and `defame`) is safely ignored so targets are never famed or defamed twice from the same message.

### Fame Board (`@grouchibot fame board` & `/fame board`)

Replies directly with a standalone PNG graphic table of every user with tracked fame in the server, ordered from highest fame level to lowest:

- **Header & Columns:** Includes a server-colored top accent bar, the server's icon and `Fame Board for <Server Name>` title inside the graphic (plus a `Page X of Y` indicator when multiple pages exist), and columns for rank (`#`), circular user **Avatar** + **Name**, **Fame** (current fame level), and **Past 7d** (color-coded net fame delta indicator: `+N`, `-N`, or `0`). If image rendering fails, it falls back cleanly to a 3-column text embed table.
- **No arguments:** Extra arguments on `@grouchibot fame board` are rejected (`Usage: fame board`).
- **Empty state:** If no fame has been recorded in the server yet, displays `No fame has been recorded in this server yet.`
- **Pagination (10 per page):**
  - **10 or fewer** users display cleanly without pagination buttons.
  - **More than 10** users include **◀ Previous** and **Next ▶** buttons directly underneath the image. Only the member who ran the command can use those pagination controls, and the buttons disable automatically after **5 minutes** of inactivity.

---

## Reaction Join-Ins on `@grouchibot fame` Messages

Every `@grouchibot fame @user...` command seeds the fame emoji on the author's message and sends a plain non-pinging reply:

```text
@actor has raised @target's level of fame. React to @actor's message with 👍 to also raise their level of fame.
```

*(Negative `/fame drop` and `@grouchibot defame` replies post `"@actor has dropped @target's level of fame."` and `/fame raise` posts `"@actor has raised @target's level of fame."`, all without join-in reactions.)*

- **Configured emoji (`👍` default):** Uses the server's configured **Fame Emoji (+1)** if set (and available on the server), or defaults to `👍`. The bot automatically adds that emoji as an initial seed reaction on the author's `@grouchibot fame` message so others can click it to join in (the bot's reaction does not grant fame).
- **Debounced live counter (no expiration):** Whenever an eligible server member reacts to the author's message with that emoji, they grant `+1` fame to the targets (not the author, unless included in a party command) and the bot updates its reply message (debounced to respect Discord edit limits) to `"@actor and 1 other member have raised ..."` / `"@actor and x other members have raised ..."`. Tracked fame messages do not expire and continue working across bot restarts.
- **Changing the configured fame emoji:** Updating the server's **Fame Emoji (+1)** does not update or backfill older tracked messages; reactions with the previous emoji or the newly configured emoji on older messages are ignored.
- **One fame per user per message (one-way):** Each member can grant fame once per tracked message. Unreacting and reacting again will not grant additional fame, and removing a reaction does not revoke fame or decrement `x` — so `x` tracks how many distinct users granted fame, even if Discord's reaction count badge differs.
- **Original actor, sole target & restricted users:** Fame-emoji reactions from the original `@actor`, the sole target on a single-user command, bots/system accounts, or users who hold a **Blocked Role** or have an active **bot timeout** are silently ignored and do not increment `x` or credit the author. (On multi-target or party commands, a target reacting automatically skips themselves and grants `+1` fame to the remaining targets.)
- **Defame emoji on `@grouchibot fame` messages:** Reacting with the server's configured **Defame Emoji (-1)** on a `@grouchibot fame` message within 24 hours falls through to general reaction fame and drops the message author's fame by `-1`.

---

## Slash Commands (`/fame`)

| Command | Who can use | What it does |
| :--- | :--- | :--- |
| `/fame raise @user` | Any member | Raises `@user`'s fame by `+1` and replies with a plain non-pinging message. |
| `/fame drop @user` | Any member | Drops `@user`'s fame by `-1` with a plain non-pinging reply. |
| `/fame check [@user]` | Any member | Displays a member's current fame level (defaults to yourself if `@user` is omitted). |
| `/fame set @user <value>` | Server Admins | Sets `@user`'s fame level to an exact integer value (admins may set their own fame; bots cannot be targeted). |
| `/fame board` | Any member | Displays the server's fame board graphic ordered by fame descending with 7-day deltas (matching `@grouchibot fame board`). |

---

## General Message Reaction Fame

Servers can optionally configure a **Fame Emoji (`+1`)** and/or **Defame Emoji (`-1`)** using `@grouchibot config edit` (see the [Server Configuration Guide](ServerConfig.md)):

- Reacting to any user message sent within the last **24 hours** silently raises (`+1`) or drops (`-1`) that message author's fame once per reactor per message.
- Self-reactions, reactions by bots/system accounts, reactions on bot/webhook messages, and reactions from blocked-role or timed-out users are silently ignored.

---

## Common Messages & Troubleshooting

| Message | Why it happened / What to do |
| :--- | :--- |
| `This command can only be used within a server.` | Run fame commands inside a server channel instead of Direct Messages. |
| `Please mention at least one user (e.g. @user).` | Put one or more `@user` mentions right after `@grouchibot fame` or `@grouchibot defame`. |
| `Please mention a user to check (Usage: fame check @user).` / `Please mention only one user to check (Usage: fame check @user).` | Include one explicit `@user` mention after `@grouchibot fame check`. |
| `Usage: fame board` | Run `@grouchibot fame board` without any extra arguments. |
| `Only the user who ran this command can use these controls.` | You clicked someone else's `fame board` pagination buttons. Run `@grouchibot fame board` yourself. |
| `You can only raise fame for up to 50 users at once.` / `You can only drop fame for up to 50 users at once.` | Reduce the number of unique `@user` mentions to 50 or fewer. |
| `You cannot raise your own fame!` / `You cannot drop your own fame!` | You cannot fame yourself alone or defame yourself (even in a group). |
| `You cannot raise fame for a bot!` / `You cannot drop fame for a bot!` | Bot accounts (and Discord system accounts) cannot be targeted. |
| `You cannot raise fame for a role!` / `You cannot raise fame for @everyone or @here!` | Mention individual users instead of roles or `@everyone` / `@here`. |
| `Could not find server member @...` | One of the mentioned users is not a member of this server. |
| `You are timed out from using bot commands until ...` | You currently have an active bot timeout. Wait until it expires or ask an admin to cancel it. |
| `Something went wrong. Please try again later.` | A temporary backend error occurred. Wait a moment and try again. |

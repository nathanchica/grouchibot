# Fame System Guide

Server members can raise (`+1`) or drop (`-1`) fame for one another using **slash commands**, **mention commands**, **Give fame** card buttons, and **message reactions**.

All fame commands must be run in a **server channel** (they cannot be used in Direct Messages). See the [Server Configuration Guide](ServerConfig.md) to customize Embed Color, Admin Roles, Blocked Roles, and Fame/Defame reaction emojis, and the [Bot Timeout Guide](Timeout.md) for timeout rules.

> **Tip:** If you changed the bot's server nickname (via `@grouchibot profile set nick`), mention it by its current server name when running mention commands. Also, if you make a typo on a mention command that failed validation, editing your message within **15 minutes** automatically re-runs it.

---

## Mention Commands (`@grouchibot fame` & `@grouchibot defame`)

Mention the bot followed by `fame` or `defame`. Commands are case-insensitive.

| Command | What it does |
| :--- | :--- |
| `@grouchibot fame` | Shows the usage embed for `@grouchibot fame`. |
| `@grouchibot fame @user... [message]` | Raises fame by `+1` for 1–50 mentioned users (with an optional message and a 24-hour **Give fame** button). |
| `@grouchibot fame check @user` | Displays `@user`'s current fame profile embed (requires one explicit `@user` mention; bots/system accounts can also be checked, matching `/fame check`). |
| `@grouchibot fame board` | Displays the server's fame board in descending order with each user's clickable profile name, current fame level, and past 7-day delta (takes no arguments). |
| `@grouchibot defame` | Shows the usage embed for `@grouchibot defame`. |
| `@grouchibot defame @user... [message]` | Drops fame by `-1` for 1–50 mentioned users (with an optional message). |

### Targeting Multiple Users

Mention one or more users right after `fame` or `defame`:

```text
@grouchibot fame @Bob great carry!
@grouchibot fame @Bob @Carol @Dave helping me learn a boss
@grouchibot fame @Bob, @Carol, @Dave
@grouchibot defame @Bob pulled the boss early
```

- **Target limit:** Up to **50** unique users per command. Duplicate mentions in the same command are automatically collapsed so each user is only updated once.
- **Explicit `@mention` required:** Targets must be Discord `@user` mentions (spaces, commas, newlines, or adjacent mentions like `@Bob@Carol` all work). Plain usernames, role mentions (`@role`), `@everyone`/`@here`, bot accounts, and Discord system accounts are rejected.
- **Atomic batch updates:** All targets in the command are validated and updated together in one database transaction. If validation fails for any target (such as mentioning a bot or exceeding 50 users), no fame changes are saved.
- **No double pings:** Because your chat message already pings the tagged users, the bot's reply card renders clickable `@user` mentions without sending duplicate notifications (`AllowedMentions.none()` and `mention_author=False`).

### Party Self-Inclusion (`@grouchibot fame`)

You cannot fame yourself **alone**, **but** you can include yourself alongside one or more other users in a `@grouchibot fame` command (useful for boss parties or raids):

```text
@grouchibot fame @Yourself @Bob @Carol cleared the raid!
```

- **Initial command:** You do **not** give yourself fame initially — only `@Bob` and `@Carol` receive `+1` fame right away.
- **Card display:** The headline truthfully credits the initial recipients (`"@Yourself has raised @Bob and @Carol's level of fame!"`), the join-in prompt notes `-# Join in (includes @Yourself):`, and your avatar is included in the group avatar banner (even for a 2-person party `@Yourself @Bob`).
- **When others click Give fame:** Both `@Bob`, `@Carol`, and bystanders can click **Give fame** to support the party (skipping themselves if they are in the list — so `@Bob` gives `+1` to `@Yourself` and `@Carol`, and on a 2-person `@Yourself @Bob` card, `@Bob` gives `+1` to `@Yourself`).
- **Not allowed on `defame`:** Including yourself in `@grouchibot defame` is always rejected (`You cannot drop your own fame!`).

### Optional Quote Messages

Any text after the leading `@user` mentions is treated as an optional quote message:

- **Length limit:** Maximum **140 characters** (after normalizing whitespace).
- **Formatting & safety:** Line breaks collapse into a single line, `@user` / `@role` / `#channel` mentions inside the quote are converted into readable text (`@DisplayName`, `@RoleName`, `#channel`), Discord markdown and mass pings are escaped, and URLs or Discord invite links are rejected.

### Single vs. Group Cards

- **Single target (non-party):** Displays a right-hand thumbnail of the target user's avatar, matching `/fame raise` and `/fame drop`.
- **Multi-user or 2-person party (`2+` users total):** Omits the right-hand thumbnail and attaches a transparent circular avatar banner (`fame_avatars.png`, up to 10 avatars per row) inside the card. If fetching or rendering avatars fails temporarily, the card still posts cleanly without the image.

### Message Edits

- **Failed command edited to valid syntax:** Editing within **15 minutes** re-runs the command, updates fame, and posts the card.
- **Already-succeeded command edited:** Editing within **15 minutes** (for example, fixing a typo in your quote, changing targets, or switching between `fame` and `defame`) is safely ignored so targets are never famed or defamed twice from the same message.

### Fame Board (`@grouchibot fame board`)

Displays an embed table of every user with tracked fame in the server, ordered from highest fame level to lowest:

- **Header & Columns:** Shows `Fame Board for <Server Name>` with the server's icon at the top, followed by 3 inline columns — **Name** (clickable name linking to each user's Discord profile), **Fame** (current fame level), and **Past 7 Days** (net fame delta over the past 7 days, formatted as `+N`, `-N`, or `0`).
- **No arguments:** Extra arguments are rejected (`Usage: fame board`).
- **Empty state:** If no fame has been recorded in the server yet, displays `No fame has been recorded in this server yet.`
- **Pagination (25 per page):**
  - **25 or fewer** users display cleanly without pagination buttons.
  - **More than 25** users include **◀ Previous** and **Next ▶** buttons (showing `Page X of Y • N users` in the footer). Only the member who ran `@grouchibot fame board` can use those pagination controls, and the buttons disable automatically after **5 minutes** of inactivity.

---

## Interactive `Give fame` Cards (24-Hour Join-In Button)

Every `/fame raise` and `@grouchibot fame` reply includes a green **Give fame** button valid for **24 hours** (negative `/fame drop` and `@grouchibot defame` cards do not include a button):

- **One click per user per card:** Any other server member can click **Give fame** once to award `+1` fame to the card's targets (backed by persistent card records that survive bot restarts).
- **Self-skip on group/party cards:** If one of the targets on a multi-target or party card clicks **Give fame**, they are automatically skipped and `+1` fame is given to the remaining targets on the card. (If you are the *only* target on a single-user card, clicking it replies *"You cannot raise your own fame!"*.)
- **Original actor protection:** The user who originally ran the command cannot also click **Give fame** on their own card (*"You already gave fame when running this command!"*).
- **24-hour expiration:** Clicking after 24 hours disables the button and replies *"This fame button has expired."*

---

## Slash Commands (`/fame`)

| Command | Who can use | What it does |
| :--- | :--- | :--- |
| `/fame raise @user [message]` | Any member | Raises `@user`'s fame by `+1` with an optional 140-character message and a 24-hour **Give fame** card. |
| `/fame drop @user [message]` | Any member | Drops `@user`'s fame by `-1` with an optional 140-character message. |
| `/fame check [@user]` | Any member | Displays a member's current fame level (defaults to yourself if `@user` is omitted). |
| `/fame set @user <value>` | Server Admins | Sets `@user`'s fame level to an exact integer value (admins may set their own fame; bots cannot be targeted). |
| `/fame board` | Any member | Placeholder fame report embed. |

---

## Reaction-Based Fame

Servers can optionally configure a **Fame Emoji (`+1`)** and/or **Defame Emoji (`-1`)** using `@grouchibot config edit` (see the [Server Configuration Guide](ServerConfig.md)):

- Reacting to any message sent within the last **24 hours** silently raises (`+1`) or drops (`-1`) that message author's fame once per reactor per message.
- Self-reactions, reactions by bots/system accounts, reactions on bot/webhook messages, and reactions from timed-out or blocked-role users are silently ignored.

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
| `You cannot raise your own fame!` / `You cannot drop your own fame!` | You cannot fame yourself alone, defame yourself (even in a group), or click **Give fame** when you are the only target. |
| `You already gave fame when running this command!` | You ran the original command that created this card, so you cannot also click its **Give fame** button. |
| `You cannot raise fame for a bot!` / `You cannot drop fame for a bot!` | Bot accounts (and Discord system accounts) cannot be targeted. |
| `You cannot raise fame for a role!` / `You cannot raise fame for @everyone or @here!` | Mention individual users instead of roles or `@everyone` / `@here`. |
| `Could not find server member @...` | One of the mentioned users is not a member of this server. |
| `Message must be 140 characters or fewer.` | Shorten the optional quote message to 140 characters or fewer. |
| `Message cannot contain links or server invites.` | Remove URLs or Discord invite links from the optional quote message. |
| `This fame button has expired.` | The 24-hour window on that **Give fame** card has ended. |
| `You have already used this button to give fame!` | You can only click **Give fame** once per card. |
| `You are timed out from using bot commands until ...` | You currently have an active bot timeout. Wait until it expires or ask an admin to cancel it. |
| `You do not have permission to interact with the bot.` | You currently hold a role configured in this server's **Blocked Roles** list. |
| `Something went wrong. Please try again later.` | A temporary backend error occurred. Wait a moment and try again. |

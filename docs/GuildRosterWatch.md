<!-- public-docs: ignore -->

# Guild Roster Watch Guide

Every day right after **Midnight UTC (`00:00 UTC` / 4:00 PM PST)**, **grouchibot** can automatically check your server's registered Windia MapleStory guilds on **ClassicRank** and post a summary in your configured channel listing any characters who left those guilds since the last check.

> **Note:** Server admins can configure Guild Roster Watch with `@grouchibot config guildrosterwatch edit` (short alias: `@grouchibot config guildwatch edit`). See the [Server Configuration Guide](ServerConfig.md) for admin permission rules, and the [User Characters Guide](UserCharacters.md) for how players link their MapleStory characters to Discord.

---

## Commands

All Guild Roster Watch commands must be run in a **server channel** by a **server admin** (members holding a configured Admin Role, or Discord's **Moderate Members** / **Administrator** permission when no Admin Roles are set). Commands are case-insensitive.

| Command | Aliases | What it does |
| :--- | :--- | :--- |
| `@grouchibot config guildrosterwatch` | `guildwatch` | Shows the Guild Roster Watch configuration subcommand tree. |
| `@grouchibot config guildrosterwatch show` | `view` | Displays your server's current Guild Roster Watch status, announcement channel, registered guilds, and any channel permission warnings. |
| `@grouchibot config guildrosterwatch edit` | `ui` | Opens an interactive configuration card to pick an announcement channel, register or remove guilds, or reset settings. |
| `@grouchibot config guildrosterwatch reset` | *(none)* | Prompts for confirmation, then clears only Guild Roster Watch settings (does not affect core server settings or Daily Level-Up). |

---

## Server Requirements & Settings

For a server to receive daily guild departure posts, both an **Announcement Channel** and at least one **Registered Guild** must be configured:

| Setting | What it controls | Rules & Limits |
| :--- | :--- | :--- |
| **Announcement Channel** | Where daily member-left updates and guild notices are posted (supports text channels, announcement channels, and threads; commonly an admin channel). | **grouchibot** must be able to view the channel, send messages (or **Send Messages in Threads** for threads), and embed links. |
| **Registered Guilds** | Which **Windia** MapleStory guilds **grouchibot** watches for your server. | Up to **10** guilds per Discord server (case-insensitive unique per server). Multiple Discord servers can independently watch the same guild. |

### Activation Status

- **Active:** An announcement channel is selected and at least one guild is registered.
- **Incomplete:** Either the announcement channel or registered guilds are still missing.
- **Disabled:** Neither a channel nor any guilds are configured (or the feature is currently disabled on the bot).

---

## Using the Interactive Editor (`@grouchibot config guildwatch edit`)

Running `@grouchibot config guildrosterwatch edit` (or `@grouchibot config guildwatch edit`) posts a caller-only editor card themed with your server's **Embed Color**:

1. **Announcement Channel dropdown:** Pick a text channel, announcement channel, or thread (or clear it to stop posting). The card warns you if **grouchibot** is missing required permissions in the selected channel.
2. **Registered Guilds (`N/10`):** Lists each guild your server is currently watching, with a **Remove** button on each guild row that immediately removes that guild and updates the card.
3. **Register Guild button:**
   - Disabled once your server reaches 10 registered guilds.
   - Opens a modal textbox to enter a Windia guild name.
   - **grouchibot** looks up the guild on **ClassicRank**:
     - **Found:** Shows a private confirmation card displaying the matched guild's in-game name, banner display name (if different), guild master(s), member count, and ClassicRank link with **Register** and **Cancel** buttons.
     - **Not found:** Rejects the entry and lists up to 5 close guild name matches from ClassicRank (if any) to help catch typos or lookalike characters (such as `ChaneI` vs. `Chanel`).
   - Clicking **Register** saves the guild's current roster as your starting baseline (no announcement is posted immediately; departures begin reporting on the next `00:00 UTC` check).
4. **Reset button:** Opens a private confirmation prompt (`Confirm Reset` / `Cancel`) that clears only your server's Guild Roster Watch channel and registered guilds.
5. **Done button:** Closes the editor card and disables all controls.

### Controls & Timeouts

- **Caller-only & live permission checks:** Only the admin who ran the command can interact with its controls, and admin permissions are re-checked on every action.
- **Timeouts:** The editor card times out after **5 minutes** of inactivity; register confirmation and reset confirmation prompts time out after **60 seconds**.

---

## What the Announcement Looks Like

Each daily post uses your server's **Embed Color** (set via `@grouchibot config edit`) and lists every character who disappeared from any of your server's watched guild rosters since the previous snapshot:

- **When the character is registered in `/characters`:**
  `CharacterName (GuildName) • [DiscordDisplayName](https://discord.com/users/...)`
- **When the character is not registered in `/characters`:**
  `CharacterName (GuildName)`

Additional announcement behavior:

- **Non-pinging links:** User links are clickable masked Discord profile links sent with mentions disabled, so nobody is ever pinged. If a registered player has already left your Discord server, their profile link is still included so admins can identify who left.
- **Combined across your server's guilds:** Departures across all watched guilds in your server appear in one daily post, sorted alphabetically by guild name and then character name. Large departure lists split cleanly across multiple pages (`Page 1/2`, `Page 2/2`, and so on).
- **Quiet days:** If nobody left any of your watched guilds (and all watched guilds were found on ClassicRank), **grouchibot** stays quiet and posts nothing that day.
- **ClassicRank attribution:** Every post includes a visible clickable link to [ClassicRank](https://classicrank.com) with the UTC snapshot time.
- **Guild not found notice:** If a watched guild can no longer be found on ClassicRank (for example, it was renamed, disbanded, or became empty), **grouchibot** posts a daily notice in your announcement channel (instead of falsely listing every member as having left) until the guild is removed or found again.

---

## Schedule, Missed Days, & Restarts

- **When checks run:** Shortly after **`00:00 UTC`** (4:00 PM PST / 5:00 PM PDT) each day.
- **Initial baseline on registration:** Registering a guild captures its current ClassicRank roster as Day 0. Departures are reported starting at the next `00:00 UTC` check.
- **No double-posting:** **grouchibot** records once per server each UTC day so restarts never send duplicate departure posts.
- **Restarting right after reset (`00:00` to `01:00 UTC`):** If the bot restarts during the first hour after Midnight UTC, it automatically catches up for any server that has not been processed yet today.
- **Restarting later in the day (`01:00 UTC` onward):** Outside that 1-hour window, the bot waits until the next `00:00 UTC` check so it never posts stale announcements mid-day.
- **ClassicRank outages or offline days:**
  - If ClassicRank is temporarily unavailable or rate-limited at midnight, **grouchibot** automatically retries every **10 minutes** for up to one hour (`00:00` to `01:00 UTC`).
  - If an outage lasts past that hour, the next successful daily check compares against the most recent earlier stored roster snapshot so departures during the outage are still caught.

---

## Good to Know & Troubleshooting

| Question / Situation | Why it happens & what to do |
| :--- | :--- |
| **"This feature is currently disabled."** | Shown on `@grouchibot config guildwatch` commands when the bot host has not enabled ClassicRank API access required for guild roster lookups. Contact the bot host if you expect this feature to be enabled. |
| **"Someone left in game today, why weren't they in the post?"** | Roster checks rely on **ClassicRank**'s Windia guild roster data. A departure is detected once ClassicRank scans the change and removes the character from the guild's roster. Also, brand-new registered guilds establish their baseline on registration and start reporting at the next `00:00 UTC` check. |
| **"Someone was reported as left, but they are still in the guild!"** | ClassicRank never lists hidden characters and identifies roster entries by character name. If a player hid their character on ClassicRank or renamed their character, their old name disappears from the roster and looks like a departure. |
| **"Someone left and rejoined before reset, will they be announced?"** | No. Checks compare daily `00:00 UTC` snapshots, so leaving and rejoining before the next check will not trigger an alert. |
| **"Why wasn't anything posted today?"** | Either nobody left any of your watched guilds, your server is missing a configured channel or registered guild, or **grouchibot** is missing channel permissions (`Send Messages` or `Send Messages in Threads`, and `Embed Links`). |
| **"My guild wasn't found when registering."** | Only **Windia** guilds indexed on **ClassicRank** can be registered, and the lookup uses the guild's exact in-game spelling (not banner display text). Check any close-match suggestions returned by the bot or verify the guild's page on ClassicRank. |

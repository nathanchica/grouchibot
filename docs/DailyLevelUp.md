# Daily Level-Up Announcements Guide

Every day right after **Midnight UTC (`00:00 UTC`)**, **grouchibot** can automatically post a celebratory summary card in your Discord server showing every guild member whose Windia MapleStory character leveled up since the last check.

> **Note:** Server admins can configure daily level-up posts with `@grouchibot config dailylevelup edit` (or check status with `@grouchibot config dailylevelup show`). See the [Server Configuration Guide](ServerConfig.md) for setup details, and [User Characters](UserCharacters.md) for how players register their characters.

---

## How It Works for Players

To be included in your server's daily reset post:

1. **Register your character(s):** Run `/characters add <name>` (or `@grouchibot characters add <name>`) in any server channel where **grouchibot** is present.
   - You can register up to **10** characters globally across your Discord account (see [User Characters Guide](UserCharacters.md)).
   - Only **Windia** characters found on **ClassicRank** can be tracked.
2. **Hold an allowed server role:** Your server chooses which roles are eligible (for example, `@Guild Member`). As long as you are in the server and hold at least one of those roles, your characters are included automatically.
3. **Wait for your first reset baseline:**
   - When you register a character (if ClassicRank finds it right away) or on the first `00:00 UTC` snapshot after adding it, **grouchibot** saves that level as your starting baseline.
   - You will not appear on the day tracking begins; starting at the next `00:00 UTC` reset, any level gains will be announced!

### Multiple Characters & Quiet Days

- **Alts and mules count:** If two or three of your registered characters level up in the same day, each character gets its own row.
- **No spam on quiet days:** If nobody in your server gained a level (or everyone is still waiting on their first baseline snapshot), **grouchibot** stays quiet and skips posting that day.

---

## What the Announcement Looks Like

Each daily post uses your server's **Embed Color** (set in `@grouchibot config edit`; see [Server Configuration Guide](ServerConfig.md)) and sends:

- **Title:** `Happy Daily Reset!`
- **Message:** Your server's custom greeting (up to 500 characters), or `"Gz to our guildies who've leveled up"` by default.
- **Image Card:** A graphic listing each player who leveled up, sorted from **highest new level** down to lowest (ties broken alphabetically by Discord display name, then character name). Each row shows:
  - Your Discord server avatar
  - `Discord Name (Character Name)` (very long Discord display names shorten with `...` so the character name stays readable)
  - An optional **level-up streak** (`🔥2` up to `🔥99+`) for characters that leveled up for **2 or more consecutive UTC days**
  - `Old Level -> New Level`

If **1 to 15 characters** level up in one day, **grouchibot** sends a single 1-column card. For **16 to 30 characters**, it switches to a single compact **2-column card**. For **more than 30 characters**, it fills each **2-column card** up to 30 entries before continuing onto the next card and stacks them together in a single Discord message (up to 10 cards / 300 entries per message) with the greeting and source footer shown once on the first card. The colored accent bar frames the top edge of the first (or only) card and the bottom edge of the last card.

---

## Server Requirements & Settings

For a server to receive daily posts, both an **Announcement Channel** and at least one **Allowed Role** must be configured:

| Setting | What it controls | Rules & Limits |
| :--- | :--- | :--- |
| **Announcement Channel** | Where the daily `Happy Daily Reset!` card is posted (supports text channels, announcement channels, and threads). | **grouchibot** must be able to view the channel, send messages (or **Send Messages in Threads** for threads), embed links, and attach files. |
| **Allowed Roles** | Which server members are included in the server's post. | Up to **25** roles. A member must be in the server and hold at least one of these roles (they are still included even if they hold a Bot Blocked Role). If no allowed roles are selected, the server will not post. |
| **Custom Message** | Optional greeting text shown above the level-up card. | Up to **500** characters (defaults to `Gz to our guildies who've leveled up`). Standard and server emojis work normally. |
| **Level-Up Streaks** | Whether to display consecutive-day streaks (`🔥2` to `🔥99+`) next to each character's level change. | **Enabled** by default; can be toggled on or off in `@grouchibot config dailylevelup edit`. |

---

## Schedule, Missed Days, & Restarts

- **When posts go out:** Shortly after **`00:00 UTC`** each day.
- **No double-posting:** **grouchibot** records once per server each UTC day, so restarts will never post the same day's level-ups twice.
- **Restarting right after reset (`00:00` to `01:00 UTC`):** If the bot restarts during the first hour after Midnight UTC, it automatically catches up for any server that has not received today's post yet.
- **Restarting later in the day (`01:00 UTC` onward):** Outside that 1-hour window, the bot waits until the next `00:00 UTC` reset so it never surprises your server with old reset messages mid-day.
- **ClassicRank outages or offline days:**
  - If ClassicRank is temporarily unavailable or rate-limited at midnight, **grouchibot** automatically retries every **10 minutes** for up to one hour (`00:00` to `01:00 UTC`).
  - If an outage or downtime lasts past that hour, **grouchibot** compares against each character's **most recent earlier snapshot** on the following reset, so missed days are not lost: someone who went from `50` to `53` over two days shows `50 -> 53` on the next announcement.

---

## Quick Troubleshooting

| Question / Situation | Why it happens & what to do |
| :--- | :--- |
| **"I leveled up today, why wasn't I in the post?"** | Make sure you added your character with `/characters list`, check that the spelling matches **ClassicRank** in **Windia** (`/characters view <name>`), confirm you hold one of your server's **Allowed Roles**, and remember that brand-new characters start with a Day-1 baseline and show gains starting on their next reset. |
| **"Why wasn't anything posted today?"** | Either nobody in your server gained a level compared to their last snapshot, the server is missing a configured channel or allowed role, or **grouchibot** is missing channel permissions (`Send Messages` or `Send Messages in Threads`, `Embed Links`, and `Attach Files`). |
| **"Someone leveled up multiple times in one day, what does it show?"** | It compares yesterday's (or the latest prior) snapshot against today's `00:00 UTC` snapshot and shows the full jump, such as `68 -> 71`. |

---

## Known Issues

- **Partial multi-message announcements (over 300 level-ups):** Up to 10 stacked cards (300 characters) are sent together in a single Discord message. When more than 300 characters in one server level up on the same day, the announcement spans multiple Discord messages. If the first message sends and a later batch fails with an unretried Discord error (such as a `503` service error), **grouchibot** skips automatic retries for that server for the rest of the day to avoid duplicating the first message, leaving the remaining batches unsent. Because the day is not recorded as completed in that case, a bot restart or a retry triggered by another server during the `00:00` to `01:00 UTC` catch-up window can still re-send starting from the first message.

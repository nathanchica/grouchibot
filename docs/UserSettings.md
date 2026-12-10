# Personal User Settings Guide

Each Discord user can manage their own personal **grouchibot** preferences inside any server channel using slash commands. Personal settings are tied to your Discord account and **apply globally across every server** where you use **grouchibot**.

> **Looking for server-wide admin configuration?** See the [Server Configuration Guide](ServerConfig.md) (`@grouchibot config`).

---

## Scope & Privacy

- **Must be run in a server channel:** Like other bot commands, `/settings` commands can only be invoked inside a Discord server channel (not Direct Messages).
- **Private (ephemeral) slash commands:** `/settings view` and `/settings timezone <timezone>` always reply **ephemerally** so only you can see your saved values, local clock, and updates.
- **Mention redirect:** Running `@grouchibot settings` replies without pinging anyone (`Please use /settings to view or edit your user settings.`) so personal values aren't exposed in public chat.

---

## Commands

| Command | What it does |
| :--- | :--- |
| `/settings view` | Opens a private read-only card showing your current personal settings (including current local time) and hints for the edit commands. |
| `/settings timezone <timezone>` | Sets your timezone directly with live autocomplete, or clears it when given `clear`. |
| `@grouchibot settings` | Replies with a reminder to use `/settings`. |

---

## Configurable Settings

### Timezone

Stores a canonical [IANA timezone identifier](https://www.iana.org/time-zones) (such as `America/Los_Angeles` or `Asia/Tokyo`) so daylight saving time transitions stay accurate automatically.

#### Accepted Inputs

- **IANA identifiers:** `America/Los_Angeles`, `Europe/London`, `Asia/Tokyo`, `UTC`, or legacy aliases like `US/Pacific` (normalized automatically to canonical IANA names).
- **Common cities & countries:** e.g. `Seattle`, `New York`, `Montreal`, `Tokyo`, `London`, `Japan`, `Germany`.
- **Unambiguous abbreviations:** e.g. `PST`, `PDT`, `EST`, `EDT`, `CET`, `CEST`, `JST`, `SGT`, `GMT`, `UTC`.
- **Clear (`clear`):** Run `/settings timezone clear` (or choose **Clear timezone (unset)** in autocomplete) to unset your timezone. If you have active recurring weekly hours or upcoming special dates in [Availability](Availability.md), **grouchibot** prompts for confirmation before clearing your timezone and deleting your saved availability.
- **Availability coupling:** Updating your timezone to another zone preserves your saved local wall-clock hours and special dates and re-interprets them in the new timezone.

> **Tip:** Ambiguous abbreviations (such as `CST` or `IST`) and fixed numeric offsets (such as `UTC-8` or `+05:30`) are rejected because fixed offsets do not track daylight saving time and abbreviations can overlap across regions. Use `/settings timezone` autocomplete or enter a city or IANA name instead.

# User Characters Guide

Each Discord user can register and display their game characters using **grouchibot** slash or mention commands, and look up Windia character stats via the **ClassicRank API**. Registered characters are tied to your Discord account and **apply globally across every server** where you use **grouchibot**.

---

## Scope & Rules

- **Must be run in a server channel:** Like other bot commands, `/characters` and `@grouchibot characters` (`chars`) commands can only be invoked inside a Discord server channel (not Direct Messages).
- **Global per-user list:** Characters you add in one server are visible in every server where **grouchibot** is present.
- **Public replies:** Commands reply publicly in-channel (without pinging users). Invalid command inputs on slash commands fail ephemerally.
- **Capacity:** Up to **10** characters per user.
- **Naming rules:**
  - **1–25 characters** per name (single-line text; spaces are allowed, extra whitespace is collapsed, and unsafe/control characters are stripped).
  - **Global case-insensitive uniqueness:** Character names are globally unique across all users. Duplicate names differing only by letter case (for example, `Hero` and `hero`) are rejected if already registered by you or another user. When a ClassicRank match is confirmed, ClassicRank's capitalization is adopted for display; otherwise your original capitalization is preserved.
- **Registration confirmation (`add`):**
  - Rejects immediately if the name is invalid, already registered (by you or another user), or you have already reached the 10-character limit.
  - Otherwise, looks up the character on ClassicRank and displays a confirmation card with caller-only **Confirm** and **Cancel** buttons (60-second timeout):
    - **Found on ClassicRank:** Shows the character profile card (photo, Job, Level, In-Game Fame, and ClassicRank source footer) with `'Please confirm that this is your character'`.
    - **Not found / ClassicRank unavailable:** Notes that the character was not found on ClassicRank (it might not have been scanned yet, or may be in a different world since only Windia is currently supported) or could not be fetched right now, and asks if you are sure you typed the name correctly and still want to register it.
  - Clicking **Confirm** disables the buttons and updates the card to `'Character successfully registered'`; clicking **Cancel** disables the buttons and updates the card to `'Character registration cancelled'`.
- **Ordering & enrichment (`list`):** `/characters list` and `@grouchibot characters list` display characters in **insert order (oldest first)** without pagination. When ClassicRank data is available, each entry includes a masked link to the character's ClassicRank page along with their job and level (for example, `1. grouchi (Bandit Lv. 60)`); characters without ClassicRank data omit the link and stats (`1. grouchi`).
- **ClassicRank Character Lookup (`view`):**
  - Looks up Windia characters from the [ClassicRank API](https://classicrank.com) and caches snapshots in PostgreSQL/memory for **15 minutes** (with stale cached fallback if the API is temporarily rate-limited or unreachable).
  - Lookup names must be **single-word** (1–25 characters, no spaces or special URL/query characters such as `/`, `\`, `?`, `#`, `,`, `%`).
  - Displays the character's **photo** as thumbnail, **Job**, **Level**, **In-Game Fame** (labeled to distinguish from grouchibot's server fame system), a clickable **ClassicRank** source link, and the **last-checked UTC datetime** in the card footer.

---

## Slash Commands

| Command | What it does |
| :--- | :--- |
| `/characters add <character_name>` | Looks up a character on ClassicRank and prompts you to confirm before registering it to your account. |
| `/characters remove <character_name>` | Removes one of your registered characters by name (with live autocomplete). |
| `/characters list [@user]` | Lists your registered characters (or another server member's) in insert order with ClassicRank job, level, and profile links when available. |
| `/characters view <character_name>` | Views a Windia character's photo, job, level, and in-game fame from ClassicRank (with autocomplete from your registered characters). |

---

## Mention Commands

The mention command group supports both `@grouchibot characters` and the short alias `@grouchibot chars`:

| Command | What it does |
| :--- | :--- |
| `@grouchibot characters` / `@grouchibot chars` | Shows the characters command usage embed. |
| `@grouchibot characters add <character_name>` | Looks up a character on ClassicRank and prompts you to confirm before registering it to your account. |
| `@grouchibot characters remove <character_name>` | Removes one of your registered characters by name. |
| `@grouchibot characters list [@user]` | Lists your registered characters (or another server member's) in insert order with ClassicRank job, level, and profile links when available. |
| `@grouchibot characters view <character_name>` | Views a Windia character's photo, job, level, and in-game fame from ClassicRank. |
| `@grouchibot characters help` | Shows the characters command usage embed. |

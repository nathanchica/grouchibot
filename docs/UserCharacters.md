# User Characters Guide

Each Discord user can register and display their game characters using **grouchibot** slash or mention commands, and look up Windia character stats via the **ClassicRank API**. Registered characters are tied to your Discord account and **apply globally across every server** where you use **grouchibot**.

---

## Scope & Rules

- **Must be run in a server channel:** Like other bot commands, `/characters`, `@grouchibot characters` (`chars`), and `@grouchibot who` commands can only be invoked inside a Discord server channel (not Direct Messages).
- **Global per-user list:** Characters you add in one server are visible in every server where **grouchibot** is present.
- **Visibility:** `/characters add` and `/characters remove` (including the registration confirmation card and responses) are **ephemeral** (visible only to you). `/characters who` and `/characters noreg` reply **ephemerally** by default and post publicly in-channel (without pinging users) when `public: true` is set. `/characters list`, `/characters view`, and mention commands reply publicly in-channel (without pinging users); invalid command inputs on slash commands fail ephemerally.
- **Capacity:** Up to **10** characters per user.
- **Naming rules:**
  - **1–25 characters** per name (single-line text; spaces are allowed, extra whitespace is collapsed, and unsafe/control characters are stripped).
  - **Global case-insensitive uniqueness:** Character names are globally unique across all users. Duplicate names differing only by letter case (for example, `Hero` and `hero`) are rejected if already registered by you or another user. When a ClassicRank match is confirmed, ClassicRank's capitalization is adopted for display; otherwise your original capitalization is preserved.
- **Registration confirmation (`add`):**
  - Rejects immediately if the name is invalid, already registered (by you or another user), or you have already reached the 10-character limit.
  - Otherwise, looks up the character on ClassicRank and displays a confirmation card with caller-only **Confirm** and **Cancel** buttons (60-second timeout):
    - **Found on ClassicRank:** Shows the character profile card (photo, Job, Level, Guild, In-Game Fame, and ClassicRank source footer) with `'Please confirm that this is your character'`.
    - **Not found / ClassicRank unavailable:** Notes that the character was not found on ClassicRank (it might not have been scanned yet, or may be in a different world since only Windia is currently supported) or could not be fetched right now, and asks if you are sure you typed the name correctly and still want to register it.
  - Clicking **Confirm** disables the buttons and updates the card to `'Character successfully registered'`; clicking **Cancel** disables the buttons and updates the card to `'Character registration cancelled'`.
- **Ordering & enrichment (`list`):**
  - **Server roster (no `@user`):** `/characters list` and `@grouchibot characters list` share the same interactive paginated server-wide roster (15 characters per page, caller-only **Previous** / **Next** buttons) of all registered characters belonging to current server members, sorted by cached ClassicRank level descending (characters without cached ClassicRank data appear at the bottom). Both include caller-only role filter and job family filter dropdowns above the character lookup dropdown to filter by member role and character job family (Beginner, Bowman, Magician, Pirate, Thief, or Warrior). Filters can be combined or cleared independently, and selecting `@everyone` clears the role filter.
  - **Single member (`@user`):** `/characters list @user` and `@grouchibot characters list @user` display that member's registered characters in **insert order (oldest first)** without pagination. When ClassicRank data is available, each entry includes a masked link to the character's ClassicRank page along with their job and level (for example, `1. grouchi (Bandit Lv. 60)`); characters without ClassicRank data omit the link and stats (`1. grouchi`).
- **ClassicRank Character Lookup (`view`):**
  - Looks up Windia characters from the [ClassicRank API](https://classicrank.com) and caches snapshots in PostgreSQL/memory for **15 minutes** (with stale cached fallback if the API is temporarily rate-limited or unreachable).
  - Lookup names must be **single-word** (1–25 characters, no spaces or special URL/query characters such as `/`, `\`, `?`, `#`, `,`, `%`).
  - Displays the character's **photo** as thumbnail, **Job**, **Level**, **Guild** (`N/A` when unavailable), **In-Game Fame** (labeled to distinguish from grouchibot's server fame system), a clickable **ClassicRank** source link, and the **last-checked UTC datetime** in the card footer.
- **Character Owner Lookup (`who`):**
  - Looks up which current non-bot server member owns a registered character (case-insensitive) and replies with `<character_name> is [DisplayName](<https://discord.com/users/...>)` using the stored canonical capitalization without pinging the user or unfurling a link preview.
  - Characters owned by users who are not current non-bot members of the server return the exact same message as unregistered characters: `That character is not registered.`
  - `/characters who` is ephemeral by default; set `public: true` to post the result publicly in the channel.

---

## Admin Moderation

Server admins can add or remove characters on another member's list, for example to fix a typo or free up a name that someone registered by mistake.

- **Syntax:**
  - Mention: `@grouchibot chars @user add <character_name>` and `@grouchibot chars @user remove <character_name>`.
  - Slash: the optional `user` option on `/characters add` and `/characters remove`.
- **Who can use it:** Members who count as server admins (see [Server Configuration](ServerConfig.md): the configured Admin Roles, or Discord's `Moderate Members` / `Administrator` permission when none are set). Everyone else gets the standard admin-permission error and nothing changes.
- **Target rules:**
  - The target must currently be a member of the server where the command is run. Bots and system accounts are rejected.
  - Targeting yourself behaves exactly like the normal command, with no admin check.
- **Same rules as normal use:** The 10-character limit, 1–25 character names, and global case-insensitive uniqueness all still apply to the target.
- **Admin `add`:** Shows the usual ClassicRank confirmation card, worded for the target. Only the admin who ran the command can press **Confirm** or **Cancel**. When **Confirm** is pressed, the bot re-checks that the admin still has admin access and that the target is still a server member.
- **Replies:** Replies name the target (`<@user>`) without pinging them.
- **Name already taken:** If a name is already registered by someone else, the error names the current owner. To move a name to its rightful owner, remove it from the current owner (`@grouchibot chars @squatter remove Hero`), then add it to the right user (`@grouchibot chars @owner add Hero`).
- **Global lists:** Character lists are global across servers, so an admin's change is visible everywhere **grouchibot** runs.
- **Autocomplete:** For admins, `/characters remove` autocomplete suggests the selected `user`'s characters. Non-admins get no suggestions for other members.
- **Audit log:** Admin additions and removals are written to the bot's log with the admin, target, and character.
- **Unregistered members list (`/characters noreg`):** Lists non-bot server members who do not have a registered character, optionally filtered by `role`, paginated 25 per page with caller-only admin **Previous** / **Next** buttons (only the admin who ran the command can turn pages) and clickable masked Discord profile links. Replies ephemerally by default; set `public: true` to post publicly in the channel. Passing `@everyone` shows all unregistered members in the server.

---

## Slash Commands

| Command | What it does |
| :--- | :--- |
| `/characters add <character_name> [@user]` | Looks up a character on ClassicRank and prompts you ephemerally to confirm before registering it to your account. `user` is admin only (see [Admin Moderation](#admin-moderation)). |
| `/characters remove <character_name> [@user]` | Ephemerally removes one of your registered characters by name (with live autocomplete). `user` is admin only (see [Admin Moderation](#admin-moderation)). |
| `/characters list [@user]` | Lists all registered characters in this server (paginated, sorted by cached level), or a specific member's characters in insert order when `user` is provided. |
| `/characters noreg [@role] [public]` | **Admin only.** Lists server members without a registered character (optionally filtered by `role`), paginated 25 per page with clickable masked profile links. Ephemeral by default; set `public: true` to post publicly. |
| `/characters view <character_name>` | Views a Windia character's photo, job, level, guild, and in-game fame from ClassicRank (with autocomplete from your registered characters, or your typed name when none match). |
| `/characters who <character_name> [public]` | Looks up which server member owns a registered character (non-pinging masked profile link). Ephemeral by default; set `public: true` to post publicly. |

---

## Mention Commands

The mention command group supports both `@grouchibot characters` and the short alias `@grouchibot chars`:

| Command | What it does |
| :--- | :--- |
| `@grouchibot characters` / `@grouchibot chars` | Shows the characters command usage embed. |
| `@grouchibot characters add <character_name>` | Looks up a character on ClassicRank and prompts you to confirm before registering it to your account. |
| `@grouchibot characters remove <character_name>` | Removes one of your registered characters by name. |
| `@grouchibot characters list [@user]` | Lists all registered characters in this server (paginated, sorted by cached level), or a specific member's characters in insert order when `@user` is provided. |
| `@grouchibot characters view <character_name>` | Views a Windia character's photo, job, level, guild, and in-game fame from ClassicRank. |
| `@grouchibot characters who <character_name>` / `@grouchibot who <character_name>` | Looks up which server member owns a registered character (non-pinging masked profile link). |
| `@grouchibot characters @user add\|remove <character_name>` | **Admin only.** Adds or removes a character on a server member's list (see [Admin Moderation](#admin-moderation)). |
| `@grouchibot characters help` | Shows the characters command usage embed. |

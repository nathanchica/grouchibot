# grouchibot

A simple Python Discord bot with various features

## Features

- **Slash Commands**:
  - `/time`: Returns the current time in UTC time, and local timestamp.
  - `/fame board`: Leaderboard report with custom embed and banner.
  - `/fame raise @user`: Increments target user's fame level by 1 with a plain non-pinging reply.
  - `/fame drop @user`: Decrements target user's fame level by 1 with a plain non-pinging reply.
  - `/fame set @user <value>`: Overwrites a user's fame level to a specified value.
  - `/fame check [@user]`: Checks a user's fame level (defaults to yourself).
  - `/settings view`: Opens your private read-only personal settings card (cross-server). See the [Personal User Settings Guide](docs/UserSettings.md) for details.
  - `/settings timezone <timezone>`: Sets or clears your personal timezone ephemerally with live autocomplete. See the [Personal User Settings Guide](docs/UserSettings.md) for details.
  - `/characters add <character_name>`: Looks up a character on ClassicRank and prompts for confirmation before registering it globally for your account (up to 10 characters, max 25 characters each). See the [User Characters Guide](docs/UserCharacters.md) for details.
  - `/characters remove <character_name>`: Removes one of your registered characters by name with live autocomplete. See the [User Characters Guide](docs/UserCharacters.md) for details.
  - `/characters list [@user]`: Lists your registered characters (or another server member's) in oldest-first insert order with ClassicRank job, level, and profile links when available. See the [User Characters Guide](docs/UserCharacters.md) for details.
  - `/characters view <character_name>`: Looks up a Windia character on ClassicRank and displays their photo, job, level, and in-game fame. See the [User Characters Guide](docs/UserCharacters.md) for details.
  - `/availability view [user] [public]`: Displays your effective 7-day availability (or another member's) privately in your timezone or publicly in UTC with a **View in My Timezone** button. See the [Availability Guide](docs/Availability.md) for details.
  - `/availability edit`: Opens a pre-filled modal to edit or clear your recurring weekly schedule. See the [Availability Guide](docs/Availability.md) for details.
  - `/availability special`: Opens a pre-filled modal to edit or clear your date-specific special hours and days off. See the [Availability Guide](docs/Availability.md) for details.
  - `/availability clear [scope]`: Prompts for confirmation before clearing `all`, `weekly`, or `special` availability. See the [Availability Guide](docs/Availability.md) for details.
  - `/party availability <alias> [when]`: Lists active members of a party available now or at a queried time, sorted by character level. See the [Party Guide](docs/Party.md) for details.
- **Mention Commands**:
  - `@grouchibot help`: Displays a usage overview of all available top-level mention commands.
  - `@grouchibot fame @user...`: Increments 1–50 mentioned users' fame levels by 1 (ignoring any trailing text), supports party self-inclusion, seeds the fame emoji reaction on the author's message, and replies with a plain non-pinging live-counter message (`@actor and x other members have raised...`). See the [Fame Guide](docs/Fame.md) for details.
  - `@grouchibot fame check @user`: Checks a mentioned user's fame level (returns the same fame profile embed as `/fame check @user`).
  - `@grouchibot fame board`: Displays the server's fame board sorted by fame level descending, showing each user's clickable profile name, current fame level, and past 7-day delta (25 per page with caller-only pagination controls). See the [Fame Guide](docs/Fame.md) for details.
  - `@grouchibot defame @user...`: Decrements 1–50 mentioned users' fame levels by 1 (ignoring any trailing text) with a plain non-pinging reply. See the [Fame Guide](docs/Fame.md) for details.
  - `@grouchibot config [show | edit | reset]` *(Admin only)*: View the current server configuration (`show` / `view`), open the interactive vertical editor (`edit` / `ui`), or reset all settings with confirmation (`reset`). See the [Server Configuration Guide](docs/ServerConfig.md) for details.
  - `@grouchibot settings`: Directs you to `/settings` to view or edit your personal settings. See the [Personal User Settings Guide](docs/UserSettings.md) for details.
  - `@grouchibot characters [chars] <add | remove | list | view>`: Registers, removes, lists (with ClassicRank job, level, and profile links when available), or views game characters (ClassicRank API lookups for `list` and `view`). See the [User Characters Guide](docs/UserCharacters.md) for details.
  - `@grouchibot availability [avail] [view @user | help]`: Posts an availability schedule card in UTC with a **View in My Timezone** button (edits redirect to `/availability` slash commands). See the [Availability Guide](docs/Availability.md) for details.
  - `@grouchibot party <alias> availability [avail] [when]`: Lists active members of a party available now or at a queried time, sorted by character level. See the [Party Guide](docs/Party.md) for details.
  - `@grouchibot profile set avatar` *(Admin only; attach a PNG, JPEG, GIF, or WEBP image, up to 10 MB)*: Sets the bot's per-server profile picture.
  - `@grouchibot profile set banner` *(Admin only; attach a PNG, JPEG, GIF, or WEBP image, up to 10 MB)*: Sets the bot's per-server profile banner.
  - `@grouchibot profile set nick <nickname>` *(Admin only; requires `Change Nickname` permission)*: Sets the bot's per-server nickname (up to 32 characters).
  - `@grouchibot profile set bio <text>` *(Admin only; alias: `description`)*: Sets the bot's per-server bio (up to 190 characters).
  - `@grouchibot profile reset <avatar | banner | nick | bio | all>` *(Admin only; `description` alias supported for `bio`; `nick` / `all` require `Change Nickname` permission)*: Resets the specified per-server profile field (or all profile fields) to its global default.
  - `@grouchibot timeout @user <time>` *(Admin only)*: Times out a user from using all bot commands, buttons, and reaction fame for the given duration (e.g. `15mins`, `3 days`; min 1 minute, max 5 years).
  - `@grouchibot timeout cancel @user` *(Admin only)*: Ends a user's active bot timeout early (admins cannot cancel their own timeout).
  - `@grouchibot timeout list` *(Admin only)*: Lists all currently timed-out users and when their timeouts expire. See the [Timeout Guide](docs/Timeout.md) for details.
- **Reaction-Based Fame**:
  - Reacting to a `@grouchibot fame` message with its prompted emoji (`👍` by default, or the server's configured fame emoji) raises the targets' fame once per eligible reactor and updates the bot's reply count (`@actor and x other members...`) with debounced edits.
  - Reacting to any user message sent within the last 24 hours using a server's configured fame or defame emoji (standard Unicode emoji like `⭐` or custom server emoji) silently raises (+1) or drops (-1) the author's fame once per user per message, ignoring self-reactions, bots, system accounts, restricted users, and webhooks.

### Technical Features

- **Modular Cog & View Architecture**: Slash and mention commands are organized in `cogs/`, interactive Discord Views in `views/`, and database persistence in `data/` (PostgreSQL + SQLAlchemy + Alembic).
- **Atomic PostgreSQL Persistence & Debounced Edits**: Uses SQLAlchemy async transactions (`data/`), Alembic migrations (`data/migrations/`), persistent `fame_messages` tracking, partial unique indexing on `fame_transactions` (`(server_id, source, source_id, giver_id, receiver_id)` and `idempotency_key`) to enforce one-time per-user fame actions, and per-message async debouncing for live reaction-count message edits.
- **Pillow Group Avatar Compositing**: Concurrently downloads, caches, and composites circular RGBA avatar grids in worker threads (`utils/avatars.py`).
- **In-Memory Caching**: Uses `async-lru` TTL caching in `data/` for server configurations, user timeouts, personal user settings, user availability, and user characters (minimizing PostgreSQL reads) and in `utils/` for Discord user/webhook bot checks and display names (alongside `bot.cached_messages` lookups to minimize REST calls).
- **On-Demand Slash Command Sync**: Fast bot startup with rate-limit protection using `sync.py`.
- **Hot Reloading**: Fast local development via `dev.py`.
- **Automated Testing & Deployment**: GitHub Actions runs Ruff lint/format checks and the `pytest` suite on pull requests and merges to `main`, deploys the verified commit over SSH to the GCP systemd service via `scripts/deploy.sh`, and comments on the merged PR once production is updated (see the [Deployment Guide](docs/Deployment.md)).
- **Runtime, Deployment & Health Alerting**: Sends deduplicated, rate-limited Discord webhook notifications via `ALERT_WEBHOOK_URL` on unexpected runtime errors (`utils/alerting.py`), if a `main` deploy workflow fails (`.github/workflows/deploy.yml`), or if VM health checks (`scripts/health_alert.sh`) detect service stops/restarts, kernel OOM kills, or RAM/swap/disk threshold breaches.

## Setup & Running

### 1. Installation

```bash
# Create and activate virtual environment
python3 -m venv .venv
source .venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Install development tools and Git hooks
pip install -r requirements-dev.txt
pre-commit install
```

### 2. Configure `.env`

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
```

```env
DISCORD_TOKEN=your_bot_token_here
DISCORD_GUILD_ID=your_testing_server_id

# PostgreSQL
DATABASE_URL=postgresql://<username>:<password>@<host>:5432/<database>
# Optional direct connection string for migrations (defaults to DATABASE_URL when unset)
# DIRECT_DATABASE_URL=postgresql://<username>:<password>@<host>:5432/<database>

# Discord Error & Health Alerts
ALERT_WEBHOOK_URL=https://discord.com/api/webhooks/<webhook_id>/<webhook_token>
```

### 3. Run Database Migrations

To apply the PostgreSQL schema and indexes via Alembic:

```bash
alembic upgrade head
```

### 4. Sync Slash Commands

Run the sync script whenever you add, delete, or rename slash commands:

```bash
# Sync to your dev server (uses DISCORD_GUILD_ID in .env)
python sync.py

# Or sync globally to all servers
python sync.py --global

# Or clear commands
python sync.py --clear
```

### 5. Run the Bot

```bash
# Normal run:
python bot.py

# Or run with hot-reloading (auto-restarts on code edits):
python dev.py
```

### 6. Configure a Discord Server (Optional)

Once the bot is running in your server, server admins can configure the server's embed color, admin roles, and fame/defame reaction emojis directly inside Discord:

```text
@grouchibot config edit
```

See the [Server Configuration Guide](docs/ServerConfig.md) for all available commands, permissions, and options.

## Deployment

Automated CI checks (`ruff` + `pytest`) and SSH deployments to the GCP `e2-micro` systemd service ([grouchibot.service](grouchibot.service)) are configured via GitHub Actions. See the [Deployment Guide](docs/Deployment.md) for one-time VM and GitHub secret setup.

## Development & Code Quality

This project uses **[Ruff](https://docs.astral.sh/ruff/)** for linting/formatting and **[pre-commit](https://pre-commit.com/)** to trigger checks automatically before git commits.

Whenever you want to run checks manually:

```bash
# Run tests with pytest
pytest

# Run all pre-commit hooks on all files
pre-commit run --all-files

# Run Ruff linter (with auto-fixes)
ruff check . --fix

# Run Ruff formatter
ruff format .
```

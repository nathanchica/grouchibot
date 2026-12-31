# grouchibot

A Python Discord bot for fame tracking, parties, availability schedules, and character lists.

## Features

Commands are available as slash commands (`/`) and `@grouchibot` mention commands (which also support editing typos within 15 minutes).

### Commands by Domain

- **[Fame & Reactions](docs/Fame.md)** (`/fame`, `@grouchibot fame` / `defame`):
  - Raise, drop, set, and check user fame levels, or view the server's paginated fame leaderboard with 7-day changes.
  - **Reaction-Based Fame**: Reacting to a `@grouchibot fame` prompt updates the live counter, and reacting to any message within 24 hours using the server's configured fame/defame emoji silently adjusts the author's fame (+1 / -1).
- **[Parties](docs/Party.md)** (`/party`, `@grouchibot party`):
  - Create and manage parties, member lists, and leaders, and check which party members are available now or at a specific time.
- **[Availability](docs/Availability.md)** (`/availability`, `@grouchibot availability`):
  - Manage your recurring weekly schedule and date-specific special hours/days off, pause or resume availability, and view schedules in your personal timezone or UTC.
- **[Characters](docs/UserCharacters.md)** (`/characters`, `@grouchibot characters`):
  - Register and manage up to 10 game characters on your account, look up Windia character profiles on ClassicRank, and (for server admins) add or remove characters on a member's list.
- **[Personal Settings](docs/UserSettings.md)** (`/settings`, `@grouchibot settings`):
  - View your cross-server personal settings and configure your timezone with live autocomplete.
- **Server Administration & Moderation** *(Admin only)*:
  - **[Server Config](docs/ServerConfig.md)** (`@grouchibot config`): View, interactively edit, or reset server settings (embed color, admin roles, and fame/defame reaction emojis).
  - **[Timeouts](docs/Timeout.md)** (`@grouchibot timeout`): Temporarily restrict users from all bot commands, buttons, and reaction fame, cancel timeouts early, or list active timeouts.
  - **Bot Profile** (`@grouchibot profile set|reset`): Customize or reset the bot's per-server `avatar`, `banner`, `nick`, and `bio`.
- **Utilities**:
  - `/time`: Returns the current UTC time and local Discord timestamp.
  - `@grouchibot help`: Displays an overview of top-level mention commands.

### Technical Features

- **Modular Cog & View Architecture**: Slash and mention commands live in `cogs/`, interactive Discord Views in `views/`, and persistence in `data/`.
- **Atomic PostgreSQL Persistence & Debounced Edits**: Uses SQLAlchemy async transactions and Alembic migrations (PostgreSQL 15+) in `data/`. Persistent `fame_messages` tracking and partial unique indexes on `fame_transactions` (`(server_id, source, source_id, giver_id, receiver_id)` and `idempotency_key`) enforce one-time per-user fame actions, while per-message async debouncing batches live reaction-count message edits.
- **Pillow Fame Board & Group Avatar Graphics**: Concurrently downloads, caches, and renders circular RGBA avatars (`utils/avatars.py`) and paginated fame board table graphics (`views/fame/board_image.py`) in worker threads.
- **In-Memory Caching**: Preloads authoritative server configs and active user timeouts at startup, with per-server locked write-through on mutations and single-server reload on ambiguous commits. Uses `AsyncTTLCache` in `data/` and `utils/avatars.py` for user settings, availability, characters, ClassicRank, and avatar PNGs. Uses `async-lru` in `utils/` for Discord user/webhook bot checks and display names (alongside `bot.cached_messages` lookups to cut REST calls).
- **On-Demand Slash Command Sync**: Sync slash commands via `sync.py` to keep startup fast and avoid Discord rate limits.
- **Hot Reloading**: Auto-restart on code edits during local development via `dev.py`.
- **On-Demand Testing, Deployment & Docs Publishing**: GitHub Actions handles `!run-tests` on open PRs (publishing `ci/run-tests`), plus `!deploy` (with optional `--sync`) and `!publish-docs` on merged PRs or via `workflow_dispatch`. CI runs Ruff lint/format checks, Pyright, and `pytest`. `!deploy` requires `ci/run-tests` to pass on the PR head commit, re-runs CI on `main`, deploys over SSH via `scripts/deploy.sh`, and comments back on the PR (see the [Deployment Guide](docs/Deployment.md)).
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

# PostgreSQL 15+
DATABASE_URL=postgresql://<username>:<password>@<host>:5432/<database>
# Optional direct connection string for migrations (defaults to DATABASE_URL when unset)
# DIRECT_DATABASE_URL=postgresql://<username>:<password>@<host>:5432/<database>

# Discord Error & Health Alerts
ALERT_WEBHOOK_URL=https://discord.com/api/webhooks/<webhook_id>/<webhook_token>
```

### 3. Run Database Migrations

Requires **PostgreSQL 15 or newer**. To apply the PostgreSQL schema and indexes via Alembic:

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

Once the bot is running in your server, admins can configure the embed color, admin roles, and fame/defame reaction emojis directly inside Discord:

```text
@grouchibot config edit
```

See the [Server Configuration Guide](docs/ServerConfig.md) for all available commands, permissions, and options.

## Deployment

Automated CI checks (`ruff` + `pyright` + `pytest`) and SSH deployments to a Linux systemd service ([grouchibot.service](grouchibot.service)) are configured via GitHub Actions. See the [Deployment Guide](docs/Deployment.md) for a reference VM setup (GCP Always Free example) and GitHub secret configuration.

## Development & Code Quality

This project uses [Ruff](https://docs.astral.sh/ruff/) for linting and formatting, [Pyright](https://github.com/microsoft/pyright) for static type checking (configured in `pyproject.toml`), and [pre-commit](https://pre-commit.com/) to run checks before commits and pushes (Pyright runs on `pre-push`).

Whenever you want to run checks manually:

```bash
# Run tests with pytest
pytest

# Run Pyright static type checks
pyright

# Run all pre-commit hooks on all files
pre-commit run --all-files

# Run Ruff linter (with auto-fixes)
ruff check . --fix

# Run Ruff formatter
ruff format .
```

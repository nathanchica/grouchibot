# grouchibot

A simple Python Discord bot with various features

## Features

Commands are available as slash commands (`/`) and `@grouchibot` mention commands (which also support editing typos within 15 minutes).

### Commands by Domain

- **[Fame & Reactions](docs/Fame.md)** (`/fame`, `@grouchibot fame` / `defame`):
  - Raise, drop, set, and check user fame levels, or view the server's paginated fame leaderboard with 7-day deltas.
  - **Reaction-Based Fame**: Reacting to a `@grouchibot fame` prompt updates the live counter, and reacting to any message within 24 hours using the server's configured fame/defame emoji silently adjusts the author's fame (+1 / -1).
- **[Parties](docs/Party.md)** (`/party`, `@grouchibot party`):
  - Create and manage parties, membership rosters, and leaders, and check which party members are available now or at a queried time.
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

- **Modular Cog & View Architecture**: Slash and mention commands are organized in `cogs/`, interactive Discord Views in `views/`, and database persistence in `data/` (PostgreSQL 15+ + SQLAlchemy + Alembic).
- **Atomic PostgreSQL Persistence & Debounced Edits**: Uses SQLAlchemy async transactions (`data/`), Alembic migrations (`data/migrations/`), persistent `fame_messages` tracking, partial unique indexing on `fame_transactions` (`(server_id, source, source_id, giver_id, receiver_id)` and `idempotency_key`) to enforce one-time per-user fame actions, and per-message async debouncing for live reaction-count message edits.
- **Pillow Fame Board & Group Avatar Graphics**: Concurrently downloads, caches, and renders circular RGBA avatars (`utils/avatars.py`) and paginated fame board table graphics (`views/fame/board_image.py`) in worker threads.
- **In-Memory Caching**: Preloads authoritative server configurations and active user timeouts into memory at startup (with per-server locked write-through on mutations and fallback single-server reload on ambiguous commits), uses `AsyncTTLCache` in `data/` and `utils/avatars.py` for personal user settings, user availability, user characters, ClassicRank, and avatar PNGs, and uses `async-lru` in `utils/` for Discord user/webhook bot checks and display names (alongside `bot.cached_messages` lookups to minimize REST calls).
- **On-Demand Slash Command Sync**: Fast bot startup with rate-limit protection using `sync.py`.
- **Hot Reloading**: Fast local development via `dev.py`.
- **On-Demand Testing, Deployment & Docs Publishing**: Commenting `!run-tests` on an open PR (publishes a `ci/run-tests` commit status), or `!deploy` (optionally `!deploy --sync` for global slash command sync) or `!publish-docs` on a PR merged into `main` (or triggering `workflow_dispatch`), runs GitHub Actions; CI runs execute Ruff lint/format checks, Pyright type checks, and `pytest`, `!deploy` requires `ci/run-tests` to have passed on the PR head commit and re-runs CI on `main` before deploying over SSH to the GCP systemd service via `scripts/deploy.sh`, and workflows comment back on the PR with the result (see the [Deployment Guide](docs/Deployment.md)).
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

Once the bot is running in your server, server admins can configure the server's embed color, admin roles, and fame/defame reaction emojis directly inside Discord:

```text
@grouchibot config edit
```

See the [Server Configuration Guide](docs/ServerConfig.md) for all available commands, permissions, and options.

## Deployment

Automated CI checks (`ruff` + `pyright` + `pytest`) and SSH deployments to the GCP `e2-micro` systemd service ([grouchibot.service](grouchibot.service)) are configured via GitHub Actions. See the [Deployment Guide](docs/Deployment.md) for one-time VM and GitHub secret setup.

## Development & Code Quality

This project uses **[Ruff](https://docs.astral.sh/ruff/)** for linting/formatting, **[Pyright](https://github.com/microsoft/pyright)** for static type checking (configured in `pyproject.toml`), and **[pre-commit](https://pre-commit.com/)** to trigger checks automatically before git commits and pushes (Pyright runs on `pre-push`).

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

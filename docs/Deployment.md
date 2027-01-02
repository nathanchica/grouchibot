<!-- public-docs: ignore -->
# Reference Deployment Guide (GCP `e2-micro` + GitHub Actions)

Grouchibot runs on any Linux host with `systemd` and PostgreSQL 15+ (managed, self-hosted, or serverless such as Neon). This setup uses GitHub Actions for CI and on-demand SSH deploys to a GCP Ubuntu VM, keeping CI off the VM's RAM budget.

## Workflow Overview

- **Reusable CI Checks** (`.github/workflows/ci.yml`): Runs `ruff check .`, `ruff format --check .`, `pyright`, and `pytest` on GitHub-hosted `ubuntu-latest` when invoked by `.github/workflows/run-tests.yml` or `.github/workflows/deploy.yml`.
- **On-Demand PR Test Run** (`.github/workflows/run-tests.yml`): Triggered by commenting `!run-tests` (or `!run-tests --merge-on-green` to auto-merge the exact tested commit once checks pass) on an open pull request (requires write/maintain/admin permission), or manually via `workflow_dispatch`. Serializes the gate and notify/merge jobs per PR, rejects duplicate comments while a `ci/run-tests` run is already in flight for the PR head commit, short-circuits docs-only PRs (markdown files under `docs/` or at repo root) by marking `ci/run-tests` `success` without running CI, publishes the `ci/run-tests` commit status (`pending`, then `success`, `failure`, or `error`, guarding against stale runs overwriting a newer run's status), runs Ruff lint/format checks, Pyright type checks, and `pytest`, optionally merges the PR if `--merge-on-green` was requested and branch protection permits (then deletes the PR head branch, skipping fork branches, base/default branches, and branches targeted by another open PR; GitHub branch-protection rejections on delete are reported without failing the merge), and posts the result back to the PR.
- **On-Demand Production Deploy** (`.github/workflows/deploy.yml`): Triggered by commenting `!deploy` (or `!deploy --sync` for global slash command sync) on a pull request that has already been merged into `main`, or manually via `workflow_dispatch`.
  1. Validates the commenter has repository write/maintain/admin permission, the command syntax is valid, the PR has been merged into `main`, and the `ci/run-tests` status check passed on the PR head commit (`scripts/pr_command_gate/`). Always tests and deploys the latest `main` head so commenting on an older merged PR cannot roll back production. (If a PR was intentionally merged without `!run-tests`, run the Deploy workflow manually via `workflow_dispatch`.)
  2. Runs the `CI` workflow first; deploys only if all checks pass.
  3. SSHs into the GCP VM, checks out/resets `main` to the exact tested commit SHA, and runs `scripts/deploy.sh`.
  4. Cleans up stale repo bytecode (`__pycache__` / `*.pyc` outside `.venv` and `.git`), `~/.cache/pip`, and user-owned `/tmp/pip-*` temp directories.
  5. Reinstalls `requirements.txt` (`--no-cache-dir`) only if `requirements.txt` changed.
  6. Runs `alembic upgrade head` (using `DIRECT_DATABASE_URL` when configured in `.env`, otherwise falling back to `DATABASE_URL`). This applies any pending migrations, or exits quickly as a no-op when already at `head`.
  7. Restarts `grouchibot.service` and verifies systemd reports `active (running)`.
  8. On PR comment triggers, posts or updates a confirmation comment on the PR (`scripts/notify_pr_deploy.py`) showing the deployed commit, whether production is on the latest `main` head, slash command sync status (when `--sync` was requested), and database migration status (or posts a failure comment if `ci` or `deploy` failed).
  9. If `ci` or `deploy` fails on `main` (and `ALERT_WEBHOOK_URL` is configured), sends a failure alert embed to Discord.
- **On-Demand Public Docs Publish** (`.github/workflows/docs.yml`): Triggered by commenting `!publish-docs` on a PR merged into `main` (requires write/maintain/admin permission), or manually via `workflow_dispatch`. Posts the result back to the triggering PR when run from a comment.
- **Manual Fallback** (`workflow_dispatch` on `.github/workflows/run-tests.yml`, `.github/workflows/deploy.yml`, and `.github/workflows/docs.yml`): Run CI checks, deploys (with an optional `sync_commands` checkbox for global slash command sync), or docs publishing from the GitHub Actions tab.

## GCP VM Instance Outline (Always Free Tier)

If provisioning the VM from scratch in **Google Cloud Console → Compute Engine → VM instances**:

- **Region / Zone:** Pick an Always Free eligible US region (`us-central1`, `us-west1`, or `us-east1`).
- **Machine type:** `e2-micro` (shared 2 vCPU, 1 GB RAM).
- **Boot disk:** Ubuntu LTS (e.g., 20 GB Standard Persistent Disk; Always Free includes up to 30 GB standard PD).
- **Firewall & Network:** Allow SSH (TCP port `22`, enabled via GCP's default `default-allow-ssh` firewall rule) and keep password SSH authentication disabled.
- **External IP behavior:**
  - **Ephemeral (default):** Stays the same across normal Ubuntu OS reboots (`sudo reboot`) and service restarts, but **changes** if you Stop and Start the VM in GCP. If it changes, update `VM_HOST` in GitHub Secrets.
  - **Static (optional):** Promote the VM's IP under **VPC network → IP addresses** so it survives Stop/Start cycles. The Always Free allowance covers **1 in-use external IPv4 address** attached to an active `e2-micro` VM in an eligible region. Never leave a static IP reserved and unattached (or attached to a stopped VM you aren't running), as unattached static IPs are billed hourly.

Install baseline packages on a fresh Ubuntu VM, then clone and configure the repo:

```bash
sudo apt-get update && sudo apt-get install -y git python3 python3-venv
git clone https://github.com/nathanchica/grouchibot.git /home/your_username/grouchibot
cd /home/your_username/grouchibot
python3 -m venv .venv
.venv/bin/pip install --no-cache-dir -r requirements.txt
cp .env.example .env
# Edit .env with your DISCORD_TOKEN, DATABASE_URL (and optional DIRECT_DATABASE_URL), and ALERT_WEBHOOK_URL
```

## One-Time GCP VM Setup

Replace `your_username` below with your VM Linux username (`/home/your_username/grouchibot`), and ensure `User=` and paths in `/etc/systemd/system/grouchibot.service` (based on [grouchibot.service](../grouchibot.service)) match it.

### 1. Verify the Repository, `.env`, and `systemd` Service

On the GCP VM (as `your_username`):

```bash
cd /home/your_username/grouchibot
git status
```

Make sure:
- `.env` exists in `/home/your_username/grouchibot/.env` with valid `DISCORD_TOKEN`, `DATABASE_URL` (pointing to a PostgreSQL 15+ database), and `ALERT_WEBHOOK_URL` values (optionally set `DIRECT_DATABASE_URL` for DDL migrations on pooled endpoints such as Neon; otherwise Alembic falls back to `DATABASE_URL`).
- `.venv` exists (`python3 -m venv .venv && .venv/bin/pip install --no-cache-dir -r requirements.txt`).
- The systemd unit is installed and enabled:

```bash
sudo cp /home/your_username/grouchibot/grouchibot.service /etc/systemd/system/grouchibot.service
sudo systemctl daemon-reload
sudo systemctl enable --now grouchibot
sudo systemctl status grouchibot
```

> **If your GitHub repository is private:** Configure a read-only GitHub Deploy Key on the VM (**GitHub Repo → Settings → Deploy keys**) and set the VM's `origin` remote to `git@github.com:nathanchica/grouchibot.git` so `git fetch origin main` works non-interactively.

### 2. Create a Dedicated SSH Deploy Key

On your local machine, generate a dedicated Ed25519 keypair in `/tmp` (outside the git repo so it can never be committed) with an empty passphrase:

```bash
ssh-keygen -t ed25519 -C "github-actions-grouchibot-deploy" -f /tmp/grouchibot_deploy_key -N ""
```

Print the **public** key (`grouchibot_deploy_key.pub`) and copy the single line (`ssh-ed25519 AAAA...`):

```bash
cat /tmp/grouchibot_deploy_key.pub
```

On the GCP VM (as `your_username`), authorize that public key in `~/.ssh/authorized_keys` with strict permissions:

```bash
mkdir -p ~/.ssh
chmod 700 ~/.ssh
touch ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
echo 'PASTE_PUBLIC_KEY_LINE_HERE' >> ~/.ssh/authorized_keys
```

*(Optional hardening)* Prefix the public key line in `~/.ssh/authorized_keys` with `restrict ` so the deploy key cannot forward ports, X11, or SSH agents.

Test the key from your local machine before deleting the temporary files:

```bash
ssh -i /tmp/grouchibot_deploy_key your_username@<VM_IP> "echo SSH deploy key works"
```

Print the **private** key (`grouchibot_deploy_key`), paste the entire output (including the `BEGIN` and `END` lines) into the `VM_SSH_KEY` GitHub Secret below, and then delete both temporary key files:

```bash
cat /tmp/grouchibot_deploy_key
rm -f /tmp/grouchibot_deploy_key /tmp/grouchibot_deploy_key.pub
```

Capture the VM's host key for the required `VM_SSH_KNOWN_HOSTS` secret (and confirm the key fingerprint matches `/etc/ssh/ssh_host_ed25519_key.pub` on your VM via `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`):

```bash
ssh-keyscan -t ed25519 <VM_IP>
```

### 3. Allow Passwordless `systemctl restart grouchibot`

`scripts/deploy.sh` uses `sudo -n systemctl restart grouchibot`. Grant passwordless `sudo` **only** for restarting that single service.

First check the exact `systemctl` binary path on your VM:

```bash
command -v systemctl
```

Using that path (typically `/usr/bin/systemctl`), add a narrow `sudoers` drop-in file:

```bash
echo "your_username ALL=(root) NOPASSWD: /usr/bin/systemctl restart grouchibot" | sudo tee /etc/sudoers.d/grouchibot-deploy
sudo chmod 440 /etc/sudoers.d/grouchibot-deploy
sudo visudo -c
```

Verify it works without prompting for a password:

```bash
sudo -n systemctl restart grouchibot
```

### 4. Recommended on `e2-micro`: Add Swap Space

An `e2-micro` VM has 1 GB of RAM. If `requirements.txt` changes and `pip install` runs while the bot is running, adding a 1 GB swapfile helps prevent out-of-memory kills:

```bash
free -h
swapon --show
```

If no swap is configured and you have free disk space (`df -h`):

```bash
sudo fallocate -l 1G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

### 5. Firewall & IP Address Notes

- **Port 22:** GitHub-hosted runners connect over SSH using rotating IP ranges, so TCP port `22` (or `VM_SSH_PORT`) must be reachable on your VM's external IP (GCP's default `default-allow-ssh` firewall rule allows this; keep password SSH authentication disabled).
- **External IP changes:** If your VM uses an ephemeral external IP and is stopped/restarted in GCP, update `VM_HOST` and `VM_SSH_KNOWN_HOSTS` in GitHub Secrets. If you promoted the IP to Static, keep it attached to the active VM and make sure to release it during teardown.

### 6. Optional: VM Health Alerts via Discord Webhook (`scripts/health_alert.sh`)

To get notified in a private Discord channel if the bot stops, auto-restarts, hits an OOM kill, or crosses RAM/swap/disk thresholds (without running a heavy background monitoring agent on `e2-micro`'s 1 GB RAM):

1. In your private Discord server/channel, go to **Edit Channel → Integrations → Webhooks → New Webhook** and copy the Webhook URL.
2. Add it to `.env` on the VM (`bot.py` also requires `ALERT_WEBHOOK_URL` on startup for runtime error alerts, and `scripts/health_alert.sh` reuses the same variable; ensure `.env` stays private with `chmod 600 .env` and prefer `.env` over passing `--webhook-url` in `crontab` so the token does not appear in `ps`):

   ```env
   ALERT_WEBHOOK_URL=https://discord.com/api/webhooks/...
   ```

3. Ensure the account running cron has read access to the systemd kernel journal (required for OOM killer detection):

   ```bash
   journalctl -k -n 1
   ```

   If it reports insufficient permissions, grant journal-read access to that user (and log out/back in for your interactive shell):

   ```bash
   sudo usermod -aG systemd-journal your_username
   ```

4. Test delivery and journal access from the VM:

   ```bash
   /home/your_username/grouchibot/scripts/health_alert.sh --test
   ```

5. Schedule it via `crontab -e` (for example, every 15 minutes):

   ```cron
   */15 * * * * /home/your_username/grouchibot/scripts/health_alert.sh 2>&1 | logger -t grouchibot-health
   ```

Default thresholds (`--mem-threshold 85`, `--swap-threshold 50`, `--disk-threshold 80`, `--cooldown 21600`) can be customized via flags (see `scripts/health_alert.sh --help`), and a **Resolved** notification is sent automatically when active alerts clear. Also consider capping `systemd` journal disk usage (`SystemMaxUse=500M` in `/etc/systemd/journald.conf`).

## GitHub Repository Configuration

Go to your GitHub repository → **Settings → Secrets and variables → Actions**.

### Required Secrets

| Name | Value |
| :--- | :--- |
| `VM_HOST` | External IP (or hostname) of your GCP VM |
| `VM_USER` | SSH username on the VM (e.g., `your_username`) |
| `VM_SSH_KEY` | Full contents of the private deploy key (`grouchibot_deploy_key`) |
| `VM_SSH_KNOWN_HOSTS` | Output of `ssh-keyscan -t ed25519 <VM_HOST>` for strict host-key verification |

### Optional Secrets & Variables

| Kind | Name | Value |
| :--- | :--- | :--- |
| Secret | `VM_SSH_PORT` | Custom SSH port if not `22` |
| Secret | `ALERT_WEBHOOK_URL` | Discord webhook URL for deploy workflow failure alerts (can reuse the same webhook as `bot.py` and `scripts/health_alert.sh`) |
| Variable | `VM_APP_DIR` | Repo path on the VM (defaults to `$HOME/grouchibot`) |

> **Security tip:** Store these secrets inside the **`production` environment** (**Settings → Environments → `production`**) rather than as repository-wide secrets, and set **Deployment branches and tags** to **`main`** only. That prevents non-`main` branches from ever accessing `VM_SSH_KEY` during manual `workflow_dispatch` runs.

### Requiring `!run-tests` Before Merging (Branch Protection / Rulesets)

`!run-tests` publishes a GitHub commit status named `ci/run-tests` on the PR head commit. To block merges until `!run-tests` passes:

1. Run `!run-tests` once on a PR so GitHub records the `ci/run-tests` status context.
2. Go to **Settings → Rules → Rulesets** (or **Settings → Branches → Branch protection rules**) and edit or create a rule targeting `main`.
3. Enable **Require status checks to pass before merging** and add **`ci/run-tests`**.

Note: Branch protection rules and rulesets on GitHub require either a public repository or GitHub Pro/Team on private repositories.

## Syncing Slash Commands

Normal `!deploy` runs skip `sync.py` so deploys stay fast and avoid Discord command-sync rate limits. When you add, rename, or remove slash commands:

- Comment `!deploy --sync` on a PR merged into `main` to deploy and run `.venv/bin/python sync.py --global` (syncs globally to all servers; takes up to 1 hour to propagate).

Alternatively, open **Actions → Deploy → Run workflow** in GitHub as a manual fallback and check `sync_commands`, or SSH into the VM and run `.venv/bin/python sync.py --global` (or `.venv/bin/python sync.py` for a local guild sync using `DISCORD_GUILD_ID`) manually.

## Public Documentation Publishing (Cloudflare Pages)

`scripts/build_public_docs.py` automatically builds a static user-facing documentation bundle into `site/` (`llms-full.txt`, `llms.txt`, `index.html`, `_headers`, and cleaned copies under `site/docs/`).

- **No script edits needed for new features:** Any new `.md` file added under `docs/` is automatically discovered and included. Live slash commands are extracted from `cogs/` and live mention commands from `command_docs/help.py`.
- **Excluding internal docs/sections:** Put internal docs inside `docs/internal/` or `docs/dev/`, or add `<!-- public-docs: ignore -->` to skip an entire file. Use `<!-- public-docs: ignore-start -->` and `<!-- public-docs: ignore-end -->` around internal sections inside mixed docs (such as database tables or codebase layout).
- **Optional directives:** `<!-- public-docs: title: Custom Title -->` overrides the display title in `llms.txt` and `index.html`, and `<!-- public-docs: order: 10 -->` controls guide ordering.

### One-Time Cloudflare Pages Setup (Free Tier, No GitHub Profile Exposure)

Hosting on Cloudflare Pages gives you a neutral `https://<project>.pages.dev` URL with zero reference to your GitHub profile or repo. `.github/workflows/docs.yml` skips cleanly until configured:

1. In the Cloudflare Dashboard, go to **Workers & Pages → Create → Pages → Direct Upload** (or create an empty project named e.g. `grouchibot-docs`) so Cloudflare does not connect directly to your GitHub account.
2. Create an API Token under **My Profile → API Tokens → Create Token** (Custom token with **Account → Cloudflare Pages → Edit**).
3. Copy your Account ID from the Cloudflare dashboard sidebar.
4. In your GitHub repo under **Settings → Secrets and variables → Actions**, add:
   - Secret `CLOUDFLARE_API_TOKEN`: your Cloudflare API token
   - Secret `CLOUDFLARE_ACCOUNT_ID`: your Cloudflare Account ID
   - Variable `CLOUDFLARE_PAGES_PROJECT`: your Cloudflare Pages project name (e.g. `grouchibot-docs`)
   - *(Optional)* Variable `DOCS_BASE_URL`: defaults to `https://<CLOUDFLARE_PAGES_PROJECT>.pages.dev`
5. Comment `!publish-docs` on a PR merged into `main` (requires repository write/maintain/admin permission), or run **Actions → Publish Public Docs → Run workflow** from `main` as a manual fallback. The workflow queries the project's configured `production_branch` (Dashboard Direct Upload projects default to `production`) so deploys publish directly to `https://<CLOUDFLARE_PAGES_PROJECT>.pages.dev` instead of a branch preview URL.
6. Verify automated fetchers (such as ChatGPT) can read the published file without bot-protection blocks:

   ```bash
   curl -I -A "ChatGPT-User" https://<CLOUDFLARE_PAGES_PROJECT>.pages.dev/llms-full.txt
   ```

   You should see `HTTP/2 200` with `content-type: text/plain; charset=utf-8`.

## Database Migrations

**Minimum PostgreSQL version:** `grouchibot` requires **PostgreSQL 15 or newer** (enforced during online Alembic migrations, metadata schema creation, and bot database startup checks because schema constraints such as `ON DELETE SET NULL (shift_id)` require PostgreSQL 15+).

`scripts/deploy.sh` runs `.venv/bin/python -m alembic -c alembic.ini upgrade head` on every deploy before restarting `grouchibot.service` (preferring `DIRECT_DATABASE_URL` from `.env` if set, otherwise falling back to `DATABASE_URL`). Because Alembic checks `alembic_version`, `alembic upgrade head` is a fast no-op at `head` and still catches missing revisions if `.env` points to a fresh or restored database or is downgraded out of band. Failed migrations roll back transactionally in PostgreSQL and abort the deploy before restarting the service.

### Rules of Thumb

- **Additive migrations (default):** Let deploys apply new tables, nullable/defaulted columns, and new indexes automatically.
- **Destructive or heavy migrations:** Because migrations run briefly before `systemctl restart`, avoid dropping or renaming actively used tables/columns in a single deploy if zero-error overlap matters; split them into two PRs (add new + switch code first, drop old in a follow-up) or take a database backup/snapshot before merging. For large backfills or long locks, run them manually ahead of time outside the 10-minute deploy job timeout (`alembic upgrade head` is idempotent if already applied).
- **No automatic schema rollback:** If a migration succeeds but the new bot fails startup checks, the database stays upgraded; either fix forward or SSH in and run `.venv/bin/python -m alembic downgrade <rev>` manually.

## Teardown / Decommissioning

If you want to shut down the bot and clean up GCP resources without leaving billable items behind:

1. **Stop the service** (optional if deleting the VM immediately):

   ```bash
   sudo systemctl disable --now grouchibot
   ```

2. **Delete the GCP VM instance:**
   - In **GCP Console → Compute Engine → VM instances**, delete the instance (confirm the boot disk is also deleted if you no longer need it), or via `gcloud`:

     ```bash
     gcloud compute instances delete <INSTANCE_NAME> --zone=<ZONE>
     ```

3. **Release any reserved Static External IP (avoids hourly billing):**
   - Deleting a VM does **not** automatically release a promoted Static External IP, and unused/unattached static IPs are billed hourly.
   - Check **GCP Console → VPC network → IP addresses** and release any unused static IP, or via `gcloud`:

     ```bash
     gcloud compute addresses list
     gcloud compute addresses delete <ADDRESS_NAME> --region=<REGION>
     ```

4. **Revoke GitHub access & secrets:**
   - Delete `VM_HOST`, `VM_USER`, `VM_SSH_KEY`, `VM_SSH_KNOWN_HOSTS` (and any optional `VM_SSH_PORT`, `ALERT_WEBHOOK_URL`, `VM_APP_DIR`) under **GitHub Repo → Settings → Secrets and variables → Actions**.
   - If you added a read-only Deploy Key for a private repo under **Settings → Deploy keys**, delete it as well.
   - *(If keeping the VM running without automated deploys)* Remove the deploy key line from `~/.ssh/authorized_keys` and delete `/etc/sudoers.d/grouchibot-deploy` (`sudo rm -f /etc/sudoers.d/grouchibot-deploy`).

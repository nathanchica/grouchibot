<!-- public-docs: ignore -->
# Usage Metrics & Reporting Guide

Grouchibot tracks lightweight, privacy-conscious usage, retention, and engineering efficiency metrics directly in PostgreSQL using daily rollups (`data/metrics/`). All metric recording is **non-blocking and in-memory**; periodic 60-second flushes write to PostgreSQL only when active (non-passive) usage or DB activity is buffered, while purely in-memory passive counters (`PASSIVE_METRIC_KEYS` such as `reaction.fast_path.dropped` and cache hits) piggyback on the next active flush, the daily UTC snapshot, or shutdown drain so idle servers do not wake PostgreSQL.

---

## 1. Rollup Tables (`0004_usage_metrics`)

| Table | Primary Key | Purpose |
| :--- | :--- | :--- |
| **`usage_daily_counters`** | `(day, server_id, metric_key, user_type)` | Daily aggregated counts for commands, UI interactions, latencies, reaction fame, cache hits/misses, debouncer coalescing, retries, and domain lifecycle events (`server_id = 0` for global counters). |
| **`usage_daily_actors`** | `(day, server_id, user_id)` | Deduplicated daily active users per server with `user_type` (`admin`, `regular`, or `unknown`), `first_seen_at`, and `last_seen_at` for DAU/WAU/MAU and D7/WoW retention. |
| **`usage_daily_snapshots`** | `(day, server_id)` | Daily per-server snapshot of `member_count` reach, `active_parties`, `active_party_members`, and `has_custom_config`. |

---

## 2. User-Type Filtering (`admin` vs. `regular`)

Every command, authorized UI interaction, reaction fame action, and domain lifecycle event classifies the actor synchronously without extra DB queries (`services/metrics.py#resolve_metric_user_type`):

- **`admin`**: Member holds at least one configured `admin_role_id` in the server's cached `ServerConfig`, or Discord `Moderate Members` / `Administrator` permission when no custom admin roles are configured.
- **`regular`**: Guild member with role/permission data who is not a server admin.
- **`unknown`**: Actor without cached role/permission data (e.g., DM commands or uncached `on_raw_reaction_add` events where `payload.member` is absent).
- **`system`**: Internal efficiency and background metrics (cache hits/misses, debouncer coalescing, reaction fast-path drops/passes, DB retries, idempotency deduplications, and background temp-member expiration sweeps).

On `usage_daily_actors`, precedence `admin > regular > unknown` ensures a user seen in both roles on the same UTC day retains `admin`. UI interactions (`ui.component.invoked`, `ui.modal.submitted`) and their actor DAU entries are recorded only **after** guild, caller, restriction, and admin authorization checks succeed (`views/interaction_auth.py`).

---

## 3. Tracked Metric Keys (`data/metrics/constants.py`)

| Category | Metric Key Pattern | Notes |
| :--- | :--- | :--- |
| **Slash & Mention Commands** | `cmd.slash.<command>.<outcome>`, `cmd.mention.<command>.<outcome>` | `<outcome>` is `ok`, `rejected`, `restricted`, `db_error`, `error`, or `not_found` (`cmd.mention.unknown.not_found`). |
| **Autocomplete** | `cmd.autocomplete.<command>.<outcome>` | Tracks `ok`, `restricted`, `db_error`, `error`. |
| **Interactive UI** | `ui.component.invoked`, `ui.modal.submitted`, `ui.interaction.restricted`, `ui.interaction.caller_denied` | `invoked`/`submitted` fire post-authorization; `restricted`/`caller_denied` capture blocked attempts. |
| **Latency Buckets** | `latency.cmd_slash.<bucket>`, `latency.cmd_mention.<bucket>` | Recorded on `.ok` completions only. Buckets: `lt_100ms`, `100_250ms`, `250_500ms`, `500_1000ms`, `ge_1000ms`. |
| **Reaction Fame** | `reaction.fame_join.applied`, `reaction.fame_general.raise`, `reaction.fame_general.drop`, `reaction.fast_path.{dropped,passed}` | Measures reaction engagement and the % of reactions filtered out in-memory with zero DB queries. |
| **Debouncer** | `debouncer.fame_edit.scheduled`, `debouncer.fame_edit.coalesced`, `debouncer.fame_edit.sent_ok`, `debouncer.fame_edit.sent_error` | Measures Discord REST API edit calls avoided via `FameMessageEditDebouncer`. |
| **Caches** | `cache.server_config.{hit,miss}`, `cache.user_timeout.{hit,miss}`, `cache.user_settings.{hit,miss}`, `cache.user_availability.{hit,miss}`, `cache.user_characters.{hit,miss}`, `cache.classicrank.{hit,miss}`, `cache.avatar.{hit,miss}` | Measures cache hit rates across startup-preloaded authoritative caches (`data/server_config/cache.py`, `data/timeout/cache.py`) and TTL caches (`data/user_settings/cache.py`, `data/availability/cache.py`, `data/user_characters/cache.py`, `data/classicrank/cache.py`, `utils/avatars.py`). |
| **ClassicRank** | `classicrank.lookup.{cache_hit,api_fetch,negative_hit,stale_fallback,not_found,error}` | Tracks ClassicRank cache/DB fresh hits, API fetches, negative cache hits, stale fallbacks, 404s, and upstream lookup failures. |
| **Reliability & Safety** | `db.retry.{operations,attempted,recovered,exhausted}`, `safety.mention_idempotency.deduplicated`, `safety.fame_reaction.duplicate_blocked` | Tracks transient DB retry operations/attempts/recoveries/exhaustions, edit deduplications, and duplicate reaction blocks. |
| **Domain Lifecycle** | `party.{created,deleted,member_joined,member_joined.permanent,member_joined.temporary,member_left,member_added,member_removed,member_moved,temp_expired_swept}`, `timeout.{created,cancelled}`, `user_settings.timezone.{updated,cleared}`, `user_availability.{weekly.updated,special.updated,cleared,paused,unpaused,overrides_expired_swept}`, `user_character.{added,removed}` | Tracks lifetime party, timeout, user settings, availability, and user character activity (including records later deleted or expired). |

---

## 4. Reporting CLI (`scripts/metrics_report.py`)

`build_usage_report` automatically extends its actor-day query lookback window (`min(start_day - 7 days, end_day - 29 days)`) so `MAU`, `Stickiness (DAU/MAU)`, `D7 Retention`, and `WoW Retention` remain accurate even on short windows such as `--days 7`.

Run reports from the repository root after applying Alembic migrations (`alembic upgrade head`):

```bash
# Last 30 days across all users (plain text)
.venv/bin/python scripts/metrics_report.py --days 30

# Last 7 completed UTC days (excluding partial today) for regular users
.venv/bin/python scripts/metrics_report.py --days 7 --exclude-today --user-type regular

# Specific date range & server in JSON format
.venv/bin/python scripts/metrics_report.py --start 2026-12-01 --end 2026-12-31 --server-id 123456789012345678 --format json

# Preview or post a Discord webhook digest
.venv/bin/python scripts/metrics_report.py --days 7 --exclude-today --format webhook --dry-run
.venv/bin/python scripts/metrics_report.py --days 7 --exclude-today --format webhook
```

### Optional Weekly Digest via Cron

```cron
0 9 * * 1 cd /home/your_username/grouchibot && .venv/bin/python scripts/metrics_report.py --days 7 --exclude-today --format webhook >/dev/null 2>&1
```

Set `METRICS_WEBHOOK_URL` in `.env` if you want digest embeds sent to a different channel than `ALERT_WEBHOOK_URL`.

---

## 5. Sample Ad-Hoc SQL Queries

```sql
-- Daily Active Users (DAU) split by admin vs. regular over the last 30 days
SELECT day, user_type, COUNT(DISTINCT user_id) AS dau
FROM usage_daily_actors
WHERE day >= CURRENT_DATE - INTERVAL '30 days'
GROUP BY day, user_type
ORDER BY day DESC, user_type;

-- Top commands for regular users over the last 30 days
SELECT metric_key, SUM(count) AS total
FROM usage_daily_counters
WHERE day >= CURRENT_DATE - INTERVAL '30 days'
  AND user_type = 'regular'
  AND (metric_key LIKE 'cmd.slash.%.ok' OR metric_key LIKE 'cmd.mention.%.ok')
GROUP BY metric_key
ORDER BY total DESC
LIMIT 15;
```

# Availability Guide

Each Discord user can maintain a personal recurring weekly availability schedule (`Mon`–`Sun`) and date-specific special hours in **grouchibot**. Like [Personal User Settings](UserSettings.md) and [User Characters](UserCharacters.md), availability is tied to your Discord account and **applies globally across every server** where you use **grouchibot**.

---

## Commands

| Command | Visibility | What it does |
| :--- | :--- | :--- |
| `/availability view [user] [public]` | Ephemeral *(or public with `public: true`)* | Shows the effective **Next 7 Days** plus any upcoming special dates beyond day 7. Private views convert times to your configured timezone (or UTC if unset) and include **Edit Weekly**, **Edit Special**, and **Clear** buttons on your own card; public cards render in **UTC** with a **View in My Timezone** button for any viewer. |
| `/availability edit` | Ephemeral launcher → modal | Defers ephemerally (`SlashDeferPolicy.EPHEMERAL`), loads your saved weekly schedule (`use_cache=True`), and displays an ephemeral `AvailabilityEditLauncherView` (**Edit Weekly** / **Cancel**) whose button opens the pre-filled multi-line editor without extra DB calls (leave blank to clear weekly hours). |
| `/availability special` | Ephemeral launcher → modal | Defers ephemerally (`SlashDeferPolicy.EPHEMERAL`), loads your active special hours (`use_cache=True`), and displays an ephemeral `AvailabilityEditLauncherView` (**Edit Special Hours** / **Cancel**) whose button opens the pre-filled multi-line editor without extra DB calls (leave blank to clear all special hours). |
| `/availability clear [scope]` | Ephemeral confirmation | Prompts before clearing `all` saved availability, `weekly` hours only, or `special` hours only. |
| `/availability pause [user]` | Ephemeral status | Pauses your availability so you are hidden from `/party availability` searches (`user` is admin only). |
| `/availability unpause [user]` | Ephemeral status | Resumes your paused availability so you appear in `/party availability` searches again (`user` is admin only). |
| `@grouchibot availability [@user]` *(alias: `avail`)* | Public message | Posts the target user's (or your own) availability card in **UTC** with a **View in My Timezone** button, without pinging anyone. |
| `@grouchibot availability help` *(or `avail help`)* | Public message | Displays the mention command usage summary. |
| `/party availability <alias> [when]` / `@grouchibot party <alias> availability [when]` *(alias: `avail`)* | Public paginated card | Finds active members of `<alias>` available at `<when>` (`now` by default; accepts e.g. `in 2hrs`, `6pm`, `tomorrow 6pm`, `fri 6pm`, `dec 12 3pm`; date-only inputs without a time are rejected). Requires your personal timezone to be set. See the [Party Guide](Party.md) for details. |

> **Slash-only edits & expired sweeps:** `@grouchibot avail edit`, `special`, `clear`, `pause`, and `unpause` redirect to their `/availability` slash commands so personal schedule edits stay ephemeral. Expired special-date overrides older than 2 UTC days are automatically pruned in the background once per UTC day (and on bot startup) alongside the daily metrics snapshot.

### Interactive Self-Card Modals & Read Caching

- **Fast-path vs. launcher fallback in `AvailabilityView`:** When `load_availability_view` loads your own card (`is_self=True`), it attaches `owner_state: UserAvailabilityState` to `EffectiveAvailabilityView` (never populated when `is_self=False`, preserving target user timezone privacy). Clicking **Edit Weekly** or **Edit Special** on an ephemeral self-card uses that preloaded `owner_state` to open the pre-filled modal immediately with **zero DB calls**; if `owner_state` is `None`, the button falls back to deferring ephemerally (`EPHEMERAL_THINKING`), reading `load_user_availability(..., use_cache=True)`, and showing an ephemeral `AvailabilityEditLauncherView` whose button opens the modal and calls back to refresh the parent card on save.
- **Cache-first read paths (`use_cache=True`):** Read and preview operations (`/availability view`, `@grouchibot avail`, **View in My Timezone**, `/availability edit`/`special`/`clear` pre-checks, **Clear** button pre-check, and post-mutation card refreshes) read through `AsyncTTLCache` (`use_cache=True`). Because availability and timezone mutations synchronously invalidate the affected user's cache entries on commit in `data/availability/` and `data/user_settings/`, cached reads stay consistent while authoritative write paths in `services/availability/` still re-read with `use_cache=False` under per-user async locks.

---

## Core Rules & Scope

- **Recurring weekly schedule (`Mon`–`Sun`):** Represents your regular weekly training/play hours rather than specific calendar dates.
- **Special hours & one-time dates:** Calendar-date overrides in your local timezone that can **add extra hours** (`+` / `add` / `extra`), **replace** a date's regular hours (`replace` / `only` or default), or mark **days off** (`off` / `unavailable`). Users with no recurring weekly schedule can also use special hours standalone for one-time dates.
- **30-minute granularity:** All start and end times (and spontaneous durations) must fall on `:00` or `:30` boundaries.
- **Local wall-clock storage:** Hours are stored in your local time (`day_of_week` or `override_date`, start minute, end minute) rather than a fixed UTC offset so Daylight Saving Time changes never silently shift your schedule. Conversions for other viewers, charts, and party rotations are projected on demand using your configured timezone.
- **Timezone prerequisite & privacy:**
  - You must have a personal timezone configured in [User Settings](UserSettings.md) before saving availability.
  - Changing your timezone keeps your saved local wall-clock hours and dates and interprets them in the new timezone.
  - Clearing your timezone requires confirmation if you have saved availability and deletes your saved schedule (weekly and special) together with your timezone so hours are never left without a zone.
  - Exact IANA timezone identifiers are never exposed publicly in channel messages.

---

## Pausing & Resuming Availability

- **Hiding from searches & views:** Running `/availability pause` keeps your saved weekly and special hours intact while hiding you from `/party availability` (`@grouchibot party <alias> avail`) searches. Anyone viewing your availability via `/availability view`, `@grouchibot avail`, or **View in My Timezone** sees a notice that your availabilities are currently paused instead of your schedule.
- **Re-pausing reminder:** Running `/availability pause` when already paused returns a notice that your availabilities are currently paused and reminds you to use `/availability unpause` to unpause.
- **Preserved across edits:** Updating weekly or special hours (or clearing only one scope while other hours remain) preserves your paused status; clearing `all` saved availability, clearing your timezone, or having expired-only special hours pruned resets paused status.
- **Admin moderation (`user`):** Passing `user` to `/availability pause` or `/availability unpause` requires server admin access (configured Admin Roles, or Discord `Moderate Members` / `Administrator` when unset), targets a non-bot member of the server, applies globally across servers, and writes an audit log entry. Targeting yourself behaves identically to omitting `user` with no admin check.

---

## Schedule Text Syntax

### Structure & Separators

- **Line-by-line or single-line:** Writing one day-group per line is recommended for readability, and multiple rules on the same line separated by `;`, `,`, `&`, or `and` are also accepted.
- **Whitespace & blank input:** Blank lines, extra spaces/tabs, and trailing commas or semicolons are ignored. Submitting blank or whitespace-only text represents an empty schedule (clears saved availability).
- **Additive rules:** Every rule adds available hours and merges with earlier rules. Negative/subtraction keywords (such as `off` or `none`) are not supported — simply omit days you are unavailable.
- **Limits:** Up to **1,000 characters** and **50 rules** per submission.

### Day Expressions

Day names are **case-insensitive** and accept an optional trailing colon (`Mon:` or `Mon-Fri:`):

| Type | Accepted Formats |
| :--- | :--- |
| **Full names & plurals** | `Monday`–`Sunday`, `Mondays`–`Sundays` |
| **Standard abbreviations** | `Mon`, `Tue` / `Tues`, `Wed` / `Weds`, `Thu` / `Thur` / `Thurs`, `Fri`, `Sat`, `Sun` *(optional trailing `.`, e.g. `Mon.`)* |
| **Two-letter codes** | `Mo`, `Tu`, `We`, `Th`, `Fr`, `Sa`, `Su` *(optional trailing `.`)* |
| **Day ranges** | Joined by `-`, `–`, `—`, `−`, `~`, `to`, `thru`, or `through` (`Mon-Fri`, `Mon to Fri`), including wrap-around (`Fri-Mon` → `Fri`, `Sat`, `Sun`, `Mon`) |
| **Day lists** | Separated by `,`, `/`, `&`, or `and` (`Mon, Wed, Fri`, `Mon/Wed/Fri`, `Mon-Wed, Fri`, `Mon & Fri`) |
| **Group keywords** | `weekday` / `weekdays` (`Mon`–`Fri`), `weekend` / `weekends` (`Sat`–`Sun`), `daily` / `everyday` / `every day` / `all` / `all week` / `all days` (`Mon`–`Sun`) |

### Time Ranges & All-Day Keywords

- **All-day keywords:** `all day`, `allday`, `anytime`, `any time`, `24h`, `24hr`, `24hrs`, `24 hours`, or `24/7` after a day expression marks those days as available for the full 24 hours (`12:00 AM - 12:00 AM`). Standalone `24/7` marks all seven days (`Mon`–`Sun`) as all day.
- **Multiple ranges per rule:** Separate multiple windows with `,`, `&`, or `and`. You can either omit the repeated day or repeat it explicitly — both parse identically:
  - `mon 11am-2pm, 5pm-8pm, tues 8am-5pm`
  - `mon 11am-2pm, mon 5pm-8pm, tues 8am-5pm`
- **Range separators:** `-`, `–`, `—`, `−`, `~`, `to`, `thru`, or `through` (e.g. `6pm-11pm`, `6pm to 11pm`).
- **12-hour & 24-hour times:**
  - **12-hour:** `6pm`, `6p`, `6:30pm`, `6:30 PM`, `6:30 p.m.`, `12am`, `12a`, `12pm`, `noon`, `midnight`.
  - **24-hour:** `00:00`, `09:00`, `18:30`, `24:00` (as an end time). Must include `:MM` whenever `am`/`pm` is omitted.
  - **Mixed formats:** `18:30-11pm` and `09:00-5pm` are accepted cleanly.
- **Shared-suffix `am`/`pm` inheritance:**
  - When a start time omits `am`/`pm` and the end time specifies `am`/`pm` (for example `6-11pm`, `12-4pm`, `6:30-11pm`, `9:30-11:30am`), the start time inherits the end time's `am`/`pm` **only when `start < end`** in that half of the day.
  - Leading-zero 24-hour start times such as `06:30-11pm` or `09:00-5pm` keep their 24-hour meaning (`6:30 AM` and `9:00 AM`).
  - Ambiguous descending ranges like `9-2am` or `9-5pm` are rejected with a suggestion instead of guessing (see [Validation & Rejected Inputs](#validation--rejected-inputs)).
- **Midnight semantics:**
  - Full 24 hours: `12am-12am`, `00:00-00:00`, `00:00-24:00`, `midnight-midnight`, and `12am-midnight` all resolve to a full 24-hour day (`00:00`–`24:00`).
  - End of day: `9pm-12am`, `9pm-midnight`, `21:00-00:00`, and `21:00-24:00` end at midnight on the same day without spilling into the next day.

### Examples

**Multi-line input:**

```text
Mon-Fri 6-11pm
Sat 1:30pm-5pm, 9pm-2am
Sun 10pm-midnight
```

Normalized schedule:

```text
Mon-Fri 6:00 PM - 11:00 PM
Sat 1:30 PM - 5:00 PM, 9:00 PM - 12:00 AM
Sun 12:00 AM - 2:00 AM, 10:00 PM - 12:00 AM
```

**Single-line comma-separated input:**

```text
mon-fri 8am-5pm, weds 6-9pm, thurs 6-7pm, sat 10pm-3am
```

Normalized schedule:

```text
Mon-Tue, Fri 8:00 AM - 5:00 PM
Wed 8:00 AM - 5:00 PM, 6:00 PM - 9:00 PM
Thu 8:00 AM - 5:00 PM, 6:00 PM - 7:00 PM
Sat 10:00 PM - 12:00 AM
Sun 12:00 AM - 3:00 AM
```

---

## Normalization, Overnight Wrapping & Canonical Output

- **Overnight splitting:** Ranges where the end time is earlier than the start time (such as `Fri 9pm-2am`) automatically split at midnight (`Fri 9:00 PM - 12:00 AM` and `Sat 12:00 AM - 2:00 AM`). Overnight hours on **Sunday** wrap cleanly into **Monday** (`12:00 AM` onward).
- **Automatic coalescing:** Overlapping or touching intervals on the same day — including overnight spillover that meets the next day's hours (such as `Sun 10pm-2am` + `Mon 2am-5am`) — are merged automatically into sorted, non-overlapping windows.
- **Canonical editor formatting:** When displaying or pre-filling your schedule for editing, weekdays with identical windows are grouped together (for example `Mon-Fri` or `Mon-Wed, Fri`), full 24-hour days render as `all day`, and each group appears on its own line in a format that parses back identically.

---

## Validation & Rejected Inputs

All rules in a submission are validated together in one pass so every line error can be reported at once; nothing is saved if any rule fails validation.

| Rejected Case | Example | Why It Is Rejected / How to Fix |
| :--- | :--- | :--- |
| **Non-30-minute times** | `Mon 6:15pm-11pm` | Minutes must be `:00` or `:30`. |
| **Ambiguous shared `am`/`pm`** | `Sat 9-2am`, `Sat 9-12am`, `Sat 11-12pm`, `Mon 9-5pm`, `Mon 12-12pm` | Start time wouldn't precede end time in the same `am`/`pm`; write both sides explicitly (e.g. `9pm-2am`, `9am-5pm`, `11am-12pm`). |
| **Missing `am`/`pm` / bare numbers** | `Mon 6-11`, `Mon 18-23`, `Mon 6pm-11`, `Mon 9-midnight`, `Mon 13-5pm` | Bare hours without `am`/`pm` or `:MM` are rejected; add `am`/`pm` or use 24-hour `HH:MM` (e.g. `18:00-23:00`). |
| **Invalid clock values** | `Mon 0pm-5pm`, `Mon 13pm-15pm`, `Mon 25:00-26:00`, `Mon 24:30-25:00`, `Mon 6:60pm-11pm` | 12-hour clocks must be `1`–`12`, 24-hour clocks `00:00`–`23:59` (or `24:00` as end), and minutes `00`–`59`. |
| **`24:00` start time** | `Mon 24:00-02:00` | Use `00:00` or `12am` for a midnight start; `24:00` is only valid as an end time. |
| **Zero-length range** | `Mon 6pm-6pm`, `Mon 12pm-12pm`, `Mon noon-noon`, `Mon 18:00-18:00` | Non-midnight start and end times cannot be identical. *(Use `12am-12am`, `00:00-24:00`, or `all day` for 24h.)* |
| **Unavailable / negative keywords** | `off`, `Sun off`, `Wed none`, `Thu unavailable`, `Fri busy`, `Sat closed` | Subtraction/unavailable keywords aren't supported; omit unavailable days instead (submit blank input to clear saved availability). |
| **Missing days** | `6-11pm`, `all day` | Every rule (except standalone `24/7`) must begin with one or more days or a day group. |
| **Missing schedule** | `Mon-Fri`, `Mon-Fri:` | Days must be followed by `all day` / `24/7` or at least one time range. |
| **Incomplete time range** | `Mon 6pm`, `Mon 6pm-11pm, 2am`, `Mon 6pm-` | A single time without a range separator and end time is incomplete. |
| **Separator-only input** | `;;;`, `,,,` | Contains separators without any rules. |
| **Syntax errors** | `Funday 6-11pm`, `Mon 6pm 11pm`, `Mon 6:5pm-11pm` | Unrecognized day/token, missing separator between ranges, or malformed minute digits. |
| **Size limits** | `> 1,000` chars or `> 50` rules | Exceeds the maximum submission length or rule count. |

---

## Special Hours & One-Time Availabilities

Special hours let you override specific calendar dates (from **today** up to **90 days ahead** in your local timezone, capped at **60 active dates**) without altering your regular weekly schedule.

### Override Modes

- **`replace` (Modify / Limit hours — default for timed entries):** Replaces your regular recurring hours on that date with the specified windows (e.g. `Dec 18 8-10pm`, `Dec 18 only 8-10pm`, `Dec 18 replace 8-10pm`).
- **`add` (Extra hours):** Adds extra windows on top of your regular recurring hours for that date using `+`, `add`, or `extra` (e.g. `Dec 18 + 1-3pm`, `Dec 18 add 1pm-3pm`).
- **Days off (`off` / `unavailable` / `none` / `busy` / `closed`):** Marks the date(s) as completely unavailable (`replace` with no windows), e.g. `Dec 24-26 off`.

### Date Expressions

Date expressions are **case-insensitive** and accept an optional trailing colon (`Dec 18:`):

| Type | Accepted Formats | Notes |
| :--- | :--- | :--- |
| **Relative days** | `today`, `tomorrow` (`tmr`, `tmrw`) | Resolved against your local calendar date. |
| **Month + Day** | `Dec 18`, `December 18`, `Dec 18th`, `18 Dec`, `18th Dec 2026`, `Dec 18, 2026` | Full & 3-letter month names (`Jan`–`Dec`, `Sept`, optional `.`). Omitted year infers the next upcoming occurrence within the 90-day horizon. |
| **Optional weekday prefix** | `Fri Dec 18`, `Fri, Dec 18`, `Fri, 18 Dec`, `Fri 18th Dec`, `Fri, 2026-12-18` | Verified against the resolved calendar date; mismatches are rejected with the actual weekday. |
| **ISO Date** | `2026-12-18` | Universally unambiguous `YYYY-MM-DD`. |
| **Date ranges** | `Dec 24-26`, `Dec 24 to 26`, `Dec 24-26, 2026`, `Dec 30 - Jan 2`, `today - tomorrow`, `2026-12-24 to 2026-12-26` | Up to **31 days** per single range; cross-year rollover (`Dec 30 - Jan 2`) is inferred automatically. |
| **Date lists** | `Dec 14, Dec 16, Dec 18`, `Dec 14, 16, 18`, `Dec 14, 16-18, 20`, `today & tomorrow` | Separated by `,`, `&`, or `and`. Shorthand day numbers inherit the preceding month (and explicit year, if given). |

### Spontaneous & Duration Shortcuts

- **`now for <duration>` / `for <duration>` / `next <duration>`:** Starts at the current 30-minute slot boundary in your local timezone (e.g. `14:17` → `2:00 PM`) and extends by `<duration>` (`30m` to `24h` in 30-minute increments, such as `now for 2h`, `for 1h 30m`, `next 3 hours`). Defaults to `add` mode unless `only`/`replace` specifies otherwise.
- **`now - <time>` / `now until <time>`:** Starts at the current 30-minute slot boundary and runs until `<time>` (e.g. `now - 11pm`, `now until midnight`, `now - 2am`).
- **`<time> for <duration>`:** Starts at `<time>` and extends by `<duration>` (e.g. `Dec 19 8:00 AM for 24h`, `Dec 19 6pm for 3h`).

### Overnight Spillover & Canonical Formatting

- **Anchored overnight spillover:** Overnight special windows (such as `Dec 19 9pm-2am`) stay anchored to `Dec 19` (`9:00 PM - 2:00 AM`) and extend into `Dec 20` up to 24 hours total (`end_minute <= 2880`) without replacing `Dec 20`'s regular schedule.
- **24-hour non-midnight windows:** A full 24-hour window starting after midnight (e.g. `Dec 19 8:00 AM for 24h`) is preserved canonically as `Dec 19 8:00 AM for 24h`.
- **Canonical grouping:** Consecutive dates with identical mode and windows are compressed into ranges (e.g. `Dec 24-26 off`, up to 31 days per line) for lossless editing.

### Special Hours Validation & Limits

- **Limits:** Up to **1,000 characters**, **50 rules**, **60 active override dates**, **90-day horizon**, and **31 days** per single range.

| Rejected Case | Example | Why It Is Rejected / How to Fix |
| :--- | :--- | :--- |
| **Ambiguous numeric dates** | `04/05 6-11pm`, `12/18/2026 off`, `12-18-2026 6-11pm` | Numeric slash/D-M-Y dates are rejected to avoid `MM/DD` vs `DD/MM` confusion; use `Apr 5` or ISO `2026-04-05`. |
| **Weekday-only rules** | `Mon 6-11pm`, `Mon-Fri 6-11pm`, `weekdays 6-11pm`, `next Friday 6-11pm` | Recurring weekdays belong in `/availability edit`; provide specific calendar dates (e.g. `Fri, Dec 18 6-11pm`). |
| **Invalid calendar date** | `Feb 30 6-11pm`, `Apr 31 off`, `2027-02-29 off` | Non-existent calendar date or leap-day in a non-leap year. |
| **Past or out-of-horizon date** | `yesterday 6-11pm`, `Dec 5 6-11pm`, `2028-01-01 off` | Dates must fall between today and `today + 90 days` in your local timezone. |
| **Invalid or oversized range** | `Dec 26-24 off`, `Dec 1 - Jan 15 off` | End date cannot precede start date, and a single range cannot exceed 31 days. |
| **Weekday/date mismatch** | `Mon, Dec 18 6-11pm` | The stated weekday does not match the actual weekday of that calendar date. |
| **Mode conflicts** | `Dec 18 + off`, `Dec 18 + 1-3pm, Dec 18 8-10pm`, `Dec 18 8-10pm, Dec 18 off` | Cannot combine `+`/`add` with `off`, or mix `add`, `replace`, and `off` for the same date in one submission. |
| **Duration errors** | `now for 45m`, `now for 15m`, `now for 25h`, `now for` | Durations must be `30m`–`24h` in 30-minute increments. |
| **Window > 24h on one date** | `Dec 18 8:00 AM for 24h, Dec 18 7:00 AM - 10:00 AM` | Merged availability anchored to a single date cannot span more than 24 continuous hours. |
| **Missing dates** | `6-11pm`, `all day`, `24/7`, `off` | Every rule must specify a calendar date or spontaneous expression (`now for ...`). |

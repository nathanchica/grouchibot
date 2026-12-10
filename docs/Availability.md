# Weekly Availability Guide

> **Note:** This guide currently documents the core availability rules and schedule text syntax. Commands and interactive UI flows will be added here as the remaining milestones are built.

Each Discord user can maintain a personal recurring weekly availability schedule (`Mon`–`Sun`) in **grouchibot**. Like [Personal User Settings](UserSettings.md) and [User Characters](UserCharacters.md), availability is tied to your Discord account and **applies globally across every server** where you use **grouchibot**.

---

## Core Rules & Scope

- **Recurring weekly schedule (`Mon`–`Sun`):** Represents your regular weekly training/play hours rather than specific calendar dates.
- **30-minute granularity:** All start and end times must fall on `:00` or `:30` boundaries.
- **Local wall-clock storage:** Hours are stored in your local time (`day_of_week`, start minute, end minute) rather than a fixed UTC offset so Daylight Saving Time changes never silently shift your schedule. Conversions for other viewers, charts, and party rotations are projected on demand using your configured timezone.
- **Timezone prerequisite & privacy:**
  - You must have a personal timezone configured in [User Settings](UserSettings.md) before saving availability.
  - Changing your timezone keeps your saved local wall-clock hours and interprets them in the new timezone.
  - Clearing your timezone requires confirmation if you have saved availability and deletes your saved schedule together with your timezone so hours are never left without a zone.
  - Exact IANA timezone identifiers are never exposed publicly in channel messages.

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

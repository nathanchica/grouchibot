# Player Rotation System: User Requirements & Flows

This guide describes how the 24/7 map-holding player rotation system works from a player, leader, and server admin perspective. It focuses purely on rules, workflows, and expected behavior.

---

## 1. Core Concepts: 30-Minute Time Blocks

- **48 fixed time blocks per day:** Every day is divided into fixed 30-minute time blocks aligned to `:00` and `:30` (`00:00-00:30`, `00:30-01:00`, ..., `23:30-00:00`).
- **Key terms:**
  - **Rotation:** A 24/7 schedule bound to one Discord channel or thread.
  - **Team:** A group of slots inside a rotation (for example, separate in-game channels or parties such as `ch19` and `ch20`).
  - **Slot (Map Position):** A specific spot on the map a player holds (for example, `Top Platform`, `Bottom Platform`, `Left Rope`).
  - **Time Block:** One fixed 30-minute window on the clock (for example, `6:00-6:30`).
  - **Shift (Run):** Back-to-back time blocks assigned to the same player on the same slot. Even though scheduling uses 30-minute blocks underneath, consecutive blocks appear as a single continuous bar (for example, `6:00-8:00`) and only require one check-in at the start.
- **How saved availability is used:**
  - Saved availability is used strictly for **auto-scheduling** and choosing who gets pinged during **cover searches**.
  - The auto-scheduler only assigns a player to a 30-minute block if their saved availability covers the entire 30 minutes. For example, availability of `6:00-7:15` covers `6:00-6:30` and `6:30-7:00`, but not `7:00-7:30`.
  - Manually claiming open blocks and manual leader assignments work regardless of a player's saved availability.
- **Mid-block actions:**
  - Starting a rotation, manually assigning someone, or claiming an open slot mid-block (for example, at `6:12`) covers the remainder of the current `6:00-6:30` block and continues cleanly onto regular `:30`/`:00` boundaries afterward.
  - That partial current block counts as 1 block toward the 18-hour continuous limit.

---

## 2. Rotations, Channels, Teams & Permissions

- **One rotation per channel:**
  - Each rotation belongs to one Discord server and is bound to a single unused text channel or unlocked thread. Bound channels are unique across rotations in the server.
  - Most day-to-day commands run directly inside the rotation's channel without needing to type the rotation's alias.
  - Discovery and admin commands (`list`, `view`, `channel`, `delete`) can be run from other channels using the rotation's alias.
- **Rotation settings:**
  - Name (1-50 characters), short alias (1-8 lowercase characters, excluding reserved subcommand names, unique across rotations within the server), access mode (`public` or `private`), and optional short description (up to 200 characters).
  - Each rotation receives a dedicated **non-mentionable** Discord role (`Rotation-<alias>`) so members can display it on profiles without risking accidental mass pings to sleeping teammates.
- **Roles & permissions:**
  - **Server Admins:** Can create, move (`channel`), and delete rotations, plus perform any leader action.
  - **Rotation Leaders (0-25 per rotation):** Can edit settings, manage teams, slots, and priorities, add or remove roster members, promote or demote other leaders, start or stop the rotation, and manually override assignments. Leaders do not have to be on the playing roster, and leaderless rotations are allowed.
  - **Roster Members (up to 1,000 per rotation):** Eligible players who participate in auto-scheduling, check-ins, cover requests, and claiming open blocks.
- **Teams & slots:**
  - Up to **25 teams** per rotation. New rotations start with a default `Team 1` so single-team rotations can add slots and start immediately.
  - Up to **25 named slots** per team (1-30 characters, unique within the team, shown in creation order).
  - Up to **25 priority roster members** per slot who receive first preference on that slot when open blocks are scheduled or filled.
- **Channel safety:**
  - If the bound channel or thread is deleted, locked, or the bot loses permission to view or send messages there, the rotation stops automatically. Active playtime ends at that moment, upcoming blocks are freed, and active cover searches are cancelled, while teams, slots, priorities, roster, leaders, and playtime totals are preserved so an admin can move or delete the rotation later.

---

## 3. Joining, Eligibility & No Double-Booking

To join a rotation (or be added by a leader), be auto-scheduled, or claim an open block, a player must meet all of the following requirements:

1. **Personal timezone configured.**
2. **At least one registered character.** If a player has multiple characters, their oldest/primary character represents them on schedules, rosters, and level tie-breakers.
3. **Active, unpaused availability configured** (at least one recurring weekly window or an upcoming special-date window).
4. **Active, unrestricted server member:** Still in the Discord server, not currently timed out by the bot, and not holding a server-configured blocked role.

Additional roster rules:
- **No double-booking across the server:** A player can hold at most one slot across all running rotations in the same Discord server during any 30-minute block.
- **Public vs. private access:** Any eligible server member can self-join a `public` rotation. Only leaders or admins can add members to a `private` rotation (or join it themselves).
- **Leaving or losing eligibility:**
  - **Leaving the rotation (`/rotation leave`), removed by a leader, leaving the Discord server, or becoming restricted (timeout or blocked role):**
    - Removed from the roster (if leaving/removed), removed from slot priority lists, and cleared from pre-start seeds.
    - All of their active and upcoming blocks (including confirmed/locked shifts) are vacated immediately, ending any active playtime at that exact second.
    - Blocks more than 15 minutes away are immediately auto-scheduled for teammates; any active or imminent blocks (within 15 minutes) open a cover search and appear on the sticky claim board.
  - **Pausing availability, clearing timezone, or removing their last character** (while still an unrestricted server member):
    - Unconfirmed auto-scheduled future blocks are freed quietly for teammates, and the player cannot be auto-scheduled or claim open blocks until they meet all requirements again.
    - Any active or already-confirmed shifts stay on them until finished or released through `/rotation cover`.

---

## 4. Rotation Lifecycle (Stopped vs. Running)

### While Stopped
- No auto-scheduling, check-ins, cover pings, playtime tracking, or sticky claim board run.
- Leaders can freely set up teams, slots, and priority lists.
- Leaders can **pre-seed** players who are already holding slots before turning the rotation on (without spamming the channel). A player can only be pre-seeded on one slot at a time within the same stopped rotation. Pre-seeds wait until `/rotation start` so durations do not tick down during setup. If no duration is given on a seed, it defaults to 1 block (30 minutes).
- Viewing the schedule while stopped shows all configured slots as open alongside any pre-seeded starting blocks.

### Starting (`/rotation start`)
- Requires bot view/send access in the bound channel, at least 1 team, and at least 1 slot.
- Consumes and clears pre-start seeds:
  - Each seeded player is checked for eligibility and conflicts with other running rotations.
  - Valid seeds immediately become locked active shifts, and playtime begins tracking from the exact start timestamp.
  - Invalid or conflicting seeds are skipped with a clear warning in the start summary.
- Populates the rolling 24-hour schedule:
  - **Blocks more than 15 minutes away** are auto-scheduled immediately (for example, starting at `6:12` auto-schedules from `6:30` onward; starting at `6:16` leaves `6:00-6:30` and `6:30-7:00` open for claims and auto-schedules from `7:00` onward).
  - **Unseeded current or imminent blocks (within 15 minutes)** are left open for claims (and ping available candidates when at least 15 minutes remain in the gap). Claiming an open starting block never pushes back or displaces a player who was already scheduled for a later block.
- Posts a public start announcement mentioning starting holders and shows the sticky claim board if any immediate or imminent blocks are open.

### Stopping (`/rotation stop`)
- Immediately ends all active playtime tracking at that exact second.
- Frees all active and upcoming blocks so players can be scheduled by other running rotations in the server.
- Cancels active check-ins and cover searches and removes the sticky claim board.
- Preserves teams, slots, priority lists, roster, leaders, channel binding, and recorded playtime history.

---

## 5. How Auto-Scheduling Works

- **Rolling 24-hour schedule:** While running, the schedule stays populated 18 to 24 hours ahead (36 to 48 blocks) and extends forward automatically as time moves on.
- **15-minute imminent cutoff:** The auto-scheduler only fills open blocks starting **more than 15 minutes from now**. Open blocks within 15 minutes are filled via player claims and cover pings.
- **No bumping already-scheduled players:**
  - Once a player is scheduled for a block on the 24-hour schedule (even before they check in), they are never pushed off it just because another player joins, updates availability, or gets added to a priority list.
  - New players, priority changes, and added availability take effect on open blocks (such as newly freed gaps or newly added future schedule hours the next day).
- **Single-block gaps are filled:** There is no minimum shift length for auto-scheduling; if an eligible player is available for a single 30-minute open block, the scheduler can assign them.
- **Priority preference & continuity (when filling open blocks):**
  1. **Priority members first:** Priority members for a slot always take preference over general roster members when filling an open block. If the player from the previous block is a priority member for that slot and is still eligible, available, unbooked, not opted out, and under the 18-hour limit, they continue seamlessly; otherwise the highest-ranked available priority member is chosen. All slots evaluate their priority pools before any slot pulls from the general roster so a general slot cannot steal a priority member away from their priority slot in the same block.
  2. **General roster next:** If no priority member can take the block, a continuing general-roster holder from the previous block stays on the slot; otherwise the highest-ranked available general member is chosen.
- **Candidate ranking (within the priority pool and within the general pool):**
  1. **Least rotation time over the rolling past 7 days** (combining actual tracked playtime so far plus already-scheduled upcoming blocks up to the block being filled).
  2. **Known character level** ahead of unscanned characters, then highest character level.
  3. **Most consecutive available blocks** starting from that block (reduces unnecessary handoffs).
  4. **Earliest roster join order** as the final tie-breaker.
- **18-hour continuous limit (36 consecutive blocks):**
  - No single continuous shift (auto-scheduled, manual, claimed, or seeded) can exceed 18 hours.
  - Once a player reaches 36 consecutive blocks, the auto-scheduler hands block 37 to another eligible available player.
  - If nobody else is available, block 37 is left `OPEN`. Once it enters the 15-minute claim window, the player can explicitly click **Claim** to start a brand-new shift (where block 37 becomes block 1 of a fresh 18-hour counter).
- **Editing availability after being scheduled:**
  - **Before check-in confirmation:** If a player edits or pauses their availability so it no longer covers an unconfirmed auto-scheduled block, that block is freed quietly and auto-scheduled for someone else.
  - **After confirming a check-in (or on a claimed, manual, or seeded shift):** The entire confirmed shift stays locked to that player regardless of availability changes. If they can no longer make it, they use `/rotation cover`.

---

## 6. Playtime Tracking

The rotation tracks actual active time held by each player down to the **second**, rather than crediting whole 30-minute blocks:

- **When playtime starts:**
  - Confirmed scheduled shifts start at the scheduled shift start time (waiting during the 15-minute check-in window never counts as playtime).
  - Pre-seeded shifts start at the exact second `/rotation start` runs.
  - Immediate claims and immediate leader assignments start at the exact second the player takes over the slot.
- **When playtime ends:**
  - Natural end of a shift.
  - The exact second another player claims a `Needs Cover` slot (the outgoing player is credited up to the handoff, and the incoming player starts at that exact second).
  - The exact second a player clicks **Drop**, a leader unassigns or overwrites them, the player leaves or becomes restricted, or the rotation stops.
  - Unconfirmed shifts that expire before starting record 0 seconds.
  - Swapping slots ends time on the old slot and immediately starts time on the new slot with no lost seconds.
- **History & totals:** Recent detailed sessions are used for 7-day fairness ranking, and cumulative playtime totals per rotation are preserved permanently.

---

## 7. Check-Ins (2-Stage Flow)

- **One check-in per continuous shift:** 15 minutes before the first block of an upcoming shift starts (including future leader-assigned shifts), the bot pings the player once in the channel showing the full continuous window (for example, `7:00-9:00`) with **Confirm** and **Can't Make It** buttons.
  - No check-in is sent if the player is already actively holding that slot and continuing seamlessly into the next block (under the 18-hour limit), starting immediately via pre-start seed, or just claimed / was manually assigned an immediate or imminent block (within 15 minutes).
  - If a player is already scheduled for `7:30-9:00` and claims `7:00-7:30` early, they are already on the slot continuously into `7:30` and will not receive a redundant check-in at `7:15`.
- **Confirm:** Locks the entire shift (`7:00-9:00`) to the player.
- **Can't Make It** or **No response by 5 minutes before start:**
  - The entire unconfirmed shift (`7:00-9:00`) is vacated immediately, and the player is opted out of those blocks so the auto-scheduler will not put them right back.
  - Any blocks more than 15 minutes away (for example, `7:30-9:00`) are immediately auto-scheduled for teammates.
  - Any blocks within 15 minutes (for example, `7:00-7:30`) become `OPEN`, opening a cover search with batch pings and appearing on the sticky claim board.
  - If the player arrives late and the block is still open, they can still click **Claim** directly.

---

## 8. Requesting Cover, Fill Pings & Claiming

### Requesting Cover (`/rotation cover [when] [duration]`)
Any player holding an active or upcoming shift in the next 24 hours can run `/rotation cover [when] [duration]` inside the rotation channel (players without scheduled blocks are directed to edit `/availability` instead):

- **Time & duration rules:**
  - `[when]` defaults to `now`. Mid-block times snap down to the start of the containing 30-minute block (for example, `8:10` or `8:29` targets the `8:00-8:30` block).
  - If `[when]` is omitted (`now`) and the caller is not currently holding an active slot (for example, while prompted to check in for an upcoming shift), the bot tells them they are not in an active shift and asks them to specify `when` and `duration` (or click **Can't Make It** on the check-in prompt).
  - `[duration]` is optional (for example, `1h`, `60m`, `until 9:00`, or `all`). Omitting `[duration]` covers **1 block (30 minutes)** everywhere (for both `now` and future `when` values). Passing `all` covers the rest of the continuous shift. Specifying a duration lets a player cover just a portion of a shift (for example, covering `8:00-9:00` out of a `6:00-10:00` shift and returning at `9:00`, with a normal check-in at `8:45`).
  - Partial durations round up to whole 30-minute blocks (for example, 31-59 minutes covers 2 blocks / 60 minutes).
  - If the requested `[when]` / `[duration]` targets block(s) not assigned to the caller, the command rejects the request and tells them they are not assigned to those blocks.
- **Active cover (`now`, while holding the slot):**
  - Marks the **entire** requested cover window as **Needs Cover** and opens a fill search.
  - The player remains listed as holding the slot (and keeps earning playtime) until someone claims it or they click **Drop**. Future blocks in the cover window are not auto-reassigned away while the player is still holding, so teammates can claim the whole block at once and `Keep` restores everything cleanly.
- **Pre-start imminent cover (within 15 minutes, not yet active):**
  - Vacates the requested blocks immediately, cancels any pending check-in, opts the player out of those blocks, auto-schedules any blocks more than 15 minutes away, and opens an `OPEN` fill search + sticky board for blocks within 15 minutes (pre-start imminent requests never enter **Needs Cover**).
- **Future cover (more than 15 minutes away):**
  - Quietly frees only the requested blocks, opts the player out of those blocks, immediately runs the auto-scheduler to assign a replacement, and posts a quiet non-pinging channel notice.
- **Holder controls on an active cover card:**
  - **Keep (holder only):** Cancels the cover search, clears **Needs Cover**, and keeps the entire shift intact.
  - **Drop (holder, leader, or admin; requires confirmation):** Immediately ends the player's playtime at that exact second, vacates all cover blocks, opts them out of those blocks, auto-schedules any blocks more than 15 minutes away, and leaves blocks within 15 minutes `OPEN` on the fill card and sticky board.

### Emergency Fill Pings & Sticky Claim Board
- **Who gets pinged:** Eligible roster members who are not booked in any running rotation on the server during the target block, are not opted out, and whose saved availability covers the target block (the current block, or the next block if less than 15 minutes remain in the current block).
- **Order & cadence:** Ranked by priority pool first, then standard fairness ranking. Pinged in batches of up to 10 players every 5 minutes, replacing the previous fill card message so chat does not get cluttered. Once all eligible candidates have been pinged, pings stop while the latest card and sticky board stay live until claimed or the gap ends.
- **Very short openings (less than 15 minutes total remaining):** If less than 15 minutes remain in the entire open gap (for example, asking for cover at `8:20` when another player starts at `8:30`), batch fill pings are skipped; the brief gap still appears on the sticky claim board in case someone wants to pick up the remaining minutes.
- **Rolling multi-block cover:** If nobody claims an active `Needs Cover` window before the current 30-minute block ends and the holder is still on the map, the cover search rolls forward to the new current block and refreshes the candidate list for that block.
- **Sticky claim board:**
  - Whenever a running rotation has at least one active or imminent (within 15 minutes) `OPEN` or `Needs Cover` block, a single sticky board stays near the bottom of the channel summarizing those openings with a **Claim** button.
  - If chat scrolls past it, the bot moves it back to the bottom after a short quiet delay; if nothing is below it, it edits in place.
  - Disappears automatically once all immediate and imminent openings are covered or the rotation stops.

### Claiming Open or Cover Blocks (`Claim`)
- Available on fill cards and the sticky board strictly for active or imminent (within 15 minutes) `OPEN` or `Needs Cover` blocks. Players who want to pick up later open hours (more than 15 minutes away) are guided to update `/availability` so the auto-scheduler places them.
- Any eligible roster member can claim regardless of saved availability or earlier opt-outs, provided they are not booked in another running rotation during those blocks.
- When claiming, the player selects the slot (if multiple are open) and how long they can cover:
  - Duration must cover whole blocks (any partial overhang beyond full blocks is dropped) and cannot run past the next already-assigned block or the 18-hour limit.
  - Claims lock **only** the explicitly claimed blocks. The auto-scheduler will not tack additional blocks onto the end of a claim, though any shift the claimer already had scheduled afterward remains intact.
- **Handoff & partial claims:**
  - Claiming a `Needs Cover` block immediately ends the outgoing holder's playtime, starts the claimer's playtime at that exact second, and releases the outgoing holder from their entire cover window.
  - If the claimer takes only part of an open or `Needs Cover` window, any uncovered blocks more than 15 minutes away are immediately offered to the auto-scheduler, and any uncovered blocks still within 15 minutes remain `OPEN` on the fill card and sticky board.

---

## 9. Leader Overrides

All override commands run inside the rotation channel:

- **Assign (`/rotation slot assign <slot> <user> [duration] [when] [team]`):**
  - **While stopped:** Quietly saves or updates a pre-start seed on that slot (defaults to 1 block if `[duration]` is omitted).
  - **While running:** Locks the chosen roster member onto that slot starting at `now` or `[when]` (snapped down to the containing 30-minute block) for `[duration]` (defaults to 1 block if omitted; partial durations round up to whole blocks; capped at 18 hours).
  - Works even if the player is off-availability or opted out, while still enforcing roster eligibility and server-wide non-overlap (showing what blocks them on conflict).
  - Overwrites overlapping blocks on that slot (ending an overwritten active holder's playtime immediately, without opting displaced players out of those blocks). Posts publicly and pings the assigned player only if immediate or imminent; future manual assignments receive a normal check-in 15 minutes before start.
- **Unassign (`/rotation slot unassign <slot> [when] [duration] [team]`):**
  - **While stopped:** Quietly clears the pre-start seed.
  - **While running:** Vacates blocks starting from `now` or `[when]`.
    - Without `[duration]`, vacates the current holder's remaining continuous shift on that slot.
    - With `[duration]`, vacates that exact span even if it crosses multiple players' shifts (for example, unassigning `8:30-9:30` across Alice's `7:00-9:00` and Bob's `9:00-12:00` trims Alice to `7:00-8:30` and Bob to `9:30-12:00`).
    - Opts each affected player out of only the blocks removed from them, ends active playtime immediately if active, auto-schedules blocks more than 15 minutes away, and triggers normal fill pings plus the sticky board for any blocks within 15 minutes.
    - Prompts the leader for confirmation beforehand with a clear notice that pings will be sent to fill the opened blocks.
- **Swap (`/rotation slot swap <slot_a> <slot_b>`):**
  - **While running only:** Immediately swaps the active holders of two slots (even across different teams), or moves one active holder into an open slot.
  - Each player brings their remaining continuous shift (capped at 18 hours) to their new slot, overwriting overlapping upcoming blocks on the destination and listing any displaced players in the public summary. Any leftover uncovered blocks more than 15 minutes away immediately auto-schedule.
  - Playtime ends on the old slot and continues seamlessly on the new slot.
  - If a swapped holder has an active `Needs Cover` request, the cover search moves cleanly to their new slot (replacing the old slot's fill card with a fresh one for the new slot).

---

## 10. Viewing, Discovery & Visual Schedule

- **`/rotation list`:** Private paginated list of all rotations in the server with running/stopped status, channel link, team count, and roster size.
- **`/rotation view [alias] [public]`:** Overview card with status, channel, role pill, leaders, roster count, current slot holders (grouped by team, with a team picker for large multi-team rotations), paginated roster showing active character and level, and quick **Join/Leave**, **Roster**, and **Schedule** buttons.
- **`/rotation availability [when] [public]`:** Lists roster members of the channel's rotation whose availability covers `[when]` (default `now`), enriched with character names and levels.
- **`/rotation schedule [team] [public]`:** Visual 12-hour timeline (24 half-hour columns) per team showing each slot as a row with merged color-coded player bars, `[Needs Cover]` highlights, `OPEN` gaps, a `"NOW"` marker, and pre-start seeds when stopped. Private by default in the caller's timezone, or public in UTC with **View in My Timezone**, **Refresh**, and **Team** switcher buttons.

---

## 11. Command Summary

| Command | Who | Purpose |
| :--- | :--- | :--- |
| `/rotation create` | Admin | Create a rotation bound to the current channel (with default `Team 1`) |
| `/rotation channel <channel> [alias]` | Admin | Move a rotation to another unused channel or thread |
| `/rotation delete [alias]` | Admin | Delete a rotation (with confirmation) |
| `/rotation list` | Anyone | List all rotations in the server |
| `/rotation view [alias] [public]` | Anyone | View rotation status, teams, holders, and roster |
| `/rotation availability [when] [public]` | Anyone | See which roster members are available at a given time |
| `/rotation schedule [team] [public]` | Anyone | View the 12-hour team schedule chart |
| `/rotation join` / `/rotation leave` | Anyone / Roster | Join or leave this channel's rotation roster |
| `/rotation cover [when] [duration]` | Shift holder | Request immediate cover or release a future portion of a shift |
| `/rotation edit` | Lead / Admin | Edit rotation name, alias, access, or description |
| `/rotation promote <user>` / `demote <user>` | Lead / Admin | Manage rotation leaders |
| `/rotation start` / `stop` | Lead / Admin | Start or stop scheduling for this rotation |
| `/rotation member add [user]` / `remove <user>` | Lead / Admin | Add (single or batch) or remove roster members |
| `/rotation team add` / `rename` / `remove` | Lead / Admin | Manage teams within the rotation |
| `/rotation slot add` / `rename` / `remove` | Lead / Admin | Manage slots within a team |
| `/rotation slot priority <slot>` | Lead / Admin | Set priority roster members for a slot |
| `/rotation slot assign` / `unassign` / `swap` | Lead / Admin | Manually seed, assign, vacate, or swap slots |

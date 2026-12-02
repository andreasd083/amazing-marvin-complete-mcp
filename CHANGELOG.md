# Changelog

Release notes for earlier versions are on the
[GitHub releases page](https://github.com/andreasd083/amazing-marvin-complete-mcp/releases).

## 1.9.0 (2026-12-02)

Tested against a Marvin test account (web app 1.71.4, Android and Windows
apps) on 2026-12-01 and 2026-12-02.

**New**
- `get_today_items` reads the account's rollover setting
  (`strategies.rollover`, cached for an hour) and says in the response which
  selection applies: `day <= date` with rollover on, otherwise the exact day.
- `get_today_items` and `get_due_items` leave out snoozed tasks
  (`itemSnoozeTime` in the future) as the app does; they are counted in
  `snoozed_count` and listed under `snoozed`. New parameter `include_snoozed`.
- Day Starts At: "today" in the tools is the previous day before the
  account's `dayStartTime` (00:00-06:00, cached for an hour). `mark_done`
  moves a day the server set to the calendar date back to the user's day
  (`day_corrected`; one extra write); points and `doneAt` stay. The rate
  limiter's daily counter is unchanged.
  Verification level: the tool logic is unit-tested and the `day` move was
  live-tested; that the Marvin app itself counts 00:00 until the day start
  as the previous day is inferred from the setting, not yet observed.
- `get_goals` shows tracker progress: the latest value of each goal's
  tracker (`tracker_progress`, one call per tracker, at most 10,
  `tracker_reads`). New parameter `include_trackers`.
- Docker image on GHCR: a workflow builds and publishes
  `ghcr.io/andreasd083/amazing-marvin-complete-mcp` (amd64, arm64, with
  provenance and SBOM) on every release tag.

**Fixed**
- A 2xx response whose body carries `{"error": ...}` is now an error. Marvin
  answered `/doc/delete` with HTTP 200 and `too_many_requests` while the
  document stayed; the tool used to report it as deleted. `too_many_requests`
  is handled as a 429 with the usual pause. `GET /doc` with `not_found` is
  unchanged.
- Deleting an occurrence (`delete_task`, and the cleanup in
  `update_recurring_task`) also removes its server reminders from a
  recurring task's reminder (`rt_<occurrence>_<date>_<HHMM>`), also when
  the occurrence's own list is empty.
- The cleanup in `update_recurring_task` counts an occurrence as edited when
  any field (other than masterRank, dueDate, updatedAt) was stamped more
  than 10 s after it was generated (was 60 s), and keeps occurrences with
  tracked time, as the app does.
- Deleting counts a 404 from `/doc/delete` (now returned for an id that
  does not exist) as already deleted (`already_absent`); chains go on.
- The cleanup counts an occurrence whose only late stamp is `reminders`
  as untouched when its reminders match the recurring task's
  `reminderTimes` (the app stamps them on every occurrence when a reminder
  is set on the whole recurring task).
- `spend_reward_points` over the balance returns a clear error (Marvin now
  answers 400 "Not enough reward points", not 500).

**Descriptions corrected**
- Reward points: Marvin keeps one award per task. `claim_reward_points`
  after `mark_done` does nothing, and `unclaim_reward_points` after
  `unmark_done` gets 404; 1.8.2 said this doubled the points. The strategy
  keys are named (`strategies.rewardPoints`, `strategies.rewards`), an
  unknown `item_id` is accepted by claim without an error, and the stray
  `isReward` mention in `update_task` is gone.
- `is_reward`: a rainbow row with the Reward Tasks strategy on; not linked
  to the Reward Shop. The Reward Shop has no list endpoint, so there is no
  tool to read it.
- `time_block_section`: the strategy is called Time Blocking, the grouping
  is stored in the synced database, and the section shows after the block's
  end too. `icon`: on subcategories only with Show Custom Icons On = All
  Categories. `create_occurrences: default`: the account default differs
  per type.
- Deleting via the API: current web and desktop apps remove the row at
  once; the reload advice is kept only for older clients.
- `get_done_items` filters on the completion time (`doneAt`); the app's
  Logbook follows `day`.

internal 0.8.11 ≈ public 1.9.0

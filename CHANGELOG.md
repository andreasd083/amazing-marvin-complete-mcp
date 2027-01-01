# Changelog

Release notes for earlier versions are on the
[GitHub releases page](https://github.com/andreasd083/amazing-marvin-complete-mcp/releases).

## 1.10.0 (unreleased)

Ten new tools (60 in all) for what Marvin 1.73 added, one retry rule for all
calls, checks before a write, and shorter read responses. Tested against a
Marvin test account on 2026-12-31 and 2027-01-01.

**Please read before upgrading**
- The read tools `get_today_items`, `get_due_items`, `get_done_items`,
  `get_children`, `get_categories`, `list_habits`, `get_habit`, `get_goals`
  and `get_reminders` now leave out empty values and internal fields. The
  outer shape of the response is the same, but a field that used to be `null`,
  `""`, `0`, `false` or `[]` may be missing, and internal fields such as
  `recurring` are missing whatever their value. `raw=true` gives Marvin's full
  response as before. If you have a script or prompt that reads `_rev`,
  `fieldUpdates`, `updatedAt` or similar, add `raw=true`.
- A `parent_id` or label id that does not exist is now rejected before the
  write. Earlier it was stored and the item was hard to find.
- `update_notebook_page(text=...)` over a text longer than 4,000 characters
  writes nothing until `confirm=true`. Shorter texts are replaced as before
  and returned in `previous_text`.
- After a 500 on a write that is unsafe to repeat (`/addTask`, `/addProject`,
  `/addEvent`, habit recordings, points, time tracking) the error carries
  `write_outcome: "unknown"`. Habit recordings in a chain were earlier
  repeated blindly.
- Some tools make more calls: one or two reads an hour to check parents and
  labels, up to four reads after a write to see whether the features behind
  the fields are on (cached for an hour), one extra read in `get_habit` and
  when a project is deleted.
- A read that meets a 429 now waits out the 60 s pause once instead of
  failing. A client with a shorter timeout gives up before that.

**New tools**
- `create_tasks`: up to 20 tasks in one call. All rows are checked first, and
  the same call can be repeated the same day without duplicates.
- `create_label`, and `set_mip` for Most Important Projects
  (`get_categories(include_mip=true)` shows them).
- `create_habit` (track, build, quit) and `pause_habit`. `list_habits` and
  `get_habit` show mode and pause in plain words.
- `save_goal` creates and changes goals and dreams; `link_to_goal` links
  tasks, projects and categories. `get_goals` shows the state in plain words.
- `get_helper_note` and `set_helper_note` for the note at the top of a day.
- `get_features`: which features are on, and the settings for rollover, missed
  recurring tasks and automatic unscheduling.

**Changed**
- Retries in one place: reads and repeatable writes get two new attempts after
  a 500 or 503. `/doc/create` and `/markDone` read the document back first.
- `/doc/create` waits 3.1 s instead of 1.1 s after the previous call.
- `get_today_items` and `get_due_items` follow the account's choice for missed
  recurring tasks (`rtSettings.missedMode`) for recurring tasks without one of
  their own, and the rollover text says when the list and the setting disagree.
- New `warnings` in responses: a task linked to a calendar was changed or
  deleted, a clock time or reminder has passed, an item is both in orbit and
  on the backburner, a feature behind a field is off, a page text was
  replaced, a deleted project remains among the Most Important Projects.

**Fixed**
- A new title on a task with a clock time keeps the time first, as the app
  does.
- `delete_notebook`: a notebook that does not exist gives `already_absent`,
  and a deleted parent no longer turns the deletion into an error.
- Descriptions corrected: a missing document gives 404, not 500; the windows
  behind "Create occurrences: default" apply only with Create occurrences
  ahead of time on; what calendar sync does with API changes.

**Known limits**
- Labels and Most Important Projects are one shared list each, and Marvin's
  API has no conditional write. A change made in the app at the same moment,
  or on a device that has not synced, can be lost. The tools say so in
  `warnings` when they detect it, and never create a list that is missing:
  make the first label or the first marking in the app.
- Habits for a quarter or a year, and cutting down to a limit, are created in
  the app.

internal 0.8.12–0.9.0 ≈ public 1.10.0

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

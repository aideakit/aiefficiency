# Performance and benchmarks

This page collects what has been measured about AIEFFICIENCY's cost and benefit, up to release 1.9.9. Every figure comes from one installation on one machine, an 8-core/16-thread Windows 11 desktop, between 26 November and 11 December 2026. Releases 1.9.8 and 1.9.9 cut the hook's own cost again; that is measured in the first two sections. Release 1.8.9 changed two things measured further down: ordinary commands take a faster path through the hook (a paired bench of 8 Dec 2026, n = 20: call before + call after 169 ms in 1.8.8 against 87 ms in 1.8.9 at rest, 94 ms in 1.8.9 with eight CPU-bound processes running), and the hook no longer holds repeats unless a project sets `[gate] hold = true`. The holds counted below were made under the earlier default. Several Claude Code and Codex agents worked on that machine at the same time on a few private projects. The projects are called Project A (a large Python project of about 6,700 tests whose full run takes 13 to 18 minutes) and Project B (a smaller project with a quick full check and long measurement jobs).

Each figure is labelled with the kind of evidence behind it:

- **Measured**: timed directly, either on a bench or from the records AIEFFICIENCY keeps during real work.
- **Simulation**: recorded inputs replayed through a model of the scheduler. It shows what a rule would have done on that day's jobs, not what happened.
- **Estimate**: computed from measured parts with a stated assumption, for example "a held repeat saves the duration of the earlier run".

Sums of waiting or hook time cover all agents on the machine. Agents work in parallel, so these sums are not the time one person waited.

## Summary

| Claim | Value | Kind | Conditions |
|---|---|---|---|
| Hook process around one ordinary shell command, release 1.9.9 | 56.1 ms (28.0 before + 28.1 after) for Claude Code, 56.9 ms for Codex; 76.6 and 78.7 ms for 1.9.8 | Measured | Bench, 11 Dec, n = 60 per call, interleaved, idle machine, launch to exit |
| Hook time in one process, release 1.9.8 against 1.9.7 | ordinary command, full path 46.0 → 35.5 ms; before `aieff run` in Project A 69.9 → 44.2 ms; before pytest in the AIEFFICIENCY repository 201 → 157 ms | Measured | Profile, n = 15, medians, Python start-up not included |
| `git status` for a snapshot of a fresh worktree, release 1.9.8 | 471 and 268 ms → 17 and 18 ms | Measured | Two fresh clones; the same output byte for byte |
| Hook before a project runner with 2,546 receipts, release 1.9.8 | 829 → 361 ms (median) | Measured | The same answer for all files and 324 argument combinations |
| Hook time in use, 8 to 10 Dec | 43.7 min in 3 days; about 22.6 min of it starting the hook process; about 89% of calls ended at the text screen | Measured; start-up share estimated | `aieff report --value --days 3`; start-up estimated as 38 ms × 35,674 calls |
| Hook calls around one ordinary shell command, release 1.8.7 | 158 ms (call before + call after, medians) | Measured | Bench, 6 Dec, n = 20 per call, launch to exit |
| Same, releases 1.5.5 and 1.5.6 in the same bench | 198 ms and 152 ms | Measured | As above; releases rotated every round |
| Hook time saved by release 1.5.6 over 30 days | about 2,150 s (36 min) | Estimate | Saving per call in the 2 Dec bench × call counts of the 30 days to 2 Dec |
| Time spent inside hooks, all recorded use | at least 199.8 min in 100,780 calls | Measured, lower bound | 26 Nov to 6 Dec (9.8 days); Python start-up not included |
| Check time saved by held repeats in the same period | 8.7 min (22 holds), all in test and demo copies; 0 in real projects | Estimate | Each hold valued at the earlier run's duration |
| Receipts reused by `aieff run` in real projects | 0 of 905 runs (743 started with `--force`, 162 new); 5 reuses happened in test copies | Measured | 30 Nov to 6 Dec |
| Machine-slot queue, total wait of 33 heavy jobs | 942 min (rule before 1.8.6) → 374 min (1.8.6, durations declared); 764 min if durations come only from earlier runs | Simulation | 6 Dec, 03:30 to 11:00, 325 min of work; summed over agents; 1.8.6 rules: since 1.9.4 no side job runs beside a `--heavy` measurement |
| Machine-slot queue, longest wait of one job | 122 min → 69 min (1.8.6, durations declared) | Simulation | As above |
| Full runs of one session in Project A | 100.7 min in 6 runs; 57.0 min in failed runs; 33.7 min in 2 runs failed only by one flaky test | Measured | 4 Dec, pytest with 4 or 8 workers |
| Session time with a held repeat, release 1.0.0 | 45.7 s → 35.6 s (−22%); model time +46%, output tokens +51%, client cost estimate +27% | Measured | 26 Nov, n = 5 sessions per variant, demo project with a 20 s test suite |
| One Advisor run | 120 to 213 s, 12 to 21 model turns | Measured | 3 production runs, 4 and 5 Dec, Sonnet, medium effort |

The plain reading: on this machine the hooks cost more time than held repeats saved. Held repeats happened only in test copies and demos; in real project work agents mostly asked for a fresh run with `--force` and never reused a receipt. The queue rules of 1.8.6 promise shorter waits in a replay, but that has not been measured in use yet. The reports found time lost to a flaky test, which is time found, not time saved. Releases 1.8.9 to 1.9.9 therefore worked on the cost side: the hook of an ordinary command now takes about 28 ms per call, most of it the start of Python.

## Hook process of an ordinary command, release 1.9.9

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="hook-process-dark.svg">
  <img alt="Whole hook process for one ordinary command, median of 60 interleaved calls on 11 Dec 2026, release 1.9.8 against 1.9.9: Claude Code before ls -la 38.2 to 28.0 ms, after ls -la 38.4 to 28.1 ms; Codex before Get-ChildItem 39.2 to 28.5 ms, after Get-ChildItem 39.5 to 28.4 ms; Claude Code before cd X && ls, which still parses the folder move, 42.4 to 40.9 ms." src="hook-process-light.svg" width="960">
</picture>

Since 1.8.9 an ordinary command leaves the hook at a text screen. In 1.9.8 that early path still imported Python's `json` module, which pulls in `re`, `enum`, `functools` and `collections`: about 12 ms of a 38 ms process. Release 1.9.9 reads the event with Python's built-in JSON scanner and small hand-written readers, each tested against the expression it replaced, and runs the folder-move rules only when a command contains a move verb.

| Whole hook process, ms: median (10th percentile) | 1.9.8 | 1.9.9 | Saved |
|---|---:|---:|---:|
| Claude Code, before `ls -la` | 38.2 (37.6) | 28.0 (27.6) | 10.2 |
| Claude Code, after `ls -la` | 38.4 (37.6) | 28.1 (27.4) | 10.3 |
| Codex, before `Get-ChildItem` | 39.2 (38.4) | 28.5 (27.7) | 10.7 |
| Codex, after `Get-ChildItem` | 39.5 (38.9) | 28.4 (27.6) | 11.1 |
| Claude Code, before `cd X && ls` (parses the folder move) | 42.4 (41.8) | 40.9 (40.1) | 1.5 |

The rest is mostly the start of the Python interpreter itself. An empty native program that only reads standard input takes about 15 ms on the same machine, the floor for any hook process. Going below 28 ms would need a native hook command or a resident process; both change the hook command, which Codex asks the user to approve again, so neither is in this release.

## Hook path in one process, release 1.9.8

Release 1.9.8 compiles regular expressions on first use (126 compilations per ordinary full-path call before, 28 after) and loads rare modules only when needed. It also snapshots on a private copy of the Git index and caches parsed project receipts. Times inside one process, without Python start-up (profile of the hook with byte code compiled, text screen off, n = 15, medians):

| Hook call | 1.9.7 (ms) | 1.9.8 (ms) |
|---|---:|---:|
| After an ordinary command, Claude Code, full path | 46.0 | 35.5 |
| After an ordinary command, Codex, full path | 46.2 | 36.3 |
| Before `aieff run`, Project A | 69.9 | 44.2 |
| Before pytest, AIEFFICIENCY repository | 201 | 157 |

- **Fresh worktrees.** Git's own index stays in its racy window in a worktree whose index nobody has rewritten since checkout, so every `git status` re-read all tracked files. On a private, updated copy of the index, `git status` in two fresh clones went from 471 and 268 ms to 17 and 18 ms, with the same output byte for byte. Worktrees that agents had already used were not slower (33 to 35 ms), so the gain is in the first minutes of a fresh copy and under load.
- **Parsed receipts.** On 2,546 real receipts of a project runner, reading them took 487 to 601 ms; with a warm cache 36 to 39 ms. The hook before that runner went from 829 to 361 ms (median), with the same answer for every file and 324 argument combinations.

## Hook overhead per call, releases 1.5.5 to 1.8.7

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="hook-latency-dark.svg">
  <img alt="Median hook call time on 6 Dec 2026 for releases 1.5.5, 1.5.6 and 1.8.7: before an ordinary command 84, 69 and 70 ms; after an ordinary command 114, 84 and 87 ms; before a check command 222, 208 and 220 ms; after a recorded check 287, 274 and 294 ms; session start 168, 159 and 165 ms." src="hook-latency-light.svg" width="960">
</picture>

Every hook call starts a Python process. This bench times the whole call, from launch to exit, for eight kinds of call. It rotates three releases every round, and each release writes to its own copy of one state database (a copy of the real one from 2 Dec). The hook commands, payloads and test projects are the same for every release. No model is called.

| Hook call, median of 20 (ms) | 1.5.5 | 1.5.6 | 1.8.7 | 1.8.7 p95 |
|---|---:|---:|---:|---:|
| Before an ordinary command, Claude Code | 84 | 69 | 70 | 75 |
| After an ordinary command, Claude Code | 114 | 84 | 87 | 137 |
| After an ordinary command, Codex | 113 | 83 | 87 | 98 |
| After an ordinary command, project of 1,600 files | 118 | 91 | 95 | 98 |
| After a failed ordinary command | 114 | 82 | 88 | 97 |
| Before a check command, small git project | 222 | 208 | 220 | 247 |
| After a recorded check | 287 | 274 | 294 | 308 |
| Session start, git project | 168 | 159 | 165 | 258 |

An ordinary command costs one call before it and one after it: 198 ms in 1.5.5, 152 ms in 1.5.6 and 158 ms in 1.8.7. Release 1.5.6 stopped importing modules that ordinary commands never need; this bench reproduces that gain (−31 ms after an ordinary command, against −28 ms in the release bench of 2 Dec). Release 1.8.7 is 2 to 6 ms slower than 1.5.6 around ordinary commands and at session start, and 12 to 21 ms slower around check commands; where the extra time goes was not profiled. Differences of a few milliseconds are within the noise of 20 calls.

At the call rate of the 30 days to 2 Dec (about 51,000 ordinary commands), the 1.5.6 change saves about 2,150 s (36 min) of hook time a month, summed over all agents. This is an estimate: bench savings per call multiplied by recorded call counts.

## Hook time against held repeats

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="field-balance-dark.svg">
  <img alt="From 26 Nov to 6 Dec 2026 the hooks spent at least 199.8 minutes in 100,780 calls. Held repeats saved about 8.7 minutes, all in test and demo copies, and 0 minutes in real projects." src="field-balance-light.svg" width="960">
</picture>

AIEFFICIENCY records how long each hook call spends inside its process and every repeat it holds back (in that period holding was the default). Over the whole recorded period (26 Nov to 6 Dec, 9.8 days) the hooks spent at least 11,990 s (199.8 min) in 100,780 calls. This is a lower bound: it leaves out Python start-up, which the bench above includes. Under releases 1.8.x alone (4 to 6 Dec, 1.9 days) the figure was 3,032 s in 22,869 calls, about 27 minutes a day summed over all agents.

In the same period AIEFFICIENCY held 31 repeated checks. The agent ran 9 of them again anyway. The other 22 are valued at the duration of the earlier run: 524 s (8.7 min). All 31 holds, and all 5 reuses of a receipt by `aieff run`, happened in demo projects, live-test copies and one review snapshot. In real project work there were none. From 30 Nov, when `aieff run` started recording its decisions, agents in real projects ran 905 checks through it: 743 with `--force` and 162 that found no earlier receipt to reuse.

So, measured by time alone, the hooks have not paid for themselves through held repeats. Two things are left out of this balance. Tokens a repeated run would have added to the agent's context are not counted. Neither is the value of the receipts, the machine slot and the reports, which the sections below cover separately.

## Machine-slot queue replay

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="queue-replay-dark.svg">
  <img alt="Simulation on 33 recorded heavy jobs of 6 Dec 2026. Total wait summed over all jobs: rule before 1.8.6 942 min, plain first-come first-served 885 min, 1.8.6 with durations from history only 764 min, 1.8.6 with declared durations 374 min. Longest wait of one job: 122, 95, 95 and 69 min. Since 1.9.4 no side job starts beside a --heavy measurement; the replay predates that rule." src="queue-replay-light.svg" width="960">
</picture>

The machine slot lets one heavy check run at a time, so that full test suites and benchmarks do not slow each other down. Release 1.8.6 changed the order of the queue. Before it, full checks went first and the rest waited in arrival order. In 1.8.6:

- a quick full check (under 60 s, no parallel workers) skips the slot;
- one job expected to take at most 2 min may run beside a holder expected to take 30 min or more;
- a job that has waited 20 min is served with the full checks;
- an agent can declare the expected duration with `aieff run --expect <minutes>` (in 1.8.6 written with `--heavy`, which since 1.9.4 marks a measurement that runs alone).

The replay takes the 33 heavy jobs of two projects recorded on 6 Dec between 03:30 and 11:00, with their real arrival and run times (325 min of work), and replays them through one slot under each rule. The scheduler in the model knows a job's duration only as the median of earlier runs of the same command, or, in the declared variant, as the job's real duration rounded up to a class (1, 2, 10, 30 or 120 min).

| Rule | Total wait, min | Longest wait, min | Longest wait of a job of ≤ 2 min | Total wait of Project A's pre-merge checks |
|---|---:|---:|---:|---:|
| Before 1.8.6: full checks first, then arrival order | 942 | 122 | 122 | 131 |
| Plain first-come, first-served | 885 | 95 | 95 | 133 |
| 1.8.6, durations known only from earlier runs | 764 | 95 | 95 | 133 |
| 1.8.6, agents declare durations | 374 | 69 | 29 | 127 |
| Rejected: 1.8.6 + keep the slot free 15 min before a pre-merge check | 413 | 78 | 29 | 138 |
| Rejected: 1.8.6 + keep the slot free 60 min before a pre-merge check | 739 | 109 | 39 | 249 |

How to read it:

- Most of the gain in the best row comes from short jobs running beside two long measurement jobs of Project B (97 and 78 min). Neither had earlier runs, so without a declared duration the side lane never opens: hence 764 min instead of 374.
- Since 1.9.4 a `--heavy` measurement holds the machine alone and opens no side lane, so that gain is not available when such jobs run with `--heavy`; the replay was not repeated under this rule. Beside a long full check or parallel test run the side lane works as modelled. In the field data of 7–9 Dec none of 56 heavy runs had a known expected duration, so none took the side lane; since 1.9.4 the expected duration also comes from other worktrees of the same repository.
- Three jobs were cancelled by their agents while they queued. The model lets them wait to the end, about 55 min each under the old rule and almost nothing under the new one. That is 165 min of the 568 min difference, and in reality the cancellations cut that waiting short.
- Check of the model: for the 30 jobs that completed, the old rule in the model gives 776 min of waiting against 764 min recorded that day; no job differs by more than 2 min.
- Not modelled: a side job slows the holder it runs beside. The total wait is summed over jobs of several agents waiting at the same time.
- The rejected variants were tested and left out of 1.8.6 because they made waits longer.

## Failed full runs in one series

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="full-run-series-dark.svg">
  <img alt="Six full test runs of Project A on 4 Dec 2026: 3 passed (43.7 min), 2 failed only by one flaky test (33.7 min), 1 failed with a cause that was not established (23.3 min). 100.7 min in all." src="full-run-series-light.svg" width="960">
</picture>

One agent session in Project A ran the full suite six times in under three hours. The check receipts give each run's wall time and outcome:

| Outcome | Runs | Wall time |
|---|---:|---:|
| Passed | 3 | 43.7 min |
| Failed only by one test that passed alone on the same files | 2 | 33.7 min |
| Failed in another test, cause not established | 1 | 23.3 min |
| Total | 6 | 100.7 min |

AIEFFICIENCY's speed report (`aieff report --speed`) built this table from the recorded receipts and JUnit results. It matched the two failures to later passing runs of the same test on the same files and packages, which proves that the test is flaky there. The cost of the flaky test is time found, not time saved. Fixing the test is the project's job, and that gain has not been measured. The same report replayed the recorded test times of run 6 on its 8 workers: 13.7 min against 14.0 min recorded, the difference being time outside pytest (start-up, collection, cleanup).

## Session-level comparison (release 1.0.0)

The only controlled comparison of whole agent sessions is older than the current hooks. On 26 Nov 2026 a reviewer agent (Claude Opus) was asked to check a demo project right after a developer agent had run its 20-second test suite. In one variant AIEFFICIENCY 1.0.0 held the repeat; in the other the hooks were disabled. Means per measured session:

| Variant | Sessions | Suite runs by the reviewer | Session time | Model time | Turns | Cache write tokens | Cache read tokens | Output tokens |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| With AIEFFICIENCY | 5 | 0 | 35.6 s | 28.1 s | 4.8 | 17,729 | 236,496 | 2,396 |
| Hooks disabled | 5 | 5 | 45.7 s | 19.2 s | 4.0 | 14,585 | 194,634 | 1,587 |

The session was 10 s (22%) shorter because the 20 s suite did not run again. The model spent about 9 s and 0.8 turns more reading and handling the hold, so cache write and cache read tokens rose by about 22% and output tokens by 51%. The client's own cost estimate rose by 27%. A second scenario (run the tests, write a log entry, then make sure the suite is green) showed no repeats in either variant (n = 2 each). With n = 5, and with a suite this short, these figures show the trade-off rather than a typical effect: a held repeat pays off in time only when the check it skips is longer than the extra turn.

## Advisor runs

The Advisor is a read-only agent that studies a series of long checks and proposes how to shorten them. In the four runs below it ran headless with Sonnet at medium effort, started by AIEFFICIENCY (releases 1.7.6 to 1.8.2) or, for the probe, by a test script that starts it the same way. All four analysed full runs of Project A:

| Date | Run | Checks in the series | Duration | Model turns | Input tokens | Cache write tokens | Cache read tokens | Output tokens |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| 4 Dec | Probe, reading commands only | 6 | 146 s | 25 | 30 | 49,101 | 682,284 | 9,484 |
| 4 Dec | Production run | 6 | 213 s | 21 | 26 | 89,636 | 797,703 | 14,252 |
| 4 Dec | Production run | 1 | 120 s | 12 | 8 | 65,125 | 104,599 | 8,351 |
| 5 Dec | Production run | 2 | 147 s | 19 | 26 | 64,839 | 587,559 | 9,997 |

Token kinds are listed separately and not converted to money. Three later runs on 6 Dec were started by the lead agent in its own client and recorded without token counts, so they are not in the table. The value of the Advisor's proposals has not been measured.

## What was not measured, and limits

- **No controlled study of token or money savings in real work.** The only session-level comparison is the release 1.0.0 test above, on a demo project.
- **One machine, Windows only.** No Linux or macOS figures. Every bench and field figure comes from the same desktop, which other agents were using at the same time.
- **Short windows.** The field data covers 9.8 days (26 Nov to 6 Dec), of which releases 1.8.x cover 1.9 days, plus the 3 days of 8 to 10 Dec in the summary. The queue rules of 1.8.6 were deployed in the afternoon of 6 Dec, so their effect in use is unknown.
- **Database lock errors.** On the morning of 6 Dec the hooks logged 45 "database is locked" errors in five bursts. Four of the bursts coincided with imports of test results that held the database's write lock for 8 to 39 s. Release 1.8.6 moved most of that import's reads out of the write lock. In the two hours after it was deployed there were no such errors, but there were none in the eight hours before either, so this shows no effect yet.
- **Bench absolute values move with machine load.** Compare releases inside one bench run. The 1.5.6 bench of 2 Dec measured 1.5.5 at 106 ms after an ordinary command; the 6 Dec bench measured 114 ms for the same release.
- **Field hook times per release are not comparable.** Their medians swing with load (36 to 104 ms in-process for the same kind of call across 1.7.x), so they are not charted per release.
- **Not counted as savings:** tokens of output that a held repeat kept out of the context, waiting avoided by the machine slot compared with no slot, and the effect of the Advisor's proposals.

## Method and reproduction

- **Hook process bench (1.9.9).** Each call is `pythonw -I -B` running one release's hook on a payload from standard input, release 1.9.8 and the 1.9.9 tree interleaved, 60 calls per cell. A small driver stands for the launcher: the 1.9.8 launcher imported `json` before the hook ran, the 1.9.9 one does not. The state and home folders are an empty temporary folder and sampling is off, so every call ends at the screen and writes nothing.
- **In-process profile (1.9.8).** The hook runs inside one process with byte code compiled and the text screen off, 15 calls per case; times exclude Python start-up.
- **Hook bench (6 Dec).** Each release runs from its own copy of the deployed files (launcher and package) with byte code compiled in advance, as `aieff deploy` does. For 1.5.6 this is the candidate build used in the 2 Dec bench; its code differs from the published 1.5.6 only in the version string and one helper used by tests. The bench sends the same JSON payloads to `aieff_hook.py` with `pythonw.exe -I -B`, 20 rounds per call, releases rotated each round, three warm-up calls per release. It ran through `aieff run --heavy`, so no other heavy check held the machine slot. The first attempt on 6 Dec was discarded: the copied homes had stale byte code, which added about 30 to 60 ms to the older releases.
- **Field figures.** `aieff report --days N --json` shows the same counters for your own installation: `hook_overhead` (in-process time per event), `signals.rerun_hold` (holds and overrides with the estimated saving, with `[gate] hold = true`), `signals.rerun_advice` (the advice given instead by default since 1.8.9), and `aieff report --value` for hook cost by layer and `run_decisions` (forced, new and reused `aieff run` checks). The split between real projects and test copies was made by project folder and is not part of the report.
- **Queue replay.** An event-driven model of one slot without preemption, fed with the recorded arrival, start and end times of the day's heavy jobs. `aieff slot` shows the live queue; `aieff run --expect <minutes>` declares a duration.
- **Failed full runs.** `aieff report --speed --run <id>` builds the series, the cost of red runs, flaky-test proof and the worker replay from receipts and JUnit files.
- **Advisor.** Duration, turns and tokens by kind come from the client's own usage report, recorded in the speed report's ledger.

## Files

- `data/hook_process_bench_1_9_9.csv`: median and 10th percentile per call and release, for the 11 Dec bench of 1.9.8 against 1.9.9.
- `data/hook_latency_bench.csv`: p50, p95 and maximum per release and call, for the 6 Dec bench and the 2 Dec bench of 1.5.5 against 1.5.6.
- `data/field_balance.csv`: hook time and estimated saving from held repeats, by period.
- `data/run_decisions.csv`: `aieff run` checks that were forced, new or reused, in real projects and in test copies.
- `data/queue_replay_rules.csv` and `data/queue_replay_jobs.csv`: per-rule results and the 33 anonymised jobs with arrival offset, run time and simulated waits.
- `data/full_run_series.csv`: the six full runs.
- `data/advisor_runs.csv` and `data/session_ab_release_1_0.csv`: the two tables above.
- `make_charts.py`: draws the five charts in light and dark versions from the CSV files. It needs only the Python 3.11+ standard library: `python make_charts.py`.

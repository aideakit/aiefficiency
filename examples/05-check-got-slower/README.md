# 05: the full check got slower

## Problem

The project's full check usually takes 7 seconds here (minutes in a real project). After one commit it takes 19. Each run looks normal on its own, so nobody notices until the waits add up.

## What AIEFFICIENCY does

When a project declares its full check (`[checks] full`), AIEFFICIENCY compares each run of it with the median wall time of the earlier passing runs of the same command in the repository, at the same worker count. `aieff report --speed --run <id>` shows the comparison for every long check of the session (the "vs. median" column) and names a slowdown in one line.

The rules, from `src/aiefficiency/speed.py` and `config.py`:

- the comparison needs at least 3 earlier passing runs of the declared full check (or `run_checks --full`) from the last 30 days, with per-test results (a JUnit report); it uses at most the 10 newest;
- a run is a slowdown at `[speed] slowdown_factor` times the median or more (1.3 by default, allowed 1.05 to 10);
- runs on a busy machine stay out of the median and are not called a slowdown: at least `[speed] busy_load_pct` (50%) of the CPUs busy at the start, as recorded in a project runner receipt, or, without such a record, on average during the check from other work, as measured by `aieff run` (1.9.4);
- the report covers checks of at least `[speed] minutes` (7 by default; any positive value is accepted). There is no fixed seven-minute floor for the report: the demo sets `minutes = 0.25` (15 s). The built-in 420-second floor only lets a declared full check of 7 minutes or more start the background report job when `minutes` is set higher.

The per-test times come from the JUnit file the demo runner writes; it prints `generated xml file: reports\junit.xml`, and AIEFFICIENCY reads the path from the log.

## Run it

```powershell
pwsh -ExecutionPolicy Bypass -File examples\05-check-got-slower\run.ps1
```

About 50 seconds: three 7-second full checks with a commit between each, then a commit that makes the integration test sleep 16 seconds instead of 4, then the slow run. Full transcript of our run: [expected-output.txt](expected-output.txt).

## Result

```text
> aieff report --speed --run 4
...
| ID | Start | Mode | Workers | Outcome | Min | vs. median | ...
| 4 | <time> | — | — | passed | 0.3 | ×2.69 (0.1) | — | — | 0.0 |  |
...
Slowdown in #4 — 0.3 min, ×2.69 the median of 0.1 min (3 prior runs, threshold ×1.30).
...
- Files with the highest share of test time include test_integration.py 84.2%, test_calc.py 15.8%.
```

The report names the run, the ratio and the file that now holds most of the test time. In a session with hooks installed, such a slowdown also asks the lead agent for a read-only advisor review; [example 06](../06-advisor-finds-a-loss/) shows that step for a failed check.

The fourth run also shows another rule: once the full check has a median under `[slot] light_full_s` (60 s) from 3 green runs, it no longer waits for the machine slot (see [example 02](../02-heavy-checks-queue/)):

```text
[AIEFFICIENCY] check #4: the project's full check is light: median 7 s of 3 earlier green runs is under [slot] light_full_s = 60 s and it runs no xdist workers; it ran without the machine slot.
```

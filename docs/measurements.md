# Historical measurements

These benchmarks and usage figures cover earlier releases on one installation. Hook latency is the time spent in the hook or its process, depending on the measurement. The figures do not establish end-to-end agent speed or changes in model usage.

## Release 1.5.6 hook timings

On an ordinary shell command, the hooks used to import modules they never needed there (`dataclasses` with `inspect`, `subprocess`, `shutil`, `ctypes`, `uuid`). That took about 28 ms of every such call. Release 1.5.6 imports them only when a hook has to start a process or call git, as it does for checks. Advice, holds and records are the same as before.

After Python has started, the median time of the hook that follows an ordinary command fell from 66 ms to 35 ms (−47%). The 1.5.5 figure covers 1,374 calls in the 24 hours before the update, and the 1.5.6 figure covers the first 104 calls after it, in six sessions.

The whole hook call, from launch to exit, was timed on a bench with 20 alternating runs per scenario. Each release wrote to its own copy of the working database.

| Hook call | 1.5.5 | 1.5.6 | Change |
|---|---:|---:|---:|
| After an ordinary command, Claude Code | 106 ms | 77 ms | −27% |
| After an ordinary command, project of 1,600 files | 109 ms | 84 ms | −23% |
| After an ordinary command, Codex | 105 ms | 77 ms | −26% |
| After a failed ordinary command | 106 ms | 78 ms | −27% |
| Before an ordinary command, Claude Code | 79 ms | 65 ms | −18% |
| Before a check, small git project | 208 ms | 198 ms | −5% |
| After a recorded check | 261 ms | 252 ms | −4% |
| Session start, git project | 160 ms | 150 ms | −6% |

The two calls around an ordinary command now take about 0.14 s together instead of 0.19 s (−22%). At the command rate of the last 30 days, that is about 36 minutes less hook time a month. Check commands gain less, because their hooks take a project snapshot, which this release did not change.

## Last 30 days of use

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/check-outcomes-dark.svg">
  <img alt="Outcome of 1,743 recorded checks in 30 days: 897 passed (51%), 446 failed (26%), 337 outcome not proven (19%), 63 incomplete, interrupted or still running (4%)" src="images/check-outcomes-light.svg" width="780">
</picture>

| Measure, 30 days to 2 Dec 2026 | Value |
|---|---|
| Checks recorded | 1,743, with 49.9 hours of check time |
| Checks with a proven outcome | 1,343 (77%): 897 passed, 446 failed |
| Repeats held | 31; the agent ran 9 of them again anyway (29%) |
| Check time saved by held repeats | about 524 s (8.7 min), 0.29% of all check time |
| Time spent inside the hooks | at least 6,758 s (1.9 h) over 57,024 measured calls, on release 1.4.5 or older |

For each held repeat the agent did not override, the saving is estimated as the duration of the earlier run. Tokens that a repeated run would have added to the context are not counted. The hook figure is a lower bound, because Python start-up and the fast exit for ordinary commands before they run are not measured. Until 2 Dec 2026 the machine ran release 1.4.5 or older. With 1.5.6, the hook after an ordinary command spends about half as much time inside its process (see [Release 1.5.6](#release-156-hook-timings)).

## Hook speed across releases

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/hook-latency-dark.svg">
  <img alt="Median time of a hook call in release 1.4.5 and 1.5.1 for seven scenarios; the same values are in the table below" src="images/hook-latency-light.svg" width="780">
</picture>

Each hook call starts a Python process. The chart and the table give the median time of a whole call, from launch to exit, in release 1.4.5 and in 1.5.1, six releases later. Both were measured on 2 Dec 2026 with 20 alternating runs per scenario. The table shows 8 of the 22 scenarios.

| Hook call | 1.4.5 | 1.5.1 | Change |
|---|---:|---:|---:|
| Before an ordinary command, Claude Code | 96 ms | 72 ms | −24% |
| After an ordinary command, Claude Code | 143 ms | 92 ms | −35% |
| Before an ordinary command, Codex | 95 ms | 72 ms | −24% |
| Session start, git project | 199 ms | 132 ms | −34% |
| Subagent start, git project | 196 ms | 131 ms | −33% |
| Before a check, small git project | 237 ms | 163 ms | −31% |
| Before pytest, project of 1,600 files | 450 ms | 203 ms | −55% |
| Before a check, 25,000 files without git | 1,675 ms | 1,616 ms | −4% |

With 1.5.1, the two calls around an ordinary command take about 0.16 s together, and about 0.37 s around a check command in a small git project. In a folder of 25,000 files without git, the hook still spends about 1.6 s before it gives up on the snapshot. Releases 1.5.2 to 1.5.4 were not timed. Release 1.5.5 is the baseline of the [1.5.6 table](#release-156-hook-timings), which comes from another bench run, so compare the changes in the two tables rather than their absolute times.

The hooks also became quieter. On a replay of 12 recorded Claude Code and Codex sessions (9,330 events), the number of messages they would show fell from 107 in 1.4.5 to 91 in 1.5.1, mostly because lessons are shown less often.

## Accuracy

The field data records holds and overrides. Independent reviews tested additional cases.

- Only a proven pass is reused. In the 30 days, 77% of checks had a proven outcome. The other 23% (outcome not proven, cut off or still running) were never reused.
- The agent ran 9 of the 31 held repeats again. The data doesn't show whether those repeats were held wrongly or the agent had another reason, such as a flaky test or a changed database.
- Separate Claude Code and Codex sessions reviewed releases 1.5.1 and 1.5.2. They found cases where another run could yield a different result despite being held. Examples included a pytest cache mode in a config file, tests that read ignored files, dependencies outside the project and ignored files replaced without changing their timestamps. Releases 1.5.2 and 1.5.3 addressed those cases. See [current limits](../README.md#support-and-limits).

The measurements cover check and hook timings. Changes in token use and monetary cost across whole sessions remain unmeasured.

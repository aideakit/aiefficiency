# 02: heavy checks queue for the machine slot

## Problem

Three agents start heavy checks (load tests, benchmarks, big parallel suites) at the same moment. Side by side they compete for the CPU, all of them take longer, and timing-sensitive tests start to fail.

## What AIEFFICIENCY does

`aieff run --heavy` waits for the machine slot before the check starts. One participating heavy check holds the slot at a time, across projects and agents; light checks never wait.

- A waiting check's receipt reads `QUEUED`, with its place in the queue and the holder.
- `aieff slot` shows the holder, its expected end, and each waiter in serving order.
- Side lane: one short check (expected up to `[slot] side_max_s`, 120 s) may start beside a holder that declared an expected run of at least `[slot] side_holder_min` (30 min by default). The expected run comes from the median of earlier passing runs of the same command, or from `--expect <minutes>`.

The demo sets `side_holder_min = 1` in `.aiefficiency.toml` so that a 60-second holder opens the side lane; with the default it would take a 30-minute holder.

## Run it

```powershell
pwsh -ExecutionPolicy Bypass -File examples\02-heavy-checks-queue\run.ps1
```

About 1.5 minutes. Full transcript of our run: [expected-output.txt](expected-output.txt).

## Result

Agent A's 60-second load test holds the slot; B's and C's checks wait:

```text
> aieff slot
[AIEFFICIENCY] machine slot (<demo>\machine-slot.lock): held by aieff run #1 (heavy), pid <pid>, in <demo>\demo-repo, since <time>; running 8 s of ~1.0 min expected, ends ~<time> (in 52 s); waiting: 2, in serving order
  1. pid <pid>: aieff run #2 (heavy) in <demo>\demo-repo, waiting 4 s, expected run unknown
  2. pid <pid>: aieff run #3 (heavy) in <demo>\demo-repo, waiting 4 s, expected run unknown
```

```text
> aieff result 2 --lines 0
[AIEFFICIENCY] check #2: QUEUED (not started yet: it waits for the machine slot); exit code 3 means no result yet, not a failure
```

Agent D's short check (`--expect 0.5`, 30 s) does not wait behind them:

```text
[AIEFFICIENCY] check #4 starts on the machine slot's side lane beside aieff run #1 (heavy), pid <pid>, in <demo>\demo-repo, since <time> (expected ~30 s; one side job at a time).
```

When A ends, B and then C run one at a time, and each receipt records the wait:

```text
note: machine slot: waited 58 s before start behind aieff run #1 (heavy), ...
note: machine slot: waited 1.1 min before start behind aieff run #2 (heavy), ...
```

B and C started only after A had finished, one after the other, so neither competed with A's load test for the CPU. D, declared short, ran beside A on the side lane instead of waiting more than a minute behind them.

The load tests are not declared in `.aiefficiency.toml`, so their receipts read "result validity unknown": they are recorded but never reused, which is what you want for a load test.

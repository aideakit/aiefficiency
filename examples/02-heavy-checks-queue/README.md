# 02: heavy checks queue for the machine slot

## Problem

Three agents start heavy checks (load tests, benchmarks, big parallel suites) at the same moment. Side by side they compete for the CPU, all of them take longer, and timing-sensitive tests start to fail.

## What AIEFFICIENCY does

`aieff run --heavy` marks a load test or benchmark. It waits for the machine slot before the check starts, and while it runs it holds the machine alone. One participating heavy check holds the slot at a time, across projects and agents; light checks never wait.

- A waiting check's receipt reads `QUEUED`, with its place in the queue and the holder.
- `aieff slot` shows the holder, its expected end and activity (CPU use, last output), and each waiter in serving order.
- Side lane: one short check (expected up to `[slot] side_max_s`, 120 s) may start beside a long declared full check or parallel pytest run (expected to take at least `[slot] side_holder_min`, 30 min by default). Never beside a `--heavy` measurement: `aieff slot` shows the lane closed, and a short check started with `--heavy` queues like the others. The expected run comes from the median of earlier passing runs of the same command, or from `--expect <minutes>`.

## Run it

```powershell
pwsh -ExecutionPolicy Bypass -File examples\02-heavy-checks-queue\run.ps1
```

About 2 minutes. Full transcript of our run: [expected-output.txt](expected-output.txt).

## Result

Agent A's 60-second load test holds the slot; B's and C's checks wait:

```text
> aieff slot
[AIEFFICIENCY] machine slot (<demo>\machine-slot.lock): held by aieff run #1 (heavy), pid <pid>, in <demo>\demo-repo, since <time>; running 8 s of ~1.0 min expected, ends ~<time> (in 52 s); waiting: 2, in serving order
  holder activity: CPU in use, output 7 s ago
  side lane: closed while the holder runs alone (a measurement, aieff run --heavy)
  1. pid <pid>: aieff run #2 (heavy) in <demo>\demo-repo, waiting 4 s, expected run unknown
  2. pid <pid>: aieff run #3 (heavy) in <demo>\demo-repo, waiting 4 s, expected run unknown
```

```text
> aieff result 2 --lines 0
[AIEFFICIENCY] check #2: QUEUED (not started yet: it waits for the machine slot); exit code 3 means no result yet, not a failure
```

Agent D's short check (`--heavy --expect 0.5`: declared 30 s, it runs 10 s) is a measurement too, so it does not start beside A; it queues behind B and C:

```text
[AIEFFICIENCY] check #4 (heavy) waits for the machine slot: queued behind pid <pid>: aieff run #2 (heavy) in <demo>\demo-repo, waiting 5 s, expected run unknown. Place 3 of 3 in the queue. Light checks are not affected.
```

When A ends, B, C and D run one at a time, and each receipt records the wait (the note names the first check the waiter queued behind):

```text
note: machine slot: waited 58 s before start behind aieff run #1 (heavy), ...
note: machine slot: waited 1.1 min before start behind aieff run #2 (heavy), ...
note: machine slot: waited 1.2 min before start behind aieff run #2 (heavy), ...
```

B, C and D started only after A had finished, one after the other, so none of them competed with A's load test for the CPU. Up to 1.9.3 a short check declared like D could start on the side lane beside a long `--heavy` holder; since 1.9.4 a `--heavy` measurement holds the machine alone. Started without `--heavy`, D's command would have been a light check and would not have waited at all.

Each receipt also has a `machine load` line: the CPU seconds of the check's own processes and how busy the rest of the machine was.

The load tests are not declared in `.aiefficiency.toml`, so their receipts read "result validity unknown": they are recorded but never reused, which is what you want for a load test.

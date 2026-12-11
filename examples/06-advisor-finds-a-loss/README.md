# 06: an advisor review after a failed long check

## Problem

A long full check fails. The lead agent fixes the code and moves on; nobody looks at what the red run cost or how to catch the same mistake sooner next time.

## What AIEFFICIENCY does

After a long check (at least `[speed] minutes`) with per-test results, the `aieff run` runner leaves a mark, and the next hook call of any session starts a background speed job. The job rewrites the session's speed report and, when the series has a failed check or a slowdown nobody has reviewed yet, asks for a read-only advisor (`[speed] advisor = "lead"`, the default):

1. it writes the advisor's task file (`<state>\speed\cases\<case>-<request>.request.md`) and the measured facts next to it;
2. the lead's next shell command gets a request line from the `PostToolUse` hook: start a new read-only subagent with that task, then record its final message;
3. the lead records the answer verbatim with `aieff advisor-record --case <case> --file <answer> --model ... --effort ... --tokens input,cache_read,cache_write,output --duration <seconds>`;
4. the speed report's Advisor section then carries the answer, who ran it and its reported cost, and lists its proposals so later answers can see what became of them;
5. the remedy named in the answer's `PRIORITY` block becomes a task of the repository (`aieff tasks`), shown to the lead until someone resolves it ([priority tasks](../../docs/usage.md#priority-tasks)).

The answer is expected to open with one or two sentences, contain a six-column table (Change, Evidence, Estimated gain, Coverage and assumptions, Decision owner, First measurement) whose Change cells start with a remedy id in square brackets, then a line `Not verified: ...`, and end with the `PRIORITY` block; `advisor-record` warns when one is missing, and records the answer anyway.

Limits: at most `[speed] daily_agent_runs` (2) requests per repository in 24 hours, at least `[speed] min_gap_minutes` (60) apart. After a red check the job waits 300 seconds first, so a lead can mark an intended failure with `aieff mark expected-red <id>`; an intended red gets no review.

## What the demo changes

- No model is called. The "advisor answer" is [advisor-answer-demo.md](advisor-answer-demo.md), written by hand and labelled as a demo; it is recorded with `--model hand-written-demo --effort none --tokens 0,0,0,0 --duration 0`. Its `PRIORITY` block names `calc-tests-first`, so recording it also creates that repository task in the demo's own state folder.
- The script plays Claude Code's hook calls: `PostToolUseFailure` after the failed `aieff run`, then `PostToolUse` after the lead's next command, each as a JSON payload on standard input of `python -I -B bin\aieff.py hook --client claude --event ...`.
- `AIEFF_SPEED_RED_GRACE_S=5` shortens the 300-second wait for an expected-red mark to 5 seconds.
- `[speed] minutes = 0.25` lets a 20-second check count as long.

## Run it

```powershell
pwsh -ExecutionPolicy Bypass -File examples\06-advisor-finds-a-loss\run.ps1
```

About 30 seconds. Full transcript of our run: [expected-output.txt](expected-output.txt).

## Result

A commit breaks `calc.add()`, and the full check fails after 20 seconds. On the lead's next command the hook adds:

```text
[AIEFFICIENCY] Your long checks need a read-only speed review (new failed check #1). Start a read-only subagent of your own client (its `aiefficiency-advisor` where installed) and give it the task in <demo>\aieff-state\speed\cases\<case>-<request-time>.request.md as it is: ...
Record its final message verbatim with `aieff advisor-record --case <case> --file <file with the message> --model <model> --effort <effort> --tokens <input,cache_read,cache_write,output> --duration <seconds>` ... The answer's PRIORITY block becomes a task of the repository (`aieff tasks`). ...
```

The task file starts:

```text
You are the AIEFFICIENCY Advisor, started by the lead agent of a session after AIEFFICIENCY asked for a review
of its long checks. Work without questions: the lead records your final message as it is.
...
Why you were started: new failed check #1. Explain that problem first: for a red check, whether it is an unstable test or a defect and what the red run cost; ...
```

Recording the answer also creates the repository task named in its `PRIORITY` block:

```text
aieff advisor-record: recorded; the speed report: <demo>\aieff-state\speed\reports\<project-id>\speed_<date>_lead-A.md; task calc-tests-first created (`aieff tasks`)
```

After `aieff advisor-record`, the Advisor section of `aieff report --speed --run 1` (and of the report file) reads:

```text
## Advisor

Advisor review started by the lead agent (claude; model hand-written-demo, effort none, as reported by the lead) at <time> for checks #1. Triggered by new failed check #1. Advisor tokens by kind (as reported by the lead): input 0, cache read 0, cache write 0, output 0; run time 0 s. ...
Repository task from the answer's PRIORITY block: `calc-tests-first` (list and outcomes: `aieff tasks`). Proposals of this series: 1 — Run tests/test_calc.py alone after editing calc.py, then the full check (not done); 2 — ...

**DEMO ANSWER, written by hand for this example; no model was called.** The red full check is a real defect, ...
```

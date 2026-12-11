# Command reference

Generated from `aieff <command> --help` of this version. Everyday commands run through the deployed launcher (`<AIEFF_HOME>\runtime\aieff.exe` or `aieff.cmd`, or `aieff` on `PATH`); installation and maintenance commands run from the repository with `python -I -B bin\aieff.py`. See [usage.md](usage.md) and [hooks.md](hooks.md) for what the commands do.

```text
usage: aieff [-h] [--version]
             {install,uninstall,status,doctor,disable,enable,gc,backup,slot,deploy,rollback,restore-state,report,context,mark,speed-job,advisor-record,tasks,ingest,rules,run,result,wait,plan,cancel,watchdog,update,lesson} ...

AIEFFICIENCY: efficiency signals for coding agents

positional arguments:
  {install,uninstall,status,doctor,disable,enable,gc,backup,slot,deploy,rollback,restore-state,report,context,mark,speed-job,advisor-record,tasks,ingest,rules,run,result,wait,plan,cancel,watchdog,update,lesson}
    install             add hooks (and the rules block) for Claude Code and/or Codex
    uninstall           remove our hooks (and the rules block); other settings stay
    status              installation, trust, database and recent errors
    doctor              self-test with simulated hook events
    disable             pause for all sessions without touching settings
    enable              resume after disable
    gc                  expire runtime data older than the retention period
    backup              copy the state database and project lessons to <state>/db-backups (daily, started by
                        the first session of the day)
    slot                who holds the machine slot for heavy checks and who waits for it (changes nothing
                        but removing tickets of dead waiters)
    deploy              publish the repository release and its state for all hooks
    rollback            switch to the previous release and its state
    restore-state       copy a deployment backup into a fresh directory
    report              what was detected and saved, hook cost
    context             show current project context or find a confirmed lesson
    mark                mark a branch review or annotate an expected check failure
    speed-job           internal: refresh the speed report of a long check's series and, within the daily
                        limit, ask the session's lead for the read-only advisor (or run it in the
                        background)
    advisor-record      put the final message of the Advisor subagent you started (after an AIEFFICIENCY
                        request notice) into the speed report, or decline it
    tasks               the repository's priority tasks from the speed advisor's PRIORITY blocks (1.9.7):
                        list them, take one, resolve it
    ingest              read per-test results (junit, project receipt) of finished checks again
    rules               project rules: what Claude and Codex load (check) or add @AGENTS.md (connect)
    run                 run a check and keep a receipt (outcome, who, when, on which files); reuses a
                        receipt that still holds; --background detaches it
    result              show a check receipt: outcome, who and when, whether it holds for the current files
    wait                block until checks end (returns as soon as they do), then show their receipts
    plan                advice on a sufficient check for the current changes (targeted checks, reasons to
                        widen, uncovered files, receipts that still hold)
    cancel              stop a running check started by aieff run (its whole process tree)
    watchdog            observe agent processes, receipt identity and contention
    update              check for public releases, manage reminders, or install a verified update
    lesson              record, confirm, retire, list, promote lessons

options:
  -h, --help            show this help message and exit
  --version             show program's version number and exit
```

## Everyday commands

### aieff run

```text
usage: aieff run [-h] [--cwd CWD] [--background] [--force] [--shell] [--timeout TIMEOUT] [--label LABEL]
                 [--scope SCOPE] [--live] [--heavy] [--expect MIN] [--input PATH] [--progress-file PATH]
                 ...

positional arguments:
  command               -- then the command and its arguments

options:
  -h, --help            show this help message and exit
  --cwd CWD             folder to run in (default: the current folder)
  --background          start detached and return at once with the receipt id
  --force               run even if a receipt for this state exists or one is running
  --shell               run the words as one shell command line (cmd.exe / sh)
  --timeout TIMEOUT     stop the check after this many seconds (default: none)
  --label LABEL         short label kept in the receipt
  --scope SCOPE         what the check covers (e.g. 'tests/test_api.py only'), kept in the receipt
  --live                also print the output while it runs (it always goes to the log)
  --heavy               a load-sensitive or machine-wide heavy check (load test, benchmark, big suite): wait
                        for the machine slot first and hold the machine alone (never a side job, and none
                        beside it); full checks and parallel pytest runs take the slot anyway
  --expect MIN          expected run time in minutes, used when the command has no green history: shown to
                        the slot's queue and, when short ([slot] side_max_s), makes a check without --heavy
                        eligible for the side lane
  --input PATH          a file or folder the check reads that the project snapshot does not cover (an
                        ignored Artifacts/ or Temp/ folder, a fixture outside the project); repeatable. Its
                        content is hashed (SHA-256) into the receipt, so reuse and validity are known
                        without taking the whole folder in
  --progress-file PATH  a file the check writes progress to; `aieff result` and `aieff wait` show its last
                        line and its age while the check runs
```

### aieff result

```text
usage: aieff result [-h] [--project PROJECT] [--command COMMAND] [--list] [--limit LIMIT] [--lines LINES]
                    [--json]
                    [id]

positional arguments:
  id

options:
  -h, --help         show this help message and exit
  --project PROJECT  any folder in the project (default: the current folder)
  --command COMMAND  newest receipt whose command contains this text
  --list             recent receipts of the project, one line each
  --limit LIMIT
  --lines LINES      last output lines to show
  --json
```

### aieff wait

```text
usage: aieff wait [-h] [--timeout TIMEOUT] [--any] [--project PROJECT] [--command COMMAND] [--lines LINES]
                  [--json]
                  [ids ...]

positional arguments:
  ids

options:
  -h, --help         show this help message and exit
  --timeout TIMEOUT  seconds to wait at most (default 110, under common tool limits; 0 = just look)
  --any              return when the first of several ends
  --project PROJECT  without ids: the newest running check of this project
  --command COMMAND  without ids: the newest running check whose command contains this text
  --lines LINES
  --json
```

### aieff cancel

```text
usage: aieff cancel [-h] id

positional arguments:
  id

options:
  -h, --help  show this help message and exit
```

### aieff plan

```text
usage: aieff plan [-h] [--project PROJECT] [--base BASE] [--json] [--preflight] [--independent]

options:
  -h, --help         show this help message and exit
  --project PROJECT  any folder in the project (default: the current folder)
  --base BASE        git: also count commits since this revision
  --json
  --preflight        check project and observed worktree or receipt conflicts
  --independent      plan a fresh check without reuse or join advice
```

### aieff report

```text
usage: aieff report [-h] [--days DAYS] [--project PROJECT] [--json] [--repository] [--project-receipts]
                    [--summary] [--from FROM_DATE] [--to TO_DATE] [--durations] [--run RUN] [--speed]
                    [--never-run] [--value] [--losses] [--top TOP] [--session SESSION | --current]
                    [--client {claude,codex}] [--compare ID [ID ...]]

options:
  -h, --help            show this help message and exit
  --days DAYS           rolling window in days (default: 7)
  --project PROJECT
  --json
  --repository          show activity across worktrees of one Git repository
  --project-receipts    include compatible project runner receipts in the repository report
  --summary             show compact repository totals including project receipts
  --from FROM_DATE      summary start as an ISO date or timestamp (default zone: local)
  --to TO_DATE          summary end, excluded, as an ISO date or timestamp (default zone: local)
  --durations           where the time of long checks goes: slowest tests and files, steps, share of tests
                        >= 10 s
  --run RUN             with --durations: one check (default: the project's checks of --days); with --speed:
                        the newest check of the series
  --speed               speed report of a session's long checks up to --run N: series, cost of red checks an
                        unstable test caused, time outside pytest, replay of recorded test times on N
                        workers, what-ifs, noise
  --never-run           tests no check in the worktrees of this Git repository executed in --days (only
                        skipped), grouped by the JUnit skip reason, platform skips apart
  --value               value summary from already-recorded data: hook cost layers, per-1000-cmd estimate,
                        savings, unknown outcomes, slot_runs, reliability/10k, rules & card sizes, split
                        into work projects, AIEFFICIENCY itself and test or demo copies (default --days 14)
  --losses              where the agents of this project lost time (read-only, from transcripts, receipts
                        and the database): proven losses apart from possible ones; --session ID[,ID] narrows
                        to those sessions and the sessions they started; window --days (default 1) or
                        --from/--to
  --top TOP
  --session SESSION     analyze one exact session in this project, with --client (with --losses: one or more
                        session IDs, comma-separated)
  --current             analyze the current client session when its identity is available
  --client {claude,codex}
                        client of --session
  --compare ID [ID ...]
                        one value: show a second session from the same client and project alongside the
                        first; two check numbers N M: new, vanished and changed tests of M against N, per
                        file (read only)
```

### aieff context

```text
usage: aieff context [-h] [--project PROJECT] [--query QUERY] [--role {unknown,main,subagent}]
                     [--continuation] [--checkpoint CHECKPOINT]

options:
  -h, --help            show this help message and exit
  --project PROJECT     folder in the project (default current folder)
  --query QUERY         lesson ID or search terms
  --role {unknown,main,subagent}
  --continuation        show current revision and receipt pointers for a handoff
  --checkpoint CHECKPOINT
                        with --continuation: path to an existing task checkpoint
```

### aieff lesson

```text
usage: aieff lesson [-h] [--scope {project,global}] [--project PROJECT] [--role {main,subagent}]
                    [--command-contains COMMAND_CONTAINS] [--text TEXT] [--applies APPLIES]
                    [--evidence EVIDENCE] [--note NOTE] [--status {candidate,confirmed}]
                    [--review-days REVIEW_DAYS] [--all]
                    {add,list,confirm,retire,review,promote} [id]

positional arguments:
  {add,list,confirm,retire,review,promote}
  id

options:
  -h, --help            show this help message and exit
  --scope {project,global}
  --project PROJECT     any folder inside the project
  --role {main,subagent}
                        limit a lesson to this known role
  --command-contains COMMAND_CONTAINS
                        also show this confirmed lesson before shell commands containing all specified
                        fragments
  --text TEXT
  --applies APPLIES
  --evidence EVIDENCE
  --note NOTE
  --status {candidate,confirmed}
  --review-days REVIEW_DAYS
  --all
```

### aieff mark

```text
usage: aieff mark [-h] [--note NOTE] [--remove] [--branch BRANCH] [--project PROJECT] [--minutes MINUTES]
                  [--done]
                  {review,expected-red} [id]

positional arguments:
  {review,expected-red}
  id                    with expected-red: the failed check's receipt id

options:
  -h, --help            show this help message and exit
  --note NOTE           with expected-red: optional evidence for why the failure was expected
  --remove              with expected-red: remove the annotation
  --branch BRANCH       default: the branch of --project or the current folder
  --project PROJECT     any folder of the repository (default: the current folder)
  --minutes MINUTES     the review mark ends by itself after this (default 60)
  --done                the review ended
```

### aieff advisor-record

```text
usage: aieff advisor-record [-h] --case CASE [--file ANSWER | --declined DECLINED | --proposal PROPOSAL |
                            --priority-file PRIORITY_FILE]
                            [--status {applied,declined,escalated,not-done,done,measured}]
                            [--evidence EVIDENCE] [--reason REASON] [--model MODEL] [--effort EFFORT]
                            [--client CLIENT] [--tokens TOKENS] [--duration DURATION]

options:
  -h, --help            show this help message and exit
  --case CASE           the case id from the notice
  --file, --answer ANSWER
                        file with the advisor's final message, recorded verbatim ('-': standard input)
  --declined DECLINED   why you will not run the advisor for this request
  --proposal PROPOSAL   with --status: number of an earlier proposal of this series
  --priority-file PRIORITY_FILE
                        file with a corrected PRIORITY block for the case's last recorded answer (its own
                        block had an error and created no task)
  --status {applied,declined,escalated,not-done,done,measured}
                        with --proposal: what became of that proposal (applied needs --evidence; declined
                        and escalated need --reason; done is the old word for applied without evidence;
                        measured is written by AIEFFICIENCY)
  --evidence EVIDENCE   with --status applied: a commit hash, #N or #N,#M (receipts before and after;
                        AIEFFICIENCY writes the verdict)
  --reason REASON       with --status declined or escalated: why, or what the owner decides
  --model MODEL         the model you set for the advisor (default: unknown)
  --effort EFFORT       the reasoning effort you set (default: unknown)
  --client CLIENT       codex or claude (default: the client that ran the check)
  --tokens TOKENS       the advisor's tokens by kind as your client shows them:
                        input,cache_read,cache_write,output (four whole numbers), or unknown
  --duration DURATION   the advisor's run time in seconds
```

### aieff tasks

```text
usage: aieff tasks [-h] [--project PROJECT] [--all] [--applied] [--evidence EVIDENCE] [--declined WHY]
                   [--escalated WHAT] [--json]
                   [{list,take,resolve}] [task]

positional arguments:
  {list,take,resolve}
  task                 with take and resolve: the task id (the remedy id)

options:
  -h, --help           show this help message and exit
  --project PROJECT    any folder of the repository (default: the current folder)
  --all                list the tasks of every repository
  --applied            resolve: the remedy is applied (needs --evidence)
  --evidence EVIDENCE  with --applied: a commit hash, #N, or #N,#M (receipts before and after; AIEFFICIENCY
                       writes the verdict)
  --declined WHY       resolve: you will not apply it (only the session that took it)
  --escalated WHAT     resolve: what the owner decides
  --json
```

### aieff ingest

```text
usage: aieff ingest [-h] [--hours HOURS] [ids ...]

positional arguments:
  ids

options:
  -h, --help     show this help message and exit
  --hours HOURS  without ids: checks of the last hours not read yet
```

### aieff rules

```text
usage: aieff rules [-h] [--json] [--tasks] [--dry-run] {check,connect} [paths ...]

positional arguments:
  {check,connect}
  paths            project folders (default: the current folder)

options:
  -h, --help       show this help message and exit
  --json
  --tasks          with connect: keep the AIEFFICIENCY priority-tasks block in AGENTS.md (created if
                   missing)
  --dry-run        with connect --tasks: show what would change, write nothing
```

### aieff watchdog

```text
usage: aieff watchdog [-h] [--json] [--interval INTERVAL] [--project PROJECT] [--all] [--no-state]
                      [--period PERIOD] [--count COUNT]
                      {scan,watch}

positional arguments:
  {scan,watch}

options:
  -h, --help           show this help message and exit
  --json               one JSON object per scan
  --interval INTERVAL  seconds between two CPU samples
  --project PROJECT    show process detail only for this project
  --all                also show findings within the cooldown
  --no-state           skip reading or writing watchdog scan history
  --period PERIOD      watch interval in seconds
  --count COUNT        watch stops after this many scans (0 waits for Ctrl+C)
```

### aieff slot

```text
usage: aieff slot [-h] [--json]

options:
  -h, --help  show this help message and exit
  --json
```

## Installation and maintenance

### aieff install

```text
usage: aieff install [-h] [--client {claude,codex,all}] [--no-rules] [--dry-run] [--codex-wait]
                     [--no-codex-wait] [--rules-only]

options:
  -h, --help            show this help message and exit
  --client {claude,codex,all}
  --no-rules
  --dry-run
  --codex-wait          add the Codex wait_agent hook (a new hook: approve it once in Codex /hooks)
  --no-codex-wait       remove the Codex wait_agent hook (default: keep what is installed)
  --rules-only          update only existing managed rules blocks in client files (never touches hooks or
                        runtime)
```

### aieff uninstall

```text
usage: aieff uninstall [-h] [--client {claude,codex,all}] [--keep-rules] [--dry-run]

options:
  -h, --help            show this help message and exit
  --client {claude,codex,all}
  --keep-rules
  --dry-run
```

### aieff status

```text
usage: aieff status [-h]

options:
  -h, --help  show this help message and exit
```

### aieff doctor

```text
usage: aieff doctor [-h]

options:
  -h, --help  show this help message and exit
```

### aieff disable

```text
usage: aieff disable [-h]

options:
  -h, --help  show this help message and exit
```

### aieff enable

```text
usage: aieff enable [-h]

options:
  -h, --help  show this help message and exit
```

### aieff gc

```text
usage: aieff gc [-h]

options:
  -h, --help  show this help message and exit
```

### aieff deploy

```text
usage: aieff deploy [-h]

options:
  -h, --help  show this help message and exit
```

### aieff rollback

```text
usage: aieff rollback [-h] [--state-dir STATE_DIR]

options:
  -h, --help            show this help message and exit
  --state-dir STATE_DIR
                        use a separately restored state directory for that release
```

### aieff restore-state

```text
usage: aieff restore-state [-h] backup destination

positional arguments:
  backup
  destination

options:
  -h, --help   show this help message and exit
```

### aieff backup

```text
usage: aieff backup [-h] [--if-due] [--keep KEEP]

options:
  -h, --help   show this help message and exit
  --if-due     only when the newest backup is older than 20 h
  --keep KEEP  newest backups to keep (default 3)
```


### aieff update

```text
usage: aieff update [-h] [--days DAYS] [--yes] [--dry-run] [--sha256 SHA256] [--require-checksum] [--json]
                    [{install,check,status,later,skip,disable,enable}] [version]

positional arguments:
  {install,check,status,later,skip,disable,enable}
  version               version to skip (with `update skip`)

options:
  -h, --help            show this help message and exit
  --days DAYS           days to snooze reminders (with `update later`, default 7)
  --yes                 confirm update installation (only after explicit user approval)
  --dry-run             preview update without modifying files
  --sha256 SHA256       expected SHA-256 digest of the release archive
  --require-checksum    refuse update unless a SHA-256 checksum is verified
  --json
```

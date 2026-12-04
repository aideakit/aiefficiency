# Project_X case study

Project_X is an anonymized engineering project where several agents ran checks across linked worktrees. AIEFFICIENCY used the recorded results to trace some of the cost of failed full checks to one flaky test. The series predates 1.8.1. The measurements below describe that series.

## What happened

| Full-check outcome | Runs | Wall time | Share of total |
| --- | ---: | ---: | ---: |
| Passed | 3 | 43.7 min | 43.4% |
| Failed with the same flaky test | 2 | 33.7 min | 33.5% |
| Other failure, flakiness unconfirmed | 1 | 23.3 min | 23.1% |
| **Total** | **6** | **100.7 min** | **100%** |

The test that failed in two full checks passed in other runs on the same files and packages. That established flaky behavior under the observed conditions. The underlying cause and the gain from a fix were unmeasured.

## Replaying worker schedules

The local analysis took **0.55 seconds** on this series. It assigned recorded test durations to workers to estimate how long the test portion could take under a fixed-duration model.

| Example | Workers | Replay from test timings | Recorded full-check wall time |
| --- | ---: | ---: | ---: |
| A | 8 | 15.0 min | 15.2 min |
| B | 4 | 22.5 min | 23.3 min |
| C | 8 | 12.4 min | 14.4 min |

The differences also include recorded time outside pytest. Changing the worker count can change the duration of individual tests through contention. Compare worker counts with full checks on the same tree under similar machine load.

## Model usage in one Advisor run

One Advisor run under 1.7.6 took **3 min 33 s** and **21 model turns**.

| Token category | Count |
| --- | ---: |
| Input | 26 |
| Cache write | 89,636 |
| Cache read | 797,703 |
| Output | 14,252 |

The report did not calculate a monetary cost. One historical run does not measure typical Advisor usage or the value of its recommendations.

## What 1.8.1 can measure next

Versions before 1.8.1 can use JUnit record order to estimate the share of tests completed before a failure. With 1.8.1, a project receipt can additionally record `first_failure_s` and `after_first_failure_s` on the pytest step. The speed report can then estimate the time an earlier stop might have avoided, with a deduction in practice for work already running.

The historical Project_X receipts lack that timing. The 33.7 minutes in the table are the wall time of two failed runs. An early-stop estimate for those runs would require new evidence. To measure a change, capture the same test coverage and runner configuration before and after the change, then record whether the failed runs or repeat checks actually decrease.

[Back to overview](../README.md) · [Set up a project runner](usage.md#setting-up-a-project-runner)

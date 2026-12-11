**DEMO ANSWER, written by hand for this example; no model was called.** The red full check is a real defect, not an unstable test: the commit "refactor calc" changed `calc.add` to subtract, and both failing tests call it, so the next full check gets shorter only by catching such a change before the 20-second suite runs.

| Change | Evidence | Estimated gain | Coverage and assumptions | Decision owner | First measurement |
|---|---|---|---|---|---|
| [calc-tests-first] Run `tests/test_calc.py` alone after editing `calc.py`, then the full check | Both failures (`test_add`, `test_report_pipeline`) go through `calc.add`; the unit tests take 15 s of the 20 s run | Estimate: a red full check found in about 15 s instead of 20 s | Same coverage: the full check still runs before a merge | lead | Time of `python -m unittest tests.test_calc` on the broken commit |
| [integration-in-full-only] Keep the 5 s integration test in the full check only | `test_integration.py` holds 25% of the summed test time in this run | Estimate: 5 s per targeted run | Assumes the integration test adds no coverage of `calc.add` beyond `test_add` | lead | Recorded time of the targeted run in the next series |

Not verified: the gain of the targeted run was not measured; the sleep times of the demo tests stand in for real work.

PRIORITY: calc-tests-first
Action: Run tests/test_calc.py alone after each edit of calc.py, before the full check.
Decider: lead
Verify: python -m unittest tests.test_calc fails on the "refactor calc" commit in about 15 s.
Metric: wall
Expected: about 5 s per red full check (20 s suite against 15 s of unit tests).

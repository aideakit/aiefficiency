"""DEMO DATA. Test runner of the demo project: runs the unittest suite in tests/ and writes a JUnit XML report.

AIEFFICIENCY reads per-test times from the JUnit file named on the line "generated xml file: <path>".
Standard library only. Exit code 0 when every test passed, 1 otherwise.
"""

import os
import sys
import time
import unittest
from xml.etree import ElementTree as ET

REPORT = os.path.join("reports", "junit.xml")


class TimedResult(unittest.TextTestResult):
    """Keeps each test's outcome and wall time for the JUnit report."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cases = []
        self._t0 = 0.0

    def startTest(self, test):
        self._t0 = time.perf_counter()
        super().startTest(test)

    def _keep(self, test, outcome, message=""):
        self.cases.append((test, outcome, time.perf_counter() - self._t0, message))

    def addSuccess(self, test):
        super().addSuccess(test)
        self._keep(test, "pass")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._keep(test, "failure", str(err[1]))

    def addError(self, test, err):
        super().addError(test, err)
        self._keep(test, "error", str(err[1]))

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._keep(test, "skipped", reason)


def write_junit(cases, wall_s):
    suite = ET.Element("testsuite", name="demo", tests=str(len(cases)),
                       failures=str(sum(1 for c in cases if c[1] == "failure")),
                       errors=str(sum(1 for c in cases if c[1] == "error")), time=f"{wall_s:.3f}")
    for test, outcome, seconds, message in cases:
        case = ET.SubElement(suite, "testcase", classname=f"{type(test).__module__}.{type(test).__qualname__}",
                             name=test._testMethodName, time=f"{seconds:.3f}")
        if outcome != "pass":
            ET.SubElement(case, outcome, message=message[:200])
    os.makedirs(os.path.dirname(REPORT), exist_ok=True)
    ET.ElementTree(suite).write(REPORT, encoding="utf-8", xml_declaration=True)


def main():
    started = time.perf_counter()
    suite = unittest.defaultTestLoader.discover("tests", top_level_dir=".")
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2, resultclass=TimedResult).run(suite)
    write_junit(result.cases, time.perf_counter() - started)
    print(f"generated xml file: {REPORT}", flush=True)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())

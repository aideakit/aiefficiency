"""DEMO DATA. A slower "integration" test; example 05 makes it sleep longer."""

import time
import unittest

import calc
from tests import timing


class IntegrationTests(unittest.TestCase):
    def test_report_pipeline(self):
        time.sleep(timing.SLOW_SECONDS)
        self.assertEqual(calc.mean([calc.add(1, 1), calc.multiply(2, 3)]), 4)

"""DEMO DATA. Unit tests of calc.py; each one sleeps to stand in for real work."""

import time
import unittest

import calc
from tests import timing


class CalcTests(unittest.TestCase):
    def test_add(self):
        time.sleep(timing.STEP_SECONDS)
        self.assertEqual(calc.add(2, 3), 5)

    def test_multiply(self):
        time.sleep(timing.STEP_SECONDS)
        self.assertEqual(calc.multiply(4, 5), 20)

    def test_mean(self):
        time.sleep(timing.STEP_SECONDS)
        self.assertEqual(calc.mean([1, 2, 3]), 2)

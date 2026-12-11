import unittest

from process_observation.jev_decision import (
    DEFAULT_THRESHOLD,
    OPTIONS,
    probability_threshold,
    select_status,
)


class JevDecisionTests(unittest.TestCase):
    def test_model_choices_exclude_uncertain(self):
        self.assertEqual({status for status, _ in OPTIONS.values()}, {"complete", "failed", "running"})
        for candidate, _ in OPTIONS.values():
            with self.subTest(candidate=candidate):
                scores = {status: 0.2 for status, _ in OPTIONS.values()}
                scores[candidate] = 0.6
                self.assertEqual(select_status(scores, DEFAULT_THRESHOLD), candidate)

    def test_default_threshold_is_exclusive(self):
        self.assertEqual(DEFAULT_THRESHOLD, 0.5)
        for highest in (0.49, 0.5, 0.500001):
            with self.subTest(highest=highest):
                scores = {"complete": highest, "failed": 0.2, "running": 0.8 - highest}
                expected = "complete" if highest > 0.5 else "uncertain"
                self.assertEqual(select_status(scores, DEFAULT_THRESHOLD), expected)

    def test_custom_threshold_and_invalid_values(self):
        scores = {"complete": 0.6, "failed": 0.2, "running": 0.2}
        self.assertEqual(select_status(scores, probability_threshold("0.55")), "complete")
        self.assertEqual(select_status(scores, probability_threshold("0.65")), "uncertain")
        for value in ("-0.01", "1.01", "nan", "inf", "not-a-number"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                probability_threshold(value)

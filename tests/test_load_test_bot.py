"""The load harness emits only synthetic Telegram channel updates."""
import unittest

from scripts.load_test_bot import build_synthetic_update, percentile


class LoadTestHarnessTests(unittest.TestCase):
    def test_synthetic_update_is_not_a_user_message(self):
        update = build_synthetic_update(12, timestamp=123456)
        self.assertEqual(update["update_id"], 900000012)
        self.assertIn("channel_post", update)
        self.assertNotIn("message", update)
        self.assertNotIn("callback_query", update)
        self.assertNotIn("from", update["channel_post"])
        self.assertEqual(update["channel_post"]["date"], 123456)

    def test_percentiles_are_interpolated(self):
        self.assertEqual(percentile([1.0, 2.0, 3.0], 50), 2.0)
        self.assertEqual(percentile([1.0, 2.0, 3.0], 0), 1.0)
        self.assertEqual(percentile([1.0, 2.0, 3.0], 100), 3.0)
        self.assertIsNone(percentile([], 95))


if __name__ == "__main__":
    unittest.main()

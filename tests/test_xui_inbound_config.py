"""Configuration boundary tests for panel inbound selection."""
import importlib
import os
import unittest
from unittest.mock import patch

import config
from config import _parse_xui_inbound_ids


class TestXuiInboundConfig(unittest.TestCase):
    def test_default_preserves_the_current_production_inbounds(self):
        expected = [85, 106, 108, 109, 111, 113, 115, 118, 121]
        self.assertEqual(_parse_xui_inbound_ids(None), expected)
        self.assertEqual(_parse_xui_inbound_ids(""), expected)

    def test_legacy_singular_inbound_does_not_override_the_configured_list(self):
        with patch.dict(os.environ, {
            "XUI_INBOUND_ID": "71",
            "XUI_INBOUND_IDS": "78,79,80,81,82,83",
        }):
            reloaded = importlib.reload(config)
            try:
                self.assertEqual(
                    reloaded.XUI_INBOUND_IDS,
                    [78, 79, 80, 81, 82, 83, 118, 121],
                )
                self.assertEqual(reloaded.XUI_INBOUND_ID, 78)
            finally:
                importlib.reload(config)

    def test_operator_can_configure_a_unique_positive_inbound_set(self):
        self.assertEqual(_parse_xui_inbound_ids("2, 5,40"), [2, 5, 40])

    def test_sweden_reality_and_mobile_inbounds_have_stable_labels(self):
        self.assertEqual(config.XUI_INBOUND_NAMES[118], "🇸🇪Sweden")
        self.assertEqual(config.XUI_INBOUND_NAMES[121], "🇸🇪Sweden Mobile")
        self.assertIn(118, config.XUI_INBOUND_IDS)
        self.assertIn(121, config.XUI_INBOUND_IDS)

    def test_invalid_inbound_configuration_fails_closed(self):
        for value in ("abc", "0,2", "-1", "2,2", ",,"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _parse_xui_inbound_ids(value)


if __name__ == "__main__":
    unittest.main()

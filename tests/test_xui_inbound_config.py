"""Configuration boundary tests for panel inbound selection."""
import importlib
import os
import unittest
from unittest.mock import patch

import config
from config import _parse_xui_inbound_ids


class TestXuiInboundConfig(unittest.TestCase):
    def test_default_preserves_the_current_production_inbounds(self):
        expected = [85, 96, 97, 98, 99, 100, 101, 102, 103, 104]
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
                    [78, 79, 80, 81, 82, 83],
                )
                self.assertEqual(reloaded.XUI_INBOUND_ID, 78)
            finally:
                importlib.reload(config)

    def test_operator_can_configure_a_unique_positive_inbound_set(self):
        self.assertEqual(_parse_xui_inbound_ids("2, 5,40"), [2, 5, 40])

    def test_invalid_inbound_configuration_fails_closed(self):
        for value in ("abc", "0,2", "-1", "2,2", ",,"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _parse_xui_inbound_ids(value)


if __name__ == "__main__":
    unittest.main()

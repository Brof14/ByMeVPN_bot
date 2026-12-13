import unittest

from constants import (
    TARIFF_BONUS_MONTHS,
    TARIFF_DAYS,
    get_price_for_months,
)


class ExactTariffTermTests(unittest.TestCase):
    def test_new_tariffs_grant_only_selected_months(self):
        self.assertEqual(TARIFF_BONUS_MONTHS, {1: 0, 3: 0, 6: 0, 12: 0})
        self.assertEqual(TARIFF_DAYS, {1: 30, 3: 90, 6: 180, 12: 360})

    def test_total_price_is_monthly_price_times_selected_months(self):
        expected = {
            (1, 2): (89, 30),
            (3, 2): (237, 90),
            (6, 2): (414, 180),
            (12, 2): (708, 360),
            (1, 5): (109, 30),
            (3, 5): (297, 90),
            (6, 5): (534, 180),
            (12, 5): (948, 360),
            (1, 10): (129, 30),
            (3, 10): (387, 90),
            (6, 10): (654, 180),
            (12, 10): (1188, 360),
        }
        for args, result in expected.items():
            with self.subTest(months=args[0], devices=args[1]):
                self.assertEqual(get_price_for_months(*args), result)


if __name__ == "__main__":
    unittest.main()

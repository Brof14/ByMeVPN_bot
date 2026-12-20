import unittest

from constants import (
    TARIFF_BONUS_MONTHS,
    TARIFF_DAYS,
    get_price_for_months,
    get_legacy_price_for_months,
    get_previous_price_for_months,
)


class ExactTariffTermTests(unittest.TestCase):
    def test_new_tariffs_grant_only_selected_months(self):
        self.assertEqual(TARIFF_BONUS_MONTHS, {1: 0, 3: 0, 6: 0, 12: 0})
        self.assertEqual(TARIFF_DAYS, {1: 30, 3: 90, 6: 180, 12: 360})

    def test_previous_standard_invoice_quotes_remain_valid(self):
        expected = {
            (1, 2): (119, 30), (3, 2): (329, 90),
            (6, 2): (599, 180), (12, 2): (1079, 360),
            (1, 5): (149, 30), (3, 5): (419, 90),
            (6, 5): (769, 180), (12, 5): (1379, 360),
            (1, 10): (249, 30), (3, 10): (699, 90),
            (6, 10): (1299, 180), (12, 10): (2299, 360),
        }
        for args, result in expected.items():
            with self.subTest(months=args[0], devices=args[1]):
                self.assertEqual(get_previous_price_for_months(*args), result)

    def test_legacy_invoice_quotes_remain_valid(self):
        expected = {
            (1, 2): (119, 30), (3, 2): (440, 120),
            (6, 2): (800, 240), (12, 2): (1350, 450),
            (1, 5): (149, 30), (3, 5): (560, 120),
            (6, 5): (1024, 240), (12, 5): (1725, 450),
            (1, 10): (249, 30), (3, 10): (932, 120),
            (6, 10): (1728, 240), (12, 10): (2880, 450),
        }
        for args, result in expected.items():
            with self.subTest(months=args[0], devices=args[1]):
                self.assertEqual(get_legacy_price_for_months(*args), result)

    def test_total_price_matches_published_tariff_matrix(self):
        expected = {
            (1, 2): (119, 30),
            (3, 2): (327, 90),
            (6, 2): (594, 180),
            (12, 2): (1068, 360),
            (1, 5): (149, 30),
            (3, 5): (417, 90),
            (6, 5): (774, 180),
            (12, 5): (1428, 360),
            (1, 10): (249, 30),
            (3, 10): (717, 90),
            (6, 10): (1314, 180),
            (12, 10): (2388, 360),
        }
        for args, result in expected.items():
            with self.subTest(months=args[0], devices=args[1]):
                self.assertEqual(get_price_for_months(*args), result)


if __name__ == "__main__":
    unittest.main()

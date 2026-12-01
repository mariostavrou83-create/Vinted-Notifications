"""Home size checks use the region named with a seller's numeric size."""

import unittest

from vinted_home_sizes import over_limit


class HomeSizeTests(unittest.TestCase):
    def test_title_sizes_can_put_the_region_after_the_number(self):
        for title in (
            "Vintage Diesel skirt size 38 EU",
            "Vintage Diesel skirt size EU 38",
            "Trousers size 40–42 (EU)",
            "Coat size 10 US",
        ):
            with self.subTest(title=title):
                self.assertFalse(over_limit("S / UK 8-10", title))

    def test_title_size_suffix_does_not_supersede_other_size_evidence(self):
        for title in (
            "Coat size 16 UK",
            "Coat size UK 16",
            "Coat size 16",
            "Coat size 42–44 EU",
            "Coat size 38 EU; also fits UK 16",
            "Coat size 38 EU / XL",
        ):
            with self.subTest(title=title):
                self.assertTrue(over_limit("S / UK 8-10", title))
        self.assertTrue(over_limit("L", "Coat size 38 EU"))
        self.assertTrue(over_limit("EU 44", "Coat size 38 EU"))

    def test_unrelated_title_numbers_do_not_become_sizes(self):
        self.assertFalse(over_limit("S", "1998 trench coat £38 with 40% wool"))

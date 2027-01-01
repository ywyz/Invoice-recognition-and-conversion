import unittest

from item_names import match_name, unit_hint


class ItemNamesTests(unittest.TestCase):
    def test_normalizes_width_case_space_stars_unit_hint_and_food_f(self):
        for raw, expected in (
            ("带皮五花肉F", "带皮五花肉"),
            ("带皮五花肉f", "带皮五花肉"),
            ("带皮五花肉Ｆ", "带皮五花肉"),
            ("  ＊带皮五花肉＊ ", "带皮五花肉"),
            ("带皮五花肉（KG）", "带皮五花肉"),
            ("带皮五花肉 ( kg )", "带皮五花肉"),
            ("带皮五花肉F（KG）", "带皮五花肉"),
            ("带皮五花肉（KG）F", "带皮五花肉"),
            ("带皮五花肉（散装）F", "带皮五花肉(散装)"),
            ("Ａ级五花肉F", "a级五花肉"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(match_name(raw), expected)
        self.assertEqual(unit_hint("带皮五花肉（KG）"), "kg")
        self.assertEqual(unit_hint("带皮五花肉(kg)"), "kg")
        self.assertEqual(unit_hint("带皮五花肉"), "")

    def test_qualifiers_are_not_equivalent(self):
        for left, right in (
            ("带皮五花肉", "去皮五花肉"),
            ("带骨五花肉", "去骨五花肉"),
            ("后腿肉", "前腿肉"),
            ("鲜五花肉", "冷冻五花肉"),
        ):
            with self.subTest(left=left, right=right):
                self.assertNotEqual(match_name(left), match_name(right))

    def test_unknown_models_packaging_volume_and_brands_are_preserved(self):
        self.assertEqual(match_name("鱼缸型号F"), "鱼缸型号f")
        self.assertEqual(match_name("＊青*椒＊"), "青椒")
        self.assertNotEqual(match_name("包装120g*10"), match_name("包装120g10"))
        self.assertEqual(match_name("ABF"), "abf")
        self.assertNotEqual(match_name("ABF"), match_name("AB"))
        self.assertNotEqual(match_name("带皮五花肉ABF"), match_name("带皮五花肉"))
        self.assertNotEqual(match_name("带皮五花肉A"), match_name("带皮五花肉"))
        self.assertEqual(match_name("包装120g*10"), "包装120g*10")
        self.assertNotEqual(match_name("包装120g*10"), match_name("包装120g"))
        self.assertEqual(match_name("鲜牛奶1L"), "鲜牛奶1l")
        self.assertNotEqual(match_name("鲜牛奶1L"), match_name("鲜牛奶1"))
        self.assertNotEqual(match_name("双汇带皮五花肉F"), match_name("带皮五花肉"))
        self.assertEqual(match_name("双汇带皮五花肉F"), match_name("双汇带皮五花肉"))
        self.assertEqual(match_name(""), "")

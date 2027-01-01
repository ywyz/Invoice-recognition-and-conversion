"""T3: pork classification and public-variety matching (synthetic data only)."""
import unittest
from dataclasses import replace
from decimal import Decimal as D

from ledger import DEFAULT_RULES, FACE_VALUE_RULE, evaluate, infer_rule, match_product, recommend
from prices import PriceRow
from receipt import ReceiptItem


def row(name, spec, price, unit="元/500克"):
    return PriceRow(name, spec, unit, None if price is None else D(str(price)))


BULLETIN = (
    row("鲜猪肉", "五花肉", "14.88"),
    row("鲜猪肉", "带皮肋条肉", "12.68"),
    row("鲜猪肉", "去骨后腿肉无皮", "11.98"),
    row("鲜猪肉", "带皮后腿", "11.58"),
    row("鲜猪肉", "肋排", "20.80"),
    row("鲜猪肉", "新鲜带肉筒骨", "9.57"),
    row("鲜猪肉", "后腿精瘦肉", "12.58"),
)
FIVE = BULLETIN[0]
RIBS = BULLETIN[1]
BONELESS = BULLETIN[2]
SKIN_LEG = BULLETIN[3]
RIB = BULLETIN[4]
BONE = BULLETIN[5]
LEAN = BULLETIN[6]


class PorkClassificationTests(unittest.TestCase):
    def test_pork_cuts_and_f_forms_are_pork_products(self):
        for name in ("五花肉", "五花肉F", "带皮五花肉F", "猪五花肉", "带肉筒骨",
                     "带内后筒骨", "后腿肉", "去骨后腿肉无皮", "带皮后腿", "肋排",
                     "猪排骨", "排骨", "精肉", "碎肉", "鲜猪肉"):
            with self.subTest(name=name):
                self.assertEqual(infer_rule(name, "苏食"), "猪产品")

    def test_processed_food_and_other_animals_are_not_pork(self):
        for name in ("肉松蛋糕", "思念猪猪包", "猪猪包", "猪肉松", "猪肉香肠", "猪肉脯"):
            with self.subTest(name=name):
                self.assertEqual(infer_rule(name, "苏食"), FACE_VALUE_RULE)
        for name in ("牛羊排骨", "羊排骨", "牛排骨", "牛肋排", "羊筒骨", "牛排"):
            with self.subTest(name=name):
                self.assertNotEqual(infer_rule(name, "苏食"), "猪产品")
        self.assertEqual(infer_rule("牛腱", ""), "牛肉")
        self.assertEqual(infer_rule("巴沙鱼", ""), "巴沙鱼")
        self.assertEqual(infer_rule("进口香蕉", "润思达"), "润思达水果")

    def test_processed_food_is_not_matched_to_fresh_pork(self):
        for name in ("肉松蛋糕", "思念猪猪包"):
            m = match_product(name, "", None, BULLETIN)
            self.assertEqual((m.auto, m.review, m.selected), ((), (), None))
            self.assertEqual(recommend(name, "", None, BULLETIN), [])


class PorkMatchTests(unittest.TestCase):
    def test_other_species_negation_grades_and_receipt_unit(self):
        lamb = row("鲜羊肉", "肋排", "32")
        self.assertEqual(match_product("鲜猪肉肋排", "", None, [RIB, lamb]).selected, RIB)
        self.assertNotIn(lamb, match_product("鲜猪肉", "", None, [RIB, lamb]).candidates)
        for name in ("猪肝", "猪爪", "猪肚", "猪腰"):
            exact = row(name, "", "12")
            self.assertEqual(match_product(name, "", None, [exact]).selected, exact)
        self.assertNotIn(SKIN_LEG, match_product("鲜不带皮后腿肉", "", None, BULLETIN).candidates)
        self.assertIsNone(match_product("鲜猪肉", "带皮去皮后腿肉", None, BULLETIN).selected)
        for suffix in ("1级", "12", "250g*20", "ABF"):
            self.assertIsNone(match_product("鲜五花肉" + suffix, "", None, BULLETIN).selected)
        self.assertIsNone(match_product("鲜五花肉", "", "14.88", BULLETIN,
                                        unit="袋", reference_unit="斤").selected)

    def test_packaging_does_not_change_the_food_category(self):
        for name, expected in (("巴沙鱼500克/包", "巴沙鱼"), ("虾仁500克/包", "虾仁"),
                               ("青菜500克/包", "蔬菜"), ("鸡蛋6个/包", "蛋类")):
            self.assertEqual(infer_rule(name, ""), expected)
        veg = row("青菜", "", "3")
        self.assertEqual(match_product("青菜", "1包", None, [veg]).selected, veg)

    def test_bare_f_skin_prefix_and_separate_spec_forms(self):
        # Classification succeeds for all forms, but only the fully written
        # fresh-name + separate five-flower spec is safe for automatic selection.
        for name, spec in (("五花肉", ""), ("五花肉F", ""), ("带皮五花肉F", ""), ("猪五花肉", "")):
            with self.subTest(name=name, spec=spec):
                self.assertEqual(infer_rule(name, "苏食"), "猪产品")
                m = match_product(name, spec, None, BULLETIN)
                self.assertEqual(m.auto, ())
                self.assertIsNone(m.selected)
                self.assertEqual([c.row for c in m.review], [FIVE])
                self.assertEqual(recommend(name, spec, None, BULLETIN), [])

        m = match_product("带皮五花肉F", "", None, BULLETIN)
        self.assertIn("带皮", m.reason)
        self.assertIn("带皮", m.review[0].reason)
        self.assertNotIn("肋条", [c.row.spec for c in m.review])

        m = match_product("鲜猪肉", "五花肉", None, BULLETIN)
        self.assertEqual(m.auto, (FIVE,))
        self.assertEqual(m.review, ())
        self.assertEqual(m.selected, FIVE)
        self.assertEqual(recommend("鲜猪肉", "五花肉", None, BULLETIN), [FIVE])
        self.assertEqual(recommend("鲜五花肉", "", None, BULLETIN), [FIVE])

    def test_five_flower_never_suggests_rib_streak_meat(self):
        for name, spec in (("猪五花肉", ""), ("带皮五花肉F", ""), ("鲜猪肉", "五花肉")):
            with self.subTest(name=name, spec=spec):
                m = match_product(name, spec, None, BULLETIN)
                self.assertNotIn(RIBS, m.candidates)
                self.assertNotIn(RIBS, m.auto)
                self.assertNotIn(RIBS, [c.row for c in m.review])

    def test_fresh_and_frozen_are_not_interchangeable(self):
        frozen = row("冷冻猪肉", "五花肉", "13.88")
        fresh = row("鲜猪肉", "五花肉", "14.88")
        m = match_product("冷冻五花肉", "", None, [fresh, frozen])
        self.assertEqual(m.auto, (frozen,))
        self.assertNotIn(fresh, m.candidates)
        self.assertEqual(match_product("鲜五花肉", "", None, [frozen]).candidates, ())
        self.assertEqual(match_product("冷冻五花肉", "", None, [fresh]).candidates, ())

    def test_skin_off_does_not_prove_boneless(self):
        only_boneless = [BONELESS]
        m = match_product("去皮后腿肉", "", None, only_boneless)
        self.assertEqual(m.auto, ())
        self.assertIsNone(m.selected)
        self.assertEqual([c.row for c in m.review], [BONELESS])
        self.assertIn("去皮不代表去骨", m.review[0].reason)
        self.assertEqual(recommend("去皮后腿肉", "", None, only_boneless), [])

        m = match_product("带皮后腿肉", "", None, BULLETIN)
        self.assertEqual(m.auto, ())
        self.assertIn(SKIN_LEG, [c.row for c in m.review])
        self.assertNotIn(BONELESS, m.candidates)
        self.assertIn("带皮", m.reason)
        self.assertEqual(recommend("带皮后腿肉", "", None, [SKIN_LEG]), [])

        m = match_product("鲜猪肉", "去骨后腿肉无皮", None, BULLETIN)
        self.assertEqual(m.auto, (BONELESS,))
        self.assertEqual(match_product("鲜带皮后腿", "", None, BULLETIN).auto, (SKIN_LEG,))

    def test_bone_soup_is_suggestion_unless_spec_is_proven(self):
        m = match_product("带内后筒骨", "", None, BULLETIN)
        self.assertEqual(m.auto, ())
        self.assertEqual([c.row for c in m.review], [BONE])
        self.assertIn("带内", m.review[0].reason)
        self.assertIn("仅作建议", m.review[0].reason)
        self.assertEqual(recommend("带内后筒骨", "", None, BULLETIN), [])

        for name in ("筒骨", "带肉筒骨"):
            with self.subTest(name=name):
                m = match_product(name, "", None, BULLETIN)
                self.assertEqual(m.auto, ())
                self.assertEqual([c.row for c in m.review], [BONE])
                self.assertEqual(recommend(name, "", None, [BONE]), [])
        self.assertEqual(match_product("新鲜带肉筒骨", "", None, BULLETIN).auto, (BONE,))
        self.assertEqual(match_product("鲜猪肉", "带肉筒骨", None, BULLETIN).auto, (BONE,))

    def test_lean_meat_never_auto_selects_leg_lean(self):
        m = match_product("精肉", "", None, BULLETIN)
        self.assertEqual(m.auto, ())
        self.assertIsNone(m.selected)
        self.assertEqual([c.row for c in m.review], [LEAN])
        self.assertIn("精肉", m.review[0].reason)
        self.assertEqual(recommend("精肉", "", None, BULLETIN), [])
        self.assertEqual(recommend("精肉", "", None, [LEAN]), [])

    def test_ribs_are_classified_and_matched_by_cut(self):
        m = match_product("鲜猪肉", "肋排", None, BULLETIN)
        self.assertEqual(m.auto, (RIB,))
        m = match_product("肋排", "", None, BULLETIN)
        self.assertEqual(m.auto, ())
        self.assertEqual([c.row for c in m.review], [RIB])
        # Generic 排骨 cannot auto-prove 肋排, and unrelated cuts are excluded.
        m = match_product("鲜排骨", "", None, BULLETIN)
        self.assertEqual(m.auto, ())
        self.assertEqual([c.row for c in m.review], [RIB])
        self.assertEqual(recommend("鲜排骨", "", None, BULLETIN), [])
        self.assertEqual(match_product("羊排骨", "", None, BULLETIN).candidates, ())

    def test_unit_conflict_missing_price_and_multiple_candidates_never_auto(self):
        bag = row("鲜猪肉", "五花肉", "14.88", "元/袋")
        m = match_product("鲜猪肉", "五花肉", None, [bag], unit="斤")
        self.assertEqual((m.auto, m.review, m.selected), ((), (), None))
        self.assertEqual(recommend("鲜猪肉", "五花肉", None, [bag], unit="斤"), [])
        self.assertIn("单位", m.reason)

        unpriced = replace(FIVE, price=None)
        m = match_product("鲜猪肉", "五花肉", None, [unpriced])
        self.assertEqual((m.auto, m.selected), ((), None))
        self.assertEqual([c.row for c in m.review], [unpriced])
        self.assertIn("均价", m.review[0].reason)
        self.assertEqual(recommend("鲜猪肉", "五花肉", None, [unpriced]), [])

        duplicate = row("鲜猪肉", "五花肉", "15.88")
        m = match_product("鲜猪肉", "五花肉", None, [FIVE, duplicate])
        self.assertEqual(m.auto, (FIVE, duplicate))
        self.assertIsNone(m.selected)
        self.assertEqual(len(recommend("鲜猪肉", "五花肉", None, [FIVE, duplicate])), 2)

        skin_row = row("鲜猪肉", "带皮五花肉", "15.88")
        m = match_product("鲜五花肉", "", None, [FIVE, skin_row])
        self.assertEqual(m.auto, (FIVE,))
        self.assertEqual([c.row for c in m.review], [skin_row])
        self.assertIsNone(m.selected)
        self.assertEqual(len(recommend("鲜五花肉", "", None, [FIVE, skin_row])), 2)

    def test_reference_price_only_orders_and_never_overrides_cut_or_fills_price(self):
        # Reference price equals 肋条肉's price; it still must not pull 肋条肉 in.
        m = match_product("猪五花肉", "", "12.68", BULLETIN)
        self.assertEqual([c.row for c in m.review], [FIVE])
        self.assertNotIn(RIBS, m.candidates)
        self.assertEqual(m.auto, ())

        cheap = row("鲜猪肉", "五花肉", "13.88")
        m = match_product("鲜猪肉", "五花肉", "13.90", [FIVE, cheap])
        self.assertEqual(m.auto, (cheap, FIVE))
        self.assertEqual([r.price for r in m.auto], [D("13.88"), D("14.88")])
        self.assertEqual(m.auto[1].price, D("14.88"))  # never replaced by reference
        bag = row("鲜猪肉", "五花肉", "13.88", "元/袋")
        m = match_product("鲜猪肉", "五花肉", "13.88", [bag])
        self.assertEqual((m.auto, m.review), ((), ()))


class SelectedPorkEvaluationTests(unittest.TestCase):
    def test_five_flower_kg_limit_and_excess_after_selection(self):
        official = FIVE
        item = ReceiptItem(name="带皮五花肉F", unit="公斤", quantity=D("5"), price=D("21.26"),
                           amount=D("106.30"))
        result = evaluate(item, "苏食", "猪产品", DEFAULT_RULES, official)
        self.assertEqual(result.market_price, D("14.88"))
        self.assertEqual(result.unit, "斤")
        self.assertEqual(result.quantity, D("10"))
        self.assertEqual(result.price, D("10.63"))
        self.assertEqual(result.limit, D("11.7552"))
        self.assertEqual((result.status, result.total, result.excess), ("√", D("106.30"), D("0.00")))

        over = ReceiptItem(name="带皮五花肉F", unit="斤", quantity=D("2"), price=D("12"),
                           amount=D("24"))
        result = evaluate(over, "苏食", "猪产品", DEFAULT_RULES, official)
        self.assertEqual(result.limit, D("11.7552"))
        self.assertEqual(result.status, "×")
        self.assertEqual(result.excess, D("0.49"))


if __name__ == "__main__":
    unittest.main()

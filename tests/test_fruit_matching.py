import unittest
from dataclasses import replace
from decimal import Decimal as D

from ledger import DEFAULT_RULES, FACE_VALUE_RULE, RetailQuote, evaluate, fruit_candidates, infer_rule
from prices import PriceRow
from receipt import ReceiptItem


class PublicFruitTests(unittest.TestCase):
    # Examples from the 2026-12-02 Nantong bulletin.
    apple = PriceRow("苹果", "红富士一级，直径75-80mm", "元/500克", D("7.96"))
    domestic = PriceRow("香蕉", "国产 一级", "元/500克", D("2.88"))
    imported = PriceRow("香蕉", "进口", "元/500克", D("3.85"))
    grape = PriceRow("葡萄", "新鲜一级 阳光玫瑰", "元/500克", D("8.10"))
    pear = PriceRow("梨", "砀山梨 一级", "元/500克", D("2.28"))
    orange = PriceRow("橙子", "赣南脐橙 单果直径90mm左右", "元/500克", D("5.64"))
    fragrant_pear = PriceRow("香梨", "新鲜一级 非新疆库尔勒香梨单果重130-150克", "元/500克", D("4.83"))
    rows = (apple, domestic, imported, grape, pear, orange, fragrant_pear)

    def test_name_and_variety_can_appear_in_either_bulletin_field(self):
        for name, spec, expected in (
            ("红富士苹果", "", [self.apple]), ("苹果", "红富士/一级", [self.apple]),
            ("一级红富士苹果", "", [self.apple]), ("苹果", "一级红富士", [self.apple]),
            ("红富士", "散装", [self.apple]), ("国产香蕉", "", [self.domestic]),
            ("香蕉", "进口", [self.imported]), ("香蕉", "", [self.domestic, self.imported]),
            ("阳光玫瑰", "", [self.grape]), ("阳光玫瑰葡萄", "", [self.grape]),
            ("砀山梨", "", [self.pear]), ("赣南脐橙", "", [self.orange]),
            ("香梨", "", [self.fragrant_pear]), ("新疆库尔勒香梨", "", []),
            ("冬枣", "", []), ("青苹果", "", []), ("苹果", "嘎啦", []), ("冰糖心苹果", "", []),
        ):
            with self.subTest(name=name, spec=spec):
                self.assertEqual(infer_rule(name, "润思达"), "润思达水果")
                self.assertEqual(fruit_candidates(name, spec, 7.96, self.rows, reference_unit="箱"), expected)
        for name in ("苹果汁", "红富士苹果醋", "苹果片（散装）", "香蕉味饼干", "小番茄酱"):
            with self.subTest(name=name):
                self.assertEqual(infer_rule(name, "润思达"), FACE_VALUE_RULE)
                self.assertEqual(fruit_candidates(name, "", 7.96, self.rows), [])

    def test_longan_alias_is_fresh_fruit_but_not_dried_fruit(self):
        fresh = PriceRow("桂圆", "新鲜一级", "元/500克", D("8.20"))
        dried = PriceRow("桂圆干", "一级", "元/500克", D("16.80"))
        self.assertEqual(infer_rule("龙眼", "福汇经贸"), "福汇水果")
        self.assertEqual(fruit_candidates("龙眼F", "", None, [fresh, dried]), [fresh])
        self.assertEqual(infer_rule("龙眼干", "福汇"), FACE_VALUE_RULE)

    def test_listed_fruit_preempts_retail_even_with_incomplete_public_data(self):
        fruit = ReceiptItem("红富士苹果", "公斤", D(2), D(14), D(28))
        quote = RetailQuote(D(8), "元/公斤")
        rules = {**DEFAULT_RULES, "福汇水果": {"mode": "fruit", "value": "0.75"}}
        actual = evaluate(fruit, "福汇", "福汇水果", rules, self.apple, retail_quote=quote)
        self.assertEqual((actual.market_price, actual.limit, actual.excess, actual.retail_quote),
                         (D("7.96"), D("5.97"), D("4.12"), None))
        for incomplete in (replace(self.apple, price=None), replace(self.apple, unit="元/箱"),
                           replace(self.apple, unit="")):
            with self.subTest(row=incomplete):
                self.assertEqual(fruit_candidates(fruit.name, "", None, [incomplete]), [incomplete])
                result = evaluate(fruit, "福汇", "福汇水果", rules, incomplete, retail_quote=quote)
                self.assertEqual((result.market_price, result.limit, result.excess, result.retail_quote),
                                 (None, None, None, None))

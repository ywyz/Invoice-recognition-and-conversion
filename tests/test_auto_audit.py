from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from ledger import DEFAULT_RULES, FACE_VALUE_RULE, MarketQuote, RetailQuote
from prices import Bulletin, PriceRow
from receipt import Receipt, ReceiptItem
from review import Draft, Review


class AutoAuditTests(unittest.TestCase):
    def setUp(self):
        self.review = Review.__new__(Review)
        self.store = Mock()
        self.day = date(2026, 12, 3)
        self.market = PriceRow("茭白", "新鲜一级", "元/500克", D("7.79"))
        self.bulletin = Bulletin(date(2026, 12, 2), "https://fgw.nantong.gov.cn/example", (self.market,))
        self.store.cached_for_delivery.return_value = self.bulletin
        self.review.app = SimpleNamespace(rules=DEFAULT_RULES, by_delivery={}, store=self.store)
        self.line = Draft(Receipt(self.day, "福汇", "学生"),
                          ReceiptItem("茭白", "斤", D(2), D(5), D(10)))

    def test_single_candidate_and_missing_bulletin_are_cached_per_date(self):
        for bulletin in (self.bulletin, None):
            with self.subTest(bulletin=bulletin):
                self.store.reset_mock()
                self.store.cached_for_delivery.return_value = bulletin
                cache = {}
                for _ in range(4):
                    row, reason = self.review.preview_line(self.line, bulletins=cache)
                    self.assertFalse(row.confirmed)
                    self.assertIsNone(self.line.result)
                    self.assertEqual(row.result.total, D(10))
                    if bulletin:
                        self.assertEqual(reason, "")
                        self.assertEqual((row.official_url, row.result.market_price, row.result.limit),
                                         (bulletin.url, D("7.79"), D("4.9077")))
                    else:
                        self.assertIn("缺少公示", reason)
                        self.assertIsNone(row.result.excess)
                        self.assertEqual(row.official_url, "")
                self.store.cached_for_delivery.assert_called_once_with(self.day)

    def test_ambiguous_or_incomplete_rows_retain_known_data_and_never_pass(self):
        other = replace(self.market, spec="二级", price=D("7.70"))
        self.store.cached_for_delivery.return_value = replace(self.bulletin, rows=(self.market, other))
        ambiguous, issue = self.review.preview_line(self.line)
        self.assertIn("多个", issue)
        self.assertEqual((ambiguous.result.total, ambiguous.result.ratio, ambiguous.result.limit),
                         (D(10), D(".63"), None))
        self.store.cached_for_delivery.return_value = self.bulletin
        incomplete = replace(self.line, receipt=replace(self.line.receipt, group=""))
        display, issue = self.review.preview_line(incomplete)
        self.assertIn("分表", issue)
        self.assertIs(display.item, incomplete.item)
        self.assertEqual((display.result.market_price, display.result.status, display.result.excess),
                         (D("7.79"), "待核", None))
        mismatch = replace(self.line, item=replace(self.line.item, amount=D(15)))
        display, issue = self.review.preview_line(mismatch)
        self.assertIn("金额不同", issue)
        self.assertEqual((display.item.amount, display.result.status, display.result.total), (D(15), "待核", None))
        self.assertIsNone(display.result.difference)
        with self.assertRaisesRegex(ValueError, "金额不同"):
            self.review.batch_line(mismatch, "蔬菜")

    def test_face_value_exact_derived_unit_price_and_missing_contract(self):
        bread = replace(self.line, item=ReceiptItem("面包", "袋", D(3), None, D(10)))
        face, issue = self.review.preview_line(bread)
        self.assertEqual((face.rule, face.result.total, face.result.excess, issue), (FACE_VALUE_RULE, D(10), 0, ""))
        self.assertIsNone(face.item.price)
        missing_amount, issue = self.review.preview_line(replace(bread, item=replace(bread.item, amount=None)))
        self.assertIn("票面金额", issue)
        self.assertIsNone(missing_amount.result.excess)
        contract, issue = self.review.preview_line(replace(bread, rule="约定价", contract="2.00"))
        self.assertTrue(issue)
        self.assertEqual(contract.result.status, "待核")
        priced, issue = self.review.preview_line(replace(self.line, item=replace(self.line.item, price=None)))
        self.assertEqual((priced.item.price, priced.result.price, issue), (None, D(5), ""))
        unresolved, issue = self.review.preview_line(
            replace(self.line, item=replace(self.line.item, price=None, quantity=D(3))))
        self.assertIn("单价", issue)
        self.assertEqual((unresolved.result.price, unresolved.result.total), (None, D(10)))

    def test_fruit_retail_requires_bulletin_and_yields_to_published_variety(self):
        quote = RetailQuote(D("12"), "元/斤")
        apple = replace(self.line, item=replace(self.line.item, name="红富士苹果"), retail_quote=quote)
        previously_reviewed = self.review.batch_line(apple, "福汇水果")
        self.assertEqual(previously_reviewed.result.market_price, D("12"))
        self.store.cached_for_delivery.return_value = None
        pending, issue = self.review.preview_line(previously_reviewed)
        self.assertIn("获取或导入", issue)
        self.assertIsNone(pending.result.limit)
        self.assertFalse(pending.confirmed)
        self.assertIsNone(pending.result.retail_quote)
        self.assertEqual(apple.retail_quote, quote)
        official = PriceRow("苹果", "红富士一级，直径75-80mm", "元/500克", D("7.96"))
        current = replace(self.bulletin, rows=(official,))
        self.review.app.by_delivery[self.day] = current
        display, issue = self.review.preview_line(previously_reviewed)
        self.assertFalse(display.confirmed)
        self.assertEqual((display.official_url, display.result.market_price, display.result.limit, issue),
                         (current.url, D("7.96"), D("6.368"), ""))
        self.assertIsNone(display.result.retail_quote)
        self.review.rows = [previously_reviewed]
        self.review.refresh = Mock()
        self.review.price_changed(self.day)
        self.assertFalse(previously_reviewed.confirmed)
        self.assertIsNone(previously_reviewed.result)
        reviewed_apple = self.review.batch_line(previously_reviewed, "福汇水果")
        self.assertTrue(reviewed_apple.confirmed)
        self.assertEqual(reviewed_apple.official_url, current.url)
        self.review.app.by_delivery[self.day] = replace(current, rows=(replace(official, price=D("8.11")),))
        revised, issue = self.review.preview_line(reviewed_apple)
        self.assertFalse(revised.confirmed)
        self.assertEqual((revised.result.market_price, issue), (D("8.11"), ""))

    def test_retail_cannot_bypass_ambiguous_unpriced_or_incompatible_published_fruit(self):
        banana = replace(self.line, item=replace(self.line.item, name="香蕉"),
                         retail_quote=RetailQuote(D("2"), "元/斤"))
        domestic = PriceRow("香蕉", "国产一级", "元/500克", D("2.88"))
        imported = replace(domestic, spec="进口", price=D("3.85"))
        offered = replace(self.bulletin, rows=(domestic, imported))
        for line, bulletin, message in (
                (banana, offered, "多个"),
                (replace(banana, item=replace(banana.item, name="进口香蕉", unit="箱")), offered, "单位"),
                (banana, replace(self.bulletin, rows=(), unpriced_rows=(replace(domestic, price=None),)), "尚无公示均价")):
            with self.subTest(message=message):
                self.store.cached_for_delivery.return_value = bulletin
                display, issue = self.review.preview_line(line)
                self.assertIn(message, issue)
                self.assertIsNone(display.result.market_price)
                self.assertIsNone(display.result.excess)
                self.assertIsNone(display.result.retail_quote)
                with self.assertRaisesRegex(ValueError, message):
                    self.review.batch_line(line, "福汇水果")

    def test_manual_quotes_do_not_claim_an_official_source_or_cross_rule_modes(self):
        quote = MarketQuote(D(12), "元/公斤", "当天菜场报价")
        self.assertTrue(quote.compatible_with("斤"))
        self.assertFalse(quote.compatible_with("箱"))
        draft = replace(self.line, official_url=self.bulletin.url, retail_quote=quote)
        manual, issue = self.review.preview_line(draft)
        self.assertEqual(issue, "")
        self.store.cached_for_delivery.assert_not_called()
        self.assertEqual((manual.result.market_price, manual.result.retail_quote, manual.official_url),
                         (D(6), quote, ""))
        wrong_unit, issue = self.review.preview_line(replace(draft, item=replace(draft.item, unit="箱")))
        self.assertIn("单位", issue)
        self.assertIsNone(wrong_unit.result.excess)
        fruit = replace(draft, item=replace(draft.item, name="冬枣"))
        pending, issue = self.review.preview_line(fruit)
        self.assertIn("大润发", issue)
        self.assertIsNone(pending.result.market_price)
        retail, issue = self.review.preview_line(replace(fruit, retail_quote=RetailQuote(D(12), "元/公斤")))
        self.assertEqual((retail.result.market_price, retail.result.limit, issue), (D(6), D("4.80"), ""))
        confirmed = self.review.batch_line(draft, "蔬菜")
        self.assertTrue(confirmed.confirmed)
        self.assertIs(self.review.preview_line(confirmed)[0], confirmed)

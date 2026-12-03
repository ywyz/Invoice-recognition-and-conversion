import unittest
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from ledger import DEFAULT_RULES, FACE_VALUE_RULE
from receipt import Receipt, ReceiptItem
from review import Draft, Review


class InlineEditTests(unittest.TestCase):
    def setUp(self):
        self.review = Review.__new__(Review)
        self.review.app = SimpleNamespace(busy=False, rules=DEFAULT_RULES, by_delivery={}, store=Mock())
        self.review.app.store.cached_for_delivery.return_value = None
        self.review.refresh = Mock()
        self.receipt = Receipt(date(2026, 12, 3), "润思达", "学生")
        self.review.rows = [Draft(self.receipt, ReceiptItem("冬枣", "斤", Decimal(2), Decimal(8), Decimal(16))),
                            Draft(self.receipt, ReceiptItem("茭白", "斤", Decimal(3), Decimal(5), Decimal(15)))]

    def test_header_change_invalidates_all_items_and_reinfers_supplier_rule(self):
        self.review.apply_inline_edit(0, "market_price", "20", unit="元/公斤")
        self.review.rows[0].confirmed = self.review.rows[1].confirmed = True
        self.review.apply_inline_edit(0, "supplier", "福汇")
        self.assertEqual(self.receipt.supplier, "福汇")
        self.assertEqual(self.review.rows[0].rule, "福汇水果")
        self.assertIsNone(self.review.rows[0].retail_quote)
        self.assertFalse(any(row.confirmed for row in self.review.rows))
        with self.assertRaises(ValueError):
            self.review.apply_inline_edit(0, "date", "2026-02-30")
        self.assertEqual(self.receipt.date, date(2026, 12, 3))

    def test_manual_quotes_check_units_and_preserve_number_until_edited(self):
        edit = self.review.apply_inline_edit
        edit(1, "market_price", "12.50", unit="元/公斤", source="市场实采")
        quote = self.review.rows[1].retail_quote
        self.assertEqual((quote.price, quote.unit, quote.source), (Decimal("12.50"), "元/公斤", "市场实采"))
        with self.assertRaises(ValueError):
            edit(1, "market_price", "7", unit="元/袋", source="市场实采")
        self.assertIs(self.review.rows[1].retail_quote, quote)
        edit(1, "quantity", "4")
        self.assertIs(self.review.rows[1].retail_quote, quote)
        self.assertEqual(self.review.rows[1].item.amount, Decimal(15))
        edit(1, "market_price", "")
        self.assertIsNone(self.review.rows[1].retail_quote)
        edit(1, "name", "巧克力派")
        self.assertEqual(self.review.rows[1].rule, FACE_VALUE_RULE)
        self.review.refresh.assert_called_with(1)

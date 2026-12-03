import unittest
from decimal import Decimal as D

from receipt import Token, parse_tokens


def tok(x, y, text):
    return Token(x, y, max(15, len(text) * 9), 12, text, 1)


class ReceiptColumns(unittest.TestCase):
    def draft(self, customer, signature=False):
        # Synthetic columns only, including the footer of the next overlapping sheet.
        labels = ["商品名", "单位", "数量", "市场/官网价格", "折扣率", "结算单价", "结算金额"]
        row = ["*黄＊瓜*", "斤", "10", "4.21", "0.63", "2.65", "26.50"]
        tokens = [
            tok(65, 11, "润思达配送单"),
            tok(100, 30, customer),
            tok(400, 32, "配送时间：2026-11-17"),
            tok(28, 42, "订单号：TEST12345"),
        ]
        for i, label in enumerate(labels):
            tokens.extend([tok(80 + i * 60, 70, label), tok(80 + i * 60, 92, row[i])])
        tokens.extend(
            [
                tok(50, 111, "整单合计：26.50"),
                tok(175, 97 if signature else 180, "教师："),
                tok(150, 280, "5"),
                tok(220, 280, "4.88"),
            ]
        )
        return parse_tokens(tokens)

    def test_front_sheet_and_group_are_extracted(self):
        r = self.draft("收货单位：样例幼儿园（儿）")
        self.assertEqual(
            (r.group, r.supplier, r.number, len(r.items)), ("学生", "润思达", "TEST12345", 1)
        )
        self.assertEqual(r.date.isoformat(), "2026-11-17")
        i = r.items[0]
        self.assertEqual(
            (i.name, i.price, i.reference, i.quantity, i.amount),
            ("黄瓜", D("2.65"), D("4.21"), D(10), D("26.50")),
        )
        self.assertEqual(self.draft("样例幼儿园（师）").group, "教职工")

    def test_footer_signature_never_assigns_staff(self):
        self.assertEqual(self.draft("样例幼儿园", signature=True).group, "")
        self.assertEqual(self.draft("样例幼儿园（儿）", signature=True).group, "学生")

    def test_missing_columns_returns_reviewable_draft(self):
        r = parse_tokens([tok(20, 20, "数量"), tok(40, 40, "4")])
        self.assertFalse(r.items)
        self.assertTrue(r.warnings)

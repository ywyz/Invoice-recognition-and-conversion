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

    def test_foreground_sales_ticket_date_and_explicit_group_exclude_background_menu(self):
        labels = ("品名", "单位", "数量", "单价", "金额")
        values = ("红富士苹果", "斤", "4", "6", "24")
        foreground = [tok(200, 54, "润思达"), tok(240, 54, "单据编号：TEST-0001"), tok(240, 65, "销售单")]
        for i, (label, value) in enumerate(zip(labels, values)):
            foreground.extend((tok(80 + 80*i, 116, label), tok(80 + 80*i, 134, value)))
        background = [tok(235, 10, "配送日期：2026-11-30"), tok(235, 22, "每周食谱2026-11-30~2026-12-4"),
                      tok(245, 38, "教职工")]
        explicit = [tok(180, 88, "日期：2026-12-02"), tok(340, 82, "学生")]
        ticket = parse_tokens(background + foreground + explicit)
        self.assertEqual((ticket.date.isoformat(), ticket.group, ticket.number), ("2026-12-02", "学生", "TEST-0001"))
        self.assertEqual(ticket.supplier, "润思达")
        unsigned = parse_tokens(background + foreground)
        self.assertIsNone(unsigned.date)
        self.assertEqual(unsigned.group, "")
        conflicting = parse_tokens(foreground + explicit + [tok(320, 92, "教职工")])
        self.assertEqual(conflicting.group, "")
        for label in ("日期：", "单据时间：", ""):
            with self.subTest(label=label):
                stamped = parse_tokens(background + foreground + [tok(180, 88, label + "2026-12-02 08:30")])
                self.assertEqual(stamped.date.isoformat(), "2026-12-02")
        ambiguous = parse_tokens(foreground + explicit + [tok(280, 89, "日期：2026-12-03")])
        self.assertIsNone(ambiguous.date)

    def test_yiming_milk_preserves_volume_and_supplier_alias_on_the_same_ticket(self):
        labels = ("商品名", "单位", "数量", "结算单价", "结算金额")
        values = ("一鸣鲜牛奶200ml/瓶", "瓶", "181", "2.18", "394.58")
        tokens = [tok(200, 12, "日源食品有限公司送货单"), tok(100, 30, "样例幼儿园（儿）")]
        for i, (label, value) in enumerate(zip(labels, values)):
            tokens.extend((tok(100 + i * 100, 70, label), tok(100 + i * 100, 92, value)))
        receipt = parse_tokens(tokens)
        self.assertEqual(receipt.supplier, "日源食品有限公司")
        self.assertEqual((receipt.items[0].name, receipt.items[0].unit), (values[0], values[1]))

    def test_missing_columns_returns_reviewable_draft(self):
        r = parse_tokens([tok(20, 20, "数量"), tok(40, 40, "4")])
        self.assertFalse(r.items)
        self.assertTrue(r.warnings)

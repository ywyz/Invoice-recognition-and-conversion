import unittest
from datetime import date
from decimal import Decimal as D

from receipt import Token, labeled_date, parse_tokens


def tok(x, y, text):
    return Token(x, y, max(15, len(text) * 9), 12, text, 1)


def project_ticket(
    name_parts,
    *,
    header_x=390,
    name_x=262,
    unit="千克",
    customer="收货单位：样例幼儿园教工",
    date_text="配送时间：2026-12-29~2026-12-29",
    remark="市场价14.65元/斤",
    total="366.25",
):
    tokens = [
        tok(250, 20, "肉类-苏食样例销售单"),
        tok(100, 32, customer),
        tok(250, 44, date_text),
        tok(90, 56, "单据编号：TEST123456"),
    ]
    headers = ("项目名称", "单位", "数量", "单价", "金额")
    for i, label in enumerate(headers):
        tokens.append(tok(header_x + i * 80, 90, label))
    if isinstance(name_parts, str):
        name_parts = [(name_x, name_parts)]
    y = 112
    for x, text in name_parts:
        tokens.append(tok(x, y, text))
    if unit is not None:
        tokens.append(tok(header_x + 80, y, unit))
    tokens.extend(
        [
            tok(header_x + 160, y, "5"),
            tok(header_x + 240, y, "73.25"),
            tok(header_x + 320, y, "366.25"),
        ]
    )
    if remark:
        tokens.append(tok(300, 150, remark))
    if total:
        tokens.append(tok(300, 170, "整单合计：" + total))
    return tokens


class DeliveryTokenTests(unittest.TestCase):
    def test_project_name_left_shifted_layout_keeps_name_unit_and_reference(self):
        for header_x, name_x in ((390, 262), (488, 322)):
            with self.subTest(header_x=header_x, name_x=name_x):
                receipt = parse_tokens(
                    project_ticket("1234567890带皮五花肉F", header_x=header_x, name_x=name_x)
                )
                self.assertEqual((receipt.date, receipt.group, receipt.supplier, receipt.number),
                                 (date(2026, 12, 29), "教职工", "苏食肉品", "TEST123456"))
                self.assertEqual(len(receipt.items), 1)
                item = receipt.items[0]
                self.assertEqual(
                    (item.name, item.unit, item.quantity, item.price, item.amount,
                     item.reference, item.reference_unit),
                    ("带皮五花肉F", "千克", D(5), D("73.25"), D("366.25"),
                     D("14.65"), "斤"),
                )
                self.assertFalse(receipt.warnings)

    def test_project_name_suffixes_split_boxes_and_ambiguous_code_letter(self):
        cases = [
            ("1234567890带皮五花肉F", "带皮五花肉F", False),
            ("1234567890带皮五花肉Ｆ", "带皮五花肉Ｆ", False),
            ("1234567890带皮五花肉", "带皮五花肉", False),
            ("1234567890后腿肉（KG）", "后腿肉（KG）", False),
            ("123456789O带皮五花肉", "带皮五花肉", True),
        ]
        for raw_name, expected, ambiguous in cases:
            with self.subTest(raw_name=raw_name):
                receipt = parse_tokens(
                    project_ticket(raw_name, header_x=488, name_x=322)
                )
                self.assertEqual(receipt.items[0].name, expected)
                if ambiguous:
                    self.assertTrue(any("复核" in w and "货号" in w for w in receipt.warnings))
        split = parse_tokens(
            project_ticket([(190, "1234567890"), (300, "带皮五花肉F")],
                           header_x=488, name_x=322)
        )
        self.assertEqual(split.items[0].name, "带皮五花肉F")

    def test_names_at_center_and_right_edge_and_pack_sizes(self):
        for x in (390, 405):
            self.assertEqual(parse_tokens(project_ticket("五花肉F", name_x=x)).items[0].name, "五花肉F")
        self.assertEqual(parse_tokens(project_ticket("牛奶120g*10")).items[0].name, "牛奶120g*10")
        self.assertEqual(labeled_date("配送时间：\n2026-12-29~2026-12-29", foreground=True), date(2026,12,29))

    def test_units_and_missing_unit_are_not_defaulted_to_jin(self):
        for unit in ("斤", "千克", "KG", "袋", "盒"):
            with self.subTest(unit=unit):
                receipt = parse_tokens(project_ticket(
                    "1234567890带皮五花肉F", unit=unit, remark="", total=""
                ))
                self.assertEqual(receipt.items[0].unit, unit)
        missing = parse_tokens(project_ticket(
            "1234567890带皮五花肉F", unit=None, remark="", total=""
        ))
        item = missing.items[0]
        self.assertEqual((item.unit, item.reference_unit), ("", ""))
        self.assertTrue(any("单位" in w and "核对" in w for w in missing.warnings))

    def test_names_preserve_numeric_specs_volume_and_clean_stars(self):
        cases = [
            ("1234567890一鸣鲜牛奶200ml/瓶", "瓶", "一鸣鲜牛奶200ml/瓶"),
            ("1234567890鲜牛奶200ml/瓶", "瓶", "鲜牛奶200ml/瓶"),
            ("1234567890200ml鲜牛奶", "瓶", "200ml鲜牛奶"),
            ("12345678905号白菜", "斤", "5号白菜"),
            ("5号白菜", "斤", "5号白菜"),
            ("＊带皮五花肉F*", "斤", "带皮五花肉F"),
        ]
        for raw_name, unit, expected in cases:
            with self.subTest(raw_name=raw_name):
                receipt = parse_tokens(project_ticket(
                    raw_name, unit=unit, remark="", total=""
                ))
                self.assertEqual(receipt.items[0].name, expected)

    def test_stacked_units_are_read_by_position_and_not_guessed(self):
        tokens = project_ticket("面包", name_x=390, unit=None, remark="", total="")
        tokens.extend((Token(470, 132, 15, 60, "袋包斤", 1), tok(390, 132, "饼干"),
                       tok(550, 132, "2"), tok(630, 132, "4"), tok(710, 132, "8"),
                       tok(390, 152, "蛋糕"), tok(550, 152, "3"), tok(630, 152, "6"),
                       tok(710, 152, "18")))
        self.assertEqual([it.unit for it in parse_tokens(tokens).items], ["袋", "包", "斤"])

    def test_cell_recovery_requires_consistent_optical_readings(self):
        from unittest.mock import patch
        from receipt import _refine
        tokens = project_ticket("带皮五花肉F", unit=None)
        for responses, expected in ((["斤", "千克"], ""), (["斤", "斤"], "斤")):
            draft = parse_tokens(tokens)
            with patch("receipt._read_crop", side_effect=responses):
                self.assertEqual(_refine(None, tokens, draft).items[0].unit, expected)
        tokens = [t for t in project_ticket("带皮五花肉F") if t.text != "5"]
        for observed, count in (("4", 0), ("5", 1)):
            with patch("receipt._read_crop", return_value=observed):
                self.assertEqual(len(_refine(None, tokens, parse_tokens(tokens)).items), count)

    def test_delivery_range_dates_and_rejections(self):
        self.assertEqual(
            labeled_date("配送时间：2026-12-29~2026-12-29", foreground=True),
            date(2026, 12, 29),
        )
        self.assertEqual(
            labeled_date("配送时间：2026-12-29~2026-12-29\n单据日期：2026-12-01",
                         foreground=True),
            date(2026, 12, 29),
        )
        self.assertEqual(
            labeled_date("单据日期：2026-12-01", foreground=True), date(2026, 12, 1)
        )
        for text in (
            "配送时间：2026-12-29~2026-12-30",
            "配送时间：2026-12-29~",
            "配送时间：2026-12-29~2026-12",
            "配送时间：2026-12-29\n配送时间：2026-12-30",
            "每周食谱2026-12-29~2026-12-30",
            "日期：2026-12-02\n日期：2026-12-03",
        ):
            with self.subTest(text=text):
                self.assertIsNone(labeled_date(text, foreground=True))
        receipt = parse_tokens(project_ticket(
            "1234567890带皮五花肉F",
            date_text="每周食谱2026-12-29~2026-12-30",
        ))
        self.assertIsNone(receipt.date)

    def test_staff_group_excludes_footer_signature_and_background_ticket(self):
        for header_x, name_x in ((390, 262), (488, 322)):
            with self.subTest(header_x=header_x):
                receipt = parse_tokens(project_ticket(
                    "1234567890带皮五花肉F", header_x=header_x, name_x=name_x,
                    customer="收货单位：样例幼儿园教工",
                ))
                self.assertEqual(receipt.group, "教职工")
        signed = parse_tokens(project_ticket(
            "1234567890带皮五花肉F", customer="收货单位：样例幼儿园",
            unit="千克",
        ) + [tok(120, 118, "教师：")])
        self.assertEqual(signed.group, "")
        self.assertEqual(signed.items[0].name, "带皮五花肉F")
        background = [
            tok(250, 0, "配送日期：2026-11-30"),
            tok(250, 4, "每周食谱2026-11-30~2026-12-4"),
            tok(250, 10, "幼儿园教工"),
        ]
        receipt = parse_tokens(background + project_ticket(
            "1234567890带皮五花肉F", customer="收货单位：样例幼儿园",
        ))
        self.assertEqual(receipt.group, "")
        self.assertEqual(receipt.date, date(2026, 12, 29))

    def test_missing_header_keeps_credible_header_without_rows(self):
        receipt = parse_tokens([
            tok(200, 20, "润思达配送单"),
            tok(100, 35, "收货单位：样例幼儿园（教工）"),
            tok(250, 50, "配送时间：2026-12-29~2026-12-29"),
            tok(100, 130, "教师："),
            tok(20, 90, "数量"),
            tok(40, 110, "4"),
        ])
        self.assertEqual((receipt.date, receipt.supplier, receipt.group),
                         (date(2026, 12, 29), "润思达", "教职工"))
        self.assertFalse(receipt.items)
        self.assertTrue(receipt.warnings)


if __name__ == "__main__":
    unittest.main()

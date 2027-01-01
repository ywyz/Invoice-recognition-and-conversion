import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from deepseek_compare import apply_differences, differences, match_items
from deepseek_receipt import _parse as parse_ai, recognize_deepseek
from ledger import DEFAULT_RULES, evaluate
from receipt import Receipt, ReceiptItem, Token, discount_notice, discount_text, normalize_discount, parse_tokens
from review import Draft


def tok(x, y, text):
    return Token(x, y, max(15, len(text) * 9), 12, text, 1)


def table_tokens(rows, labels, *, notes=(), total=None):
    tokens = [
        tok(65, 11, "润思达配送单"),
        tok(100, 30, "收货单位：样例幼儿园（儿）"),
        tok(400, 32, "配送时间：2026-11-17"),
        tok(28, 42, "订单号：TEST12345"),
    ]
    for i, label in enumerate(labels):
        tokens.append(tok(80 + i * 80, 70, label))
    for r, values in enumerate(rows):
        y = 92 + r * 22
        for i, value in enumerate(values):
            tokens.append(tok(80 + i * 80, y, value))
    y = 92 + len(rows) * 22 + 10
    for note in notes:
        tokens.append(tok(100, y, note))
        y += 20
    if total is not None:
        tokens.append(tok(50, y + 10, "整单合计：" + total))
    return tokens


def draft_fixture():
    original = Receipt(date(2026, 11, 17), "甲供应商", "学生", "原单号", source="example.jpg")
    original.items = [
        ReceiptItem("猪肉", "斤", D(3), D("1.86"), D("5.58"), line_no=1,
                    discount=D("0.63"), discount_source="备注"),
        ReceiptItem("牛肉", "斤", D(3), D("2.50"), D("7.50"), line_no=2,
                    discount=D("0.78"), discount_source="折扣率列"),
    ]
    return [Draft(original, item, rule="猪产品" if i == 0 else "牛肉", confirmed=True, result=object())
            for i, item in enumerate(original.items)]


class DiscountNormalizationTests(unittest.TestCase):
    def test_item_tail_fields_are_optional_and_backward_compatible(self):
        legacy = ReceiptItem("猪肉", "斤", D(1), D(10), D(10), D(14), "散装", 1, "斤")
        self.assertEqual((legacy.discount, legacy.discount_source), (None, ""))
        item = ReceiptItem("猪肉", "斤", discount=D("0.72"), discount_source="备注")
        self.assertEqual((item.discount, item.discount_source), (D("0.72"), "备注"))

    def test_normalize_percent_ratio_fold_and_lower_semantics(self):
        cases = [
            ("72%", D("0.72")), ("0.72", D("0.72")), ("７２％", D("0.72")),
            ("7.2折", D("0.72")), ("折扣率72%", D("0.72")), ("下浮28%", D("0.72")),
            ("下浮率 22%", D("0.78")), ("下浮28", D("0.72")),
        ]
        for raw, expected in cases[:7]:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_discount(raw), expected)
        self.assertEqual(normalize_discount("下浮28", allow_bare=True), D("0.72"))
        self.assertEqual(normalize_discount("72", allow_bare=True), D("0.72"))
        self.assertEqual(normalize_discount("下浮22%", kind="lower"), D("0.78"))
        for raw in ("72", "约72%", "120%", "-5%", "七折", "", None, True):
            with self.subTest(invalid=raw):
                self.assertIsNone(normalize_discount(raw))
        self.assertIsNone(normalize_discount("下浮22%", kind="discount"))

    def test_discount_text_and_notice_only_when_actual_settings_differ(self):
        self.assertEqual(discount_text(D("0.72")), "72%")
        self.assertEqual(discount_text(D("0.725")), "72.5%")
        self.assertEqual(discount_text(D("0.63")), "63%")
        ticket_72 = ReceiptItem(discount=D("0.72"))
        self.assertEqual(discount_notice(ticket_72, "0.79"), "票面 72%，系统 79%，请复核")
        self.assertEqual(discount_notice(ticket_72, D("0.79")), "票面 72%，系统 79%，请复核")
        self.assertEqual(discount_notice(ticket_72, "0.72"), "")
        self.assertEqual(discount_notice(ReceiptItem(discount=D("0.78")), "0.78"), "")
        self.assertEqual(discount_notice(ReceiptItem(discount=D("0.63")), "0.63"), "")
        self.assertEqual(discount_notice(ReceiptItem(discount=D("0.78")), "0.80"), "票面 78%，系统 80%，请复核")
        self.assertEqual(discount_notice(ReceiptItem(), "0.79"), "")
        self.assertEqual(discount_notice(ticket_72, ""), "")
        self.assertEqual(discount_notice(ticket_72, "不清楚"), "")

    def test_system_setting_drives_evaluation_even_with_ticket_discount(self):
        item = ReceiptItem("猪肉", "斤", D(10), D("7.90"), D("79.00"), reference=D(10),
                           discount=D("0.72"), discount_source="备注")
        usual = evaluate(item, "甲供应商", "猪产品", DEFAULT_RULES, market_price=D(10))
        self.assertEqual((usual.ratio, usual.limit, usual.status), (D("0.79"), D("7.90"), "√"))
        custom = {**DEFAULT_RULES, "猪产品自定义": {"mode": "ratio", "value": "0.80"}}
        changed = evaluate(replace(item, price=D("8.00"), amount=D("80.00")),
                           "甲供应商", "猪产品自定义", custom, market_price=D(10))
        self.assertEqual((changed.ratio, changed.limit, changed.status), (D("0.80"), D("8.00"), "√"))
        self.assertEqual(discount_notice(item, custom["猪产品自定义"]["value"]), "票面 72%，系统 80%，请复核")


class LocalDiscountTests(unittest.TestCase):
    def test_discount_column_is_read_by_position_for_each_row(self):
        labels = ["商品名", "单位", "数量", "市场/官网价格", "折扣率", "结算单价", "结算金额"]
        tokens = table_tokens(
            [
                ["黄瓜", "斤", "10", "4.21", "0.63", "2.65", "26.50"],
                ["牛肉", "斤", "3", "8.00", "78%", "6.24", "18.72"],
            ],
            labels,
            total="45.22",
        )
        receipt = parse_tokens(tokens)
        first, second = receipt.items
        self.assertEqual(
            (first.name, first.reference, first.discount, first.discount_source, first.price, first.amount),
            ("黄瓜", D("4.21"), D("0.63"), "折扣率列", D("2.65"), D("26.50")),
        )
        self.assertEqual(
            (second.name, second.reference, second.discount, second.discount_source, second.price, second.amount),
            ("牛肉", D("8.00"), D("0.78"), "折扣率列", D("6.24"), D("18.72")),
        )

    def test_lower_rate_column_is_normalized_not_used_as_discount_directly(self):
        labels = ["商品名", "单位", "数量", "下浮率", "结算单价", "结算金额"]
        tokens = table_tokens([["黄瓜", "斤", "10", "28%", "2.65", "26.50"]], labels)
        item = parse_tokens(tokens).items[0]
        self.assertEqual((item.discount, item.discount_source, item.price), (D("0.72"), "折扣率列", D("2.65")))

    def test_pork_remark_targets_actual_cut_or_remains_uncertain(self):
        for raw, expected in (("猪肉72%", D(".72")), ("猪肉72", None), ("牛肉72%", None),
                              ("牛肉折扣率72%", None)):
            tokens = table_tokens([["带皮五花肉F", "斤", "3", "10", "30"]],
                                  ["商品名", "单位", "数量", "结算单价", "结算金额"],
                                  notes=["发改委14.65元/斤" + raw])
            item = parse_tokens(tokens).items[0]
            self.assertEqual(item.discount, expected, raw)
            if raw == "猪肉72":
                self.assertEqual(item.discount_source, "比例待辨认")

    def test_product_remark_requires_explicit_target_and_percent_or_label(self):
        labels = ["商品名", "单位", "数量", "单价", "金额"]
        tokens = table_tokens(
            [
                ["猪肉", "斤", "23", "1.86", "42.78"],
                ["牛肉", "斤", "2", "3.00", "6.00"],
            ],
            labels,
            notes=["猪肉72% 牛肉下浮22%"],
        )
        receipt = parse_tokens(tokens)
        self.assertEqual(
            [(i.discount, i.discount_source) for i in receipt.items],
            [(D("0.72"), "备注"), (D("0.78"), "备注")],
        )
        self.assertFalse(receipt.warnings)

    def test_stated_multiplier_requires_matching_reference_and_named_average(self):
        for label, expected in (("草鸡蛋平均价", D(".84")), ("鸡肉平均价", None), ("草鸡蛋规格", None)):
            receipt = parse_tokens(table_tokens(
                [["草鸡蛋", "斤", "8", "6.77", "54.16"]], ["商品名", "单位", "数量", "单价", "金额"],
                notes=[label, "8.07*0.84"]))
            self.assertEqual(receipt.items[0].discount, expected, label)

    def test_remark_example_preserves_reference_price_and_unit(self):
        labels = ["商品名", "单位", "数量", "单价", "金额"]
        tokens = table_tokens(
            [["猪肉", "斤", "23", "1.86", "42.78"]],
            labels,
            notes=["发改委14.88元/斤猪肉72%"],
        )
        item = parse_tokens(tokens).items[0]
        self.assertEqual(
            (item.reference, item.reference_unit, item.price, item.amount, item.discount, item.discount_source),
            (D("14.88"), "斤", D("1.86"), D("42.78"), D("0.72"), "备注"),
        )

    def test_vague_or_cross_line_or_other_category_numbers_are_not_guessed(self):
        labels = ["商品名", "单位", "数量", "单价", "金额"]
        vague = parse_tokens(table_tokens(
            [["猪肉", "斤", "23", "1.86", "42.78"]], labels,
            notes=["发改委14.88元/斤猪肉72"],
        ))
        self.assertEqual((vague.items[0].discount, vague.items[0].discount_source), (None, "比例待辨认"))
        self.assertEqual(vague.items[0].reference, D("14.88"))
        self.assertTrue(any("对照原图" in w for w in vague.warnings))
        self.assertFalse(any("72%" in w for w in vague.warnings))

        cross_line = parse_tokens(table_tokens(
            [["猪肉", "斤", "23", "1.86", "42.78"]], labels,
            notes=["猪肉", "72%"],
        ))
        self.assertIsNone(cross_line.items[0].discount)
        self.assertEqual(cross_line.items[0].discount_source, "")

        other_item = parse_tokens(table_tokens(
            [["猪肉", "斤", "23", "1.86", "42.78"]], labels,
            notes=["牛肉72%", "牛肉折扣率78%"],
        ))
        self.assertIsNone(other_item.items[0].discount)
        generic_note = parse_tokens(table_tokens(
            [["猪肉", "斤", "23", "1.86", "42.78"]], labels, notes=["备注：折扣率72%"],
        ))
        self.assertEqual(generic_note.items[0].discount, D("0.72"))

        conflict = parse_tokens(table_tokens(
            [["猪肉", "斤", "23", "1.86", "42.78"]], labels,
            notes=["猪肉72% 猪肉78%"],
        ))
        self.assertIsNone(conflict.items[0].discount)
        self.assertTrue(any("冲突" in w and "对照原图" in w for w in conflict.warnings))


class DeepSeekDiscountParsingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "synthetic-ticket.jpg"
        Image.new("RGB", (60, 40), "white").save(self.path)
        self.post = self.enterContext(patch("deepseek_receipt.requests.post"))
        self.post.return_value.status_code = 200

    def call(self, data):
        self.post.return_value.json.return_value = {
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(data, ensure_ascii=False)}}]
        }
        return recognize_deepseek(self.path, "unit-test-key")

    def test_prompt_preserves_columns_discount_evidence_and_amount_conflict(self):
        self.call({"supplier": "样例公司", "date": "2026-01-02", "group": "学生", "number": "A1",
                   "items": [{"name": "猪肉", "unit": "斤", "quantity": "1", "price": "1", "amount": "1"}]})
        prompt = self.post.call_args.kwargs["json"]["messages"][0]["content"]
        for text in (
            "按各列位置分别抄录", "折扣率", "下浮", "元/斤猪肉", "百分号",
            "孤立的整数", "对照原图", "discount_type", "不修改单价", '"discount":null',
        ):
            with self.subTest(text=text):
                self.assertIn(text, prompt)

    def test_old_and_new_ai_formats_keep_reference_and_amounts(self):
        old = self.call({
            "supplier": "样例公司", "date": "2026-01-02", "group": "学生", "number": "A1",
            "total": "120.52",
            "items": [
                {"line_no": 1, "name": "土豆", "unit": "斤", "quantity": "23", "price": "1.86",
                 "amount": "42.78", "reference": "2.96", "reference_unit": "斤"},
                {"line_no": 2, "name": "西红柿", "unit": "斤", "quantity": "23", "price": "3.38",
                 "amount": "77.74", "reference": "5.38", "reference_unit": "斤"},
            ],
        })
        self.assertFalse(old.warnings)
        self.assertEqual(
            [(i.price, i.amount, i.reference, i.reference_unit, i.discount, i.discount_source)
             for i in old.items],
            [(D("1.86"), D("42.78"), D("2.96"), "斤", None, ""),
             (D("3.38"), D("77.74"), D("5.38"), "斤", None, "")],
        )
        for discount, discount_type, expected in (
            ("72%", "折扣率", D("0.72")), ("0.72", None, D("0.72")),
            ("22%", "下浮率", D("0.78")), ("72", "折扣率", D("0.72")),
            ("下浮22%", None, D("0.78")),
        ):
            with self.subTest(discount=discount, discount_type=discount_type):
                data = {"supplier": "样例公司", "date": "2026-01-02", "group": "学生", "number": "A1",
                        "items": [{"line_no": 1, "name": "猪肉", "unit": "斤", "quantity": "23",
                                   "price": "1.86", "amount": "42.78", "reference": "2.96",
                                   "reference_unit": "斤", "discount": discount,
                                   "discount_type": discount_type}]}
                receipt = self.call(data)
                item = receipt.items[0]
                self.assertEqual((item.discount, item.discount_source), (expected, "AI"))
                self.assertEqual((item.reference, item.reference_unit, item.price), (D("2.96"), "斤", D("1.86")))
                self.assertFalse(any("折扣" in w for w in receipt.warnings))

    def test_ambiguous_or_unreadable_ai_discount_is_null_with_original_photo_reminder(self):
        for row in (
            {"discount": "72"},
            {"discount": "约72%"},
            {"discount": "72", "discount_type": "大概折扣"},
        ):
            with self.subTest(row=row):
                data = {"supplier": "样例公司", "date": "2026-01-02", "group": "学生", "number": "A1",
                        "items": [{"line_no": 1, "name": "猪肉", "unit": "斤", "quantity": "23",
                                   "price": "1.86", "amount": "42.78", "reference": "2.96",
                                   "reference_unit": "斤", **row}]}
                receipt = self.call(data)
                self.assertEqual((receipt.items[0].discount, receipt.items[0].discount_source), (None, ""))
                self.assertTrue(any("对照原图" in w for w in receipt.warnings))
                self.assertFalse(any("72%" in w for w in receipt.warnings))

    def test_ai_miscopied_reference_as_price_keeps_ticket_values_pending(self):
        content = json.dumps({
            "supplier": "样例公司", "date": "2026-01-02", "group": "学生", "number": "A1",
            "total": "42.78",
            "items": [{"line_no": 1, "name": "土豆", "unit": "斤", "quantity": "23", "price": "2.96",
                       "amount": "42.78", "reference": "2.96", "reference_unit": "斤",
                       "discount": "72%", "discount_type": "折扣率"}],
        }, ensure_ascii=False)
        receipt = parse_ai(content, self.path)
        item = receipt.items[0]
        self.assertEqual((item.price, item.amount, item.reference, item.discount),
                         (D("2.96"), D("42.78"), D("2.96"), D("0.72")))
        self.assertTrue(any("数量乘单价" in w for w in receipt.warnings))


class DeepSeekCompareDiscountTests(unittest.TestCase):
    def test_accepting_discount_links_ai_source_and_keeps_shared_header(self):
        drafts = draft_fixture()
        ai = replace(drafts[0].receipt, items=[
            replace(drafts[0].item, discount=D("0.72"), discount_source="AI"),
            replace(drafts[1].item),
        ])
        matched = match_items(drafts, ai)
        rows = differences(drafts, ai, matched)
        self.assertEqual([(r.field, r.current, r.proposed) for r in rows], [("discount", "0.63", "0.72")])
        self.assertIsNone(apply_differences(drafts, ai, [], matched))
        self.assertEqual((drafts[0].item.discount, drafts[0].item.discount_source), (D("0.63"), "备注"))

        after = apply_differences(drafts, ai, rows, matched)
        self.assertEqual((after[0].item.discount, after[0].item.discount_source), (D("0.72"), "AI"))
        self.assertEqual((after[1].item.discount, after[1].item.discount_source), (D("0.78"), "折扣率列"))
        self.assertIs(after[0].receipt, after[1].receipt)
        self.assertEqual((after[0].receipt.date, after[0].receipt.number), (date(2026, 11, 17), "原单号"))
        self.assertFalse(after[0].confirmed)
        self.assertIsNone(after[0].result)
        self.assertEqual((drafts[0].item.discount, drafts[0].item.discount_source), (D("0.63"), "备注"))

    def test_manual_adoption_links_missing_ai_source_and_updates_header_once(self):
        drafts = draft_fixture()
        new_date = date(2026, 11, 18)
        ai = replace(drafts[0].receipt, date=new_date, items=[
            replace(drafts[0].item, discount=D("0.72"), discount_source=""),
            replace(drafts[1].item),
        ])
        matched = match_items(drafts, ai)
        rows = differences(drafts, ai, matched)
        self.assertEqual({r.field for r in rows}, {"date", "discount"})
        after = apply_differences(drafts, ai, rows, matched)
        self.assertTrue(all(d.receipt is after[0].receipt for d in after))
        self.assertEqual(after[0].receipt.date, new_date)
        self.assertEqual((after[0].item.discount, after[0].item.discount_source), (D("0.72"), "AI"))
        self.assertTrue(all(not d.confirmed and d.result is None for d in after))

    def test_keeping_local_evidence_and_adding_ai_row_preserve_discount_sources(self):
        drafts = draft_fixture()
        ai = replace(drafts[0].receipt, items=[
            replace(drafts[0].item, price=D("2.00"), discount=None, discount_source=""),
            replace(drafts[1].item),
            ReceiptItem("鸡蛋", "斤", D(2), D("5.00"), D("10.00"), line_no=3,
                        discount=D("0.84"), discount_source=""),
        ])
        matched = match_items(drafts, ai)
        rows = differences(drafts, ai, matched)
        self.assertNotIn("discount", {r.field for r in rows if r.local_index == 0})
        price_change = [r for r in rows if r.field == "price"]
        after = apply_differences(drafts, ai, price_change, matched)
        self.assertEqual((after[0].item.price, after[0].item.discount, after[0].item.discount_source),
                         (D("2.00"), D("0.63"), "备注"))
        addition = [r for r in rows if r.kind == "new"]
        with_new = apply_differences(drafts, ai, addition, matched)
        new_item = with_new[-1].item
        self.assertEqual((new_item.name, new_item.discount, new_item.discount_source), ("鸡蛋", D("0.84"), "AI"))
        self.assertTrue(all(d.receipt is with_new[0].receipt for d in with_new))

    def test_manual_adoption_of_correct_ai_items_keeps_mismatch_pending(self):
        local_receipt = Receipt(date(2026, 1, 2), "样例公司", "学生", "A1", source="example.jpg")
        local_receipt.items = [ReceiptItem("土豆", "斤", D(23), D("1.86"), D("42.78"),
                                           reference=D("2.96"), reference_unit="斤", line_no=1)]
        drafts = [Draft(local_receipt, local_receipt.items[0])]
        content = json.dumps({
            "supplier": "样例公司", "date": "2026-01-02", "group": "学生", "number": "A1",
            "total": "42.78",
            "items": [{"line_no": 1, "name": "土豆", "unit": "斤", "quantity": "23", "price": "1.86",
                       "amount": "42.78", "reference": "2.96", "reference_unit": "斤",
                       "discount": "72%", "discount_type": "折扣率"}],
        }, ensure_ascii=False)
        ai = parse_ai(content, Path("example.jpg"))
        matched = match_items(drafts, ai)
        rows = differences(drafts, ai, matched)
        self.assertEqual([r.field for r in rows], ["discount"])
        adopted = apply_differences(drafts, ai, rows, matched)
        self.assertEqual((adopted[0].item.price, adopted[0].item.amount, adopted[0].item.discount,
                          adopted[0].item.discount_source), (D("1.86"), D("42.78"), D("0.72"), "AI"))

        bad = parse_ai(content.replace('"price": "1.86"', '"price": "2.96"'), Path("example.jpg"))
        bad_rows = differences(drafts, bad, match_items(drafts, bad))
        self.assertTrue(any(r.field == "price" and r.proposed == "2.96" for r in bad_rows))
        bad_adopted = apply_differences(drafts, bad, [r for r in bad_rows if r.field == "price"],
                                        match_items(drafts, bad))
        item = bad_adopted[0].item
        self.assertEqual((item.price, item.amount), (D("2.96"), D("42.78")))
        self.assertNotEqual((item.quantity * item.price).quantize(D(".01")), item.amount)
        self.assertFalse(bad_adopted[0].confirmed)


if __name__ == "__main__":
    unittest.main()

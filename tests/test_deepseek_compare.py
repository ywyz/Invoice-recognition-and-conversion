import tkinter as tk
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal
from tkinter import ttk

from deepseek_compare import apply_differences, differences, match_items, review_suggestion
from ledger import RetailQuote
from receipt import Receipt, ReceiptItem
from review import Draft


def fixture(names=("胡萝卜", "带皮蒜头")):
    original = Receipt(date(2026, 11, 17), "甲供应商", "学生", "原单号", source="example.jpg")
    original.items = [ReceiptItem(name, "斤", Decimal(3), Decimal("2.50"), Decimal("7.50"), line_no=i)
                      for i, name in enumerate(names, 1)]
    return [Draft(original, item, rule="蔬菜", result=object(), note="手工依据｜公示另见采购记录",
                  official_name="旧品种", confirmed=True, official_url="https://fgw.nantong.gov.cn/old")
            for item in original.items]


def suggestion(drafts, items, **header):
    return replace(drafts[0].receipt, items=items, **header)


class CompareTests(unittest.TestCase):
    def test_new_delivery_date_invalidates_manual_retail_quote(self):
        quote = RetailQuote(Decimal("12.80"), "元/斤")
        drafts = [replace(d, rule="福汇水果", retail_quote=quote, official_name="", official_url="")
                  for d in fixture(("冬枣", "香蕉"))]
        ai = suggestion(drafts, [d.item for d in drafts], date=date(2026, 11, 18))
        matched = match_items(drafts, ai)
        after = apply_differences(drafts, ai, differences(drafts, ai, matched), matched)
        self.assertTrue(all(d.retail_quote is None and not d.confirmed for d in after))
        self.assertTrue(all(d.retail_quote is quote for d in drafts))

    def test_field_acceptance_preserves_confirmed_rows_and_typed_edits(self):
        drafts = fixture()
        # Editor keeps edited item on Draft; Receipt.items may still hold the OCR snapshot.
        drafts[0].item = replace(drafts[0].item, quantity=Decimal(8))
        ai = suggestion(drafts, [replace(drafts[0].item, price=Decimal(4), amount=None),
                                 replace(drafts[1].item)], number="另一个单号")
        matched = match_items(drafts, ai)
        changed = differences(drafts, ai, matched)
        self.assertEqual({r.field for r in changed}, {"number", "price"})
        chosen = [r for r in changed if r.field == "price"]
        result = apply_differences(drafts, ai, chosen, matched)
        self.assertEqual(result[0].item.price, Decimal(4))
        self.assertEqual(result[0].item.quantity, Decimal(8))
        self.assertEqual(result[0].item.amount, Decimal("7.50"))
        self.assertEqual(result[0].receipt.number, "原单号")
        self.assertIs(result[0].receipt, result[1].receipt)
        self.assertEqual(result[0].receipt.items, [d.item for d in result])
        self.assertFalse(result[0].confirmed)
        self.assertIsNone(result[0].result)
        self.assertEqual(result[0].rule, "蔬菜")
        self.assertEqual(result[0].note, drafts[0].note)
        self.assertTrue(result[1].confirmed)
        self.assertIs(result[1].result, drafts[1].result)
        self.assertEqual(drafts[0].item.price, Decimal("2.50"))
        self.assertTrue(drafts[0].confirmed)
        self.assertIsNone(apply_differences(drafts, ai, [], matched))

    def test_header_date_invalidates_whole_ticket_without_mutating_original(self):
        drafts = fixture()
        new_date = date(2026, 11, 18)
        ai = suggestion(drafts, drafts[0].receipt.items, date=new_date)
        matched = match_items(drafts, ai)
        actions = differences(drafts, ai, matched)
        self.assertEqual([row.field for row in actions], ["date"])
        after = apply_differences(drafts, ai, actions, matched)
        self.assertTrue(all(d.receipt.date == new_date and not d.confirmed and d.result is None for d in after))
        self.assertTrue(all(d.official_name == "" and d.official_url == "" and d.note == drafts[0].note
                            for d in after))
        self.assertEqual(drafts[0].receipt.date, date(2026, 11, 17))

    def test_duplicate_names_and_unrelated_rows_never_auto_overlay(self):
        drafts = fixture(("鸡蛋", "鸡蛋", "牛肉", "白萝卜"))
        ai = suggestion(drafts, [replace(d.item) for d in drafts])
        ai.items[3].name = "土豆"
        matched = match_items(drafts, ai)
        self.assertEqual(matched, {2: 2})
        actions = differences(drafts, ai, matched)
        result = apply_differences(drafts, ai, [row for row in actions if row.ai_index == 3], matched)
        self.assertEqual([d.item.name for d in result], ["鸡蛋", "鸡蛋", "牛肉", "白萝卜", "土豆"])
        self.assertEqual([d.item.line_no for d in result], [1, 2, 3, 4, 7])
        self.assertTrue(all(d.confirmed for d in result[:4]))
        self.assertFalse(result[4].confirmed)
        manual = matched.copy()
        manual[3] = 3
        choice = next(r for r in differences(drafts, ai, manual) if r.field == "name")
        edited = apply_differences(drafts, ai, [choice], manual)
        self.assertEqual((edited[3].item.name, edited[3].item.line_no, edited[3].rule), ("土豆", 4, ""))

    def test_reordered_unique_rows_match_by_name_and_ignore_missing_ai_values(self):
        drafts = fixture()
        ai = suggestion(drafts, [replace(drafts[1].item, line_no=1, price=None),
                                 replace(drafts[0].item, line_no=2, reference=Decimal(0))])
        matched = match_items(drafts, ai)
        self.assertEqual(matched, {0: 1, 1: 0})
        changed = differences(drafts, ai, matched)
        self.assertEqual([(r.local_index, r.field, r.proposed) for r in changed], [(0, "reference", "0")])

    def test_empty_ocr_placeholder_and_single_small_typo(self):
        drafts = fixture()
        ai = suggestion(drafts, [replace(drafts[0].item, name="胡罗卜"), replace(drafts[1].item)])
        self.assertEqual(match_items(drafts, ai), {1: 1, 0: 0})
        blank = Draft(Receipt(source="example.jpg"), ReceiptItem(line_no=1))
        self.assertEqual(match_items([blank], ai), {0: 0})

    def test_equivalent_food_suffix_pairs_with_line_unit_and_number_evidence(self):
        drafts = fixture(("带皮五花肉", "鸡蛋"))
        ai = suggestion(drafts, [replace(drafts[0].item, name="带皮五花肉F", reference=Decimal("3.00")),
                                 replace(drafts[1].item)])
        matched = match_items(drafts, ai)
        self.assertEqual(matched, {0: 0, 1: 1})
        actions = differences(drafts, ai, matched)
        self.assertFalse(any(row.kind == "new" for row in actions))
        reference = next(row for row in actions if row.field == "reference")
        after = apply_differences(drafts, ai, [reference], matched)
        self.assertEqual([d.item.name for d in after], ["带皮五花肉", "鸡蛋"])
        self.assertEqual([d.item.line_no for d in after], [1, 2])
        self.assertEqual(after[0].item.reference, Decimal("3.00"))
        self.assertIs(after[0].receipt, after[1].receipt)
        self.assertEqual(drafts[0].item.name, "带皮五花肉")
        adopted = apply_differences(drafts, ai, actions, matched)
        self.assertEqual(len(adopted), 2)

    def test_name_unit_hint_never_overrides_ticket_unit_and_fullwidth_f_pairs(self):
        drafts = fixture(("带皮五花肉",))
        fullwidth = suggestion(drafts, [replace(drafts[0].item, name="带皮五花肉Ｆ")])
        self.assertEqual(match_items(drafts, fullwidth), {0: 0})
        hinted = fixture(("带皮五花肉（KG）",))
        same_unit = suggestion(hinted, [replace(hinted[0].item, name="带皮五花肉")])
        self.assertEqual(match_items(hinted, same_unit), {0: 0})
        unit_conflict = suggestion(hinted, [replace(hinted[0].item, name="带皮五花肉", unit="公斤")])
        self.assertEqual(match_items(hinted, unit_conflict), {})

    def test_peeled_protected_models_and_packaging_do_not_auto_pair(self):
        for left, right in (
            ("带皮五花肉", "去皮五花肉"),
            ("鲜猪前腿肉", "鲜猪后腿肉"),
            ("牛奶120g", "牛奶130g"),
            ("ABF", "AB"),
            ("带皮五花肉ABF", "带皮五花肉"),
            ("带皮五花肉120g*10", "带皮五花肉"),
            ("鲜牛奶1L", "鲜牛奶1"),
            ("冷冻五花肉", "鲜五花肉"),
            ("双汇五花肉", "五花肉"),
        ):
            with self.subTest(left=left, right=right):
                drafts = fixture((left,))
                ai = suggestion(drafts, [replace(drafts[0].item, name=right)])
                self.assertEqual(match_items(drafts, ai), {})

    def test_duplicate_equivalent_names_and_order_conflicts_stay_manual(self):
        drafts = fixture(("带皮五花肉F", "带皮五花肉F"))
        ai = suggestion(drafts, [replace(d.item, name="带皮五花肉") for d in drafts])
        self.assertEqual(match_items(drafts, ai), {})
        ordered = fixture(("带皮五花肉", "鸡蛋"))
        swapped = suggestion(ordered, [replace(ordered[1].item, name="鸡蛋F"),
                                       replace(ordered[0].item, name="带皮五花肉F")])
        self.assertEqual(match_items(ordered, swapped), {})
        anchored = suggestion(ordered, [replace(ordered[1].item, name="鸡蛋"),
                                        replace(ordered[0].item, name="带皮五花肉F")])
        self.assertEqual(match_items(ordered, anchored), {1: 0})

    def test_equivalent_names_require_unit_and_numeric_corroboration(self):
        drafts = fixture(("带皮五花肉",))
        for change in (
            {"unit": "公斤"},
            {"unit": ""},
            {"quantity": Decimal(4)},
            {"quantity": None},
            {"amount": Decimal(8)},
            {"amount": None},
            {"line_no": 2},
        ):
            with self.subTest(change=change):
                ai = suggestion(drafts, [replace(drafts[0].item, name="带皮五花肉F", **change)])
                self.assertEqual(match_items(drafts, ai), {})
        price_only = suggestion(drafts, [replace(drafts[0].item, name="带皮五花肉F", price=Decimal(9))])
        self.assertEqual(match_items(drafts, price_only), {0: 0})

    def test_actual_tk_modal_skip_and_adopt(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.addCleanup(root.destroy)
        root.withdraw()
        drafts = fixture()
        ai = suggestion(drafts, [replace(drafts[0].item, price=Decimal(9)), drafts[1].item])

        def click(*labels):
            def children(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from children(child)
            buttons = {b.cget("text"): b for b in children(root) if isinstance(b, ttk.Button)}
            for label in labels:
                buttons[label].invoke()

        root.after(60, click, "跳过本张")
        self.assertIsNone(review_suggestion(root, drafts, ai))
        root.after(60, click, "全选建议", "采用勾选建议")
        after = review_suggestion(root, drafts, ai)
        self.assertEqual(after[0].item.price, Decimal(9))
        self.assertEqual(drafts[0].item.price, Decimal("2.50"))

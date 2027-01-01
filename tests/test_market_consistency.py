"""T5: review window, editable list and Excel export stay consistent."""

import tempfile
import time
import tkinter as tk
import unittest
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

from openpyxl import load_workbook

from app import App
from ledger import FACE_VALUE_RULE, MarketQuote, RetailQuote
from prices import Bulletin, PriceRow
from receipt import Receipt, ReceiptItem
from review import Draft, Editor
from test_review import descendants

DAY = date(2026, 12, 3)
PUBLISHED = date(2026, 12, 2)
URL = "https://fgw.nantong.gov.cn/ntsfgw/zfspjg/content/market-consistency.html"
URL2 = "https://fgw.nantong.gov.cn/ntsfgw/zfspjg/content/market-consistency-2.html"
FIVE = PriceRow("鲜猪肉", "五花肉", "元/500克", D("14.88"))


def bulletin(*rows, url=URL, published=PUBLISHED, unpriced=()):
    return Bulletin(published, url, tuple(rows), tuple(unpriced))


class MarketConsistencyTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / "settings.json").write_text('{"auto_update": false}', encoding="utf8")
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk desktop unavailable: {exc}")
        self.root.withdraw()
        self.addCleanup(self.close)
        original_init = tk.Toplevel.__init__

        def hidden(window, *args, **kwargs):
            original_init(window, *args, **kwargs)
            window.withdraw()

        self.enterContext(patch.object(tk.Toplevel, "__init__", hidden))
        self.error = self.enterContext(patch("tkinter.messagebox.showerror"))
        self.info = self.enterContext(patch("tkinter.messagebox.showinfo"))
        self.app = App(self.root, folder)
        self.review = self.app.review
        self.folder = folder

    def close(self):
        try:
            for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
                self.root.after_cancel(timer)
            self.root.destroy()
        except tk.TclError:
            pass

    def finish(self):
        deadline = time.monotonic() + 10
        while self.app.busy and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.01)
        self.assertFalse(self.app.busy)
        self.assertFalse(self.error.called, self.error.call_args_list)

    def export_to(self, name):
        target = self.folder / name
        with patch("review.filedialog.asksaveasfilename", return_value=str(target)):
            self.review.export()
            self.finish()
        book = load_workbook(target)
        self.addCleanup(book.close)
        return book

    def editing(self, index=0):
        return Editor(self.review, index)

    def test_pork_manual_selection_export_and_face_value_switch(self):
        self.app.by_delivery[DAY] = bulletin(FIVE)
        item = ReceiptItem("带皮五花肉F", "公斤", D(5), D("21.26"), D("106.30"))
        receipt = Receipt(DAY, "苏食", "学生", "P-1", items=[item])
        self.review.append(receipt)
        self.review.refresh()
        self.root.update()
        draft = self.review.rows[0]
        display, reason = self.review.preview_line(draft)
        self.assertIsNone(display.result.market_price)
        self.assertIn("带皮", reason)
        self.assertEqual(self.review.tree.set("0", "market_price"), "")
        self.assertIn("带皮", self.review.tree.set("0", "state"))

        editor = self.editing()
        self.assertEqual(editor.value("rule"), "猪产品")
        self.assertEqual(editor.choice.get(), "暂不采用公示品种")
        self.assertIn("带皮", editor.hint.get())
        self.assertTrue(any(row.price == D("14.88") for row in editor.options.values()))
        editor.choose_official()
        picker = next(w for w in editor.win.winfo_children() if isinstance(w, tk.Toplevel))
        controls = list(descendants(picker))
        next(w for w in controls if isinstance(w, ttk.Entry)).insert(0, "五花肉")
        next(w for w in controls if isinstance(w, ttk.Button) and w["text"] == "采用所选品种").invoke()
        editor.calculate(True)
        self.assertFalse(editor.win.winfo_exists())
        row = self.review.rows[0]
        self.assertTrue(row.confirmed)
        self.assertEqual((row.result.market_price, row.result.ratio, row.result.limit),
                         (D("14.88"), D(".79"), D("11.7552")))
        self.assertEqual(row.official_url, URL)
        self.review.refresh()
        self.root.update()
        self.assertEqual(self.review.tree.set("0", "market_price"), "14.88 元/斤")
        self.assertEqual(self.review.tree.set("0", "limit"), "11.7552 元/斤")
        self.assertIn("公示", self.review.tree.set("0", "source"))
        self.assertIn("鲜猪肉", self.review.tree.set("0", "source"))

        book = self.export_to("猪产品.xlsx")
        sheet = book["学生"]
        self.assertEqual(sheet.max_column, 14)
        self.assertEqual(sheet["F4"].value, 14.88)
        self.assertEqual(sheet["E4"].value, 0.79)
        self.assertIn("E4*F4", sheet["G4"].value)
        self.assertEqual(sheet["F4"].hyperlink.target, URL)
        self.assertIn("市场价来源：" + URL, sheet["D4"].comment.text)
        self.assertIn("核对状态：已人工核对", sheet["D4"].comment.text)

        reopened = self.editing()
        self.assertEqual(reopened.choice.get(), row.official_name)
        self.assertEqual(reopened.options[reopened.choice.get()].price, D("14.88"))
        reopened.fields["rule"].set(FACE_VALUE_RULE)
        self.assertEqual(reopened.choice.grid_info(), {})
        self.assertEqual(reopened.options, {})
        self.assertIn("不使用公示", reopened.hint.get())
        before = len([w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel)])
        reopened.choose_official()
        self.assertEqual(before, len([w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel)]))
        reopened.calculate(True)
        row = self.review.rows[0]
        self.assertTrue(row.confirmed)
        self.assertEqual((row.rule, row.official_name, row.official_url), (FACE_VALUE_RULE, "", ""))
        self.assertEqual((row.result.total, row.result.excess), (D("106.30"), 0))
        self.review.refresh()
        self.assertEqual(self.review.tree.set("0", "market_price"), "")
        self.assertEqual(self.review.tree.set("0", "source"), "")
        book = self.export_to("票面.xlsx")
        sheet = book["学生"]
        self.assertIsNone(sheet["F4"].value)
        self.assertIsNone(sheet["F4"].hyperlink)
        self.assertNotIn("市场价来源", sheet["D4"].comment.text)
        self.assertIn("核对状态：已人工核对", sheet["D4"].comment.text)

    def test_manual_prices_convert_and_keep_their_original_unit_without_official_link(self):
        self.app.by_delivery[DAY] = bulletin(PriceRow("小葱", "新鲜一级", "元/500克", D("5.08")))
        item = ReceiptItem("小葱", "斤", D(2), D(4), D(8))
        self.review.append(Receipt(DAY, "菜站", "学生", items=[item]))
        for price, unit in (("16", "元/斤"), ("32", "元/公斤")):
            with self.subTest(price=price, unit=unit):
                self.review.apply_inline_edit(0, "market_price", price, unit=unit, source="市场实采")
                row = self.review.rows[0]
                self.assertFalse(row.official_name)
                self.assertEqual((row.retail_quote.price, row.retail_quote.unit), (D(price), unit))
                self.review.refresh(0)
                self.root.update()
                self.assertEqual(self.review.tree.set("0", "market_price"), f"{price} {unit}")
                self.assertIn("市场实采", self.review.tree.set("0", "source"))
                display, reason = self.review.preview_line(row)
                self.assertEqual((display.result.market_price, display.result.limit, reason),
                                 (D("16"), D("10.08"), ""))
                book = self.export_to(f"手工-{unit[2:]}.xlsx")
                sheet = book["学生"]
                self.assertEqual(sheet["F4"].value, 16)
                self.assertIsNone(sheet["F4"].hyperlink)
                self.assertIn("手工录入", sheet["F4"].comment.text)
                self.assertIn(f"{price} {unit}", sheet["F4"].comment.text)
                self.assertIn("核对状态：自动核价（未人工核对）", sheet["D4"].comment.text)
        confirmed = self.review.batch_line(self.review.rows[0], "蔬菜")
        self.review.rows[0] = confirmed
        self.review.refresh(0)
        book = self.export_to("手工已核对.xlsx")
        sheet = book["学生"]
        self.assertEqual(sheet["F4"].value, 16)
        self.assertIsNone(sheet["F4"].hyperlink)
        self.assertIn("32 元/公斤", sheet["F4"].comment.text)
        self.assertIn("核对状态：已人工核对", sheet["D4"].comment.text)

    def test_empty_unit_and_unconvertible_manual_price_never_look_effective(self):
        item = ReceiptItem("小葱", "", D(2), D(4), D(8))
        self.review.append(Receipt(DAY, "菜站", "学生", items=[item]))
        with self.assertRaisesRegex(ValueError, "单位"):
            self.review.apply_inline_edit(0, "market_price", "16", unit="元/斤", source="市场实采")
        self.assertIsNone(self.review.rows[0].retail_quote)
        for unit in ("", "箱"):
            with self.subTest(unit=unit):
                draft = self.review.rows[0]
                draft.item.unit = unit
                draft.retail_quote = MarketQuote(D("16"), "元/斤", "市场实采")
                draft.confirmed, draft.result, draft.official_url = False, None, ""
                self.review.refresh(0)
                self.root.update()
                display, reason = self.review.preview_line(draft)
                self.assertIn("单位", reason)
                self.assertIsNone(display.result.market_price)
                self.assertIsNone(display.result.excess)
                self.assertEqual(self.review.tree.set("0", "market_price"), "")
                self.assertIn("未采用", self.review.tree.set("0", "source"))
                self.assertIn("待核", self.review.tree.set("0", "state"))
                book = self.export_to(f"空单位-{unit or '空'}.xlsx")
                sheet = book["学生"]
                self.assertIsNone(sheet["F4"].value)
                self.assertIsNone(sheet["F4"].hyperlink)
                self.assertEqual(sheet["I4"].value, "待核")
                self.assertIsNone(sheet["L4"].value)
                self.assertIsNone(sheet["M4"].value)
                self.assertIn("核对状态：待核（未人工核对）", sheet["D4"].comment.text)

    def test_export_states_cells_and_links_for_three_sheets(self):
        price = PriceRow("小葱", "新鲜一级", "元/500克", D("5"))
        self.app.by_delivery[DAY] = bulletin(price)
        student = Receipt(DAY, "菜站", "学生")
        auto_item = ReceiptItem("小葱", "斤", D(2), D(4), D(8), line_no=1)
        confirmed_item = ReceiptItem("小葱", "斤", D(2), D(4), D(8), line_no=2)
        self.review.append(Receipt(DAY, "菜站", "学生", items=[auto_item]))
        self.review.append(Receipt(DAY, "菜站", "学生", items=[confirmed_item]))
        self.review.rows[1] = self.review.batch_line(self.review.rows[1], "蔬菜")
        self.review.append(Receipt(DAY, "菜站", "教职工", items=[
            ReceiptItem("面包", "袋", D(1), D(3), D(3))]))
        self.review.rows[2] = Draft(
            self.review.rows[2].receipt, self.review.rows[2].item, "约定价"
        )
        self.review.append(Receipt(DAY, "菜站", "", items=[
            ReceiptItem("饼干", "盒", D(2), None, None)]))
        self.review.refresh()
        book = self.export_to("三种状态.xlsx")
        self.assertEqual(book.sheetnames, ["学生", "教职工", "待分表"])
        for sheet in book:
            self.assertEqual(sheet.max_column, 14)
        students, staff, pending = book.worksheets
        self.assertEqual((students["F4"].value, students["F4"].hyperlink.target), (5, URL))
        self.assertIn("核对状态：自动核价（未人工核对）", students["D4"].comment.text)
        self.assertEqual((students["F5"].value, students["F5"].hyperlink.target), (5, URL))
        self.assertIn("核对状态：已人工核对", students["D5"].comment.text)
        for sheet in (staff, pending):
            self.assertIn("核对状态：待核（未人工核对）", sheet["D4"].comment.text)
            self.assertIn("待核原因：", sheet["D4"].comment.text)
            self.assertIsNone(sheet["F4"].value)
            self.assertIsNone(sheet["F4"].hyperlink)
            self.assertEqual(sheet["I4"].value, "待核")
            self.assertIsNone(sheet["L4"].value)
            self.assertIsNone(sheet["M4"].value)
        self.assertIn("ROUND(H4*J4,2)", students["K4"].value)
        self.assertIn("ROUND(H5*J5,2)", students["K5"].value)
        self.assertEqual(pending["A1"].value, "待分表食材价格核查统计表")

    def test_reopen_price_change_spec_change_missing_price_conflict_and_withdrawal(self):
        self.app.by_delivery[DAY] = bulletin(PriceRow("小葱", "新鲜一级", "元/500克", D("5.08")))
        item = ReceiptItem("小葱", "斤", D(2), D(5), D(10))
        base = Draft(Receipt(DAY, "菜站", "学生"), item)
        confirmed = self.review.batch_line(base, "蔬菜")
        self.assertTrue(confirmed.confirmed)
        self.assertEqual(confirmed.official_key, (DAY, "小葱", "新鲜一级", "元/500克"))
        reopened = self.editing_with_row(confirmed)
        self.assertEqual(reopened.choice.get(), confirmed.official_name)
        reopened.win.destroy()

        changed = bulletin(PriceRow("小葱", "新鲜一级", "元/500克", D("6.00")), url=URL2)
        self.app.by_delivery[DAY] = changed
        display, reason = self.review.preview_line(confirmed)
        self.assertFalse(display.confirmed)
        self.assertEqual((display.result.market_price, display.official_url, reason), (D("6.00"), URL2, ""))
        self.review.rows = [confirmed]
        reopened = self.editing_with_row(confirmed)
        self.assertEqual(reopened.choice.get(), display.official_name)
        self.assertIn("变更", reopened.hint.get())
        reopened.win.destroy()

        self.review.rows = [confirmed]
        self.review.price_changed(DAY)
        self.assertFalse(confirmed.confirmed)
        self.assertIsNone(confirmed.result)
        revised, reason = self.review.preview_line(confirmed)
        self.assertEqual((revised.result.market_price, revised.official_url, reason), (D("6.00"), URL2, ""))

        for name, current, needle in (
            ("spec", bulletin(PriceRow("小葱", "二级", "元/500克", D("6.00")), url=URL2), "规格"),
            ("withdrawn", bulletin(url=URL2), "撤回"),
            ("unpriced", bulletin(url=URL2, unpriced=(
                PriceRow("小葱", "新鲜一级", "元/500克", None),)), "均价"),
            ("conflict", bulletin(
                PriceRow("小葱", "新鲜一级", "元/500克", D("5.00")),
                PriceRow("小葱", "新鲜一级", "元/500克", D("6.00")), url=URL2), "多条"),
        ):
            with self.subTest(case=name):
                self.app.by_delivery[DAY] = changed
                fresh = self.review.batch_line(base, "蔬菜")
                self.app.by_delivery[DAY] = current
                display, reason = self.review.preview_line(fresh)
                self.assertFalse(display.confirmed)
                self.assertIsNone(display.result.market_price)
                self.assertIsNone(display.result.excess)
                self.assertEqual(display.official_url, "")
                self.assertIn(needle, reason)

    def editing_with_row(self, row):
        self.review.rows = [row]
        self.review.refresh()
        return Editor(self.review, 0)

    def test_unknown_item_with_reference_requires_chosen_rule_after_edits(self):
        item = ReceiptItem("未知品种", "斤", D(2), D(5), D(10), reference=D(8))
        self.review.append(Receipt(DAY, "某供应商", "学生", items=[item]))
        for field, value in (("name", "未知食材"), ("supplier", "另一供应商")):
            self.review.apply_inline_edit(0, field, value)
            row = self.review.rows[0]
            self.assertIn("未识别核价品类", self.review.tree.set("0", "state"))
            self.assertEqual(self.review.tree.set("0", "status"), "待核")
            with self.assertRaisesRegex(ValueError, "参考价"):
                self.review.batch_line(row, FACE_VALUE_RULE)
        editor = self.editing()
        with patch("review.messagebox.askyesno", return_value=False) as ask:
            editor.calculate(True)
            self.assertTrue(ask.called)
            self.assertFalse(self.review.rows[0].confirmed)
        editor.win.destroy()
        self.assertTrue(self.review.batch_line(row, FACE_VALUE_RULE, explicit=True).confirmed)

    def test_unknown_milk_supplier_requires_review(self):
        item = ReceiptItem("一鸣鲜牛奶200ml/瓶", "瓶", D(1), D("2.18"), D("2.18"))
        self.review.append(Receipt(DAY, "不明供应商", "学生", items=[item]))
        self.review.refresh()
        self.assertIn("供应商", self.review.tree.set("0", "state"))
        self.assertEqual(self.review.tree.set("0", "status"), "待核")
        self.review.apply_inline_edit(0, "supplier", "月日源")
        self.assertEqual(self.review.tree.set("0", "status"), "√")

    def test_discount_without_known_product_cannot_pass_at_face_value(self):
        item = ReceiptItem("肉统", "千克", D(3), D("79.20"), D("237.60"),
                           discount=D("0.18"), discount_source="AI")
        self.review.append(Receipt(DAY, "某供应商", "学生", items=[item]))
        self.review.refresh()
        self.assertIn("18%", self.review.tree.set("0", "state"))
        self.assertEqual(self.review.tree.set("0", "status"), "待核")
        with self.assertRaisesRegex(ValueError, "核价品类"):
            self.review.batch_line(self.review.rows[0], FACE_VALUE_RULE)

    def test_clearing_either_price_reopens_pending_until_explicit_restore(self):
        current = bulletin(PriceRow("小葱", "新鲜一级", "元/500克", D("5.08")))
        self.app.by_delivery[DAY] = current
        item = ReceiptItem("小葱", "斤", D(2), D(5), D(10))
        self.review.append(Receipt(DAY, "菜站", "学生", items=[item]))
        self.review.refresh()
        for manual in (False, True):
            if manual:
                self.review.apply_inline_edit(0, "market_price", "16", unit="元/斤")
                editor = self.editing()
                self.assertEqual(editor.choice.get(), "暂不采用公示品种")
                editor.win.destroy()
            self.review.apply_inline_edit(0, "market_price", "")
            self.assertEqual(self.review.tree.set("0", "status"), "待核")
            self.assertEqual(self.review.tree.set("0", "excess"), "")
            self.assertEqual(self.review.tree.set("0", "market_price"), "")
            self.assertIn("已清除", self.review.pending_details[0])
            with self.assertRaisesRegex(ValueError, "清除"):
                self.review.batch_line(self.review.rows[0], "蔬菜")
            sheet = self.export_to(f"clear-{manual}.xlsx")["学生"]
            self.assertEqual(sheet["I4"].value, "待核")
            self.assertIsNone(sheet["F4"].value)
            self.assertIsNone(sheet["M4"].value)
            self.review.tree.selection_set("0")
            with patch.object(self.app.store, "fetch", return_value=current), \
                 patch.object(self.app.store, "cached_for_delivery", return_value=current):
                self.review.fetch_current_price()
                self.finish()
            self.assertEqual(self.review.tree.set("0", "market_price"), "5.08 元/斤")
            self.assertFalse(self.review.rows[0].confirmed)

    def test_declining_a_unique_price_and_reopening_does_not_reapply_it(self):
        current = bulletin(PriceRow("小葱", "新鲜一级", "元/500克", D("5.08")))
        self.app.by_delivery[DAY] = current
        item = ReceiptItem("小葱", "斤", D(2), D(5), D(10))
        self.review.append(Receipt(DAY, "菜站", "学生", items=[item]))
        self.review.refresh()
        editor = self.editing()
        editor.choice.set("暂不采用公示品种")
        editor.calculate(True)
        self.assertTrue(self.review.rows[0].confirmed)
        self.assertEqual(self.review.tree.set("0", "market_price"), "")
        self.assertEqual(self.review.tree.set("0", "status"), "待核")
        self.assertIn("暂不采用", self.review.tree.set("0", "state"))
        editor = self.editing()
        self.assertEqual(editor.choice.get(), "暂不采用公示品种")
        editor.set_official(current.listed_rows[0])
        editor.calculate(True)
        self.assertEqual(self.review.tree.set("0", "market_price"), "5.08 元/斤")
        self.assertFalse(self.review.rows[0].skip_official)

    def test_changed_spec_needs_reselection_and_ambiguous_key_cannot_be_saved(self):
        first = PriceRow("小葱", "新鲜一级", "元/500克", D("5.08"))
        self.app.by_delivery[DAY] = bulletin(first)
        item = ReceiptItem("小葱", "斤", D(2), D(5), D(10))
        base = Draft(Receipt(DAY, "菜站", "学生"), item)
        confirmed = self.review.batch_line(base, "蔬菜")
        self.app.by_delivery[DAY] = bulletin(PriceRow("小葱", "二级", "元/500克", D("6.48")))
        reopened = self.editing_with_row(confirmed)
        self.assertEqual(reopened.choice.get(), "暂不采用公示品种")
        self.assertIn("规格", reopened.hint.get())
        reopened.win.destroy()
        self.app.by_delivery[DAY] = bulletin(first, PriceRow("小葱", "新鲜一级", "元/500克", D("6")))
        editor = self.editing_with_row(base)
        editor.set_official(first)
        editor.calculate(True)
        self.assertIn("多条", self.error.call_args.args[1])
        self.assertFalse(self.review.rows[0].confirmed)
        editor.win.destroy()

    def test_manual_quote_survives_auto_sync_and_explicit_restore_is_visible(self):
        old = bulletin(PriceRow("小葱", "新鲜一级", "元/500克", D("5.08")))
        self.app.by_delivery[DAY] = old
        item = ReceiptItem("小葱", "斤", D(2), D(5), D(10))
        receipt = Receipt(DAY, "菜站", "学生", items=[item])
        quote = MarketQuote(D("16"), "元/斤", "市场实采")
        manual = self.review.batch_line(Draft(receipt, item, retail_quote=quote), "蔬菜")
        self.review.rows = [manual]
        self.review.refresh()
        changed = bulletin(PriceRow("小葱", "新鲜一级", "元/500克", D("6.00")), url=URL2)
        self.app.by_delivery[DAY] = changed
        self.review.price_changed(DAY)
        self.assertTrue(manual.confirmed)
        self.assertEqual(manual.retail_quote, quote)
        self.assertEqual(self.review.tree.set("0", "market_price"), "16 元/斤")
        self.assertIn("手工", self.review.tree.set("0", "source"))
        book = self.export_to("同步保留手工.xlsx")
        sheet = book["学生"]
        self.assertEqual(sheet["F4"].value, 16)
        self.assertIsNone(sheet["F4"].hyperlink)
        self.assertEqual(manual.result.market_price, D("16"))

        self.review.tree.selection_set("0")
        with patch.object(self.app.store, "fetch", return_value=changed), \
             patch.object(self.app.store, "cached_for_delivery", return_value=changed):
            self.review.fetch_current_price()
            self.finish()
        self.assertIsNone(manual.retail_quote)
        self.assertFalse(manual.confirmed)
        self.assertIn("恢复", self.app.status.get())
        self.assertIn("手工", self.app.status.get())
        self.assertIn("公示", self.app.status.get())
        self.review.refresh(0)
        self.assertEqual(self.review.tree.set("0", "market_price"), "6 元/斤")
        self.assertIn("公示", self.review.tree.set("0", "source"))
        self.assertNotIn("手工", self.review.tree.set("0", "source"))
        book = self.export_to("恢复公示.xlsx")
        sheet = book["学生"]
        self.assertEqual((sheet["F4"].value, sheet["F4"].hyperlink.target), (6, URL2))
        self.assertIsNone(sheet["F4"].comment)

    def test_name_and_unit_change_clear_price_and_leave_a_review_notice(self):
        self.app.by_delivery[DAY] = bulletin(PriceRow("小葱", "新鲜一级", "元/500克", D("5.08")))
        item = ReceiptItem("小葱", "斤", D(2), D(4), D(8))
        self.review.append(Receipt(DAY, "菜站", "学生", items=[item]))
        for field, value in (("name", "新鲜小葱"), ("unit", "公斤")):
            with self.subTest(field=field):
                self.review.apply_inline_edit(0, "market_price", "16", unit="元/斤", source="市场实采")
                self.review.rows[0] = self.review.batch_line(self.review.rows[0], "蔬菜")
                self.review.refresh(0)
                self.assertTrue(self.review.rows[0].confirmed)
                editor = self.editing()
                editor.fields[field].set(value)
                self.assertEqual(editor.value("retail_price"), "")
                self.assertIn("清除", editor.hint.get())
                self.assertIn("重新核对", editor.hint.get())
                editor.win.destroy()
                self.review.apply_inline_edit(0, field, value)
                row = self.review.rows[0]
                self.assertIsNone(row.retail_quote)
                self.assertFalse(row.confirmed)
                self.assertIn("清除", row.notice)
                self.assertIn("重新核对", row.notice)
                self.review.refresh(0)
                self.assertIn("待核", self.review.tree.set("0", "state"))
                self.assertIn("清除", self.review.tree.set("0", "state"))
                book = self.export_to(f"变更-{field}.xlsx")
                sheet = book["学生"]
                self.assertIn("核对状态：待核（未人工核对）", sheet["D4"].comment.text)
                self.assertIn("待核原因：", sheet["D4"].comment.text)

    def test_fruit_still_prefers_the_current_official_price(self):
        apple = PriceRow("苹果", "红富士一级，直径75-80mm", "元/500克", D("7.96"))
        self.app.by_delivery[DAY] = bulletin(apple)
        item = ReceiptItem("红富士苹果", "公斤", D(2), D(14), D(28))
        draft = Draft(Receipt(DAY, "福汇", "学生"), item,
                      retail_quote=RetailQuote(D(8), "元/公斤"))
        confirmed = self.review.batch_line(draft, "福汇水果")
        self.assertEqual((confirmed.result.market_price, confirmed.result.limit, confirmed.official_url),
                         (D("7.96"), D("6.368"), URL))
        self.assertIsNone(confirmed.retail_quote)
        self.assertIsNone(confirmed.result.retail_quote)


if __name__ == "__main__":
    unittest.main()

"""Drive the desktop review and export callbacks against isolated data and hidden windows."""

import tempfile
import time
import tkinter as tk
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

from openpyxl import load_workbook
from PIL import Image

from app import App
from ledger import DEFAULT_RULES, FACE_VALUE_RULE, evaluate
from prices import Bulletin, PriceRow, parse_bulletin
from receipt import Receipt, ReceiptItem
from review import Editor
from test_prices import FRI, LINKS, MON, TUE, bulletin


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


class DesktopReviewTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk desktop unavailable: {exc}")
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        original_init = tk.Toplevel.__init__

        def hidden(window, *args, **kwargs):
            original_init(window, *args, **kwargs)
            window.withdraw()

        self.enterContext(patch.object(tk.Toplevel, "__init__", hidden))
        (self.folder / "settings.json").write_text('{"auto_update": false}', encoding="utf8")
        self.errors = self.enterContext(patch("tkinter.messagebox.showerror"))
        self.infos = self.enterContext(patch("tkinter.messagebox.showinfo"))
        self.app = App(self.root, self.folder)
        self.addCleanup(self.cancel_timers)

    def cancel_timers(self):
        for timer in self.root.tk.call("after", "info"):
            self.root.after_cancel(timer)

    def finish(self):
        deadline = time.monotonic() + 10
        while self.app.busy and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.01)
        self.assertFalse(self.app.busy)
        self.assertFalse(self.errors.called, self.errors.call_args_list)

    def test_wrong_year_can_be_corrected_from_manual_price_selection(self):
        delivery = date.fromordinal(MON.toordinal() + 1)
        wrong = delivery.replace(year=delivery.year - 1)
        stored = self.folder / "saved.html"
        stored.write_bytes(bulletin(MON))
        self.app.store.import_html(stored)
        item = ReceiptItem("猪肉", "斤", Decimal(1), Decimal(10), Decimal(10))
        receipt = Receipt(wrong, "苏食", "学生", items=[item])
        self.app.review.append(receipt)
        self.app.review.append(Receipt(delivery, "苏食", "学生", items=[item]))
        editor = Editor(self.app.review, 0)
        self.assertIsNone(editor.bulletin)
        self.assertIn(str(wrong), editor.hint.get())
        with patch("review.simpledialog.askstring", return_value=None):
            editor.choose_official()
            self.assertEqual(editor.value("date"), str(wrong))
        with patch("review.simpledialog.askstring", return_value=str(delivery)) as prompt:
            editor.choose_official()
        self.assertEqual(prompt.call_args.kwargs["initialvalue"], str(delivery))
        self.assertEqual(editor.bulletin.date, MON)
        self.assertEqual(editor.value("date"), str(delivery))
        self.assertEqual(receipt.date, wrong)  # Only committing the edit may change the batch.
        self.assertTrue(any(isinstance(c, tk.Toplevel) and "选择公示品种" in c.title()
                            for c in descendants(editor.win)))

    def test_open_editor_requires_review_again_after_bulletin_replaced(self):
        item = ReceiptItem("小葱", "斤", Decimal(1), Decimal(4), Decimal(4))
        self.app.review.append(Receipt(TUE, "润思达", "学生", items=[item]))
        self.app.by_delivery[TUE] = parse_bulletin(bulletin(FRI))
        editor = Editor(self.app.review, 0)
        self.assertEqual(editor.bulletin.date, FRI)
        self.app.assign(TUE, parse_bulletin(bulletin(MON)))
        editor.calculate(True)
        self.assertFalse(self.app.review.rows[0].confirmed)
        self.assertEqual(editor.bulletin.date, MON)
        editor.calculate(True)
        row = self.app.review.rows[0]
        self.assertTrue(row.confirmed)
        self.assertEqual((row.result.market_price, row.official_url), (Decimal("5.08"), LINKS[MON]))

    def test_high_dpi_editor_scrolls_the_form_and_keeps_confirm_visible(self):
        self.root.tk.call("tk", "scaling", 2.0)
        self.root.geometry("+9000+9000")
        self.root.deiconify()
        item = ReceiptItem("面包", "袋", Decimal(2), Decimal(3), Decimal(6))
        self.app.review.append(Receipt(date(2026, 12, 3), "食堂", "学生", items=[item]))
        editor = Editor(self.app.review, 0)
        editor.win.geometry("850x460+9000+9000")
        editor.win.deiconify()
        self.root.update()
        widgets = list(descendants(editor.win))
        viewport = next(w for w in widgets if isinstance(w, tk.Canvas) and w.winfo_children())
        self.assertLess(viewport.yview()[1], 1)
        group = next(w for w in widgets if isinstance(w, ttk.Combobox) and str(w.cget("textvariable")) == str(editor.fields["group"]))
        group.event_generate("<MouseWheel>", delta=-120)
        self.assertEqual(group.get(), "学生")
        self.assertGreater(viewport.yview()[0], 0)
        viewport.yview_moveto(0)
        confirm = next(w for w in widgets if isinstance(w, ttk.Button) and w.cget("text") == "确认这一行")
        self.assertTrue(confirm.winfo_ismapped())
        self.assertLessEqual(confirm.winfo_rooty() + confirm.winfo_height(),
                             editor.win.winfo_rooty() + editor.win.winfo_height())
        note = next(w for w in widgets if isinstance(w, ttk.Entry) and str(w.cget("textvariable")) == str(editor.fields["note"]))
        note.event_generate("<FocusIn>")
        self.root.update_idletasks()
        self.assertGreater(viewport.yview()[0], 0)
        self.assertLessEqual(note.winfo_rooty() + note.winfo_height(), viewport.winfo_rooty() + viewport.winfo_height())
        editor.fields["rule"].set(FACE_VALUE_RULE)
        editor.fields["note"].set("高缩放下已核对")
        confirm.invoke()
        self.assertTrue(self.app.review.rows[0].confirmed)
        self.assertEqual(self.app.review.rows[0].note, "高缩放下已核对")

    def test_face_value_uses_ticket_total_and_preserves_custom_rules(self):
        self.app.settings["rules"] = {"蔬菜": {"mode": "ratio", "value": "0.70"}}
        self.app.build_settings()
        self.assertEqual(self.app.rules["蔬菜"]["value"], "0.70")
        self.assertIn(FACE_VALUE_RULE, self.app.rules)
        day = date(2026, 11, 17)
        item = ReceiptItem("面包", "袋", Decimal(3), Decimal("3.34"), Decimal("10.00"))
        review = self.app.review
        review.append(Receipt(day, "点心店", "学生", items=[item]))
        editor = Editor(review, 0)
        editor.fields["rule"].set(FACE_VALUE_RULE)
        editor.fields["note"].set("凭签收数量")
        with patch("tkinter.messagebox.askyesno", return_value=False):
            editor.calculate(True)
        self.assertFalse(review.rows[0].confirmed)
        with patch("tkinter.messagebox.askyesno", return_value=True):
            editor.calculate(True)
        result = review.rows[0].result
        self.assertEqual((result.total, result.excess, result.status), (Decimal("10"), 0, "√"))
        self.assertEqual(review.rows[0].note, "凭签收数量")
        item.price = None
        item.amount = Decimal(0)
        free = evaluate(item, "点心店", FACE_VALUE_RULE, DEFAULT_RULES)
        self.assertEqual((free.price, free.total, free.status), (0, 0, "√"))
        item.amount = None
        self.assertEqual(evaluate(item, "点心店", FACE_VALUE_RULE, DEFAULT_RULES).status, "待核")

    def test_search_all_official_rows_and_reopen_manual_choice(self):
        day = date(2026, 11, 17)
        self.app.by_delivery[day] = parse_bulletin(bulletin(MON))
        item = ReceiptItem("青菜", "斤", Decimal(2), Decimal(1))
        review = self.app.review
        review.append(Receipt(day, "菜站", "学生", items=[item]))
        editor = Editor(review, 0)
        self.assertFalse(editor.options)
        editor.choose_official()
        dialog = next(x for x in editor.win.winfo_children() if isinstance(x, tk.Toplevel))
        controls = list(descendants(dialog))
        query = next(x for x in controls if isinstance(x, ttk.Entry))
        tree = next(x for x in controls if isinstance(x, ttk.Treeview))
        query.insert(0, "香蕉 进口")
        self.assertEqual(len(tree.get_children()), 1)
        next(x for x in controls if isinstance(x, ttk.Button) and x["text"] == "采用所选品种").invoke()
        self.assertIn("进口", editor.choice.get())
        editor.calculate(True)
        self.assertTrue(review.rows[0].confirmed)
        self.assertEqual(review.rows[0].note, "")
        self.assertEqual(review.rows[0].official_url, self.app.by_delivery[day].url)
        self.assertEqual(review.batch_line(review.rows[0], "蔬菜").official_url, review.rows[0].official_url)
        reopened = Editor(review, 0)
        self.assertEqual(reopened.choice.get(), review.rows[0].official_name)
        self.assertEqual(reopened.options[reopened.choice.get()].price, Decimal("3.52"))
        reopened.win.destroy()

    def test_batch_selection_preview_validation_and_delete(self):
        review = self.app.review
        day = date(2026, 11, 17)
        items = [ReceiptItem("面包", "袋", Decimal(2), Decimal(4), Decimal(8)),
                 ReceiptItem("饼干", "包", Decimal(3), None, Decimal(9)),
                 ReceiptItem("漏读数量", "袋", None, Decimal(1), Decimal(2))]
        review.append(Receipt(day, "点心店", "学生", items=items))
        review.refresh()
        review.select_all()
        self.assertEqual(review.tree.selection(), ("0", "1", "2"))
        review.batch_review()
        dialog = next(x for x in self.root.winfo_children() if isinstance(x, tk.Toplevel))
        controls = list(descendants(dialog))
        rule = next(x for x in controls if isinstance(x, ttk.Combobox))
        accept = next(x for x in controls if isinstance(x, ttk.Button) and x["text"] == "确认可核对行")
        self.assertTrue(accept.instate(["!disabled"]))
        rule.set("约定价")
        rule.event_generate("<<ComboboxSelected>>")
        self.assertTrue(accept.instate(["disabled"]))
        rule.set(FACE_VALUE_RULE)
        rule.event_generate("<<ComboboxSelected>>")
        self.assertEqual([r.confirmed for r in review.rows], [False, False, False])
        accept.invoke()
        self.assertEqual([r.confirmed for r in review.rows], [True, True, False])
        self.assertEqual(review.rows[1].result.price, Decimal(3))
        review.tree.selection_set(("0", "2"))
        with patch("tkinter.messagebox.askyesno", return_value=False):
            review.remove()
        self.assertEqual(len(review.rows), 3)
        with patch("tkinter.messagebox.askyesno", return_value=True):
            review.remove()
        self.assertEqual([r.item.name for r in review.rows], ["饼干"])

    def test_retail_source_survives_batch_and_resets_on_item_or_rule_change(self):
        self.app.settings["rules"] = {"福汇水果": {"mode": "ratio", "value": "0.75"}}
        self.app.build_settings()
        self.assertEqual(self.app.rules["福汇水果"], {"mode": "fruit", "value": "0.75"})
        day = date(2026, 11, 17)
        self.app.by_delivery[day] = parse_bulletin(bulletin(MON))
        row = ReceiptItem("冬枣", "公斤", Decimal(2), Decimal(18), Decimal(36))
        review = self.app.review
        review.append(Receipt(day, "福汇", "学生", items=[row]))
        editor = Editor(review, 0)
        editor.fields["rule"].set("福汇水果")
        self.assertEqual(editor.bulletin.date, MON)
        self.assertIn("大润发优鲜", editor.hint.get())
        editor.fields["retail_price"].set("0")
        editor.calculate(True)
        self.assertTrue(self.errors.called)
        self.errors.reset_mock()
        self.assertFalse(review.rows[0].confirmed)
        editor.fields["retail_price"].set("20")
        editor.fields["retail_unit"].set("元/公斤")
        editor.calculate(False)
        self.assertIn("大润发优鲜 10", editor.preview.get())
        editor.calculate(True)
        reviewed = review.rows[0]
        self.assertEqual((reviewed.result.limit, reviewed.result.excess), (Decimal("7.50"), Decimal(6)))
        review.price_changed(day)
        self.assertFalse(reviewed.confirmed)
        review.rule_changed("福汇水果")
        self.assertFalse(reviewed.confirmed)
        recalculated = review.batch_line(reviewed, "福汇水果")
        self.assertEqual(recalculated.retail_quote, reviewed.retail_quote)
        self.assertEqual((recalculated.official_name, recalculated.official_url), ("", ""))
        self.assertIsNone(review.batch_line(recalculated, FACE_VALUE_RULE).retail_quote)
        reopened = Editor(review, 0)
        self.assertEqual((reopened.value("retail_price"), reopened.value("retail_unit")), ("20", "元/公斤"))
        reopened.fields["name"].set("另一规格冬枣")
        self.assertEqual(reopened.value("retail_price"), "")
        reopened.fields["retail_price"].set("18")
        reopened.fields["rule"].set("蔬菜")
        self.assertEqual(reopened.value("retail_price"), "")
        reopened.fields["rule"].set("福汇水果")
        reopened.calculate(True)
        self.assertEqual(review.rows[0].result.status, "待核")
        self.assertIsNone(review.rows[0].retail_quote)
        with self.assertRaisesRegex(ValueError, "大润发优鲜"):
            review.batch_line(review.rows[0], "福汇水果")

    def test_fruit_editor_rechecks_a_retail_quote_when_official_fuji_becomes_available(self):
        review = self.app.review
        item = ReceiptItem("红富士苹果", "公斤", Decimal(2), Decimal(18), Decimal(36))
        review.append(Receipt(TUE, "福汇", "学生", items=[item]))
        self.app.by_delivery[TUE] = parse_bulletin(bulletin(MON))
        editor = Editor(review, 0)
        self.assertTrue(editor.quote_panel.grid_info())
        editor.fields["retail_price"].set("21")
        editor.fields["retail_unit"].set("元/公斤")
        apple = PriceRow("苹果", "红富士一级，直径75-80mm", "元/500克", Decimal("7.96"))
        self.app.by_delivery[TUE] = Bulletin(MON, LINKS[MON], (apple,))
        editor.calculate(True)
        self.assertFalse(review.rows[0].confirmed)
        self.assertIn("公示已更新", editor.preview.get())
        self.assertIn("红富士", editor.choice.get())
        self.assertFalse(editor.quote_panel.grid_info())
        self.assertEqual(editor.value("retail_price"), "")
        editor.calculate(True)
        line = review.rows[0]
        self.assertEqual((line.result.market_price, line.result.limit, line.official_url),
                         (Decimal("7.96"), Decimal("6.368"), LINKS[MON]))
        self.assertIsNone(line.retail_quote)
        restored = Editor(review, 0)
        self.assertEqual(restored.choice.get(), line.official_name)
        restored.fields["name"].set("冬枣")
        self.assertTrue(restored.quote_panel.grid_info())
        restored.fields["name"].set("红富士苹果")
        self.assertIn("红富士", restored.choice.get())
        self.assertFalse(restored.quote_panel.grid_info())
        restored.fields["unit"].set("箱")
        restored.calculate(False)
        self.assertIn("无法换算", restored.preview.get())
        self.assertIn("待核", restored.preview.get())

    def test_fruit_editor_keeps_unavailable_or_ambiguous_prices_pending(self):
        review = self.app.review
        item = ReceiptItem("香蕉", "斤", Decimal(2), Decimal(3), Decimal(6), reference=Decimal("3.52"))
        review.append(Receipt(TUE, "润思达", "学生", items=[item]))
        editor = Editor(review, 0)
        self.assertFalse(editor.quote_panel.grid_info())
        self.assertIn("尚无可用公示", editor.hint.get())
        editor.calculate(True)
        self.assertEqual(review.rows[0].result.status, "待核")
        self.app.by_delivery[TUE] = parse_bulletin(bulletin(MON))
        editor = Editor(review, 0)
        self.assertEqual(len(editor.options), 2)
        self.assertNotIn(editor.choice.get(), editor.options)
        self.assertFalse(editor.quote_panel.grid_info())
        editor.fields["retail_price"].set("20")
        editor.calculate(True)
        self.assertEqual(review.rows[0].result.status, "待核")
        self.assertIsNone(review.rows[0].retail_quote)
        editor = Editor(review, 0)
        editor.choose_official()
        picker = next(w for w in editor.win.winfo_children() if isinstance(w, tk.Toplevel))
        widgets = list(descendants(picker))
        next(w for w in widgets if isinstance(w, ttk.Entry)).insert(0, "香蕉 进口")
        next(w for w in widgets if isinstance(w, ttk.Button) and w["text"] == "采用所选品种").invoke()
        editor.calculate(True)
        self.assertEqual((review.rows[0].result.market_price, review.rows[0].official_url),
                         (Decimal("3.52"), LINKS[MON]))

    def test_listed_fruit_with_no_published_average_stays_pending(self):
        review = self.app.review
        apple = PriceRow("苹果", "红富士一级，直径75-80mm", "元/500克", None)
        self.app.by_delivery[TUE] = Bulletin(MON, LINKS[MON], (), (apple,))
        item = ReceiptItem("红富士苹果", "斤", Decimal(2), Decimal(5), Decimal(10))
        review.append(Receipt(TUE, "润思达", "学生", items=[item]))
        editor = Editor(review, 0)
        self.assertIn("暂无均价", editor.choice.get())
        self.assertFalse(editor.quote_panel.grid_info())
        editor.fields["retail_price"].set("10")
        editor.calculate(False)
        self.assertIn("暂无均价", editor.preview.get())
        editor.calculate(True)
        self.assertIsNone(review.rows[0].result.market_price)
        self.assertIsNone(review.rows[0].retail_quote)
        self.assertEqual(review.rows[0].result.status, "待核")

    def test_corrected_supplier_reprices_current_and_other_ticket_lines(self):
        self.app.settings["rules"] = {"福汇水果": {"mode": "ratio", "value": "0.75"}}
        self.app.build_settings()
        review = self.app.review
        items = [ReceiptItem(name, "斤", Decimal(2), Decimal(9), Decimal(18), line_no=i)
                 for i, name in enumerate(("冬枣", "苹果", "香蕉"), 1)]
        self.app.by_delivery[TUE] = parse_bulletin(bulletin(MON))
        review.append(Receipt(TUE, "润思达", "学生", items=items))
        apple = Editor(review, 1)
        apple.fields["retail_price"].set("10")
        apple.calculate(True)
        self.assertEqual(review.rows[1].result.limit, Decimal("7.90"))
        banana = Editor(review, 2)
        banana.fields["rule"].set(FACE_VALUE_RULE)
        banana.calculate(True)
        self.assertTrue(review.rows[2].explicit_rule)

        editor = Editor(review, 0)
        self.assertEqual(editor.value("rule"), "润思达水果")
        editor.fields["supplier"].set("南通福汇经贸有限公司")
        self.assertEqual(editor.value("rule"), "福汇水果")
        editor.fields["retail_price"].set("10")
        editor.calculate(True)
        self.assertEqual(review.rows[0].result.limit, Decimal("7.50"))
        self.assertEqual(review.rows[1].rule, "福汇水果")
        self.assertIsNone(review.rows[1].retail_quote)
        self.assertFalse(review.rows[1].confirmed)
        self.assertEqual(review.rows[2].rule, FACE_VALUE_RULE)
        with self.assertRaisesRegex(ValueError, "大润发优鲜"):
            review.batch_line(review.rows[1], review.rows[1].rule)
        apple = Editor(review, 1)
        apple.fields["retail_price"].set("12")
        apple.calculate(True)
        review.rule_changed("福汇水果")
        review.select_all()
        review.batch_review()
        dialog = next(w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel))
        next(w for w in descendants(dialog) if isinstance(w, ttk.Button) and w["text"] == "确认可核对行").invoke()
        self.assertEqual([d.confirmed for d in review.rows], [True, True, True])
        self.assertEqual([d.result.ratio for d in review.rows], [Decimal("0.75"), Decimal("0.75"), None])
        self.assertEqual([d.result.limit for d in review.rows], [Decimal("7.50"), Decimal("9.00"), Decimal(9)])
        with self.assertRaisesRegex(ValueError, "福汇水果"):
            review.batch_line(review.rows[0], "润思达水果", explicit=True)

    def test_night_switch_applies_to_tables_and_persists(self):
        from app import read_settings

        switch = next(w for w in descendants(self.root)
                      if isinstance(w, ttk.Checkbutton) and w["text"] == "夜间模式")
        style = ttk.Style(self.root)
        day_colors = (style.lookup("Treeview", "background"), style.lookup("TLabel", "foreground"))
        switch.invoke()
        night_colors = (style.lookup("Treeview", "background"), style.lookup("TLabel", "foreground"))
        self.assertNotEqual(day_colors[0], night_colors[0])
        self.assertNotEqual(day_colors[1], night_colors[1])
        self.assertTrue(read_settings(self.folder / "settings.json")["night_mode"])
        switch.invoke()
        self.assertEqual(day_colors, (style.lookup("Treeview", "background"), style.lookup("TLabel", "foreground")))
        self.assertFalse(read_settings(self.folder / "settings.json")["night_mode"])

    def test_review_match_confirm_summary_and_direct_export(self):
        photo = self.folder / "fixture.jpg"
        Image.new("RGB", (40, 40)).save(photo)
        day = date(2026, 11, 17)
        draft = Receipt(
            day,
            "润思达",
            "学生",
            "test-100",
            source=str(photo),
            items=[
                ReceiptItem(
                    "小葱", "斤", Decimal(10), Decimal("3.31"), reference=Decimal("5.08"), line_no=1
                ),
                ReceiptItem(
                    "进口香蕉", "斤", Decimal(10), Decimal("2.00"), reference=Decimal("3.52"), line_no=2
                ),
            ],
        )
        raw = self.folder / "公示.html"
        raw.write_bytes(bulletin(MON))
        with patch("tkinter.filedialog.askopenfilename", return_value=str(raw)):
            self.app.import_html()
            self.finish()
        review = self.app.review
        with (
            patch("review.recognize", return_value=draft),
            patch("tkinter.filedialog.askopenfilenames", return_value=(str(photo),)),
        ):
            review.add_images()
            self.finish()
        review.fetch_batch()
        self.finish()
        editors = []

        def editor(*args, **kwargs):
            editors.append(Editor(*args, **kwargs))
            return editors[-1]

        with patch("review.Editor", side_effect=editor):
            for pos, upper in enumerate(("3.2004", "2.7808")):
                review.tree.selection_set(str(pos))
                review.edit()
                e = editors[-1]
                if pos == 0:
                    self.assertIn(e.choice.get(), e.options)
                else:
                    self.assertIn("进口", e.choice.get())
                    e.fields["note"].set("园方已核对")
                e.calculate(True)
                self.assertEqual(review.rows[pos].result.limit, Decimal(upper))
            review.add_row()
            e = editors[-1]
            for field, value in {
                "name": "样例点心",
                "quantity": "1",
                "price": "4",
                "unit": "袋",
                "rule": "约定价",
            }.items():
                e.fields[field].set(value)
            e.calculate(True)
        self.assertEqual([d.result.status for d in review.rows], ["×", "√", "待核"])
        self.assertIn("1.10 元", review.summary.get())
        self.assertIn("1 行已核对票面、待核价", review.summary.get())
        output = self.folder / "统计表.xlsx"
        with (
            patch("tkinter.filedialog.askopenfilename") as choose_template,
            patch("tkinter.filedialog.asksaveasfilename", return_value=str(output)) as save,
        ):
            review.export()
            self.finish()
        choose_template.assert_not_called()
        save.assert_called_once()
        w = load_workbook(output)
        self.assertEqual(w.sheetnames, ["学生", "教职工"])
        s = w["学生"]
        self.assertEqual((s["H4"].value, s["D5"].value, s["D6"].value), (3.31, "进口香蕉", "样例点心"))
        self.assertIsNone(s["N4"].value)
        self.assertIsNone(s["N4"].comment)
        self.assertEqual(s["N5"].value, "园方已核对")
        self.assertEqual((s["F4"].value, s["F4"].hyperlink.target), (5.08, LINKS[MON]))
        self.assertEqual((s["F5"].value, s["F5"].hyperlink.target), (3.52, LINKS[MON]))
        self.assertIsNone(s["F5"].comment)
        self.assertIsNone(s["F6"].hyperlink)
        self.assertIn("MAX(0", s["M4"].value)
        self.assertIsNone(s["G6"].value)
        w.close()
        self.assertTrue(self.infos.called)

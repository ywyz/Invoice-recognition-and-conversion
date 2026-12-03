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
from prices import parse_bulletin
from receipt import Receipt, ReceiptItem
from review import Editor
from test_prices import LINKS, MON, bulletin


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
                self.assertTrue(e.choice.get() in e.options)
                if pos == 1:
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
        self.assertEqual(s["F5"].hyperlink.target, LINKS[MON])
        self.assertIsNone(s["F6"].hyperlink)
        self.assertIn("MAX(0", s["M4"].value)
        self.assertIsNone(s["G6"].value)
        w.close()
        self.assertTrue(self.infos.called)

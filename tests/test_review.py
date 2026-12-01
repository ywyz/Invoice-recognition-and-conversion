"""Drive the desktop review and export callbacks against isolated data and hidden windows."""

import tempfile
import time
import tkinter as tk
import unittest
from contextlib import ExitStack
from datetime import date
from decimal import Decimal
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from PIL import Image

from app import App
from receipt import Receipt, ReceiptItem
from review import Editor
from test_prices import MON, bulletin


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

    def finish(self):
        deadline = time.monotonic() + 10
        while self.app.busy and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.01)
        self.assertFalse(self.app.busy)
        self.assertFalse(self.errors.called, self.errors.call_args_list)

    def test_review_match_confirm_summary_and_conflict_export(self):
        src = self.folder / "template.xlsx"
        book = Workbook()
        book.active.title = "学生"
        book.create_sheet("教职工")
        headers = "序号 日期 供应商 品名 规定下浮率 当日市场价 按要求下浮后价格 送货价 是否符合下浮规定 当日供货量 合计 差价 超出金额 备注".split()
        for s in book:
            s.merge_cells("A1:N1")
            for i, h in enumerate(headers, 1):
                s.cell(3, i, h)
        book["学生"].append([1, "2026.11.17", "润思达", "小葱", 0.63, 5.08, "=E4*F4", 3.00, "√", 10])
        book.save(src)
        book.close()
        original = src.read_bytes()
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
        output = self.folder / "副本.xlsx"
        with ExitStack() as dialogs:
            dialogs.enter_context(patch("tkinter.filedialog.askopenfilename", return_value=str(src)))
            dialogs.enter_context(
                patch("tkinter.filedialog.asksaveasfilename", return_value=str(output))
            )
            review.export()
            self.finish()
            controls = list(descendants(self.root))
            listbox = next(c for c in controls if isinstance(c, tk.Listbox))
            self.assertIn("送货价 3 → 3.31", listbox.get(0))
            self.assertFalse(output.exists())
            listbox.selection_set(0)
            next(
                c for c in controls if isinstance(c, ttk.Button) and c.cget("text") == "按所选项目导出"
            ).invoke()
            self.finish()
        self.assertEqual(src.read_bytes(), original)
        w = load_workbook(output)
        s = w["学生"]
        self.assertEqual((s["H4"].value, s["D5"].value, s["D6"].value), (3.31, "进口香蕉", "样例点心"))
        self.assertIn("2026-11-16", s["N4"].value)
        self.assertIn("MAX(0", s["M4"].value)
        self.assertIsNone(s["G6"].value)
        w.close()
        self.assertTrue(self.infos.called)

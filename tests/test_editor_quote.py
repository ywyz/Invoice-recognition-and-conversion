"""Round-trip manually quoted rows through the grid and the detailed review window."""
import tempfile
import tkinter as tk
import unittest
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

from app import App
from prices import parse_bulletin
from receipt import Receipt, ReceiptItem
from review import Editor
from test_prices import LINKS, MON, TUE, bulletin
from test_review import descendants


class EditorQuoteTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / "settings.json").write_text('{"auto_update": false}', encoding="utf8")
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk desktop unavailable: {exc}")
        self.addCleanup(self.close)
        self.root.geometry("850x600+9000+9000")
        original_init = tk.Toplevel.__init__
        def hidden(window, *args, **kwargs):
            original_init(window, *args, **kwargs)
            window.withdraw()
        self.enterContext(patch.object(tk.Toplevel, "__init__", hidden))
        self.enterContext(patch("tkinter.messagebox.showerror", side_effect=AssertionError))
        self.app = App(self.root, folder)
        self.app.by_delivery[TUE] = parse_bulletin(bulletin(MON))
        self.review = self.app.review
        self.grid = self.review.grid
        items = [ReceiptItem("小葱", "斤", D(2), D(4), D(8), line_no=i) for i in (1, 2)]
        self.review.append(Receipt(TUE, "福汇", "学生", items=items))
        self.review.refresh()
        self.root.update()

    def close(self):
        for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(timer)
        self.root.destroy()

    def quote(self, index, price="0.014", unit="元/克"):
        self.grid.begin_edit(index, "market_price")
        self.grid.value.set(price)
        self.grid.edit_unit.set(unit)
        self.grid.edit_source.set("市场档口价签")
        self.assertTrue(self.grid.commit())

    def open_first(self):
        opened = []
        def open_actual(review, index):
            opened.append(Editor(review, index))
        self.root.update()
        with patch("review.Editor", side_effect=open_actual):
            self.grid.buttons[0].invoke()
        return opened[0]

    def test_manual_quote_round_trip_and_switch_back_to_the_official_link(self):
        for price, unit in (("0.014", "元/克"), ("14", "元/千克")):
            with self.subTest(unit=unit):
                self.quote(0, price, unit)
                editor = self.open_first()
                editor.calculate(True)
                row = self.review.rows[0]
                self.assertTrue(row.confirmed)
                self.assertEqual((row.retail_quote.price, row.retail_quote.unit, row.retail_quote.source),
                                 (D(price), unit, "市场档口价签"))
                self.assertEqual((row.result.market_price, row.result.limit, row.official_url), (D(7), D("4.41"), ""))
        editor = self.open_first()
        editor.choose_official()
        picker = next(w for w in editor.win.winfo_children() if isinstance(w, tk.Toplevel))
        controls = list(descendants(picker))
        search = next(w for w in controls if isinstance(w, ttk.Entry))
        search.insert(0, "小葱")
        next(w for w in controls if isinstance(w, ttk.Button) and w["text"] == "采用所选品种").invoke()
        editor.calculate(True)
        row = self.review.rows[0]
        self.assertIsNone(row.retail_quote)
        self.assertIsNone(row.result.retail_quote)
        self.assertEqual((row.result.market_price, row.official_url), (D("5.08"), LINKS[MON]))

    def test_editing_item_or_shared_header_drops_only_affected_quotes(self):
        for field, value in (("name", "新鲜小葱"), ("supplier", "润思达"), ("date", str(TUE + timedelta(days=1)))):
            with self.subTest(field=field):
                self.quote(0)
                self.quote(1)
                editor = self.open_first()
                editor.fields[field].set(value)
                self.assertEqual(editor.value("retail_price"), "")
                self.assertEqual(editor.value("market_source"), "手工市场价")
                editor.calculate(True)
                if editor.win.winfo_exists():
                    editor.calculate(True)
                self.assertFalse(editor.win.winfo_exists())
                row, sibling = self.review.rows
                self.assertIsNone(row.retail_quote)
                self.assertIsNone(row.result.retail_quote)
                if field == "name":
                    self.assertEqual(sibling.retail_quote.source, "市场档口价签")
                else:
                    self.assertIsNone(sibling.retail_quote)

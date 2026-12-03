import tempfile
import time
import tkinter as tk
import unittest
from decimal import Decimal as D
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

from app import App
from receipt import Receipt, ReceiptItem
from test_prices import MON, TUE, bulletin


class EditableAuditGridTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (home / "settings.json").write_text('{"auto_update":false}', encoding="utf-8")
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk desktop unavailable: {exc}")
        self.addCleanup(self.close)
        self.app = App(self.root, home)
        self.root.geometry("850x600+9000+9000")
        self.app.tabs.select(self.app.audit_tab)
        self.review = self.app.review
        self.tree = self.review.tree
        self.grid = self.review.grid
        self.root.update()

    def close(self):
        for task in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(task)
        self.root.destroy()

    def add(self, name, quantity="2", price="4", amount="8", unit="斤"):
        item = ReceiptItem(name, unit, D(quantity), D(price), D(amount), line_no=1)
        self.review.append(Receipt(TUE, "福汇", "学生", items=[item]))

    def test_scrolled_row_buttons_open_correct_record_after_deletion(self):
        for n in range(80):
            self.add(f"面包{n}")
        self.review.refresh()
        self.root.update()
        gutter_x = self.grid.gutter.winfo_rootx()
        self.tree.yview_moveto(.64)
        self.tree.xview_moveto(.8)
        self.root.update()
        self.assertEqual(self.grid.gutter.winfo_rootx(), gutter_x)
        button = self.grid.buttons[2]
        iid = self.tree.identify_row(button.winfo_y() + button.winfo_height()//2)
        self.assertGreater(int(iid), 30)
        with patch("review.Editor") as editor:
            button.invoke()
            editor.assert_called_once_with(self.review, int(iid))
        self.tree.selection_set(("0", "3"))
        with patch("tkinter.messagebox.askyesno", return_value=True):
            self.review.remove()
        self.root.update()
        self.assertGreater(self.tree.yview()[0], .4)
        iid = self.tree.identify_row(button.winfo_y() + button.winfo_height()//2)
        with patch("review.Editor") as editor:
            button.invoke()
            editor.assert_called_once_with(self.review, int(iid))
        self.assertEqual(self.review.rows[int(iid)].item.name, f"面包{int(iid)+2}")

    def test_real_cell_editor_keeps_invalid_input_and_recalculates(self):
        self.add("面包")
        self.review.refresh()
        self.root.update()
        x,y,w,h = self.tree.bbox("0", "amount")
        for t in (1000, 1050):
            self.tree.event_generate("<ButtonPress-1>", x=x+w//2, y=y+h//2, time=t)
            self.tree.event_generate("<ButtonRelease-1>", x=x+w//2, y=y+h//2, time=t+5)
        self.assertEqual(self.grid.edit_field, "amount")
        self.grid.value.set("-3")
        self.assertFalse(self.grid.commit())
        self.assertEqual(self.grid.value.get(), "-3")
        self.assertEqual(self.review.rows[0].item.amount, D(8))
        self.grid.value.set("8.00")
        self.assertTrue(self.grid.commit())
        self.assertEqual(self.tree.set("0", "total"), "8")
        self.tree.focus("0")
        self.tree.selection_set("0")
        self.grid.last_field = "group"
        self.grid.keyboard_edit()
        self.grid.entry.set("教职工")
        self.grid.entry.event_generate("<<ComboboxSelected>>")
        self.assertEqual(self.review.rows[0].receipt.group, "教职工")

    def test_market_price_edit_and_return_to_cached_official_price(self):
        self.add("小葱")
        path = self.app.home / "sample.html"
        path.write_bytes(bulletin(MON))
        self.app.store.import_html(path)
        self.review.refresh(0)
        self.root.update()
        self.assertEqual(self.tree.set("0", "market_price"), "5.08 元/斤")
        self.assertIn(str(MON), self.tree.set("0", "source"))
        self.grid.begin_edit(0, "market_price")
        self.grid.value.set("10")
        self.grid.edit_unit.set("元/公斤")
        self.grid.edit_source.set("食堂询价")
        self.assertTrue(self.grid.commit())
        self.assertEqual(self.tree.set("0", "market_price"), "10 元/公斤")
        self.assertIn("食堂询价", self.tree.set("0", "source"))
        self.assertEqual(self.tree.set("0", "limit"), "3.15 元/斤")
        with patch.object(self.app.store, "fetch", side_effect=AssertionError("unexpected network")):
            self.review.fetch_current_price()
        self.assertIsNone(self.review.rows[0].retail_quote)
        self.assertEqual(self.tree.set("0", "market_price"), "5.08 元/斤")

    def test_toolbar_commits_pending_cell_and_rejects_invalid_input(self):
        self.add("面包")
        self.add("饼干")
        self.review.refresh(0)
        self.root.update()
        select_all = next(b for frame in self.app.audit_tab.winfo_children() for b in frame.winfo_children()
                          if isinstance(b, ttk.Button) and b.cget("text") == "全选")
        self.grid.begin_edit(0, "amount")
        self.grid.value.set("-5")
        select_all.invoke()
        self.assertEqual(self.grid.edit_field, "amount")
        self.assertEqual(self.tree.selection(), ("0",))
        self.grid.value.set("9.10")
        select_all.invoke()
        self.assertIsNone(self.grid.edit_field)
        self.assertEqual(self.review.rows[0].item.amount, D("9.10"))
        self.assertEqual(self.tree.selection(), ("0", "1"))

    def test_fruit_fetches_bulletin_then_opens_retail_only_for_unlisted_variety(self):
        self.add("冬枣")
        self.add("进口香蕉")
        self.review.refresh(0)
        def fetch_day(_):
            path = self.app.home / "fetched.html"
            path.write_bytes(bulletin(MON))
            return self.app.store.import_html(path)
        with patch.object(self.app.store, "fetch", side_effect=fetch_day) as fetch:
            self.review.fetch_current_price()
            self.assertTrue(self.app.busy)
            deadline = time.monotonic() + 5
            while self.app.busy and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            self.assertFalse(self.app.busy)
            fetch.assert_called_once_with(TUE)
        self.assertEqual(self.grid.edit_field, "market_price")
        self.assertEqual(self.grid.edit_source.get(), "大润发优鲜")
        self.grid.value.set("7.20")
        self.grid.edit_unit.set("元/公斤")
        self.assertTrue(self.grid.commit())
        self.assertEqual(self.tree.set("0", "market_price"), "7.2 元/公斤")
        self.assertIn("大润发优鲜", self.tree.set("0", "source"))
        self.tree.selection_set("1")
        with patch.object(self.app.store, "fetch", side_effect=AssertionError("unexpected network")):
            self.review.fetch_current_price()
        self.assertEqual(self.tree.set("1", "market_price"), "3.52 元/斤")
        self.assertIn("公示", self.tree.set("1", "source"))
        self.grid.begin_edit(1, "market_price")
        self.assertIsNone(self.grid.edit_field)
        self.assertIn("采用当期公示", self.app.status.get())

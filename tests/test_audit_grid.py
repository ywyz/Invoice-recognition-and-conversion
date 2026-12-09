import sqlite3
import tempfile
import time
import tkinter as tk
import unittest
from decimal import Decimal as D
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

from app import App
from prices import parse_bulletin
from receipt import Receipt, ReceiptItem
from test_prices import FRI, MON, TUE, bulletin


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

    def finish(self):
        deadline = time.monotonic() + 5
        while self.app.busy and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.assertFalse(self.app.busy)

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
        with patch.object(self.app.store, "fetch", wraps=self.app.store.fetch) as fetch, \
             patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected network")):
            self.review.fetch_current_price()
            self.finish()
        fetch.assert_called_once_with(TUE)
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
        with patch.object(self.app.store, "fetch", wraps=self.app.store.fetch) as fetch, \
             patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("unexpected network")):
            self.review.fetch_current_price()
            self.finish()
        fetch.assert_called_once_with(TUE)
        self.assertEqual(self.tree.set("1", "market_price"), "3.52 元/斤")
        self.assertIn("公示", self.tree.set("1", "source"))
        self.grid.begin_edit(1, "market_price")
        self.assertIsNone(self.grid.edit_field)
        self.assertIn("采用当期公示", self.app.status.get())

    def test_single_row_fetch_failure_drops_stale_memory_mapping(self):
        self.add("小葱")
        old = parse_bulletin(bulletin(FRI))
        self.app.by_delivery[TUE] = old
        self.review.refresh(0)
        self.root.update()
        self.assertEqual(self.tree.set("0", "market_price"), "5 元/斤")
        with patch.object(self.app.store, "fetch", side_effect=ValueError("公示已撤回")) as fetch, \
             patch.object(self.app.store, "cached_for_delivery", return_value=None), \
             patch("review.messagebox.showerror") as error:
            self.review.fetch_current_price()
            self.finish()
        fetch.assert_called_once_with(TUE)
        error.assert_called_once()
        self.assertNotIn(TUE, self.app.by_delivery)
        self.assertFalse(self.review.rows[0].confirmed)
        self.assertIsNone(self.review.rows[0].result)
        self.assertEqual(self.tree.set("0", "market_price"), "")
        display, reason = self.review.preview_line(self.review.rows[0])
        self.assertIn("缺少公示", reason)

    def test_retracted_assigned_bulletin_clears_active_but_archive_view_survives(self):
        self.add("小葱")
        path = self.app.home / "sample.html"
        path.write_bytes(bulletin(FRI))
        old = self.app.store.import_html(path)
        self.app.assign(TUE, old)
        self.review.refresh(0)
        self.root.update()
        self.assertEqual(self.app.active, old)
        self.assertEqual(self.app.active_delivery, TUE)
        self.assertEqual(self.app.cached.get(), FRI.isoformat())
        with patch.object(self.app.store, "cached_for_delivery", return_value=None):
            self.app.sync_price_cache({TUE: old})
        self.assertIsNone(self.app.active)
        self.assertIsNone(self.app.active_delivery)
        self.assertNotIn(TUE, self.app.by_delivery)
        self.assertEqual(self.app.cached.get(), "")
        self.assertIn("暂无可用公示", self.app.source.get())
        self.assertEqual(self.tree.set("0", "market_price"), "")

        # A directly viewed archive article is independent of delivery-day assignments.
        self.app.cached.set(FRI.isoformat())
        self.app.view_cached()
        self.assertEqual(self.app.active, old)
        self.assertIsNone(self.app.active_delivery)
        with patch.object(self.app.store, "cached_for_delivery", return_value=None):
            self.app.sync_price_cache({TUE: old})
        self.assertEqual(self.app.active, old)
        self.assertIsNone(self.app.active_delivery)
        self.assertIn(str(FRI), self.app.source.get())

        corrected = parse_bulletin(bulletin(MON))
        self.app.assign(TUE, corrected)
        with patch.object(self.app.store, "cached_for_delivery", return_value=corrected):
            self.app.sync_price_cache({TUE: old})
        self.assertEqual(self.app.active, corrected)
        self.assertEqual(self.app.active_delivery, TUE)
        self.assertIn(str(MON), self.app.source.get())

    def test_sync_keeps_manual_mapping_when_sqlite_read_temporarily_fails(self):
        old = parse_bulletin(bulletin(FRI))
        self.app.by_delivery[TUE] = old
        with patch.object(self.app.store, "cached_for_delivery",
                          side_effect=sqlite3.OperationalError("database is locked")):
            self.app.sync_price_cache({TUE: old})
        self.assertIs(self.app.by_delivery[TUE], old)

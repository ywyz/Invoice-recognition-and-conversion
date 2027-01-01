"""Exercise both DeepSeek desktop entry points with synthetic images and a mock HTTP service."""

import json
import os
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from decimal import Decimal
from pathlib import Path
from tkinter import ttk
from unittest.mock import Mock, patch

from PIL import Image

from app import App, read_settings
from ledger import DEFAULT_RULES, evaluate
from receipt import Receipt


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


def response(items):
    receipt = {"date": "2026-01-02", "group": "学生", "supplier": "样例公司", "items": items}
    result = Mock(status_code=200)
    result.json.return_value = {
        "choices": [{"message": {"content": json.dumps(receipt)}, "finish_reason": "stop"}]
    }
    return result


def item(name, price):
    return {"name": name, "quantity": 1, "unit": "斤", "price": price, "amount": price}


class DeepSeekWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.folder / "settings.json").write_text('{"auto_update": false}', encoding="utf8")
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk desktop unavailable: {exc}")
        self.root.withdraw()
        self.addCleanup(self.close)
        original_init = tk.Toplevel.__init__

        def hidden(dialog, *args, **kwargs):
            original_init(dialog, *args, **kwargs)
            dialog.withdraw()

        self.enterContext(patch.object(tk.Toplevel, "__init__", hidden))
        self.app = App(self.root, self.folder)
        self.app.deepseek_key = "workflow-test-key"
        self.review = self.app.review
        self.enterContext(patch.object(self.app.store, "fetch", side_effect=OSError("mock offline")))
        self.ask = self.enterContext(patch("tkinter.messagebox.askyesno", return_value=True))
        self.error = self.enterContext(patch("tkinter.messagebox.showerror"))
        self.post = self.enterContext(patch("deepseek_receipt.requests.post"))
        self.choose = self.enterContext(patch("tkinter.filedialog.askopenfilenames"))

    def close(self):
        for task in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(task)
        self.root.destroy()

    def photo(self, name, size=4):
        path = self.folder / name
        Image.new("RGB", (size, size), color=(len(name), sum(name.encode()) % 256, 255)).save(path)
        return str(path)

    def click(self, label, parent=None):
        widgets = descendants(parent or self.root)
        next(w for w in widgets if isinstance(w, ttk.Button) and w.cget("text") == label).invoke()

    def finish(self):
        deadline = time.monotonic() + 8
        while self.app.busy and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.005)
        self.assertFalse(self.app.busy, "Worker did not finish")
        self.assertFalse(self.error.called, self.error.call_args_list)

    def test_decline_keeps_all_photos_local(self):
        self.choose.return_value = [self.photo("ticket.png")]
        self.ask.return_value = False
        self.click("DeepSeek 识别照片")
        self.post.assert_not_called()
        self.assertFalse(self.app.busy)
        self.assertFalse(self.review.rows)

    @unittest.skipUnless(sys.platform == "win32", "Uses Windows OLE file drop")
    def test_drop_on_table_chooses_remembers_and_routes_photos(self):
        files = [self.photo("票 据一.png"), self.photo("票据二.PNG")]
        dropped = tuple(Path(f).as_posix() for f in files + [files[0], str(self.app.settings_file)])
        widget = str(self.review.tree)
        def drop():
            tkcall = self.root.tk.call
            tkcall("tkdnd::olednd::HandleDragEnter", widget, ("CF_HDROP",), ("copy",), "", 0, 0, (15,))
            self.assertEqual(tkcall("tkdnd::olednd::HandleDrop", widget, "", 0, 0, "CF_HDROP", dropped), "copy")
            self.root.update()

        def select_local():
            for window in self.root.winfo_children():
                if isinstance(window, tk.Toplevel) and window.title() == "选择拖入照片的默认识别方式":
                    self.click("本机识别", window)
                    return
            self.root.after(10, select_local)
        self.root.after(20, select_local)
        timeout = self.root.after(3000, lambda: self.root.grab_current() and self.root.grab_current().destroy())
        with patch("review.recognize", side_effect=lambda f: Receipt(source=f)) as local:
            drop()
            self.finish()
            self.assertEqual([c.args[0] for c in local.call_args_list], files)
        self.root.after_cancel(timeout)
        self.assertEqual(read_settings(self.app.settings_file)["drop_mode"], "local")
        self.post.assert_not_called()
        # Switch the persisted setting, then decline the cloud confirmation on the next drop.
        radio = next(w for w in descendants(self.root) if isinstance(w, ttk.Radiobutton)
                     and w.cget("text") == "DeepSeek 识别")
        radio.invoke()
        self.assertEqual(read_settings(self.app.settings_file)["drop_mode"], "deepseek")
        self.ask.return_value = False
        drop()
        self.ask.assert_called_once()
        self.post.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Uses Windows user data protection")
    def test_stored_key_survives_reload_and_can_be_cleared(self):
        key = "synthetic-persistence-test"
        self.enterContext(patch.dict(os.environ, {"DEEPSEEK_API_KEY": "synthetic-env-test"}))
        ask = self.enterContext(patch("tkinter.simpledialog.askstring", return_value=key))
        self.assertTrue(self.app.configure_deepseek())
        self.assertNotIn(key.encode(), self.app.key_file.read_bytes())
        self.assertNotIn(key, self.app.settings_file.read_text(encoding="utf8"))
        self.app.deepseek_key = ""
        self.app.load_deepseek_key()
        self.assertEqual(self.app.deepseek_key, key)
        ask.return_value = None
        self.assertFalse(self.app.configure_deepseek())
        self.assertEqual(self.app.deepseek_key, key)
        ask.return_value = ""
        self.assertTrue(self.app.configure_deepseek())
        self.assertFalse(self.app.key_file.exists())
        self.assertEqual(self.app.deepseek_key, "synthetic-env-test")

    @unittest.skipUnless(sys.platform == "win32", "Uses Windows user data protection")
    def test_unreadable_saved_key_allows_replacement(self):
        self.app.key_file.write_bytes(b"invalid encrypted test blob")
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}):
            self.app.load_deepseek_key()
            self.assertFalse(self.app.deepseek_key)
            self.assertIn("无法读取", self.app.deepseek_key_state())
            with patch("tkinter.simpledialog.askstring", return_value="replacement-test-key"):
                self.assertTrue(self.app.configure_deepseek())
            self.assertEqual(self.app.deepseek_key, "replacement-test-key")

    def test_one_upload_per_photo_and_only_reviewed_changes_apply(self):
        a, b = self.photo("one.png"), self.photo("two.png")
        self.choose.return_value = [a, a, b]
        self.post.side_effect = [
            response([item("青椒", "3.20"), item("生姜", "4.00")]),
            response([item("草鸡蛋", "6.87")]),
        ]
        self.click("DeepSeek 识别照片")
        self.finish()
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual([d.receipt.source for d in self.review.rows], [a, a, b])
        self.assertTrue(all(not d.confirmed for d in self.review.rows))
        for draft in self.review.rows:
            draft.result = evaluate(draft.item, draft.receipt.supplier, "蔬菜", DEFAULT_RULES, "5.08")
            draft.confirmed = True
        original_results = [d.result for d in self.review.rows]
        self.review.refresh()
        self.review.tree.selection_set(["0", "1"])
        self.post.side_effect = [response([item("青椒", "3.40"), item("生姜", "4.00")])]

        def approve_comparison():
            for window in self.root.winfo_children():
                if isinstance(window, tk.Toplevel) and "票据复核" in window.title():
                    self.click("全选建议", window)
                    self.click("采用勾选建议", window)
                    return
            self.root.after(10, approve_comparison)

        def end_stalled_dialog():
            for window in self.root.winfo_children():
                if isinstance(window, tk.Toplevel):
                    window.destroy()

        # wait_window runs a nested event loop; a changed widget label must fail rather than hang.
        timeout = self.root.after(6000, end_stalled_dialog)
        self.root.after(10, approve_comparison)
        self.click("DeepSeek 复核所选照片")
        self.finish()
        self.root.after_cancel(timeout)
        self.assertEqual(self.post.call_count, 3)
        first, second, third = self.review.rows
        self.assertEqual(first.item.price, Decimal("3.40"))
        self.assertFalse(first.confirmed)
        self.assertIsNone(first.result)
        self.assertIs(second.result, original_results[1])
        self.assertIs(third.result, original_results[2])
        self.assertTrue(second.confirmed and third.confirmed)

    def test_unreadable_photos_and_account_failure_keep_prior_success(self):
        first, invalid = self.photo("ok.png"), self.photo("invalid.png")
        Path(invalid).write_bytes(b"an unreadable receipt")
        large = self.photo("too-large.png", size=20)
        blocked, last = self.photo("blocked.png"), self.photo("later.png")
        self.choose.return_value = [first, invalid, large, blocked, last]
        self.post.side_effect = [response([item("青椒", "3.20")]), Mock(status_code=402)]
        # Lower the local image threshold so an ordinary 20px image exercises the decoder error.
        with patch.object(Image, "MAX_IMAGE_PIXELS", 32):
            self.click("DeepSeek 识别照片")
            self.finish()
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual([r.receipt.source for r in self.review.rows], [first])
        self.assertIn("失败 3 张", self.app.status.get())
        self.assertIn("未处理 1 张", self.app.status.get())

    def test_stop_during_upload_finishes_only_current_photo(self):
        a, b = self.photo("first.png"), self.photo("unsent.png")
        self.choose.return_value = [a, b]
        started, resume = threading.Event(), threading.Event()

        def in_flight(*args, **kwargs):
            started.set()
            if not resume.wait(timeout=6):
                raise RuntimeError("Test timed out waiting to cancel")
            return response([item("青椒", "3.20")])

        self.post.side_effect = in_flight
        self.click("DeepSeek 识别照片")
        try:
            self.assertTrue(started.wait(3))
            self.click("停止后续照片")
        finally:
            resume.set()
        self.finish()
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual([r.receipt.source for r in self.review.rows], [a])
        self.assertIn("未处理 1 张", self.app.status.get())

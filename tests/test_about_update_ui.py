"""UI regression checks for the About window and the explicit update offer."""
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest.mock import call, patch

import app
from updater import Release
from version import COPYRIGHT


RELEASE = Release(
    "9.9.9",
    "v9.9.9",
    "https://github.com/ywyz/Invoice-recognition-and-conversion/releases/download/"
    "v9.9.9/InvoiceSetup.exe",
    2 * 1024 * 1024,
    "0" * 64,
)


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


class AboutAndUpdateDialogTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (home / "settings.json").write_text('{"auto_update": false}', encoding="utf-8")
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk desktop unavailable: {exc}")
        self.addCleanup(self.close)
        self.root.geometry("850x600+9000+9000")
        self.app = app.App(self.root, home)
        self.root.update()

    def close(self):
        for task in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(task)
        self.root.destroy()

    def windows(self):
        return [window for window in descendants(self.root)
                if isinstance(window, tk.Toplevel)]

    def buttons(self, widget):
        return {control["text"]: control for control in descendants(widget)
                if isinstance(control, ttk.Button)}

    def test_about_uses_version_constants_and_closes(self):
        self.app.show_about()
        self.root.update()
        window = self.windows()[-1]
        text = next(widget for widget in descendants(window) if isinstance(widget, tk.Text))
        content = text.get("1.0", "end")
        self.assertIn(f"发布者：{app.PUBLISHER}", content)
        self.assertNotIn("署名：", content)
        self.assertIn(COPYRIGHT, content)
        self.assertEqual(content.count(COPYRIGHT), 1)
        self.assertIn(app.COPYRIGHT_NOTICE, content)
        self.assertIn(app.DISCLAIMER, content)
        self.assertIn(app.UPDATE_GUIDE, content)
        self.assertEqual(content.count(app.COPYRIGHT_NOTICE), 1)
        self.assertEqual(str(text.cget("state")), "disabled")
        self.buttons(window)["关闭"].invoke()
        self.root.update()
        self.assertFalse(window.winfo_exists())

    def test_release_buttons_open_official_pages(self):
        with patch("app.webbrowser.open", return_value=True) as opened:
            self.buttons(self.app.config_tab)["查看更新说明"].invoke()
        opened.assert_called_once_with(f"https://github.com/{app.REPOSITORY}/releases")
        expected = f"https://github.com/{app.REPOSITORY}/releases/tag/{RELEASE.tag}"
        with patch("app.webbrowser.open", return_value=False), \
                patch("app.simpledialog.askstring") as ask:
            self.app.open_releases(RELEASE.tag, self.root)
        self.assertEqual(ask.call_args.kwargs["initialvalue"], expected)
        self.assertIs(ask.call_args.kwargs["parent"], self.root)

    def test_update_dialog_offers_tag_notes_and_escape_cancels(self):
        expected = f"https://github.com/{app.REPOSITORY}/releases/tag/{RELEASE.tag}"
        seen = {}
        state = {"window": None, "timed_out": False, "error": None}

        def fail_safe():
            window = state["window"]
            if window is not None and window.winfo_exists():
                state["timed_out"] = True
                window.destroy()

        def inspect():
            window = self.windows()[-1]
            state["window"] = window
            try:
                seen["buttons"] = set(self.buttons(window))
                with patch("app.webbrowser.open", return_value=True) as opened:
                    self.buttons(window)["查看本版更新说明"].invoke()
                seen["opened"] = opened.call_args
                window.focus_force()
                window.event_generate("<Escape>", when="tail")
            except BaseException as exc:
                state["error"] = exc
                if window.winfo_exists():
                    window.destroy()

        with patch.object(app, "download_update") as download:
            self.root.after(50, inspect)
            timer = self.root.after(1000, fail_safe)
            try:
                self.app.offer_update(RELEASE)
            finally:
                self.root.after_cancel(timer)
        if state["error"] is not None:
            raise state["error"]
        self.assertFalse(state["timed_out"], "更新窗口未响应 Esc")
        self.assertEqual(seen["buttons"], {"查看本版更新说明", "下载更新", "取消"})
        self.assertEqual(seen["opened"], call(expected))
        download.assert_not_called()


if __name__ == "__main__":
    unittest.main()

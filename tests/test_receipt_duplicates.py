"""Synthetic tests for duplicate photo handling and same-number conflict reminders."""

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

from app import App
from receipt import Receipt, ReceiptItem
from receipt_duplicates import (blocking_conflicts, compare_drafts, conflict_warning, duplicate_message,
                                duplicate_summary, file_digest, notice_summary, plan_import)
from review import Draft


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


def bone(quantity, amount, *, line_no=1):
    return ReceiptItem("带肉后筒骨", "千克", Decimal(quantity), Decimal("13.78"),
                       Decimal(amount), line_no=line_no)


class DuplicatePlanTests(unittest.TestCase):
    def test_56_paths_with_48_contents_skip_only_the_8_byte_copies(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bases = []
            for index in range(48):
                path = root / f"票据-{index:02d}.bin"
                path.write_bytes(f"synthetic receipt content {index}".encode())
                bases.append(str(path))
            copies = []
            for index in range(8):
                path = root / f"副本-{index:02d}.bin"
                path.write_bytes(Path(bases[index]).read_bytes())
                copies.append(str(path))
            selected = bases + copies
            self.assertEqual(len(set(selected)), 56)

            plan = plan_import(selected)
            self.assertEqual(len(plan.process_paths), 48)
            self.assertEqual(plan.skip_count, 8)
            self.assertEqual(set(plan.process_paths), set(bases))
            message = duplicate_message(plan)
            self.assertIn("8", message)
            self.assertIn("字节相同", message)
            self.assertIn("原文件未删除", message)
            self.assertIn("已跳过", duplicate_summary(plan))
            digest = file_digest(bases[0])
            self.assertIsNotNone(digest)
            self.assertNotIn(digest, message)
            self.assertNotIn(folder, message)
            self.assertTrue(all(Path(path).exists() for path in selected))

    def test_unreadable_paths_are_not_blocked_or_treated_as_duplicates(self):
        missing = ["missing-one.jpg", "missing-two.jpg"]
        plan = plan_import(missing)
        self.assertEqual(len(plan.process_paths), 2)
        self.assertEqual(plan.skip_count, 0)
        self.assertEqual(duplicate_message(plan), "")
        self.assertIsNone(file_digest(missing[0]))

    def test_copy_of_existing_photo_is_skipped_but_explicit_recheck_is_allowed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            original = root / "original.bin"
            original.write_bytes(b"same photo bytes")
            copy = root / "copy.bin"
            copy.write_bytes(original.read_bytes())

            plan = plan_import([str(copy)], existing_sources=[str(original)])
            self.assertEqual(plan.process_paths, ())
            self.assertEqual(plan.skip_count, 1)
            self.assertTrue(plan.duplicate_groups[0].already_imported)
            self.assertIn("已导入", duplicate_message(plan))

            same_path = plan_import([str(original)], existing_sources=[str(original)])
            self.assertEqual(same_path.process_paths, (str(original.resolve()),))
            self.assertEqual(same_path.skip_count, 0)

            forced = plan_import([str(copy)], existing_sources=[str(original)], recheck_all=True)
            self.assertEqual(forced.process_paths, (str(copy.resolve()),))
            self.assertEqual(forced.skip_count, 0)


class ConflictComparisonTests(unittest.TestCase):
    def test_same_document_different_angle_prompts_without_dropping_either(self):
        day = date(2026, 12, 3)
        first = Receipt(day, "肉品供应商", "学生", "ORDER-100", source="/tmp/a/shot-one.jpg",
                        items=[bone("31.3", "431.31")])
        second = Receipt(day, "肉品供应商", "学生", "ORDER-100", source="/tmp/b/shot-two.jpg",
                         items=[bone("31.3", "431.31")])
        rows = [Draft(first, first.items[0]), Draft(second, second.items[0])]
        notices = compare_drafts(rows)
        self.assertEqual([notice.kind for notice in notices], ["reshoot"])
        self.assertEqual(notices[0].severity, "warning")
        self.assertEqual(notices[0].rows, (0, 1))
        self.assertIn("shot-one.jpg", notices[0].message)
        self.assertIn("shot-two.jpg", notices[0].message)
        self.assertIn("未自动删除", notices[0].message)
        self.assertNotIn("/tmp/", notices[0].message)
        self.assertEqual(blocking_conflicts(notices), [])
        self.assertEqual(len(rows), 2)
        self.assertIn("疑似重拍 1 组", notice_summary(notices))

    def test_same_number_different_quantity_and_amount_is_conflict_kept_separately(self):
        day = date(2026, 12, 3)
        first = Receipt(day, "肉品供应商", "学生", "ORDER-100", source="/tmp/a.jpg",
                        items=[bone("31.3", "431.31")])
        second = Receipt(day, "肉品供应商", "学生", "ORDER-100", source="/tmp/b.jpg",
                         items=[bone("24", "330.72")])
        rows = [Draft(first, first.items[0]), Draft(second, second.items[0])]
        notices = compare_drafts(rows)
        self.assertEqual([notice.kind for notice in notices], ["conflict"])
        conflict = notices[0]
        self.assertTrue(conflict.blocking)
        for text in ("带肉后筒骨", "31.3", "431.31", "24", "330.72", "不自动相加或覆盖"):
            self.assertIn(text, conflict.message)
        warning = conflict_warning(notices)
        self.assertIn("带肉后筒骨", warning)
        self.assertIn("不自动相加", warning)
        self.assertEqual(conflict.rows, (0, 1))
        self.assertEqual([row.item.quantity for row in rows], [Decimal("31.3"), Decimal("24")])
        self.assertEqual([row.item.amount for row in rows], [Decimal("431.31"), Decimal("330.72")])
        self.assertEqual(len(rows), 2)
        self.assertIn("同号冲突 1 组", notice_summary(notices))

    def test_multiline_ticket_conflict_points_to_the_differing_rows_and_lines(self):
        day = date(2026, 12, 3)
        first = Receipt(day, "肉品供应商", "学生", "ORDER-100", source="/tmp/a.jpg", items=[
            ReceiptItem("青椒", "千克", Decimal(2), Decimal(4), Decimal(8), line_no=1),
            bone("31.3", "431.31", line_no=2),
        ])
        second = Receipt(day, "肉品供应商", "学生", "ORDER-100", source="/tmp/b.jpg", items=[
            ReceiptItem("青椒", "千克", Decimal(2), Decimal(4), Decimal(8), line_no=1),
            bone("24", "330.72", line_no=2),
        ])
        rows = [Draft(first, first.items[0]), Draft(first, first.items[1]),
                Draft(second, second.items[0]), Draft(second, second.items[1])]
        notices = compare_drafts(rows)
        self.assertEqual(len(notices), 1)
        message = notices[0].message
        self.assertIn("第 2 行（票内第 2 行）", message)
        self.assertIn("第 4 行（票内第 2 行）", message)
        self.assertIn("31.3", message)
        self.assertIn("330.72", message)
        self.assertNotIn("青椒 数量 2", message)
        self.assertEqual(notices[0].rows, (0, 1, 2, 3))

    def test_different_group_and_date_are_distinguished_not_conflicts(self):
        day = date(2026, 12, 3)
        student = Receipt(day, "肉品供应商", "学生", "ORDER-100", source="a.jpg",
                          items=[bone("31.3", "431.31")])
        staff = Receipt(day, "肉品供应商", "教职工", "ORDER-100", source="b.jpg",
                        items=[bone("31.3", "431.31")])
        other_day = Receipt(date(2026, 12, 4), "肉品供应商", "学生", "ORDER-100", source="c.jpg",
                            items=[bone("24", "330.72")])
        rows = [Draft(student, student.items[0]), Draft(staff, staff.items[0])]
        notices = compare_drafts(rows)
        self.assertEqual([notice.kind for notice in notices], ["different_group"])
        self.assertIn("分表不同", notices[0].message)
        self.assertEqual(blocking_conflicts(notices), [])

        rows = [Draft(student, student.items[0]), Draft(other_day, other_day.items[0])]
        notices = compare_drafts(rows)
        self.assertEqual([notice.kind for notice in notices], ["different_date"])
        self.assertIn("送货日期不同", notices[0].message)
        self.assertEqual(blocking_conflicts(notices), [])

    def test_unnumbered_identical_angle_warns_but_unnumbered_difference_never_blocks(self):
        day = date(2026, 12, 3)
        first = Receipt(day, "肉品供应商", "学生", source="a.jpg", items=[bone("31.3", "431.31")])
        same = Receipt(day, "肉品供应商", "学生", source="b.jpg", items=[bone("31.3", "431.31")])
        different = Receipt(day, "肉品供应商", "学生", source="c.jpg", items=[bone("24", "330.72")])
        notices = compare_drafts([Draft(first, first.items[0]), Draft(same, same.items[0])])
        self.assertEqual([notice.kind for notice in notices], ["reshoot"])
        self.assertEqual(blocking_conflicts(compare_drafts(
            [Draft(first, first.items[0]), Draft(different, different.items[0])])), [])

    def test_same_number_alone_or_different_supplier_is_not_enough(self):
        day = date(2026, 12, 3)
        alpha = Receipt(day, "供应商甲", "学生", "ORDER-100", source="a.jpg",
                        items=[bone("31.3", "431.31")])
        beta = Receipt(day, "供应商乙", "学生", "ORDER-100", source="b.jpg",
                       items=[bone("24", "330.72")])
        no_number = Receipt(day, "供应商甲", "学生", "", source="c.jpg",
                            items=[bone("24", "330.72")])
        self.assertEqual(compare_drafts([Draft(alpha, alpha.items[0]), Draft(beta, beta.items[0])]), [])
        self.assertEqual(compare_drafts([Draft(alpha, alpha.items[0]), Draft(no_number, no_number.items[0])]), [])


class DuplicateReviewIntegrationTests(unittest.TestCase):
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
        self.warnings = self.enterContext(patch("tkinter.messagebox.showwarning"))
        self.ask = self.enterContext(patch("tkinter.messagebox.askyesno", return_value=False))
        self.app = App(self.root, self.folder)
        self.enterContext(patch.object(self.app.store, "fetch", side_effect=OSError("mock offline")))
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

    def test_local_import_skips_8_byte_copies_and_keeps_different_angle_prompt(self):
        root = self.folder
        bases = []
        for index in range(48):
            path = root / f"ticket-{index:02d}.png"
            path.write_bytes(f"content-{index}".encode())
            bases.append(str(path))
        copies = []
        for index in range(8):
            path = root / f"copy-{index:02d}.png"
            path.write_bytes(Path(bases[index]).read_bytes())
            copies.append(str(path))
        with patch("review.recognize", side_effect=lambda f: Receipt(source=f)) as recognize:
            self.app.review.local_files(bases + copies)
            self.finish()
        self.assertEqual(recognize.call_count, 48)
        self.assertEqual(len(self.app.review.rows), 48)
        self.assertIn("8", " ".join(self.app.review.import_notices))
        self.assertIn("已跳过 8", self.app.status.get())
        self.assertTrue(all(Path(path).exists() for path in bases + copies))

        # Different bytes showing the same ticket are both kept and only prompted.
        one, two = root / "angle-one.png", root / "angle-two.png"
        one.write_bytes(b"angle one")
        two.write_bytes(b"angle two")
        day = date(2026, 12, 3)

        def from_angle(f):
            return Receipt(day, "肉品供应商", "学生", "ORDER-200", source=f,
                           items=[bone("31.3", "431.31")])

        before = len(self.app.review.rows)
        with patch("review.recognize", side_effect=from_angle):
            self.app.review.local_files([str(one), str(two)])
            self.finish()
        self.assertEqual(len(self.app.review.rows), before + 2)
        kinds = [notice.kind for notice in self.app.review.notices]
        self.assertIn("reshoot", kinds)
        self.assertIn("疑似重拍", self.app.review.summary.get())
        self.assertEqual([d.receipt.source for d in self.app.review.rows[-2:]], [str(one.resolve()), str(two.resolve())])

    def test_deepseek_skips_8_copies_but_allows_explicit_re_review(self):
        root = self.folder
        bases = []
        for index in range(48):
            path = root / f"ds-{index:02d}.png"
            path.write_bytes(f"deepseek-content-{index}".encode())
            bases.append(str(path))
        copies = []
        for index in range(8):
            path = root / f"ds-copy-{index:02d}.png"
            path.write_bytes(Path(bases[index]).read_bytes())
            copies.append(str(path))
        day = date(2026, 12, 3)

        def recognize(source, key):
            return Receipt(day, "供应商", "学生", f"NUM-{Path(source).stem}", source=source,
                           items=[ReceiptItem("面包", "袋", Decimal(1), Decimal(4), Decimal(4), line_no=1)])

        self.app.deepseek_key = "synthetic-test-key"
        self.ask.side_effect = [True]
        with patch("review.recognize_deepseek", side_effect=recognize) as remote:
            self.app.review.deepseek_batch(bases + copies)
            self.finish()
        self.assertEqual(remote.call_count, 48)
        self.assertEqual(self.ask.call_count, 1)
        self.assertIn("48 张", self.ask.call_args.args[1])
        self.assertEqual(len(self.app.review.rows), 48)
        self.assertIn("已跳过 8", self.app.status.get())
        self.assertIn("8", " ".join(self.app.review.import_notices))
        self.assertTrue(all(Path(path).exists() for path in bases + copies))

        # An already imported photo can still be explicitly re-recognized for review.
        source = self.app.review.rows[0].receipt.source
        self.app.review.refresh()
        self.app.review.tree.selection_set("0")
        self.ask.reset_mock()
        self.ask.side_effect = None
        self.ask.return_value = True
        with (
            patch("review.recognize_deepseek", side_effect=recognize) as recheck,
            patch("review.review_suggestion", return_value=None),
        ):
            self.app.review.deepseek_selected()
            self.finish()
        self.assertEqual([call.args[0] for call in recheck.call_args_list], [source])
        self.assertEqual(self.ask.call_count, 1)
        self.assertNotIn("已跳过", self.app.status.get())

    def test_conflict_blocks_batch_review_and_export_until_explicit_confirmation(self):
        day = date(2026, 12, 3)
        first = Receipt(day, "点心店", "学生", "ORDER-300", source=str(self.folder / "a.png"),
                        items=[ReceiptItem("面包", "袋", Decimal(2), Decimal(4), Decimal(8), line_no=1)])
        second = Receipt(day, "点心店", "学生", "ORDER-300", source=str(self.folder / "b.png"),
                         items=[ReceiptItem("面包", "袋", Decimal(3), Decimal(4), Decimal(12), line_no=1)])
        review = self.app.review
        review.append(first)
        review.append(second)
        review.refresh()
        self.assertEqual([notice.kind for notice in review.notices], ["conflict"])
        self.assertIn("同号冲突", review.summary.get())
        self.assertIn("不自动相加", review.summary.get())
        review.select_all()

        self.ask.return_value = False
        review.batch_review()
        dialog = next(w for w in self.root.winfo_children()
                      if isinstance(w, tk.Toplevel) and w.title().startswith("批量核对"))
        accept = next(w for w in descendants(dialog) if isinstance(w, ttk.Button)
                      and w.cget("text") == "确认可核对行")
        self.assertTrue(accept.instate(["disabled"]))
        self.assertEqual([row.confirmed for row in review.rows], [False, False])
        self.assertIn("同号冲突", self.ask.call_args.args[1])
        dialog.destroy()

        self.ask.return_value = True
        review.batch_review()
        dialog = next(w for w in self.root.winfo_children()
                      if isinstance(w, tk.Toplevel) and w.title().startswith("批量核对"))
        accept = next(w for w in descendants(dialog) if isinstance(w, ttk.Button)
                      and w.cget("text") == "确认可核对行")
        self.assertTrue(accept.instate(["!disabled"]))
        accept.invoke()
        self.assertEqual([row.confirmed for row in review.rows], [True, True])
        self.assertEqual([row.result.total for row in review.rows], [Decimal(8), Decimal(12)])
        self.assertEqual(len(review.rows), 2)

        target = self.folder / "冲突导出.xlsx"
        self.ask.return_value = False
        with patch("review.filedialog.asksaveasfilename", return_value=str(target)) as save:
            review.export()
        save.assert_not_called()
        self.assertIn("取消", self.app.status.get())

        self.ask.return_value = True
        with patch("review.filedialog.asksaveasfilename", return_value=str(target)) as save:
            review.export()
            self.finish()
        save.assert_called_once()
        self.assertTrue(target.exists())
        self.assertIn("同号冲突", self.ask.call_args.args[1])
        book = load_workbook(target)
        try:
            sheet = book["学生"]
            self.assertEqual((sheet["D4"].value, sheet["D5"].value), ("面包", "面包"))
        finally:
            book.close()


if __name__ == "__main__":
    unittest.main()

"""Export a mixed batch through the main review action without confirming its drafts."""

import tempfile
import unittest
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from openpyxl import load_workbook

from ledger import DEFAULT_RULES, MarketQuote, evaluate
from prices import Bulletin, PriceRow
from receipt import Receipt, ReceiptItem
from review import Draft, Review


class DraftExportTests(unittest.TestCase):
    def test_manual_auto_pending_and_unassigned_rows_share_one_export(self):
        day = date(2026, 12, 3)
        school = Receipt(day, "学校供应商", "学生")
        staff = Receipt(day, "学校供应商", "教职工")
        unknown = Receipt(day, "学校供应商", "")
        onion = ReceiptItem("小葱", "斤", D(2), D("3.31"), D("6.62"))
        bread = ReceiptItem("面包", "袋", D(1), D(3), D(3))
        retail = MarketQuote(D(10), "元/公斤", "菜场价签")
        e = evaluate(onion, school.supplier, "蔬菜", DEFAULT_RULES, retail_quote=retail)
        rows = [
            Draft(school, onion, "蔬菜", e, "人工备注", confirmed=True, retail_quote=retail),
            Draft(school, onion),
            Draft(staff, ReceiptItem("饼干", "盒", D(2), None, None)),
            Draft(unknown, bread),
        ]
        official = "https://fgw.nantong.gov.cn/ntsfgw/zfspjg/content/test.html"
        bulletin = Bulletin(date(2026, 12, 2), official, (PriceRow("小葱", "新鲜一级", "元/斤", D(5)),))
        review = Review.__new__(Review)
        review.app = SimpleNamespace(root=None, busy=False, rules=DEFAULT_RULES, by_delivery={day: bulletin},
                                     store=Mock(), run=lambda title, work, done: done(work()))
        review.grid = Mock()
        review.grid.commit.return_value = True
        review.rows = rows
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "统计表.xlsx"
            with (
                patch("review.filedialog.asksaveasfilename", return_value=str(target)),
                patch("review.messagebox.showinfo") as done,
                patch("review.messagebox.showwarning") as blocked,
            ):
                review.export()
            blocked.assert_not_called()
            review.grid.commit.assert_called_once()
            self.assertIn("4 行，其中 2 行待核", done.call_args.args[1])
            self.assertEqual([d.confirmed for d in rows], [True, False, False, False])
            book = load_workbook(target)
            try:
                self.assertEqual(book.sheetnames, ["学生", "教职工", "待分表"])
                students, staff_sheet, unsorted = book.worksheets
                self.assertEqual(students["O4"].value, "已人工核对")
                self.assertEqual(students["N4"].value, "人工备注")
                self.assertEqual(students["F4"].value, 5)
                self.assertIsNone(students["F4"].hyperlink)
                self.assertEqual(students["F4"].comment.text, retail.description())
                self.assertEqual(students["O5"].value, "自动核价（未人工核对）")
                self.assertEqual(students["F5"].hyperlink.target, official)
                self.assertIn("MAX(0", students["M5"].value)
                self.assertIsNone(students["P5"].value)
                self.assertEqual(students["Q5"].value, 6.62)
                for sheet in (staff_sheet, unsorted):
                    self.assertEqual(sheet["O4"].value, "待核（未人工核对）")
                    self.assertEqual(sheet["I4"].value, "待核")
                    self.assertTrue(sheet["P4"].value)
                    self.assertIsNone(sheet["M4"].value)
                    self.assertIsNone(sheet["L4"].value)
                    self.assertIsNone(sheet["N4"].value)
                self.assertIsNone(staff_sheet["H4"].value)
                self.assertEqual(unsorted["D4"].value, "面包")
                self.assertEqual(unsorted["Q4"].value, 3)
            finally:
                book.close()

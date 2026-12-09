"""Export a mixed batch through the main review action without confirming its drafts."""

import tempfile
import unittest
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from openpyxl import load_workbook

from app import App
from ledger import DEFAULT_RULES, MarketQuote, RetailQuote, evaluate
from prices import Bulletin, PriceRow
from receipt import Receipt, ReceiptItem
from review import Draft, Review


class DraftExportTests(unittest.TestCase):
    def test_new_official_apple_price_replaces_confirmed_retail_quote_in_list_and_excel(self):
        day = date(2026, 12, 3)
        ticket = Receipt(day, "福汇", "学生")
        apple = ReceiptItem("红富士苹果", "斤", D(2), D(7), D(14))
        jujube = ReceiptItem("冬枣", "斤", D(1), D(8), D(8))
        quote = RetailQuote(D(20), "元/公斤")
        old = Bulletin(date(2026, 12, 1), "https://fgw.nantong.gov.cn/previous.html",
                       (PriceRow("西红柿", "一级", "元/500克", D(3)),))
        current = Bulletin(date(2026, 12, 2), "https://fgw.nantong.gov.cn/current.html",
                           (PriceRow("苹果", "红富士一级，直径75-80mm", "元/500克", D("7.96")),))
        review = Review.__new__(Review)
        app = SimpleNamespace(root=None, by_delivery={day: old}, review=review, store=Mock(),
                              rules=DEFAULT_RULES, refresh_cache=Mock(), active=None,
                              active_delivery=None,
                              run=lambda _title, work, done: done(work()))
        review.app = app
        review.grid = Mock()
        review.rows = [review.batch_line(Draft(ticket, item, retail_quote=quote), "福汇水果")
                       for item in (apple, jujube)]
        self.assertEqual(review.rows[0].result.market_price, D(10))
        visible = []
        review.refresh = lambda: visible.append(review.preview_line(review.rows[0])[0].result.market_price)
        app.store.cached_for_delivery.return_value = current
        App.sync_price_cache(app, {day: old})
        self.assertEqual(visible[-1], D("7.96"))
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "水果.xlsx"
            with patch("review.filedialog.asksaveasfilename", return_value=str(target)), patch("review.messagebox.showinfo"):
                review.export()
            book = load_workbook(target)
            try:
                sheet = book["学生"]
                self.assertEqual(sheet["F4"].value, 7.96)
                self.assertEqual(sheet["F4"].hyperlink.target, current.url)
                self.assertIsNone(sheet["F4"].comment)
                self.assertEqual(sheet["F5"].value, 10)
                self.assertIsNone(sheet["F5"].hyperlink)
                self.assertIn("大润发优鲜", sheet["F5"].comment.text)
            finally:
                book.close()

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
                self.assertEqual(students.max_column, 14)
                self.assertIn("核对状态：已人工核对", students["D4"].comment.text)
                self.assertIn("票面金额：6.62", students["D4"].comment.text)
                self.assertEqual(students["N4"].value, "人工备注")
                self.assertEqual(students["F4"].value, 5)
                self.assertIsNone(students["F4"].hyperlink)
                self.assertEqual(students["F4"].comment.text, retail.description())
                self.assertIn("核对状态：自动核价（未人工核对）", students["D5"].comment.text)
                self.assertIn("票面金额：6.62", students["D5"].comment.text)
                self.assertNotIn("待核原因：", students["D5"].comment.text)
                self.assertEqual(students["F5"].hyperlink.target, official)
                self.assertIn("MAX(0", students["M5"].value)
                self.assertIsNone(students["N5"].value)
                for sheet in (staff_sheet, unsorted):
                    self.assertIn("核对状态：待核（未人工核对）", sheet["D4"].comment.text)
                    self.assertIn("待核原因：", sheet["D4"].comment.text)
                    self.assertEqual(sheet["I4"].value, "待核")
                    self.assertIsNone(sheet["M4"].value)
                    self.assertIsNone(sheet["L4"].value)
                    self.assertIsNone(sheet["N4"].value)
                self.assertIsNone(staff_sheet["H4"].value)
                self.assertEqual(unsorted["D4"].value, "面包")
                self.assertIn("票面金额：3", unsorted["D4"].comment.text)
                self.assertFalse(unsorted.sheet_view.tabSelected)
                self.assertEqual(
                    (students.print_area, staff_sheet.print_area, unsorted.print_area),
                    ("'学生'!$A$1:$N$5", "'教职工'!$A$1:$N$4", "'待分表'!$A$1:$N$4"),
                )
            finally:
                book.close()

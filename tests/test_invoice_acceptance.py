"""T7: independent integration acceptance for import, pricing, edit, reopen and export.

Only synthetic tickets, mocked AI responses, temporary databases and local temporary
workbooks are used. No business module is modified by this file.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import time
import tkinter as tk
import unittest
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

from openpyxl import load_workbook

from app import App
from ledger import DEFAULT_RULES, FACE_VALUE_RULE, MarketQuote, RetailQuote, evaluate
from prices import Bulletin, PriceRow, SYNC_ROOT
from receipt import Receipt, ReceiptItem, Token, labeled_date, parse_tokens
from review import Draft, Editor
from test_discount_evidence import table_tokens
from test_import_price_jobs import make_bulletin as job_bulletin, receipts_for
from test_market_consistency import FIVE, URL, bulletin

T0 = 1_000_000
BASE = "https://fgw.nantong.gov.cn/ntsfgw/zfspjg/content/"


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


def official_link(day):
    return BASE + f"{day.isoformat()}.html"


def market_html(day, price):
    title = f"{day.year}年{day.month}月{day.day}日南通市区部分市场主副食品价格"
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>{title} - 市发改委</title></head>
        <body><h1>{title}</h1><table><tbody>
        <tr><th>商品</th><th>规格/等级</th><th>计量单位</th><th>平均价</th></tr>
        <tr><td>鲜猪肉</td><td>五花肉</td><td>元/500克</td><td>{price}</td></tr>
        </tbody></table></body></html>""".encode()


def metadata_url(day):
    return f"{SYNC_ROOT}days/{day.isoformat()}.json"


def sync_metadata(target, published, raw):
    return json.dumps({
        "schema": 1,
        "target": target.isoformat(),
        "published": published.isoformat(),
        "source_url": official_link(published),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }, ensure_ascii=False).encode()


def article_url(raw):
    return f"{SYNC_ROOT}articles/{hashlib.sha256(raw).hexdigest()}.html"


def ticket_tokens(date_text):
    tokens = table_tokens(
        [["鲜猪肉", "五花肉", "斤", "2", "10", "20"]],
        ["商品名", "规格", "单位", "数量", "单价", "金额"],
    )
    result = []
    for token in tokens:
        if token.text.startswith("配送时间："):
            if date_text is None:
                continue
            token = Token(token.x, token.y, token.width, token.height, date_text, token.confidence)
        result.append(token)
    return result


def fresh_pork_receipt(day, *, price="10.00", quantity="2"):
    amount = (D(quantity) * D(price)).quantize(D(".01"))
    item = ReceiptItem("鲜猪肉", "斤", D(quantity), D(price), amount, spec="五花肉", line_no=1)
    return Receipt(day, "苏食", "学生", f"NO-{day}", items=[item])


class InvoiceAcceptanceBase(unittest.TestCase):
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

        def hidden(window, *args, **kwargs):
            original_init(window, *args, **kwargs)
            window.withdraw()

        self.enterContext(patch.object(tk.Toplevel, "__init__", hidden))
        self.errors = self.enterContext(patch("tkinter.messagebox.showerror"))
        self.infos = self.enterContext(patch("tkinter.messagebox.showinfo"))
        self.warnings = self.enterContext(patch("tkinter.messagebox.showwarning"))
        self.ask = self.enterContext(patch("tkinter.messagebox.askyesno", return_value=True))
        self.app = App(self.root, self.folder)
        self.review = self.app.review

    def close(self):
        try:
            for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
                self.root.after_cancel(timer)
            self.root.destroy()
        except tk.TclError:
            pass

    def finish(self, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if not self.app.busy and not self.app.price_jobs.active:
                self.root.update()
                if not self.app.busy and not self.app.price_jobs.active:
                    break
            time.sleep(0.005)
        self.assertFalse(self.app.busy, "worker did not finish")
        self.assertFalse(self.app.price_jobs.active, "price jobs did not finish")
        self.assertFalse(self.errors.called, self.errors.call_args_list)

    def wait_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return True
            time.sleep(0.005)
        return predicate()

    def export_to(self, name):
        target = self.folder / name
        with patch("review.filedialog.asksaveasfilename", return_value=str(target)):
            self.review.export()
            self.finish()
        self.assertTrue(target.exists(), f"missing export {target}")
        book = load_workbook(target)
        self.addCleanup(book.close)
        return book

    def photo(self, name, content=None):
        path = self.folder / name
        path.write_bytes((content or name).encode())
        return path


class DateAndPriceImportAcceptanceTests(InvoiceAcceptanceBase):
    def test_delivery_dates_valid_invalid_missing_same_day_and_cross_day(self):
        for day_number in (25, 28, 29, 30, 31):
            expected = date(2026, 12, day_number)
            for text in (
                f"配送时间：2026-12-{day_number:02d}",
                f"配送时间：2026-12-{day_number:02d}~2026-12-{day_number:02d}",
            ):
                with self.subTest(text=text):
                    self.assertEqual(labeled_date(text, foreground=True), expected)
                    parsed = parse_tokens(ticket_tokens(text))
                    self.assertEqual(parsed.date, expected)
                    self.assertEqual((parsed.items[0].name, parsed.items[0].spec), ("鲜猪肉", "五花肉"))

        for text, reason in (
            ("配送时间：2026-02-30", "invalid"),
            ("配送时间：2026-12-29~2026-12-30", "cross-day"),
            ("配送时间：2026-12-29~", "open range"),
        ):
            with self.subTest(case=reason):
                self.assertIsNone(labeled_date(text, foreground=True))
                self.assertIsNone(parse_tokens(ticket_tokens(text)).date)
        missing = parse_tokens(ticket_tokens(None))
        self.assertIsNone(missing.date)

    def test_import_fetches_previous_natural_day_and_only_verified_gap_falls_back(self):
        deliveries = [date(2026, 12, day) for day in (25, 28, 29, 30, 31)]
        prices = {
            date(2026, 12, 24): "14.60",
            date(2026, 12, 25): "14.65",
            date(2026, 12, 28): "14.70",
            date(2026, 12, 29): "14.75",
            date(2026, 12, 30): "14.88",
        }
        published_for = {
            date(2026, 12, 24): date(2026, 12, 24),
            date(2026, 12, 27): date(2026, 12, 25),
            date(2026, 12, 28): date(2026, 12, 28),
            date(2026, 12, 29): date(2026, 12, 29),
            date(2026, 12, 30): date(2026, 12, 30),
        }
        responses = {}
        for target, published in published_for.items():
            raw = market_html(published, prices[published])
            responses[metadata_url(target)] = sync_metadata(target, published, raw)
            responses[article_url(raw)] = raw
        requested = []

        def serve(url, limit, accept, **kwargs):
            requested.append(url)
            return responses[url]

        receipts = [fresh_pork_receipt(day) for day in deliveries]
        missing_receipt = Receipt(None, "苏食", "学生", "NO-MISSING", items=[
            ReceiptItem("鲜猪肉", "斤", D(2), D(10), D(20), spec="五花肉", line_no=1)])
        files = [str(self.photo(f"day-{i}.png")) for i in range(len(receipts) + 1)]
        with patch("review.recognize", side_effect=[*receipts, missing_receipt]), \
             patch("prices._utc_epoch", return_value=T0), \
             patch("prices._sync_get", side_effect=serve), \
             patch("prices._http_bulletin", side_effect=AssertionError("unexpected fallback")), \
             patch.object(self.app.store, "fetch", wraps=self.app.store.fetch) as fetch:
            self.review.local_files(files)
            self.finish()

        self.assertEqual(sorted(call.args[0] for call in fetch.call_args_list), deliveries)
        metadata = {url for url in requested if "/days/" in url}
        self.assertEqual(metadata, {metadata_url(target) for target in published_for})
        self.assertNotIn(metadata_url(date(2026, 12, 31)), metadata)
        self.assertIn("缺少送货日期", self.app.price_job_summary.get())
        self.assertEqual(len(self.review.rows), 6)

        used = {day: self.app.by_delivery[day].date for day in deliveries}
        self.assertEqual(used, {
            date(2026, 12, 25): date(2026, 12, 24),
            date(2026, 12, 28): date(2026, 12, 25),
            date(2026, 12, 29): date(2026, 12, 28),
            date(2026, 12, 30): date(2026, 12, 29),
            date(2026, 12, 31): date(2026, 12, 30),
        })
        self.assertNotEqual(used[date(2026, 12, 31)], date(2026, 12, 31))
        self.assertEqual(self.app.price_jobs.jobs[date(2026, 12, 28)].published, date(2026, 12, 25))
        self.assertEqual(self.app.price_jobs.jobs[date(2026, 12, 31)].published, date(2026, 12, 30))

        by_day = {row.receipt.date: row for row in self.review.rows if row.receipt.date}
        fallback, fallback_reason = self.review.preview_line(by_day[date(2026, 12, 28)])
        self.assertEqual(fallback_reason, "")
        self.assertFalse(fallback.confirmed)
        self.assertEqual(
            (fallback.result.market_price, fallback.result.limit, fallback.result.status,
             fallback.official_url),
            (D("14.65"), D("11.5735"), "√", official_link(date(2026, 12, 25))),
        )
        latest, latest_reason = self.review.preview_line(by_day[date(2026, 12, 31)])
        self.assertEqual(latest_reason, "")
        self.assertFalse(latest.confirmed)
        self.assertEqual(
            (latest.result.market_price, latest.result.limit, latest.result.status,
             latest.official_url),
            (D("14.88"), D("11.7552"), "√", official_link(date(2026, 12, 30))),
        )
        missing_row = next(row for row in self.review.rows if row.receipt.date is None)
        missing_display, missing_reason = self.review.preview_line(missing_row)
        self.assertIn("请补全送货日期", missing_reason)
        self.assertIsNone(missing_display.result.market_price)
        self.assertNotIn(date.today(), self.app.by_delivery)

    def test_offline_retry_reference_never_fakes_official_and_excess_is_049(self):
        day = date(2026, 12, 31)
        item = ReceiptItem("鲜猪肉", "斤", D(2), D(12), D(24), reference=D("14.88"),
                           spec="五花肉", reference_unit="斤", line_no=1)
        receipt = Receipt(day, "苏食", "学生", "NO-OFFLINE", items=[item])
        official = bulletin(FIVE, published=date(2026, 12, 30), url=URL)
        photo = self.photo("offline.png")
        with patch("review.recognize", return_value=receipt), \
             patch.object(self.app.store, "fetch", side_effect=[OSError("模拟离线"), official]):
            self.review.local_files([str(photo)])
            self.finish()

            job = self.app.price_jobs.jobs[day]
            self.assertEqual(job.status, "失败")
            self.assertIn("模拟离线", job.error)
            self.assertNotIn(day, self.app.by_delivery)
            row = self.review.rows[0]
            display, reason = self.review.preview_line(row)
            self.assertIn("缺少公示", reason)
            self.assertIsNone(display.result.market_price)
            self.assertIsNone(display.result.excess)
            self.assertEqual(display.result.status, "待核")
            self.assertEqual(display.official_url, "")
            self.assertEqual((row.item.reference, row.item.reference_unit), (D("14.88"), "斤"))

            book = self.export_to("离线待核.xlsx")
            sheet = book["学生"]
            self.assertIsNone(sheet["F4"].value)
            self.assertIsNone(sheet["F4"].hyperlink)
            self.assertEqual(sheet["I4"].value, "待核")
            self.assertIsNone(sheet["L4"].value)
            self.assertIsNone(sheet["M4"].value)
            self.assertEqual((sheet["H4"].value, sheet["J4"].value), (12, 2))
            comment = sheet["D4"].comment.text
            self.assertIn("核对状态：待核（未人工核对）", comment)
            self.assertIn("待核原因：", comment)
            self.assertNotIn("市场价来源：", comment)
            self.assertNotIn(URL, comment)

            self.app.price_job_retry.invoke()
            self.finish()

        job = self.app.price_jobs.jobs[day]
        self.assertEqual((job.status, job.published), ("已获取", date(2026, 12, 30)))
        self.assertEqual(self.app.by_delivery[day], official)
        row = self.review.rows[0]
        display, reason = self.review.preview_line(row)
        self.assertEqual(reason, "")
        self.assertFalse(display.confirmed)
        self.assertEqual(
            (display.result.market_price, display.result.limit, display.result.status,
             display.result.excess, display.official_url),
            (D("14.88"), D("11.7552"), "×", D("0.49"), URL),
        )
        book = self.export_to("离线恢复.xlsx")
        sheet = book["学生"]
        self.assertEqual(sheet["F4"].value, 14.88)
        self.assertEqual(sheet["F4"].hyperlink.target, URL)
        self.assertEqual(sheet["E4"].value, 0.79)
        self.assertIn("E4*F4", sheet["G4"].value)
        self.assertIn("ROUND(H4*J4,2)", sheet["K4"].value)
        self.assertIn("ROUND(MAX(0,H4-G4)*J4,2)", sheet["M4"].value)
        self.assertIn('"√"', sheet["I4"].value)
        self.assertIn('"×"', sheet["I4"].value)
        comment = sheet["D4"].comment.text
        self.assertIn("核对状态：自动核价（未人工核对）", comment)
        self.assertIn("市场价来源：" + URL, comment)
        self.assertNotIn("待核原因：", comment)


class PendingAndRuleAcceptanceTests(InvoiceAcceptanceBase):
    def test_unknown_cut_multiple_candidates_and_incompatible_unit_stay_pending(self):
        d1, d2, d3 = date(2026, 12, 29), date(2026, 12, 30), date(2026, 12, 31)
        self.app.by_delivery[d1] = bulletin(FIVE, published=date(2026, 12, 28))
        self.app.by_delivery[d2] = bulletin(
            FIVE, PriceRow("鲜猪肉", "五花肉", "元/500克", D("15.88")),
            published=date(2026, 12, 29),
        )
        self.app.by_delivery[d3] = bulletin(
            PriceRow("鲜猪肉", "五花肉", "元/袋", D("14.88")), published=date(2026, 12, 30))
        receipts = [
            Receipt(d1, "苏食", "学生", items=[ReceiptItem(
                "带皮五花肉F", "斤", D(1), D(10), D(10), reference=D("14.88"),
                reference_unit="斤", line_no=1)]),
            Receipt(d2, "苏食", "学生", items=[ReceiptItem(
                "鲜猪肉", "斤", D(1), D(10), D(10), spec="五花肉", line_no=1)]),
            Receipt(d3, "苏食", "学生", items=[ReceiptItem(
                "鲜猪肉", "斤", D(1), D(10), D(10), spec="五花肉", line_no=1)]),
        ]
        self.review.rows = [Draft(r, r.items[0]) for r in receipts]
        self.review.refresh()
        needles = ("带皮", "多个", "单位")
        for row, needle in zip(self.review.rows, needles):
            with self.subTest(needle=needle):
                display, reason = self.review.preview_line(row)
                self.assertIn(needle, reason)
                self.assertIsNone(display.result.market_price)
                self.assertIsNone(display.result.excess)
                self.assertEqual(display.result.status, "待核")
                self.assertEqual(display.official_url, "")
                self.assertFalse(display.confirmed)
        book = self.export_to("待核三类.xlsx")
        sheet = book["学生"]
        for n, (name, needle) in enumerate(zip(
                ("带皮五花肉F", "鲜猪肉", "鲜猪肉"), needles), start=4):
            with self.subTest(row=n, needle=needle):
                self.assertEqual(sheet[f"D{n}"].value, name)
                self.assertIsNone(sheet[f"F{n}"].value)
                self.assertIsNone(sheet[f"F{n}"].hyperlink)
                self.assertEqual(sheet[f"I{n}"].value, "待核")
                self.assertIsNone(sheet[f"L{n}"].value)
                self.assertIsNone(sheet[f"M{n}"].value)
                comment = sheet[f"D{n}"].comment.text
                self.assertIn("核对状态：待核（未人工核对）", comment)
                self.assertIn("待核原因：", comment)
                self.assertIn(needle, comment)
                self.assertNotIn("市场价来源：", comment)

    def test_beef_milk_face_value_and_fruit_public_price_precedence(self):
        day = date(2026, 12, 31)
        beef = PriceRow("鲜牛肉", "腱子肉", "元/500克", D("54"))
        apple = PriceRow("苹果", "红富士一级，直径75-80mm", "元/500克", D("7.96"))
        self.app.by_delivery[day] = Bulletin(
            date(2026, 12, 30), URL, (FIVE, beef, apple))

        beef_row = Receipt(day, "苏食", "学生", items=[
            ReceiptItem("牛腱", "斤", D(2), D("42.12"), D("84.24"), line_no=1)])
        milk_row = Receipt(day, "月日源", "学生", items=[
            ReceiptItem("一鸣鲜牛奶200ml/瓶", "瓶", D(1), D("2.50"), D("2.50"), line_no=1)])
        face_row = Receipt(day, "天天", "学生", items=[
            ReceiptItem("面包", "袋", D(2), D(3), D(6), line_no=1)])
        for receipt in (beef_row, milk_row, face_row):
            self.review.append(receipt)
        self.review.refresh()

        row = self.review.rows[0]
        display, reason = self.review.preview_line(row)
        self.assertEqual(reason, "")
        self.assertEqual((display.rule, display.result.ratio, display.result.market_price,
                          display.result.limit, display.result.status, display.result.excess,
                          display.official_url),
                         ("牛肉", D("0.78"), D("54"), D("42.12"), "√", D("0.00"), URL))
        self.assertFalse(display.confirmed)

        row = self.review.rows[1]
        display, reason = self.review.preview_line(row)
        self.assertEqual(reason, "")
        self.assertEqual((display.rule, display.result.ratio, display.result.market_price,
                          display.result.limit, display.result.status, display.result.excess),
                         ("月日源牛奶", None, None, D("2.18"), "×", D("0.32")))

        row = self.review.rows[2]
        display, reason = self.review.preview_line(row)
        self.assertEqual(reason, "")
        self.assertEqual((display.rule, display.result.ratio, display.result.market_price,
                          display.result.total, display.result.status, display.result.excess),
                         (FACE_VALUE_RULE, None, None, D("6"), "√", D("0.00")))

        fruit_receipt = Receipt(day, "福汇", "学生", items=[
            ReceiptItem("红富士苹果", "公斤", D(2), D(14), D(28), line_no=1)])
        fruit_draft = Draft(fruit_receipt, fruit_receipt.items[0],
                            retail_quote=RetailQuote(D(8), "元/公斤"))
        fruit_display, fruit_reason = self.review.preview_line(fruit_draft)
        self.assertEqual(fruit_reason, "")
        self.assertEqual((fruit_display.result.market_price, fruit_display.result.limit,
                          fruit_display.result.excess, fruit_display.official_url),
                         (D("7.96"), D("6.368"), D("2.53"), URL))
        self.assertIsNone(fruit_display.retail_quote)
        confirmed = self.review.batch_line(fruit_draft, "福汇水果")
        self.assertTrue(confirmed.confirmed)
        self.assertEqual(confirmed.official_url, URL)
        self.assertIsNone(confirmed.retail_quote)

        book = self.export_to("规则边界.xlsx")
        sheet = book["学生"]
        self.assertEqual(sheet["E4"].value, 0.78)
        self.assertEqual(sheet["F4"].value, 54)
        self.assertIn("E4*F4", sheet["G4"].value)
        self.assertEqual(sheet["H4"].value, 42.12)
        self.assertIn("ROUND(H4*J4,2)", sheet["K4"].value)
        self.assertIn("ROUND(MAX(0,H4-G4)*J4,2)", sheet["M4"].value)
        self.assertIn("核价规则：牛肉", sheet["D4"].comment.text)
        self.assertIn("核对状态：自动核价（未人工核对）", sheet["D4"].comment.text)
        self.assertIn("市场价来源：" + URL, sheet["D4"].comment.text)

        self.assertIsNone(sheet["E5"].value)
        self.assertIsNone(sheet["F5"].value)
        self.assertEqual(sheet["G5"].value, 2.18)
        self.assertEqual(sheet["H5"].value, 2.5)
        self.assertIn("核价规则：月日源牛奶", sheet["D5"].comment.text)
        self.assertNotIn("市场价来源：", sheet["D5"].comment.text)

        self.assertIsNone(sheet["E6"].value)
        self.assertIsNone(sheet["F6"].value)
        self.assertIn("ISNUMBER(K6)", sheet["G6"].value)
        self.assertEqual(sheet["K6"].value, 6)
        self.assertIn("核价规则：" + FACE_VALUE_RULE, sheet["D6"].comment.text)


class HumanReviewAndExportAcceptanceTests(InvoiceAcceptanceBase):
    def test_discount_72_cannot_override_system_79_reminds_and_confirm_records_both(self):
        tokens = table_tokens(
            [["鲜猪肉", "五花肉", "斤", "2", "12", "24"]],
            ["商品名", "规格", "单位", "数量", "单价", "金额"],
            notes=["发改委14.88元/斤猪肉72%"],
        )
        receipt = parse_tokens(tokens)
        self.assertEqual((receipt.date, receipt.group), (date(2026, 11, 17), "学生"))
        item = receipt.items[0]
        self.assertEqual(
            (item.discount, item.discount_source, item.spec, item.reference),
            (D("0.72"), "备注", "五花肉", D("14.88")),
        )
        self.review.append(receipt)
        self.app.by_delivery[receipt.date] = bulletin(
            FIVE, published=date(2026, 11, 16), url=URL)
        self.review.refresh()

        display, reason = self.review.preview_line(self.review.rows[0])
        self.assertIn("票面 72%，系统 79%，请复核", reason)
        self.assertEqual(display.result.ratio, D("0.79"))
        self.assertEqual(display.result.limit, D("11.7552"))
        self.assertEqual(display.result.market_price, D("14.88"))
        self.assertEqual(display.result.status, "待核")
        self.assertIsNone(display.result.excess)
        self.assertFalse(display.confirmed)
        self.assertEqual((display.item.discount, display.item.discount_source), (D("0.72"), "备注"))

        book = self.export_to("折扣待确认.xlsx")
        sheet = book["学生"]
        self.assertEqual(sheet["E4"].value, 0.79)
        self.assertEqual(sheet["F4"].value, 14.88)
        self.assertIn("E4*F4", sheet["G4"].value)
        self.assertEqual(sheet["I4"].value, "待核")
        self.assertIsNone(sheet["L4"].value)
        self.assertIsNone(sheet["M4"].value)
        comment = sheet["D4"].comment.text
        self.assertIn("票面折扣率：72%（备注）", comment)
        self.assertIn("采用系统系数：79%", comment)
        self.assertIn("核对状态：待核（未人工核对）", comment)
        self.assertIn("待核原因：", comment)
        self.assertIn("票面 72%，系统 79%，请复核", comment)

        editor = Editor(self.review, 0)
        self.assertEqual(editor.value("rule"), "猪产品")
        self.assertEqual(editor.preview.get(), "票面 72%，系统 79%，请复核")
        self.ask.return_value = False
        editor.calculate(True)
        self.assertFalse(self.review.rows[0].confirmed)
        self.ask.return_value = True
        editor.calculate(True)
        self.assertFalse(editor.win.winfo_exists())
        self.assertIn("票面 72%，系统 79%，请复核", self.ask.call_args.args[1])

        line = self.review.rows[0]
        self.assertTrue(line.confirmed)
        self.assertEqual(
            (line.result.ratio, line.result.limit, line.result.market_price,
             line.result.status, line.result.excess),
            (D("0.79"), D("11.7552"), D("14.88"), "×", D("0.49")),
        )
        self.assertEqual((line.item.discount, line.item.discount_source), (D("0.72"), "备注"))
        shown, why = self.review.preview_line(line)
        self.assertTrue(shown.confirmed)
        self.assertEqual(why, "")

        book = self.export_to("折扣已确认.xlsx")
        sheet = book["学生"]
        self.assertEqual(sheet["E4"].value, 0.79)
        self.assertEqual(sheet["F4"].value, 14.88)
        self.assertIn("ROUND(MAX(0,H4-G4)*J4,2)", sheet["M4"].value)
        comment = sheet["D4"].comment.text
        self.assertIn("票面折扣率：72%（备注）", comment)
        self.assertIn("采用系统系数：79%", comment)
        self.assertIn("核对状态：已人工核对", comment)
        self.assertNotIn("待核原因：", comment)
        self.assertIn("市场价来源：" + URL, comment)

    def test_manual_official_selection_unit_conversion_reopen_and_export(self):
        day = date(2026, 12, 31)
        self.app.by_delivery[day] = bulletin(FIVE, published=date(2026, 12, 30))
        item = ReceiptItem("带皮五花肉F", "公斤", D(5), D("21.26"), D("106.30"), line_no=1)
        self.review.append(Receipt(day, "苏食", "学生", items=[item]))
        self.review.refresh()
        display, reason = self.review.preview_line(self.review.rows[0])
        self.assertIn("带皮", reason)
        self.assertIsNone(display.result.market_price)
        self.assertIn("待核", display.result.status)

        editor = Editor(self.review, 0)
        self.assertEqual(editor.value("rule"), "猪产品")
        self.assertEqual(editor.choice.get(), "暂不采用公示品种")
        self.assertTrue(any(row.price == D("14.88") for row in editor.options.values()))
        editor.choose_official()
        picker = next(w for w in editor.win.winfo_children() if isinstance(w, tk.Toplevel))
        controls = list(descendants(picker))
        next(w for w in controls if isinstance(w, ttk.Entry)).insert(0, "五花肉")
        next(w for w in controls if isinstance(w, ttk.Button)
             and w["text"] == "采用所选品种").invoke()
        editor.calculate(True)
        self.assertFalse(editor.win.winfo_exists())

        row = self.review.rows[0]
        self.assertTrue(row.confirmed)
        self.assertEqual(
            (row.result.market_price, row.result.ratio, row.result.limit,
             row.result.price, row.result.quantity, row.result.total,
             row.result.status, row.result.excess, row.official_url),
            (D("14.88"), D(".79"), D("11.7552"), D("10.63"), D("10"),
             D("106.30"), "√", D("0.00"), URL),
        )
        reopened = Editor(self.review, 0)
        self.assertEqual(reopened.choice.get(), row.official_name)
        self.assertEqual(reopened.options[reopened.choice.get()].price, D("14.88"))
        reopened.win.destroy()

        book = self.export_to("人工选价.xlsx")
        sheet = book["学生"]
        self.assertEqual(sheet["F4"].value, 14.88)
        self.assertEqual(sheet["F4"].hyperlink.target, URL)
        self.assertEqual(sheet["E4"].value, 0.79)
        self.assertIn("E4*F4", sheet["G4"].value)
        self.assertEqual(sheet["H4"].value, 10.63)
        self.assertEqual(sheet["J4"].value, 10)
        self.assertIn("ROUND(H4*J4,2)", sheet["K4"].value)
        comment = sheet["D4"].comment.text
        self.assertIn("核对状态：已人工核对", comment)
        self.assertIn("市场价来源：" + URL, comment)
        self.assertNotIn("待核原因：", comment)

    def test_manual_quote_16_yuan_jin_cap_1264_unit_conversion_and_confirmed_export(self):
        day = date(2026, 12, 31)
        self.app.by_delivery[day] = bulletin(FIVE, published=date(2026, 12, 30))
        item = ReceiptItem("鲜猪肉", "公斤", D(5), D("21.26"), D("106.30"),
                           spec="五花肉", line_no=1)
        self.review.append(Receipt(day, "苏食", "学生", items=[item]))
        self.review.refresh()
        self.review.apply_inline_edit(0, "market_price", "16", unit="元/斤", source="市场实采")
        row = self.review.rows[0]
        self.assertEqual(row.official_name, "")
        self.assertEqual((row.retail_quote.price, row.retail_quote.unit, row.retail_quote.source),
                         (D("16"), "元/斤", "市场实采"))
        display, reason = self.review.preview_line(row)
        self.assertEqual(reason, "")
        self.assertFalse(display.confirmed)
        self.assertEqual(
            (display.result.market_price, display.result.limit, display.result.price,
             display.result.quantity, display.result.status, display.result.excess,
             display.official_url),
            (D("16"), D("12.64"), D("10.63"), D("10"), "√", D("0.00"), ""),
        )

        book = self.export_to("手工未确认.xlsx")
        sheet = book["学生"]
        self.assertEqual(sheet["F4"].value, 16)
        self.assertIsNone(sheet["F4"].hyperlink)
        self.assertEqual(sheet["F4"].comment.text, "市场实采（手工录入）：16 元/斤")
        self.assertIn("核对状态：自动核价（未人工核对）", sheet["D4"].comment.text)
        self.assertNotIn("市场价来源：", sheet["D4"].comment.text)

        editor = Editor(self.review, 0)
        self.assertEqual(
            (editor.value("retail_price"), editor.value("retail_unit"), editor.value("market_source")),
            ("16", "元/斤", "市场实采"),
        )
        editor.calculate(True)
        self.assertFalse(editor.win.winfo_exists())
        row = self.review.rows[0]
        self.assertTrue(row.confirmed)
        self.assertEqual((row.result.limit, row.result.excess), (D("12.64"), D("0.00")))
        self.assertEqual(row.retail_quote, MarketQuote(D("16"), "元/斤", "市场实采"))

        book = self.export_to("手工已确认.xlsx")
        sheet = book["学生"]
        self.assertEqual(sheet["F4"].value, 16)
        self.assertIsNone(sheet["F4"].hyperlink)
        self.assertEqual(sheet["F4"].comment.text, "市场实采（手工录入）：16 元/斤")
        self.assertEqual(sheet["H4"].value, 10.63)
        self.assertEqual(sheet["J4"].value, 10)
        self.assertIn("核对状态：已人工核对", sheet["D4"].comment.text)
        self.assertNotIn("市场价来源：", sheet["D4"].comment.text)

    def test_reschedule_discards_late_response_and_keeps_manual_quote(self):
        day_a, day_b = date(2026, 12, 29), date(2026, 12, 30)
        ticket_a = fresh_pork_receipt(day_a)
        manual_receipt = receipts_for([day_b], names=["大白菜"])[0]
        quote = MarketQuote(D("2"), "元/斤", "市场实采")
        manual = self.review.batch_line(
            Draft(manual_receipt, manual_receipt.items[0], retail_quote=quote), "蔬菜")
        self.review.rows = [manual]
        self.review.refresh()
        photo = self.photo("reschedule.png")
        started, release = threading.Event(), threading.Event()
        calls = []

        def fetch(day):
            calls.append(day)
            if day == day_a:
                started.set()
                if not release.wait(5):
                    raise RuntimeError("timed out")
                return bulletin(PriceRow("鲜猪肉", "五花肉", "元/500克", D("9.99")),
                                published=day_a - timedelta(days=1))
            if day == day_b:
                return bulletin(FIVE, published=day_b - timedelta(days=1))
            raise AssertionError(f"unexpected day {day}")

        with patch("review.recognize", return_value=ticket_a), \
             patch.object(self.app.store, "fetch", side_effect=fetch):
            self.review.local_files([str(photo)])
            self.assertTrue(self.wait_until(started.is_set))
            self.review.update_header(
                ticket_a, day_b, ticket_a.supplier, ticket_a.group, ticket_a.number)
            release.set()
            self.finish()

        self.assertEqual(calls, [day_a, day_b])
        self.assertEqual(ticket_a.date, day_b)
        self.assertNotIn(day_a, self.app.by_delivery)
        self.assertEqual(self.app.by_delivery[day_b].rows[0].price, D("14.88"))
        self.assertEqual(self.app.by_delivery[day_b].date, day_b - timedelta(days=1))
        self.assertIs(self.review.rows[0], manual)
        self.assertTrue(manual.confirmed)
        self.assertEqual(manual.retail_quote, quote)
        self.assertEqual(
            (manual.result.market_price, manual.result.limit, manual.result.excess),
            (D("2"), D("1.26"), D("7.48")),
        )

    def test_same_image_replay_twice_does_not_touch_manual_correction(self):
        day = date(2026, 12, 31)
        official = bulletin(FIVE, published=date(2026, 12, 30), url=URL)
        self.app.by_delivery[day] = official
        self.app.deepseek_key = "synthetic-key"
        original = self.photo("replay-original.png", "identical synthetic image bytes")
        copy = self.photo("replay-copy.png", "identical synthetic image bytes")
        receipt = Receipt(day, "苏食", "学生", "NO-REPLAY", source=str(original.resolve()), items=[
            ReceiptItem("鲜猪肉", "斤", D(2), D(10), D(20), spec="五花肉", line_no=1)])
        with patch("review.recognize_deepseek", return_value=receipt), \
             patch.object(self.app.store, "fetch", return_value=official):
            self.review.deepseek_batch([str(original)])
            self.finish()
        self.assertEqual(len(self.review.rows), 1)
        self.review.apply_inline_edit(0, "market_price", "16", unit="元/斤", source="市场实采")
        manual = self.review.batch_line(self.review.rows[0], "猪产品")
        manual.receipt.source = str(original.resolve())
        self.review.rows[0] = manual
        self.review.refresh()
        snapshot = (manual.retail_quote, manual.result, manual.receipt, manual.item)

        changed = Receipt(day, "苏食", "学生", "NO-REPLAY", source=str(original.resolve()), items=[
            ReceiptItem("鲜猪肉", "斤", D(2), D("5.00"), D("10.00"), spec="五花肉",
                        discount=D("0.72"), discount_source="AI", line_no=1)])
        for _ in range(2):
            with patch("review.recognize_deepseek", return_value=changed) as remote, \
                 patch("review.review_suggestion", return_value=None) as suggestion, \
                 patch.object(self.app.store, "fetch", return_value=official):
                self.review.deepseek_batch([str(original), str(copy)])
                self.finish()
            self.assertGreaterEqual(remote.call_count, 1)
            self.assertGreaterEqual(suggestion.call_count, 1)
            with patch("review.recognize", return_value=changed), \
                 patch.object(self.app.store, "fetch", return_value=official):
                self.review.local_files([str(copy)])
                self.finish()

        current = self.review.rows[0]
        self.assertIs(current, manual)
        self.assertTrue(current.confirmed)
        self.assertEqual(current.retail_quote, snapshot[0])
        self.assertIs(current.result, snapshot[1])
        self.assertIs(current.receipt, snapshot[2])
        self.assertIs(current.item, snapshot[3])
        self.assertEqual(current.item.discount, None)
        self.assertEqual(
            (current.result.market_price, current.result.limit, current.result.excess),
            (D("16"), D("12.64"), D("0.00")),
        )
        book = self.export_to("回放后.xlsx")
        sheet = book["学生"]
        self.assertEqual(sheet["F4"].value, 16)
        self.assertIsNone(sheet["F4"].hyperlink)
        self.assertIn("核对状态：已人工核对", sheet["D4"].comment.text)
        self.assertNotIn("市场价来源：", sheet["D4"].comment.text)


if __name__ == "__main__":
    unittest.main()

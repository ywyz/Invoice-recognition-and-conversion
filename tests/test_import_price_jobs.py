"""Automatic bulletin jobs after imports, AI review and delivery-date corrections."""
from __future__ import annotations

import tempfile
import threading
import time
import tkinter as tk
import unittest
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from app import App
from ledger import FACE_VALUE_RULE, MarketQuote
from prices import Bulletin, PriceError, PriceRow, _SyncMissing, _SyncUnavailable
from receipt import Receipt, ReceiptItem
from review import Draft
from test_prices import article_url, bulletin, link, metadata_url, sync_metadata

T0 = 1_000_000


def make_bulletin(published, price="5.00"):
    url = f"https://fgw.nantong.gov.cn/ntsfgw/zfspjg/content/{published.isoformat()}.html"
    return Bulletin(published, url, (PriceRow("小葱", "新鲜一级", "元/500克", D(price)),))


def receipts_for(days, names=None):
    result = []
    for index, day in enumerate(days):
        name = names[index] if names else "小葱"
        item = ReceiptItem(name, "斤", D(2), D(5), D(10), line_no=1)
        result.append(Receipt(day, "润思达", "学生", items=[item]))
    return result


class ImportPriceJobTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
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
        (self.folder / "settings.json").write_text('{"auto_update": false}', encoding="utf8")
        self.errors = self.enterContext(patch("tkinter.messagebox.showerror"))
        self.infos = self.enterContext(patch("tkinter.messagebox.showinfo"))
        self.warnings = self.enterContext(patch("tkinter.messagebox.showwarning"))
        self.asks = self.enterContext(patch("tkinter.messagebox.askyesno", return_value=True))
        self.app = App(self.root, self.folder)
        self.review = self.app.review

    def close(self):
        try:
            for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
                self.root.after_cancel(timer)
            self.root.destroy()
        except tk.TclError:
            pass

    def finish(self, timeout=8):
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

    def run_local(self, receipts, fetch):
        files = [str(self.folder / f"ticket-{i}.png") for i in range(len(receipts))]
        with patch("review.recognize", side_effect=receipts), \
             patch.object(self.app.store, "fetch", side_effect=fetch) as fetch_mock:
            self.review.local_files(files)
            self.finish()
        return fetch_mock

    def test_job_drill_down_shows_the_right_bulletin_and_clears_stale_prices(self):
        days = [date(2026, 12, n) for n in (28, 31)]
        published = [date(2026, 12, n) for n in (25, 30)]
        prices = [make_bulletin(day) for day in published]
        self.run_local(receipts_for(days), prices)
        self.assertEqual(self.app.active, prices[0])
        self.assertEqual(self.app.day.get(), str(days[0]))
        self.app.view_price_job(str(days[1]))
        self.assertEqual(self.app.active, prices[1])
        self.assertEqual(self.app.cached.get(), str(published[1]))
        self.assertEqual(len(self.app.prices.get_children()), 1)
        del self.app.by_delivery[days[0]]
        self.app.view_price_job(str(days[0]))
        self.assertFalse(self.app.prices.get_children())
        self.assertEqual(self.app.cached.get(), "")
        self.app.apply_price_bulletin(days[0], prices[0])
        self.assertEqual(self.app.active, prices[0])

    def test_new_import_rechecks_day_and_removing_batch_clears_jobs(self):
        day = date(2026, 12, 29)
        old = make_bulletin(day - timedelta(days=1))
        new = make_bulletin(old.date, "6.99")
        with patch.object(self.app.store, "fetch", side_effect=[old, new]) as fetch:
            for index in range(2):
                with patch("review.recognize", return_value=receipts_for([day])[0]):
                    self.review.local_files([self.folder / f"{index}.jpg"])
                    self.finish()
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(self.app.by_delivery[day], new)
        self.review.select_all()
        self.review.remove()
        self.assertFalse(self.app.price_jobs.records())
        self.assertFalse(self.app.price_job_table.get_children())

    def test_cancel_cannot_restore_a_revoked_price(self):
        day = date(2026, 12, 29)
        previous = make_bulletin(day - timedelta(days=1))
        self.app.by_delivery[day] = previous
        self.review.append(receipts_for([day])[0])
        self.review.rows[0] = self.review.batch_line(self.review.rows[0], "蔬菜")
        started, release = threading.Event(), threading.Event()

        def withdraw(_):
            started.set()
            release.wait(5)
            raise OSError("撤回")

        with patch.object(self.app.store, "cached_for_delivery", return_value=None), \
             patch.object(self.app.store, "fetch", side_effect=withdraw):
            self.review.schedule_price_jobs()
            self.assertTrue(self.wait_until(started.is_set))
            self.app.price_jobs.cancel()
            release.set()
            self.finish()
        self.assertNotIn(day, self.app.by_delivery)
        self.assertFalse(self.review.rows[0].confirmed)
        self.assertIsNone(self.review.preview_line(self.review.rows[0])[0].result.market_price)

    def test_date_changes_away_and_back_ignore_first_response(self):
        first, second = date(2026, 12, 29), date(2026, 12, 30)
        receipt = receipts_for([first])[0]
        self.review.append(receipt)
        started, release = threading.Event(), threading.Event()
        calls = []

        def fetch(day):
            calls.append(day)
            started.set()
            release.wait(5)
            return make_bulletin(day - timedelta(days=1), "5.00" if len(calls) == 1 else "6.99")

        with patch.object(self.app.store, "fetch", side_effect=fetch):
            self.review.schedule_price_jobs()
            self.assertTrue(self.wait_until(started.is_set))
            for day in (second, first):
                self.review.update_header(receipt, day, receipt.supplier, receipt.group, receipt.number)
            release.set()
            self.finish()
        self.assertEqual(calls, [first, first])
        self.assertEqual(self.app.by_delivery[first].rows[0].price, D("6.99"))
        self.assertNotIn(second, self.app.by_delivery)

    def test_import_collects_whole_ticket_dates_once_and_explains_missing_date(self):
        d25, d29, d30, d31 = (date(2026, 12, day) for day in (25, 29, 30, 31))
        receipts = [
            Receipt(d25, "润思达", "学生", items=[
                ReceiptItem(f"菜{i}", "斤", D(1), D(2), D(2), line_no=i) for i in range(1, 5)]),
            Receipt(d29, "润思达", "学生", items=[
                ReceiptItem(f"菜{i}", "斤", D(1), D(2), D(2), line_no=i) for i in range(1, 5)]),
            # The only ticket on 12-30 is currently settled at face value, but must still be fetched.
            Receipt(d30, "苏食", "学生", items=[
                ReceiptItem("猪肉", "斤", D(2), D(10), D(20), line_no=1)]),
            Receipt(d31, "润思达", "学生", items=[
                ReceiptItem(f"菜{i}", "斤", D(1), D(2), D(2), line_no=i) for i in range(1, 4)]),
            Receipt(None, "润思达", "学生", source="IMG_20261224.png", items=[
                ReceiptItem("小葱", "斤", D(1), D(2), D(2), line_no=1)]),
        ]
        calls = []

        def fetch(day):
            calls.append(day)
            return make_bulletin(day - timedelta(days=1))

        self.run_local(receipts, fetch)
        self.assertEqual(len(self.review.rows), 13)
        self.assertEqual(sorted(calls), [d25, d29, d30, d31])
        self.assertEqual(len(calls), len(set(calls)))
        self.assertNotIn(date.today(), calls)
        pork_rows = [row for row in self.review.rows if row.receipt.date == d30]
        self.assertEqual([row.item.name for row in pork_rows], ["猪肉"])
        job = self.app.price_jobs.jobs[d30]
        self.assertEqual(job.status, "已获取")
        self.assertEqual(job.published, d30 - timedelta(days=1))
        self.assertIn("缺少送货日期", self.app.price_job_summary.get())
        self.assertIn("缺少送货日期", self.app.status.get())
        self.assertIn(date(2026, 12, 25), self.app.by_delivery)

        table = self.app.price_job_table
        rows = {table.item(iid, "values")[0]: table.item(iid, "values")
                for iid in table.get_children()}
        self.assertEqual(set(rows), {d.isoformat() for d in (d25, d29, d30, d31)})
        for delivery in (d25, d29, d30, d31):
            values = rows[delivery.isoformat()]
            self.assertEqual(values[1], (delivery - timedelta(days=1)).isoformat())
            self.assertEqual(values[2], (delivery - timedelta(days=1)).isoformat())
            self.assertEqual(values[3], "已获取")
            self.assertEqual(values[4], "")

    def test_fresh_cache_is_reused_without_extra_network(self):
        target = date(2026, 12, 2)
        delivery = target + timedelta(days=1)
        raw = bulletin(target)
        metadata = sync_metadata(target, published=target, raw=raw)
        responses = {metadata_url(target): metadata, article_url(target): raw}

        def serve(url, limit, accept, **kwargs):
            return responses[url]

        with patch("prices._utc_epoch", return_value=T0), \
             patch("prices._sync_get", side_effect=serve):
            self.app.store.fetch(delivery)
        receipt = receipts_for([delivery])[0]
        files = [str(self.folder / "fresh.png")]
        with patch("review.recognize", return_value=receipt), \
             patch("prices._utc_epoch", return_value=T0 + 100), \
             patch("prices._sync_get", side_effect=AssertionError("unexpected network")), \
             patch("prices._http_bulletin", side_effect=AssertionError("unexpected network")), \
             patch.object(self.app.store, "fetch", wraps=self.app.store.fetch) as fetch:
            self.review.local_files(files)
            self.finish()
        fetch.assert_called_once_with(delivery)
        job = self.app.price_jobs.jobs[delivery]
        self.assertEqual(job.published, target)
        self.assertEqual(job.status, "已有缓存")
        self.assertEqual(self.app.by_delivery[delivery].date, target)
        display, reason = self.review.preview_line(self.review.rows[0])
        self.assertEqual((display.result.market_price, reason), (D("5.08"), ""))

    def test_cached_offline_uses_existing_bulletin_and_empty_offline_records_failure(self):
        target = date(2026, 12, 4)
        delivery = target + timedelta(days=1)
        source = self.folder / "cached.html"
        source.write_bytes(bulletin(target))
        self.app.store.import_html(source)
        receipt = receipts_for([delivery])[0]
        files = [str(self.folder / "cached.png")]
        with patch("review.recognize", return_value=receipt), \
             patch("prices._sync_get", side_effect=AssertionError("unexpected network")), \
             patch("prices._http_bulletin", side_effect=AssertionError("unexpected network")), \
             patch.object(self.app.store, "fetch", wraps=self.app.store.fetch) as fetch:
            self.review.local_files(files)
            self.finish()
        fetch.assert_called_once_with(delivery)
        job = self.app.price_jobs.jobs[delivery]
        self.assertEqual((job.status, job.error, job.published), ("已有缓存", "", target))
        display, reason = self.review.preview_line(self.review.rows[0])
        self.assertEqual((display.result.market_price, reason), (D("5.08"), ""))

        empty_delivery = date(2026, 12, 8)
        self.review.rows.clear()
        self.review.refresh()
        receipt = receipts_for([empty_delivery])[0]
        files = [str(self.folder / "offline.png")]
        with patch("review.recognize", return_value=receipt), \
             patch("prices._sync_get", side_effect=_SyncUnavailable("无法连接价格同步服务")), \
             patch("prices._http_bulletin", side_effect=PriceError("官网直连失败")), \
             patch.object(self.app.store, "fetch", wraps=self.app.store.fetch) as fetch:
            self.review.local_files(files)
            self.finish()
        fetch.assert_called_once_with(empty_delivery)
        failed = self.app.price_jobs.jobs[empty_delivery]
        self.assertEqual(failed.status, "失败")
        self.assertIn("官网直连失败", failed.error)
        self.assertNotIn(empty_delivery, self.app.by_delivery)
        display, reason = self.review.preview_line(self.review.rows[0])
        self.assertIn("缺少公示", reason)
        self.assertEqual(self.app.price_job_table.heading("error")["text"], "失败原因")
        values = self.app.price_job_table.item(empty_delivery.isoformat(), "values")
        self.assertEqual(values[2], "待获取")
        self.assertEqual(values[3], "失败")
        self.assertIn("官网直连失败", values[4])
        self.assertTrue(self.app.price_job_retry.instate(["!disabled"]))

    def test_previous_day_target_confirmed_gap_and_no_same_day_article(self):
        deliveries = [date(2026, 12, day) for day in (25, 28, 29, 30, 31)]
        published = {
            date(2026, 12, 24): date(2026, 12, 24),
            date(2026, 12, 27): date(2026, 12, 25),
            date(2026, 12, 28): date(2026, 12, 28),
            date(2026, 12, 29): date(2026, 12, 29),
            date(2026, 12, 30): date(2026, 12, 30),
        }
        responses = {}
        for target, day in published.items():
            raw = bulletin(day)
            responses[metadata_url(target)] = sync_metadata(target, published=day, raw=raw)
            responses[article_url(day)] = raw
        requested = []

        def serve(url, limit, accept, **kwargs):
            requested.append(url)
            return responses[url]

        receipts = receipts_for(deliveries)
        files = [str(self.folder / f"day-{i}.png") for i in range(len(receipts))]
        with patch("review.recognize", side_effect=receipts), \
             patch("prices._utc_epoch", return_value=T0), \
             patch("prices._sync_get", side_effect=serve), \
             patch("prices._http_bulletin", side_effect=AssertionError("unexpected fallback")), \
             patch.object(self.app.store, "fetch", wraps=self.app.store.fetch) as fetch:
            self.review.local_files(files)
            self.finish()
        self.assertEqual(sorted(call.args[0] for call in fetch.call_args_list), deliveries)
        metadata = {url for url in requested if "/days/" in url}
        self.assertIn(metadata_url(date(2026, 12, 27)), metadata)
        self.assertNotIn(metadata_url(date(2026, 12, 31)), metadata)
        self.assertEqual(metadata, {metadata_url(target) for target in published})
        used = {day: self.app.by_delivery[day].date for day in deliveries}
        self.assertEqual(used, {
            date(2026, 12, 25): date(2026, 12, 24),
            date(2026, 12, 28): date(2026, 12, 25),
            date(2026, 12, 29): date(2026, 12, 28),
            date(2026, 12, 30): date(2026, 12, 29),
            date(2026, 12, 31): date(2026, 12, 30),
        })
        self.assertNotEqual(used[date(2026, 12, 31)], date(2026, 12, 31))

    def test_only_older_article_without_verified_gap_is_not_used(self):
        older = date(2026, 12, 25)
        delivery = date(2026, 12, 28)
        source = self.folder / "only-older.html"
        source.write_bytes(bulletin(older))
        self.app.store.import_html(source)
        receipt = receipts_for([delivery])[0]
        files = [str(self.folder / "gap.png")]
        with patch("review.recognize", return_value=receipt), \
             patch("prices._sync_get", side_effect=_SyncMissing("HTTP 404")), \
             patch("prices._http_bulletin", side_effect=PriceError("官网无法核实停发")), \
             patch.object(self.app.store, "fetch", wraps=self.app.store.fetch) as fetch:
            self.review.local_files(files)
            self.finish()
        fetch.assert_called_once_with(delivery)
        self.assertNotIn(delivery, self.app.by_delivery)
        self.assertIsNone(self.app.store.cached_for_delivery(delivery))
        job = self.app.price_jobs.jobs[delivery]
        self.assertEqual(job.status, "失败")
        self.assertIn("无法核实停发", job.error)
        self.assertEqual(self.app.store.cached_dates(), [older])

    def test_manual_date_edit_covers_whole_ticket_and_fetches_only_new_day(self):
        day_a, day_b, day_c = date(2026, 12, 25), date(2026, 12, 28), date(2026, 12, 30)
        ticket = Receipt(day_a, "润思达", "学生", items=[
            ReceiptItem("小葱", "斤", D(2), D(5), D(10), line_no=1),
            ReceiptItem("茭白", "斤", D(3), D(6), D(18), line_no=2)])
        other = Receipt(day_c, "润思达", "学生", items=[
            ReceiptItem("大白菜", "斤", D(2), D(3), D(6), line_no=1)])
        calls = []

        def fetch(day):
            calls.append(day)
            return make_bulletin(day - timedelta(days=1))

        self.run_local([ticket, other], fetch)
        self.assertEqual(sorted(calls), [day_a, day_c])
        quote = MarketQuote(D("7"), "元/斤", "市场实采")
        self.review.rows[2].retail_quote = quote
        self.review.rows[2].confirmed = True
        calls.clear()
        with patch.object(self.app.store, "fetch", side_effect=fetch):
            self.review.apply_inline_edit(0, "date", day_b.isoformat())
            self.finish()
        self.assertEqual((self.review.rows[0].receipt.date, self.review.rows[1].receipt.date),
                         (day_b, day_b))
        self.assertEqual(calls, [day_b])
        self.assertEqual(self.app.by_delivery[day_b].date, day_b - timedelta(days=1))
        self.assertEqual(self.review.rows[2].retail_quote, quote)
        self.assertTrue(self.review.rows[2].confirmed)

    def test_deepseek_adoption_and_new_photo_schedule_updated_and_new_dates(self):
        day_a, day_b, day_c = date(2026, 12, 25), date(2026, 12, 28), date(2026, 12, 29)
        source1 = str(self.folder / "ticket-one.png")
        source2 = str(self.folder / "ticket-two.png")
        existing = Receipt(day_a, "润思达", "学生", source=source1, items=[
            ReceiptItem("小葱", "斤", D(2), D(5), D(10), line_no=1),
            ReceiptItem("茭白", "斤", D(3), D(6), D(18), line_no=2)])
        self.review.append(existing)
        self.review.refresh()
        self.app.deepseek_key = "synthetic-key"
        ai_old = Receipt(day_b, "润思达", "学生", source=source1, items=[
            ReceiptItem("小葱", "斤", D(2), D(5), D(10), line_no=1)])
        ai_new = Receipt(day_c, "润思达", "学生", source=source2, items=[
            ReceiptItem("土豆", "斤", D(2), D(4), D(8), line_no=1)])

        def suggestion(parent, drafts, receipt):
            if Path(drafts[0].receipt.source).name == "ticket-one.png":
                updated = replace(drafts[0].receipt, date=day_b)
                return [replace(draft, receipt=updated, confirmed=False, result=None)
                        for draft in drafts]
            return None

        calls = []

        def fetch(day):
            calls.append(day)
            return make_bulletin(day - timedelta(days=1))

        with patch("review.recognize_deepseek", side_effect=[ai_old, ai_new]), \
             patch("review.review_suggestion", side_effect=suggestion), \
             patch.object(self.app.store, "fetch", side_effect=fetch):
            self.review.deepseek_batch([source1, source2])
            self.finish()
        self.assertEqual([row.receipt.date for row in self.review.rows],
                         [day_b, day_b, day_c])
        self.assertEqual(calls, [day_b, day_c])
        self.assertIn(day_b, self.app.by_delivery)
        self.assertIn(day_c, self.app.by_delivery)
        self.assertNotIn(day_a, self.app.by_delivery)

    def test_reschedule_during_request_discards_old_result_and_keeps_manual_price(self):
        day_a, day_b, day_c = date(2026, 12, 25), date(2026, 12, 28), date(2026, 12, 31)
        ticket = Receipt(day_a, "润思达", "学生", items=[
            ReceiptItem("小葱", "斤", D(2), D(5), D(10), line_no=1)])
        other = Receipt(day_c, "润思达", "学生", items=[
            ReceiptItem("大白菜", "斤", D(2), D(3), D(6), line_no=1)])
        quote = MarketQuote(D("2"), "元/斤", "市场实采")
        manual = self.review.batch_line(Draft(other, other.items[0], retail_quote=quote), "蔬菜")
        self.review.rows = [Draft(ticket, ticket.items[0]), manual]
        self.review.refresh()
        started, release = threading.Event(), threading.Event()
        calls = []

        def fetch(day):
            calls.append(day)
            if day == day_a:
                started.set()
                if not release.wait(5):
                    raise RuntimeError("timed out")
                return make_bulletin(day_a - timedelta(days=1), price="9.99")
            return make_bulletin(day - timedelta(days=1), price="5.00")

        with patch.object(self.app.store, "fetch", side_effect=fetch):
            self.review.schedule_price_jobs()
            self.assertTrue(self.wait_until(started.is_set))
            self.review.update_header(ticket, day_b, ticket.supplier, ticket.group, ticket.number)
            release.set()
            self.finish()
        self.assertEqual(sorted(calls), sorted({day_a, day_c, day_b}))
        self.assertEqual(ticket.date, day_b)
        self.assertEqual(self.app.by_delivery[day_b].date, day_b - timedelta(days=1))
        self.assertEqual(self.app.by_delivery[day_c].date, day_c - timedelta(days=1))
        self.assertNotIn(day_a, self.app.by_delivery)
        self.assertEqual(self.app.by_delivery[day_c].rows[0].price, D("5.00"))
        self.assertEqual(manual.retail_quote, quote)
        self.assertTrue(manual.confirmed)

    def test_failure_is_listed_and_retry_fetches_again(self):
        day = date(2026, 12, 29)
        receipt = receipts_for([day])[0]
        self.review.rows = [Draft(receipt, receipt.items[0])]
        self.review.refresh()
        calls = []

        def fetch(value):
            calls.append(value)
            if len(calls) == 1:
                raise ValueError("断网且本机无缓存")
            return make_bulletin(value - timedelta(days=1))

        with patch.object(self.app.store, "fetch", side_effect=fetch):
            self.review.schedule_price_jobs()
            self.finish()
            job = self.app.price_jobs.jobs[day]
            self.assertEqual((job.status, job.error, job.published), ("失败", "断网且本机无缓存", None))
            values = self.app.price_job_table.item(day.isoformat(), "values")
            self.assertEqual((values[3], values[4]), ("失败", "断网且本机无缓存"))
            self.assertTrue(self.app.price_job_retry.instate(["!disabled"]))
            self.app.price_job_retry.invoke()
            self.finish()
        self.assertEqual(calls, [day, day])
        job = self.app.price_jobs.jobs[day]
        self.assertEqual((job.status, job.error, job.published),
                         ("已获取", "", day - timedelta(days=1)))
        self.assertIn(day, self.app.by_delivery)
        self.assertTrue(self.app.price_job_retry.instate(["disabled"]))

    def test_only_actual_bulletin_changes_cancel_confirmations_and_view_selection_stay(self):
        day_a, day_b = date(2026, 12, 25), date(2026, 12, 28)
        old_a = make_bulletin(day_a - timedelta(days=1), price="5.00")
        new_a = make_bulletin(day_a - timedelta(days=1), price="6.00")
        old_b = make_bulletin(day_b - timedelta(days=1), price="4.00")
        self.app.by_delivery.update({day_a: old_a, day_b: old_b})
        ticket_a = Receipt(day_a, "润思达", "学生")
        quote = MarketQuote(D("8"), "元/斤", "市场实采")
        manual = self.review.batch_line(
            Draft(ticket_a, ReceiptItem("小葱", "斤", D(2), D(5), D(10)), retail_quote=quote), "蔬菜")
        face = self.review.batch_line(
            Draft(ticket_a, ReceiptItem("面包", "袋", D(1), D(3), D(3))), FACE_VALUE_RULE)
        ticket_b = Receipt(day_b, "润思达", "学生")
        other = self.review.batch_line(
            Draft(ticket_b, ReceiptItem("小葱", "斤", D(2), D(5), D(10))), "蔬菜")
        self.review.rows = [manual, face, other]
        self.review.refresh()
        self.root.update()
        self.review.tree.selection_set("2")
        self.app.display(old_b, delivery=day_b)
        self.app.day.set("2026-12-01")
        self.root.update()
        self.assertTrue(manual.confirmed and face.confirmed and other.confirmed)

        with patch.object(self.app.store, "fetch", return_value=old_a), \
             patch.object(self.review, "price_changed", wraps=self.review.price_changed) as changed:
            self.review.schedule_price_jobs([day_a])
            self.finish()
            changed.assert_not_called()
        self.assertTrue(manual.confirmed and face.confirmed and other.confirmed)

        with patch.object(self.app.store, "fetch", return_value=new_a), \
             patch.object(self.review, "price_changed", wraps=self.review.price_changed) as changed:
            self.review.schedule_price_jobs([day_a], force=True)
            self.finish()
            changed.assert_called_once_with(day_a)
        self.assertTrue(manual.confirmed)
        self.assertEqual(manual.retail_quote, quote)
        self.assertTrue(face.confirmed)
        self.assertTrue(other.confirmed)
        self.assertEqual(self.app.active_delivery, day_b)
        self.assertEqual(self.app.active, old_b)
        self.assertEqual(self.app.day.get(), "2026-12-01")
        self.assertEqual(self.review.tree.selection(), ("2",))

    def test_cancel_discards_inflight_result_and_retry_can_finish(self):
        day = date(2026, 12, 29)
        receipt = receipts_for([day])[0]
        self.review.rows = [Draft(receipt, receipt.items[0])]
        self.review.refresh()
        started, release = threading.Event(), threading.Event()
        calls = []

        def fetch(value):
            calls.append(value)
            if len(calls) == 1:
                started.set()
                if not release.wait(5):
                    raise RuntimeError("timed out")
                return make_bulletin(value - timedelta(days=1), price="9.99")
            return make_bulletin(value - timedelta(days=1), price="5.00")

        with patch.object(self.app.store, "fetch", side_effect=fetch):
            self.review.schedule_price_jobs()
            self.assertTrue(self.wait_until(started.is_set))
            self.assertTrue(self.app.price_job_cancel.instate(["!disabled"]))
            self.app.price_job_cancel.invoke()
            job = self.app.price_jobs.jobs[day]
            self.assertEqual(job.status, "已取消")
            release.set()
            self.finish()
            self.assertNotIn(day, self.app.by_delivery)
            self.assertEqual(calls, [day])
            self.assertTrue(self.app.price_job_retry.instate(["!disabled"]))
            self.app.price_job_retry.invoke()
            self.finish()
        self.assertEqual(calls, [day, day])
        job = self.app.price_jobs.jobs[day]
        self.assertEqual(job.status, "已获取")
        self.assertEqual(self.app.by_delivery[day].rows[0].price, D("5.00"))

    def test_manual_batch_entry_uses_same_jobs_and_partial_failure_can_retry(self):
        d1, d2 = date(2026, 12, 29), date(2026, 12, 30)
        self.review.rows = [Draft(receipt, receipt.items[0])
                            for receipt in receipts_for([d1, d2])]
        self.review.refresh()
        calls = []

        def fetch(day):
            calls.append(day)
            if day == d2 and calls.count(d2) == 1:
                raise ValueError("部分失败")
            return make_bulletin(day - timedelta(days=1))

        with patch.object(self.app.store, "fetch", side_effect=fetch):
            self.review.fetch_batch()
            self.finish()
            self.assertTrue(self.warnings.called)
            self.assertEqual(self.app.price_jobs.jobs[d1].status, "已获取")
            self.assertEqual(self.app.price_jobs.jobs[d2].status, "失败")
            self.warnings.reset_mock()
            self.app.price_jobs.retry_failed()
            self.finish()
            self.assertFalse(self.warnings.called)
        self.assertEqual(sorted(calls), sorted([d1, d2, d2]))
        self.assertEqual(self.app.price_jobs.jobs[d2].status, "已获取")


if __name__ == "__main__":
    unittest.main()

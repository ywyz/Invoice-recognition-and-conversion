import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from prices import (CATALOG_URL, PriceError, PriceStore, _browser_bulletin, _fetch_bulletin,
                    _http_bulletin, parse_bulletin)


MON = date(2026, 11, 16)
FRI = date(2026, 11, 13)
TUE = date(2026, 11, 17)
BASE = CATALOG_URL.rsplit("/", 1)[0] + "/content/"
LINKS = {
    MON: BASE + "e9f3e5a1-df28-4a9a-8ce5-a728f9878418.html",
    FRI: BASE + "14130275-f602-4465-968a-42389162f71c.html",
}


def title(day):
    return f"{day.year}年{day.month}月{day.day}日南通市区部分市场主副食品价格"


def bulletin(day, *, saved=True):
    marker = f"<!-- saved from url=(0099){LINKS[day]} -->" if saved else ""
    comparison = "<th>平均价周环比</th>" if day == FRI else ""
    change = "<td>-10.4%</td>" if day == FRI else ""
    price = "5" if day == FRI else "5.08"
    return f"""<!DOCTYPE html>{marker}
        <html><head><meta charset="utf-8"><title>{title(day)} - 市发改委</title></head>
        <body><h1>{title(day)}</h1>
        <table><tbody><tr><td colspan="6">说明</td></tr>
        <tr><th>商品</th><th>规格/等级</th><th>计量单位</th><th>平均价</th>
        {comparison}<th>端平桥菜市场</th></tr>
        <tr><td>小葱</td><td>新鲜一级</td><td>元/500克</td><td>{price}</td>{change}<td>4</td></tr>
        <tr><td rowspan="2">香蕉</td><td>国产一级</td><td>元/500克</td><td>2.90</td>{change}<td>3</td></tr>
        <tr><td>进口</td><td>元/500克</td><td>3.52</td>{change}<td>4</td></tr>
        <tr><td>缺价商品</td><td>一级</td><td>元/500克</td><td>—</td>{change}<td>4</td></tr>
        </tbody></table></body></html>""".encode()


class ParseTests(unittest.TestCase):
    def test_friday_weekly_change_and_merged_label(self):
        result = parse_bulletin(bulletin(FRI))
        self.assertEqual(result.date, FRI)
        self.assertEqual(result.url, LINKS[FRI])
        self.assertEqual(result.rows[0].price, Decimal("5"))
        self.assertEqual(result.rows[2].name, "香蕉")
        self.assertEqual(result.rows[2].spec, "进口")
        self.assertEqual(len(result.rows), 3)
        self.assertEqual(parse_bulletin(bulletin(MON)).rows[0].price, Decimal("5.08"))

    def test_date_and_origin_must_match(self):
        with self.assertRaises(PriceError):
            parse_bulletin(bulletin(FRI), LINKS[MON])
        with self.assertRaises(PriceError):
            parse_bulletin(bulletin(FRI), expected_date=MON)
        with self.assertRaises(PriceError):
            parse_bulletin(bulletin(FRI).replace(b"fgw.nantong.gov.cn", b"unrelated.invalid"))
        with self.assertRaises(PriceError):
            parse_bulletin(bulletin(FRI, saved=False))
        self.assertEqual(parse_bulletin(bulletin(FRI, saved=False), LINKS[FRI]).date, FRI)

    def test_absent_or_invalid_price_is_never_a_zero_pass(self):
        with self.assertRaises(PriceError):
            parse_bulletin(bulletin(FRI).replace(b"<td>5</td>", b"<td>0</td>"))
        with self.assertRaises(PriceError):
            parse_bulletin("<title>403</title>", LINKS[FRI])

    def test_edge_html_only_site_metadata(self):
        path = "/ntsfgw/zfspjg/content/sample-article.html"
        url = "https://fgw.nantong.gov.cn" + path

        def edge_html(domain, relative, extra=""):
            meta = (f'<meta name="SiteDomain" content="{domain}">'
                    f'<meta name="Url" content="{relative}">{extra}')
            return bulletin(MON, saved=False).replace(b"</head>", meta.encode() + b"</head>")

        site = "http://fgw.nantong.gov.cn/"
        self.assertEqual(parse_bulletin(edge_html(site, path)).url, url)
        for domain, ref, extra in [
            ("https://other.invalid/", path, ""),
            ("https://fgw.nantong.gov.cn/other/", path, ""),
            (site, "//other.invalid" + path, ""),
            (site, "/other/content/example.html", ""),
            (site, "/ntsfgw/zfspjg/../zfspjg/content/sample-article.html", ""),
            (site, path, '<link rel="canonical" href="/ntsfgw/zfspjg/content/other.html">'),
        ]:
            with self.subTest(domain=domain, ref=ref, extra=extra), self.assertRaises(PriceError):
                parse_bulletin(edge_html(domain, ref, extra), url)
        with self.assertRaises(PriceError):
            parse_bulletin(edge_html(site, path), LINKS[FRI])
        relative_only = bulletin(MON, saved=False).replace(b"</head>", f'<meta name="Url" content="{path}"></head>'.encode())
        with self.assertRaises(PriceError):
            parse_bulletin(relative_only)


class CachedSelectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.store = PriceStore(self.folder)

    def import_day(self, day):
        path = self.folder / f"{day.isoformat()}.html"
        path.write_bytes(bulletin(day))
        return self.store.import_html(path)

    def test_exact_import_working_offline(self):
        self.import_day(MON)
        with patch("prices._fetch_bulletin", side_effect=AssertionError("unexpected network")):
            self.assertEqual(self.store.fetch(TUE).rows[0].price, Decimal("5.08"))
        self.assertEqual(self.store.cached_dates(), [MON])
        with closing(sqlite3.connect(self.store.database)) as db:
            self.assertEqual(db.execute("SELECT html FROM bulletins").fetchone()[0], bulletin(MON))

    def test_failure_never_automatically_substitutes_an_older_file(self):
        self.import_day(FRI)
        with patch("prices._fetch_bulletin", side_effect=PriceError("403")):
            with self.assertRaisesRegex(PriceError, "403"):
                self.store.fetch(MON)
        with self.assertRaises(PriceError):
            self.store.select_import(MON, FRI, confirmed_gap=False)
        self.store.select_import(MON, FRI, confirmed_gap=True)
        with patch("prices._fetch_bulletin", side_effect=AssertionError("unexpected network")):
            self.assertEqual(PriceStore(self.folder).fetch(MON).date, FRI)

    def test_closed_dates_and_nearest_cache_only(self):
        self.import_day(FRI)
        self.store.select_import(TUE, FRI, confirmed_gap=True)
        self.import_day(MON)
        with self.assertRaises(PriceError):
            self.store.select_import(TUE, FRI, confirmed_gap=True)
        self.assertEqual(self.store.fetch(TUE).date, MON)
        with self.assertRaises(PriceError):
            self.store.select_import(MON, MON, confirmed_gap=True)

    def test_pagination_and_proven_gap(self):
        def link(day):
            return f"<a href='{LINKS[day]}'>{title(day)}</a>"

        next_url = CATALOG_URL.rsplit("/", 1)[0] + "/page-two.html"
        responses = {
            CATALOG_URL: (link(MON) + f"<a href='{next_url}'>下页</a>").encode(),
            next_url: link(FRI).encode(),
            LINKS[FRI]: bulletin(FRI),
            LINKS[MON]: bulletin(MON),
        }
        with patch("prices._download", side_effect=lambda url: (url, responses[url])) as download:
            self.assertEqual(self.store.fetch(MON).date, FRI)
            self.assertEqual(download.call_count, 3)
            self.assertEqual(self.store.fetch(MON).date, FRI)
            self.assertEqual(download.call_count, 3)
            self.assertEqual(self.store.fetch(TUE).date, MON)
            self.assertEqual(download.call_count, 5)

    def test_unexpected_article_date_rejected(self):
        def download(url):
            return ((url, bulletin(FRI, saved=False)) if url == LINKS[MON] else
                    (url, f"<a href='{LINKS[MON]}'>{title(MON)}</a>".encode()))
        with patch("prices._download", side_effect=download), self.assertRaises(PriceError):
            _http_bulletin(MON)
        self.assertEqual(self.store.cached_dates(), [])

    def test_script_driven_index_uses_rendered_catalog(self):
        data = bulletin(FRI)
        with patch("prices._download", return_value=(CATALOG_URL, b"<script src='/list.js'></script>")), \
             patch("prices._browser_bulletin", return_value=(data, parse_bulletin(data))) as browser:
            self.assertEqual(_fetch_bulletin(FRI)[1].date, FRI)
            browser.assert_called_once_with(FRI)

    @unittest.skipUnless(os.environ.get("INVOICE_TEST_EDGE") == "1", "requires installed local Edge/Chrome")
    def test_native_browser_reads_javascript_pagination(self):
        from playwright.sync_api import Browser

        original_new_page = Browser.new_page
        html = f"""<!doctype html><meta charset="utf-8">
          <div id="items"><a href="{LINKS[MON]}">{title(MON)}</a></div>
          <button onclick="showPrevious()">下页</button>
          <script>function showPrevious() {{
            setTimeout(() => {{
              document.querySelector('#items a').href = '{LINKS[FRI]}';
              document.querySelector('#items a').textContent = '{title(FRI)}';
            }}, 90);
          }}</script>"""
        def new_page(browser, *args, **kwargs):
            page = original_new_page(browser, *args, **kwargs)
            def serve(route):
                url = route.request.url
                if url == CATALOG_URL:
                    route.fulfill(body=html, content_type="text/html; charset=utf-8")
                elif url == LINKS[FRI]:
                    route.fulfill(body=bulletin(FRI), content_type="text/html; charset=utf-8")
                else:
                    route.abort()
            page.route("**/*", serve)
            return page

        with patch.object(Browser, "new_page", new_page):
            _, result = _browser_bulletin(MON - timedelta(days=1))
        self.assertEqual(result.date, FRI)
        self.assertEqual(result.rows[0].price, Decimal("5"))


if __name__ == "__main__":
    unittest.main()

import hashlib
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from http.client import IncompleteRead
from pathlib import Path
from ssl import SSLCertVerificationError
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from prices import (CATALOG_URL, SYNC_ROOT, PriceError, PriceStore, _SyncMissing, _SyncUnavailable,
                    _choose, _download, _http_bulletin, _sync_get, delivery_range, parse_bulletin)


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


def link(day):
    return LINKS.get(day, BASE + f"{day.isoformat()}.html")


def bulletin(day, *, saved=True):
    marker = f"<!-- saved from url=(0099){link(day)} -->" if saved else ""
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


def sync_metadata(target, published=None, overrides=None, raw=None):
    published = published or target
    raw = bulletin(published) if raw is None else raw
    metadata = {
        "schema": 1,
        "target": target.isoformat(),
        "published": published.isoformat(),
        "source_url": link(published),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    metadata.update(overrides or {})
    return json.dumps(metadata).encode()


def metadata_url(day):
    return f"{SYNC_ROOT}days/{day.isoformat()}.json"


def article_url(day):
    return f"{SYNC_ROOT}articles/{hashlib.sha256(bulletin(day)).hexdigest()}.html"


def current_day():
    return datetime.now(timezone(timedelta(hours=8))).date()


class ParseTests(unittest.TestCase):
    def test_friday_weekly_change_and_merged_label(self):
        result = parse_bulletin(bulletin(FRI))
        self.assertEqual(result.date, FRI)
        self.assertEqual(result.url, LINKS[FRI])
        self.assertEqual(result.rows[0].price, Decimal("5"))
        self.assertEqual(result.rows[2].name, "香蕉")
        self.assertEqual(result.rows[2].spec, "进口")
        self.assertEqual(len(result.rows), 3)
        self.assertEqual(len(result.listed_rows), 4)
        self.assertEqual([(row.name, row.price) for row in result.unpriced_rows], [("缺价商品", None)])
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
        with patch("prices._sync_bulletin", side_effect=AssertionError("unexpected network")):
            self.assertEqual(self.store.fetch(TUE).rows[0].price, Decimal("5.08"))
        self.assertEqual(self.store.cached_dates(), [MON])
        with closing(sqlite3.connect(self.store.database)) as db:
            self.assertEqual(db.execute("SELECT html FROM bulletins").fetchone()[0], bulletin(MON))

    def test_prefetch_range_reuses_cache_and_retries_only_failures(self):
        self.import_day(MON)
        days = delivery_range(MON, TUE)
        with patch("prices._sync_bulletin", side_effect=PriceError("HTTP 403")) as fetch:
            results = self.store.prefetch(days)
        fetch.assert_called_once_with(MON - timedelta(days=1))
        self.assertEqual([(r.delivery, r.published, r.status) for r in results],
                         [(MON, None, "HTTP 403"), (TUE, MON, "已有缓存")])
        failures = [r.delivery for r in results if not r.published]
        with patch("prices._sync_bulletin", return_value=(bulletin(FRI), parse_bulletin(bulletin(FRI)))):
            retry = self.store.prefetch(failures)
        self.assertEqual((retry[0].delivery, retry[0].published, retry[0].status), (MON, FRI, "已获取"))
        with self.assertRaises(PriceError):
            delivery_range(TUE, MON)

    def test_cache_round_trip_attaches_verified_gaps_and_preserves_newer_evidence(self):
        self.import_day(FRI)
        self.store.select_import(TUE, FRI, confirmed_gap=True)
        archive = self.folder / "缓存.zip"
        self.assertEqual(self.store.export_cache(archive), 1)
        recipient = PriceStore(self.folder / "offline")
        with patch("prices._sync_bulletin", side_effect=AssertionError("network")):
            self.assertEqual(recipient.import_cache(archive), (1, 0))
            self.assertEqual(recipient.import_cache(archive), (1, 0))
            self.assertEqual(recipient.fetch(TUE), self.store.get(FRI))
            self.assertIsNone(recipient.cached_for_delivery(MON))
            self.import_day(MON)
            recipient.import_html(self.folder / f"{MON}.html")
            self.assertEqual(recipient.import_cache(archive), (1, 1))
            self.assertEqual(recipient.fetch(TUE).date, MON)

    def test_cache_rejects_invalid_article_and_mapping_without_partial_import(self):
        self.import_day(FRI)
        self.import_day(MON)
        archive = self.folder / "export.zip"
        self.store.export_cache(archive)
        with zipfile.ZipFile(archive) as z:
            original = {name: z.read(name) for name in z.namelist()}
        for fault in ["wrong day", "wrong source", "invalid gap", "missing article"]:
            with self.subTest(fault=fault):
                contents = original.copy()
                manifest = json.loads(contents["manifest.json"])
                if fault == "wrong day":
                    contents[f"articles/{MON}.html"] = bulletin(FRI, saved=False)
                elif fault == "wrong source":
                    manifest["articles"][str(MON)] = "https://example.invalid/article.html"
                elif fault == "invalid gap":
                    manifest["selections"][str(MON)] = str(FRI)
                else:
                    del contents[f"articles/{MON}.html"]
                contents["manifest.json"] = json.dumps(manifest).encode()
                wrong = self.folder / "corrupt.zip"
                with zipfile.ZipFile(wrong, "w") as z:
                    for name, data in contents.items():
                        z.writestr(name, data)
                recipient = PriceStore(self.folder / "empty")
                with self.assertRaises(PriceError):
                    recipient.import_cache(wrong)
                self.assertEqual(recipient.cached_dates(), [])

    def test_same_day_conflict_keeps_existing_cache_and_empty_export_keeps_file(self):
        archive = self.folder / "export.zip"
        archive.write_bytes(b"original")
        with self.assertRaises(PriceError):
            self.store.export_cache(archive)
        self.assertEqual(archive.read_bytes(), b"original")
        self.import_day(FRI)
        self.store.export_cache(archive)
        changed = self.folder / "changed.html"
        changed.write_bytes(bulletin(FRI).replace(b"<td>5</td>", b"<td>6</td>"))
        recipient = PriceStore(self.folder / "other")
        recipient.import_html(changed)
        with self.assertRaisesRegex(PriceError, "冲突"):
            recipient.import_cache(archive)
        self.assertEqual(recipient.get(FRI).rows[0].price, Decimal("6"))

    def test_same_official_article_with_tracking_query_merges_whole_package(self):
        self.import_day(FRI)
        self.import_day(MON)
        archive = self.folder / "prices.zip"
        self.store.export_cache(archive)
        recipient = PriceStore(self.folder / "receiver")
        recipient.import_html(self.folder / f"{FRI}.html", LINKS[FRI] + "?from=mobile")
        self.assertEqual(recipient.import_cache(archive), (2, 0))
        self.assertEqual(recipient.get(FRI).url, LINKS[FRI] + "?from=mobile")
        self.assertEqual(recipient.get(MON), self.store.get(MON))

        different = PriceStore(self.folder / "different")
        same_prices = self.folder / "other-source.html"
        same_prices.write_bytes(bulletin(FRI, saved=False))
        different.import_html(same_prices, BASE + "different-article.html")
        with self.assertRaisesRegex(PriceError, "冲突"):
            different.import_cache(archive)
        self.assertEqual(different.cached_dates(), [FRI])

    def test_failure_never_automatically_substitutes_an_older_file(self):
        self.import_day(FRI)
        with patch("prices._sync_bulletin", side_effect=PriceError("403")):
            with self.assertRaisesRegex(PriceError, "403"):
                self.store.fetch(MON)
        with self.assertRaises(PriceError):
            self.store.select_import(MON, FRI, confirmed_gap=False)
        self.store.select_import(MON, FRI, confirmed_gap=True)
        with patch("prices._sync_bulletin", side_effect=AssertionError("unexpected network")):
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

    def test_cached_future_publication_is_not_used(self):
        tomorrow = current_day() + timedelta(days=1)
        self.import_day(tomorrow)
        with self.assertRaisesRegex(PriceError, "晚于今天"):
            self.store.fetch(tomorrow + timedelta(days=1))
        with self.assertRaisesRegex(PriceError, "晚于今天"):
            self.store.cached_for_delivery(tomorrow + timedelta(days=1))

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
        with patch("prices._sync_bulletin", side_effect=_SyncUnavailable("同步不可用")), \
             patch("prices._download", side_effect=lambda url: (url, responses[url])) as download:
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

    def test_static_catalog_without_readable_links_is_a_clear_failure(self):
        with patch("prices._download", return_value=(CATALOG_URL, b"<script src='/list.js'></script>")):
            with self.assertRaisesRegex(PriceError, "无法确认"):
                _http_bulletin(FRI)


class PublicationGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.store = PriceStore(self.folder)

    def test_catalog_choice_allows_today_but_not_future(self):
        today = current_day()
        tomorrow = today + timedelta(days=1)
        self.assertEqual(_choose([(today, link(today))], today, None), (today, link(today)))
        with self.assertRaisesRegex(PriceError, "晚于今天"):
            _choose([(tomorrow, link(tomorrow))], tomorrow, None)

    def test_fetch_rejects_future_bulletin_from_any_provider(self):
        tomorrow = current_day() + timedelta(days=1)
        data = bulletin(tomorrow)
        result = parse_bulletin(data, link(tomorrow), tomorrow)
        with patch("prices._sync_bulletin", return_value=(data, result)):
            with self.assertRaisesRegex(PriceError, "晚于今天"):
                self.store.fetch(tomorrow + timedelta(days=1))
        self.assertEqual(self.store.cached_dates(), [])


class _Response:
    def __init__(self, url, data, content_length=None):
        self.url = url
        self.data = data
        self.headers = {} if content_length is None else {"Content-Length": str(content_length)}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def geturl(self):
        return self.url

    def read(self, size=-1):
        return self.data if size < 0 else self.data[:size]


class _Opener:
    def __init__(self, result):
        self.result = result

    def open(self, request, timeout):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class DownloadTests(unittest.TestCase):
    def test_declared_content_length_must_match(self):
        raw = bulletin(FRI)
        response = _Response(LINKS[FRI], raw[:-10], content_length=len(raw))
        with patch("prices.urlopen", return_value=response):
            with self.assertRaisesRegex(PriceError, "中断|长度"):
                _download(LINKS[FRI])

    def test_missing_content_length_still_reads(self):
        raw = bulletin(FRI)
        response = _Response(LINKS[FRI], raw)
        with patch("prices.urlopen", return_value=response):
            self.assertEqual(_download(LINKS[FRI]), (LINKS[FRI], raw))


class SyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.store = PriceStore(self.folder)

    def fetch_target(self, target):
        return self.store.fetch(target + timedelta(days=1))

    def test_downloads_fixed_urls_and_reuses_verified_cache(self):
        raw = bulletin(FRI)
        metadata = sync_metadata(FRI)
        seen = []

        def download(url, limit, accept, **kwargs):
            seen.append(url)
            return metadata if url == metadata_url(FRI) else raw

        delivery = FRI + timedelta(days=1)
        with patch("prices._sync_get", side_effect=download) as sync:
            first = self.store.fetch(delivery)
        self.assertEqual(first, parse_bulletin(raw, link(FRI), FRI))
        self.assertEqual(seen, [metadata_url(FRI), article_url(FRI)])
        self.assertEqual(sync.call_count, 2)
        with patch("prices._sync_get", side_effect=AssertionError("unexpected network")), \
             patch("prices._http_bulletin", side_effect=AssertionError("unexpected fallback")):
            self.assertEqual(self.store.fetch(delivery), first)

    def test_saves_verified_gap_for_offline_reuse(self):
        target = date(2020, 1, 6)
        published = date(2020, 1, 3)
        delivery = target + timedelta(days=1)
        metadata = sync_metadata(target, published)
        raw = bulletin(published)

        def download(url, limit, accept, **kwargs):
            return metadata if url == metadata_url(target) else raw

        with patch("prices._sync_get", side_effect=download) as sync:
            self.assertEqual(self.store.fetch(delivery).date, published)
        self.assertEqual(sync.call_count, 2)
        with closing(sqlite3.connect(self.store.database)) as db:
            self.assertEqual(db.execute("SELECT target,day FROM selections").fetchone(),
                             (target.isoformat(), published.isoformat()))
        with patch("prices._sync_bulletin", side_effect=AssertionError("unexpected network")):
            self.assertEqual(PriceStore(self.folder).fetch(delivery).date, published)

    def test_allows_same_day_publication_for_today(self):
        today = current_day()
        metadata = sync_metadata(today)
        raw = bulletin(today)

        def download(url, limit, accept, **kwargs):
            return metadata if url == metadata_url(today) else raw

        with patch("prices._sync_get", side_effect=download):
            self.assertEqual(self.store.fetch(today + timedelta(days=1)).date, today)

    def test_rejects_old_publication_while_target_is_open(self):
        today = current_day()
        published = today - timedelta(days=5)
        for target in (today, today + timedelta(days=1)):
            with self.subTest(target=target), \
                 patch("prices._sync_get", return_value=sync_metadata(target, published)) as sync, \
                 patch("prices._http_bulletin", side_effect=AssertionError("must not fall back")):
                with self.assertRaisesRegex(PriceError, "不能沿用"):
                    self.fetch_target(target)
            self.assertEqual(sync.call_count, 1)

    def test_rejects_publication_after_beijing_today_even_at_future_target(self):
        today = current_day()
        target = today + timedelta(days=1)
        for published in (target, target + timedelta(days=1)):
            with self.subTest(published=published), \
                 patch("prices._sync_get", return_value=sync_metadata(target, published)), \
                 patch("prices._http_bulletin", side_effect=AssertionError("must not fall back")):
                with self.assertRaisesRegex(PriceError, "晚于今天"):
                    self.fetch_target(target)

    def test_bad_metadata_never_falls_back(self):
        cases = {
            "boolean schema": {"schema": True},
            "float schema": {"schema": 1.0},
            "wrong target": {"target": MON.isoformat()},
            "future publication": {"published": MON.isoformat()},
            "http source": {"source_url": link(FRI).replace("https://", "http://", 1)},
            "malformed source": {
                "source_url": "https://[fgw.nantong.gov.cn/ntsfgw/zfspjg/content/x.html"},
            "bad digest": {"sha256": "A" * 64},
        }
        for name, changes in cases.items():
            with self.subTest(name), \
                 patch("prices._sync_get", return_value=sync_metadata(FRI, overrides=changes)), \
                 patch("prices._http_bulletin", side_effect=AssertionError("must not fall back")):
                with self.assertRaises(PriceError):
                    self.fetch_target(FRI)
        with patch("prices._sync_get", return_value=b"{"), \
             patch("prices._http_bulletin", side_effect=AssertionError("must not fall back")):
            with self.assertRaisesRegex(PriceError, "JSON"):
                self.fetch_target(FRI)

    def test_article_hash_mismatch_never_falls_back(self):
        metadata = sync_metadata(FRI)
        tampered = bulletin(FRI).replace(b"<td>5</td>", b"<td>6</td>", 1)

        def download(url, limit, accept, **kwargs):
            return metadata if url == metadata_url(FRI) else tampered

        with patch("prices._sync_get", side_effect=download), \
             patch("prices._http_bulletin", side_effect=AssertionError("must not fall back")):
            with self.assertRaisesRegex(PriceError, "SHA-256"):
                self.fetch_target(FRI)

    def test_unavailable_sync_falls_back_to_public_catalog(self):
        direct = (bulletin(FRI), parse_bulletin(bulletin(FRI), link(FRI), FRI))
        with patch("prices._sync_get", side_effect=_SyncUnavailable("HTTP 503")), \
             patch("prices._http_bulletin", return_value=direct) as fallback:
            self.assertEqual(self.fetch_target(FRI), direct[1])
        fallback.assert_called_once_with(FRI)

    def test_unavailable_sync_and_direct_report_both_errors(self):
        with patch("prices._sync_get", side_effect=_SyncUnavailable("同步 503")), \
             patch("prices._http_bulletin", side_effect=PriceError("官网 403")):
            with self.assertRaisesRegex(PriceError, "同步 503.*官网 403"):
                self.fetch_target(FRI)

    def test_interrupted_sync_falls_back_to_public_catalog(self):
        direct = (bulletin(FRI), parse_bulletin(bulletin(FRI), link(FRI), FRI))
        with patch("prices.build_opener", return_value=_Opener(IncompleteRead(b"x", 10))), \
             patch("prices._http_bulletin", return_value=direct) as fallback:
            self.assertEqual(self.fetch_target(FRI), direct[1])
        fallback.assert_called_once_with(FRI)

    def test_interrupted_public_catalog_is_a_price_error(self):
        with patch("prices.urlopen", side_effect=IncompleteRead(b"x", 10)):
            with self.assertRaisesRegex(PriceError, "中断"):
                _http_bulletin(FRI)

    def test_certificate_failure_is_explicit_and_never_falls_back(self):
        failure = SSLCertVerificationError(1, "certificate verify failed")
        for error in (failure, URLError(failure)):
            with self.subTest(error=type(error).__name__), \
                 patch("prices.build_opener", return_value=_Opener(error)), \
                 patch("prices._http_bulletin", side_effect=AssertionError("must not fall back")):
                with self.assertRaisesRegex(PriceError, "证书") as raised:
                    self.fetch_target(FRI)
                self.assertNotIsInstance(raised.exception, _SyncUnavailable)
        with patch("prices._sync_get", side_effect=URLError(failure)), \
             patch("prices._http_bulletin", side_effect=AssertionError("must not fall back")):
            with self.assertRaisesRegex(PriceError, "证书"):
                self.fetch_target(FRI)


class FreshnessTests(unittest.TestCase):
    T0 = 1_000_000
    TTL = 24 * 60 * 60

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.store = PriceStore(self.folder)

    def serve(self, target, metadata, raw):
        def download(url, limit, accept, **kwargs):
            return metadata if url == metadata_url(target) else raw
        return download

    def sync_once(self, target, published=None, raw=None, now=None):
        raw = bulletin(published or target) if raw is None else raw
        metadata = sync_metadata(target, published, raw=raw)
        with patch("prices._utc_epoch", return_value=now or self.T0), \
             patch("prices._sync_get", side_effect=self.serve(target, metadata, raw)):
            return self.store.fetch(target + timedelta(days=1))

    def test_existing_database_keeps_manual_cache_offline(self):
        old = self.folder / "old"
        old.mkdir()
        with closing(sqlite3.connect(old / "prices.sqlite3")) as db, db:
            db.executescript("""
                CREATE TABLE bulletins (day TEXT PRIMARY KEY, url TEXT NOT NULL, html BLOB NOT NULL);
                CREATE TABLE selections (target TEXT PRIMARY KEY, day TEXT NOT NULL REFERENCES bulletins(day));
            """)
            db.execute("INSERT INTO bulletins VALUES (?, ?, ?)",
                       (FRI.isoformat(), link(FRI), bulletin(FRI)))
            db.execute("INSERT INTO selections VALUES (?, ?)", (MON.isoformat(), FRI.isoformat()))
        store = PriceStore(old)
        with patch("prices._utc_epoch", return_value=self.T0), \
             patch("prices._sync_bulletin", side_effect=AssertionError("unexpected network")):
            self.assertEqual(store.fetch(TUE).date, FRI)
            self.assertEqual(store.fetch(FRI + timedelta(days=1)).date, FRI)
        with closing(sqlite3.connect(store.database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sync_checks").fetchone()[0], 0)

    def test_synced_target_reused_within_24_hours(self):
        target = date(2020, 1, 6)
        self.assertEqual(self.sync_once(target).date, target)
        self.assertEqual(self.store._checked_at(target), self.T0)
        with patch("prices._utc_epoch", return_value=self.T0 + self.TTL - 1), \
             patch("prices._sync_bulletin", side_effect=AssertionError("unexpected network")):
            self.assertEqual(self.store.fetch(target + timedelta(days=1)).date, target)

    def test_stale_gap_is_replaced_by_late_publication(self):
        target = date(2020, 1, 6)
        old = date(2020, 1, 3)
        self.assertEqual(self.sync_once(target, old).date, old)
        with patch("prices._utc_epoch", return_value=self.T0 + self.TTL), \
             patch("prices._sync_get",
                   side_effect=self.serve(target, sync_metadata(target), bulletin(target))):
            self.assertEqual(self.store.fetch(target + timedelta(days=1)).date, target)
        with closing(sqlite3.connect(self.store.database)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM selections WHERE target=?",
                                         (target.isoformat(),)).fetchone())
            self.assertEqual(db.execute("SELECT checked_at FROM sync_checks WHERE target=?",
                                        (target.isoformat(),)).fetchone()[0], self.T0 + self.TTL)

    def test_stale_exact_day_refreshes_changed_article(self):
        target = date(2020, 1, 6)
        first_raw = bulletin(target)
        changed_raw = first_raw.replace(b"5.08", b"6.01")
        self.assertEqual(self.sync_once(target, raw=first_raw).rows[0].price, Decimal("5.08"))
        with patch("prices._utc_epoch", return_value=self.T0 + self.TTL), \
             patch("prices._sync_get",
                   side_effect=self.serve(target, sync_metadata(target, raw=changed_raw), changed_raw)):
            self.assertEqual(self.store.fetch(target + timedelta(days=1)).rows[0].price, Decimal("6.01"))
        self.assertEqual(self.store.get(target).rows[0].price, Decimal("6.01"))
        self.assertEqual(self.store._checked_at(target), self.T0 + self.TTL)

    def test_temporary_outage_keeps_old_value_and_timestamp(self):
        target = date(2020, 1, 6)
        self.assertEqual(self.sync_once(target).date, target)
        with patch("prices._utc_epoch", return_value=self.T0 + self.TTL + 1), \
             patch("prices._sync_bulletin", side_effect=_SyncUnavailable("HTTP 503")), \
             patch("prices._http_bulletin", side_effect=AssertionError("must not go direct")):
            self.assertEqual(self.store.fetch(target + timedelta(days=1)).date, target)
        self.assertEqual(self.store._checked_at(target), self.T0)

    def test_revoked_gap_is_not_used_offline(self):
        target = date(2020, 1, 6)
        old = date(2020, 1, 3)
        self.assertEqual(self.sync_once(target, old).date, old)
        with patch("prices._utc_epoch", return_value=self.T0 + self.TTL), \
             patch("prices._sync_get", side_effect=_SyncMissing("HTTP 404")), \
             patch("prices._http_bulletin", side_effect=PriceError("官网无结果")) as direct:
            with self.assertRaisesRegex(PriceError, "撤回"):
                self.store.fetch(target + timedelta(days=1))
        direct.assert_called_once_with(target)
        with closing(sqlite3.connect(self.store.database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM selections").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sync_checks").fetchone()[0], 0)
        restarted = PriceStore(self.folder)
        with patch("prices._utc_epoch", return_value=self.T0 + self.TTL + 1), \
             patch("prices._sync_bulletin", side_effect=_SyncUnavailable("HTTP 503")), \
             patch("prices._http_bulletin", side_effect=PriceError("官网无结果")):
            with self.assertRaises(PriceError):
                restarted.fetch(target + timedelta(days=1))
        self.assertIsNone(restarted.cached_for_delivery(target + timedelta(days=1)))

    def test_revoked_gap_accepts_newer_direct_bulletin(self):
        target = date(2020, 1, 6)
        old = date(2020, 1, 3)
        newer = date(2020, 1, 4)
        self.assertEqual(self.sync_once(target, old).date, old)
        direct = (bulletin(newer), parse_bulletin(bulletin(newer), link(newer), newer))
        with patch("prices._utc_epoch", return_value=self.T0 + self.TTL), \
             patch("prices._sync_get", side_effect=_SyncMissing("HTTP 410")), \
             patch("prices._http_bulletin", return_value=direct):
            self.assertEqual(self.store.fetch(target + timedelta(days=1)).date, newer)
        with closing(sqlite3.connect(self.store.database)) as db:
            self.assertEqual(db.execute("SELECT day FROM selections WHERE target=?",
                                        (target.isoformat(),)).fetchone()[0], newer.isoformat())
            self.assertEqual(self.store._checked_at(target), self.T0 + self.TTL)

    def test_revoked_gap_stays_pending_then_accepts_newer(self):
        target = date(2020, 1, 6)
        old = date(2020, 1, 3)
        newer = date(2020, 1, 4)
        delivery = target + timedelta(days=1)
        self.assertEqual(self.sync_once(target, old).date, old)
        old_direct = (bulletin(old), parse_bulletin(bulletin(old), link(old), old))
        for store in (self.store, self.store, PriceStore(self.folder)):
            with self.subTest(store=id(store)), \
                 patch("prices._utc_epoch", return_value=self.T0 + self.TTL), \
                 patch("prices._sync_get", side_effect=_SyncMissing("HTTP 404")), \
                 patch("prices._http_bulletin", return_value=old_direct):
                with self.assertRaisesRegex(PriceError, "旧公示"):
                    store.fetch(delivery)
            self.assertIsNone(store.cached_for_delivery(delivery))
        newer_direct = (bulletin(newer), parse_bulletin(bulletin(newer), link(newer), newer))
        with patch("prices._utc_epoch", return_value=self.T0 + self.TTL), \
             patch("prices._sync_get", side_effect=_SyncMissing("HTTP 404")), \
             patch("prices._http_bulletin", return_value=newer_direct):
            self.assertEqual(self.store.fetch(delivery).date, newer)
        with closing(sqlite3.connect(self.store.database)) as db:
            self.assertEqual(db.execute("SELECT day FROM selections WHERE target=?",
                                        (target.isoformat(),)).fetchone()[0], newer.isoformat())
            self.assertEqual(db.execute("SELECT COUNT(*) FROM revocations").fetchone()[0], 0)
        later = self.T0 + 2 * self.TTL + 1
        with patch("prices._utc_epoch", return_value=later), \
             patch("prices._sync_get",
                   side_effect=self.serve(target, sync_metadata(target), bulletin(target))):
            corrected = self.store.fetch(delivery)
        self.assertEqual(corrected.date, target)
        self.assertEqual(self.store._checked_at(target), later)

    def test_article_missing_does_not_revoke_mapping(self):
        target = date(2020, 1, 6)
        old = date(2020, 1, 3)
        self.assertEqual(self.sync_once(target, old).date, old)
        metadata = sync_metadata(target, old)

        def download(url, limit, accept, **kwargs):
            if url == metadata_url(target):
                return metadata
            raise PriceError("article 404")

        with patch("prices._utc_epoch", return_value=self.T0 + self.TTL), \
             patch("prices._sync_get", side_effect=download), \
             patch("prices._http_bulletin", side_effect=AssertionError("must not fall back")):
            with self.assertRaisesRegex(PriceError, "article 404"):
                self.store.fetch(target + timedelta(days=1))
        with closing(sqlite3.connect(self.store.database)) as db:
            self.assertEqual(db.execute("SELECT day FROM selections WHERE target=?",
                                        (target.isoformat(),)).fetchone()[0], old.isoformat())
            self.assertEqual(self.store._checked_at(target), self.T0)

    def test_integrity_failure_is_not_served_from_cache(self):
        target = date(2020, 1, 6)
        self.assertEqual(self.sync_once(target).date, target)
        with patch("prices._utc_epoch", return_value=self.T0 + self.TTL), \
             patch("prices._sync_bulletin", side_effect=PriceError("摘要不符")), \
             patch("prices._http_bulletin", side_effect=AssertionError("must not fall back")):
            with self.assertRaisesRegex(PriceError, "摘要"):
                self.store.fetch(target + timedelta(days=1))
        self.assertEqual(self.store._checked_at(target), self.T0)

    def test_prefetch_does_not_skip_stale_checks(self):
        target = date(2020, 1, 6)
        delivery = target + timedelta(days=1)
        self.assertEqual(self.sync_once(target).date, target)
        with patch("prices._utc_epoch", return_value=self.T0 + 100), \
             patch("prices._sync_bulletin", side_effect=AssertionError("unexpected network")):
            fresh = self.store.prefetch([delivery])
        self.assertEqual(fresh[0].status, "已有缓存")
        changed = bulletin(target).replace(b"5.08", b"6.01")
        with patch("prices._utc_epoch", return_value=self.T0 + self.TTL), \
             patch("prices._sync_get",
                   side_effect=self.serve(target, sync_metadata(target, raw=changed), changed)):
            stale = self.store.prefetch([delivery])
        self.assertEqual((stale[0].published, stale[0].status), (target, "已获取"))
        self.assertEqual(self.store.get(target).rows[0].price, Decimal("6.01"))


class SyncTransportTests(unittest.TestCase):
    def setUp(self):
        self.url = metadata_url(FRI)

    def test_http_status_classification(self):
        for status in (404, 410):
            with self.subTest(status=status), patch(
                    "prices.build_opener",
                    return_value=_Opener(HTTPError(self.url, status, "error", {}, None))):
                with self.assertRaises(_SyncMissing):
                    _sync_get(self.url, 1024, "application/json", missing=True)
        for status in (429, 503):
            with self.subTest(status=status), patch(
                    "prices.build_opener",
                    return_value=_Opener(HTTPError(self.url, status, "error", {}, None))):
                with self.assertRaises(_SyncUnavailable):
                    _sync_get(self.url, 1024, "application/json")
        for status in (404, 701):
            with self.subTest(status=status), patch(
                    "prices.build_opener",
                    return_value=_Opener(HTTPError(self.url, status, "error", {}, None))):
                with self.assertRaises(PriceError) as raised:
                    _sync_get(self.url, 1024, "text/html")
                self.assertNotIsInstance(raised.exception, _SyncUnavailable)
                self.assertNotIsInstance(raised.exception, _SyncMissing)

    def test_interrupted_response_is_an_availability_failure(self):
        with patch("prices.build_opener", return_value=_Opener(IncompleteRead(b"x", 10))):
            with self.assertRaises(_SyncUnavailable):
                _sync_get(self.url, 1024, "application/json")

    def test_redirect_wrong_address_and_oversize_are_strict_failures(self):
        cases = [
            (HTTPError(self.url, 302, "Found", {}, None), "重定向"),
            (_Response("https://other.invalid/article", b"{}"), "意外地址"),
            (_Response(self.url, b"x" * 1025), "过大"),
        ]
        for result, message in cases:
            with self.subTest(message=message), patch("prices.build_opener", return_value=_Opener(result)):
                with self.assertRaisesRegex(PriceError, message) as raised:
                    _sync_get(self.url, 1024, "application/json")
                self.assertNotIsInstance(raised.exception, _SyncUnavailable)

    def test_only_fixed_https_service_is_allowed(self):
        with self.assertRaises(PriceError):
            _sync_get(self.url + "?redirect=1", 1024, "application/json")
        with self.assertRaises(PriceError):
            _sync_get(self.url.replace("https://", "http://", 1), 1024, "application/json")


if __name__ == "__main__":
    unittest.main()

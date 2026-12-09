import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import price_collector
from prices import CATALOG_URL, PriceError


TODAY = date(2026, 12, 9)
BASE = CATALOG_URL.rsplit("/", 1)[0] + "/content/"


def official(day):
    return BASE + f"{day.isoformat()}.html"


def title(day):
    return f"{day.year}年{day.month}月{day.day}日南通市区部分市场主副食品价格"


def article(day, price="5.08"):
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8">
        <title>{title(day)} - 市发改委</title></head>
        <body><h1>{title(day)}</h1>
        <table><tbody>
        <tr><th>商品</th><th>规格/等级</th><th>计量单位</th><th>平均价</th></tr>
        <tr><td>小葱</td><td>新鲜一级</td><td>元/500克</td><td>{price}</td></tr>
        </tbody></table></body></html>""".encode()


def catalogue(days):
    links = "".join(
        f'<li><a href="{official(day)}" title="{title(day)}">{title(day)}</a></li>'
        for day in days
    )
    return f"<!DOCTYPE html><html><body><ul>{links}</ul></body></html>".encode()


class Site:
    def __init__(self, days, *, failures=(), prices=None):
        self.days = sorted(set(days), reverse=True)
        self.failures = set(failures)
        self.prices = prices or {}
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        if url in self.failures:
            raise PriceError(f"official site unavailable: {url}")
        if url == CATALOG_URL:
            return CATALOG_URL, catalogue(self.days)
        for day in self.days:
            if url == official(day):
                return url, article(day, self.prices.get(day, "5.08"))
        raise PriceError(f"unexpected URL: {url}")

    @property
    def article_calls(self):
        return [url for url in self.calls if url != CATALOG_URL]


def run(root, site, **options):
    options.setdefault("delay", 0)
    with patch.object(price_collector, "_download", site), patch.object(
        price_collector, "_today", return_value=TODAY
    ):
        return price_collector.collect(root, **options)


def run_main(root, site):
    with patch.object(price_collector, "_download", site), patch.object(
        price_collector, "_today", return_value=TODAY
    ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        return price_collector.main(["--output", str(root), "--delay", "0"])


def manifest(root, target):
    path = Path(root) / "days" / f"{target.isoformat()}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def manifest_exists(root, target):
    return (Path(root) / "days" / f"{target.isoformat()}.json").exists()


def snapshot(root):
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(Path(root).rglob("*"))
        if path.is_file()
    }


class CollectorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_today_article_publishes_exact_date_and_protocol_fields(self):
        site = Site([TODAY])
        result = run(self.root, site)
        self.assertTrue(result.ok)
        self.assertEqual(result.written, (TODAY,))

        sha256 = hashlib.sha256(article(TODAY)).hexdigest()
        self.assertEqual(
            manifest(self.root, TODAY),
            {
                "schema": 1,
                "target": TODAY.isoformat(),
                "published": TODAY.isoformat(),
                "source_url": official(TODAY),
                "sha256": sha256,
            },
        )
        self.assertEqual(
            (self.root / "articles" / f"{sha256}.html").read_bytes(), article(TODAY)
        )
        self.assertEqual(run_main(self.root, site), 0)

    def test_future_catalogue_dates_are_excluded(self):
        tomorrow = TODAY + timedelta(days=1)
        site = Site([tomorrow, TODAY])
        result = run(self.root, site)
        self.assertTrue(result.ok)
        self.assertTrue(manifest_exists(self.root, TODAY))
        self.assertFalse(manifest_exists(self.root, tomorrow))
        self.assertNotIn(official(tomorrow), site.calls)

    def test_today_bounds_closed_gap_without_mapping_today_to_older_article(self):
        older = TODAY - timedelta(days=3)
        result = run(self.root, Site([TODAY, older]))
        self.assertTrue(result.ok)
        self.assertEqual(manifest(self.root, TODAY)["published"], TODAY.isoformat())
        for offset in (1, 2):
            target = TODAY - timedelta(days=offset)
            self.assertEqual(manifest(self.root, target)["published"], older.isoformat())
            self.assertEqual(manifest(self.root, target)["target"], target.isoformat())

    def test_missing_today_never_creates_trailing_gap(self):
        newest = TODAY - timedelta(days=2)
        older = TODAY - timedelta(days=4)
        result = run(self.root, Site([newest, older]))
        self.assertTrue(result.ok)
        self.assertFalse(manifest_exists(self.root, TODAY))
        self.assertFalse(manifest_exists(self.root, TODAY - timedelta(days=1)))
        self.assertEqual(manifest(self.root, newest)["published"], newest.isoformat())
        self.assertEqual(
            manifest(self.root, TODAY - timedelta(days=3))["published"],
            older.isoformat(),
        )

    def test_failed_article_keeps_partial_success_without_bridging(self):
        failed = TODAY - timedelta(days=1)
        older = TODAY - timedelta(days=4)
        site = Site([TODAY, failed, older], failures={official(failed)})
        result = run(self.root, site)
        self.assertFalse(result.ok)
        self.assertTrue(any(failed.isoformat() in text for text in result.failures))
        self.assertEqual(manifest(self.root, TODAY)["published"], TODAY.isoformat())
        self.assertEqual(manifest(self.root, older)["published"], older.isoformat())
        for offset in (1, 2, 3):
            self.assertFalse(manifest_exists(self.root, TODAY - timedelta(days=offset)))
        self.assertEqual(run_main(self.root, site), 1)

    def test_repeated_run_reuses_cache_and_writes_nothing(self):
        older = TODAY - timedelta(days=3)
        site = Site([TODAY, older])
        first = run(self.root, site)
        self.assertTrue(first.ok)
        self.assertEqual(set(site.article_calls), {official(TODAY), official(older)})

        before = snapshot(self.root)
        site.calls.clear()
        second = run(self.root, site)
        self.assertTrue(second.ok)
        self.assertEqual(second.written, ())
        self.assertTrue(second.unchanged)
        self.assertEqual(site.article_calls, [])
        self.assertEqual(snapshot(self.root), before)

    def test_late_article_insertion_repairs_existing_gap_manifests(self):
        old = TODAY - timedelta(days=7)
        new = TODAY - timedelta(days=3)
        first = run(self.root, Site([TODAY, old]))
        self.assertTrue(first.ok)
        self.assertEqual(
            manifest(self.root, TODAY - timedelta(days=1))["published"], old.isoformat()
        )
        self.assertEqual(
            manifest(self.root, TODAY - timedelta(days=2))["published"], old.isoformat()
        )

        second = run(self.root, Site([TODAY, new, old]))
        self.assertTrue(second.ok)
        self.assertEqual(manifest(self.root, new)["published"], new.isoformat())
        for offset in (1, 2):
            self.assertEqual(
                manifest(self.root, TODAY - timedelta(days=offset))["published"],
                new.isoformat(),
            )
        for offset in (4, 5, 6):
            self.assertEqual(
                manifest(self.root, TODAY - timedelta(days=offset))["published"],
                old.isoformat(),
            )

    def test_failed_newer_boundary_does_not_remap_saved_gap_target(self):
        older = TODAY - timedelta(days=4)
        inserted = TODAY - timedelta(days=2)
        failed = TODAY - timedelta(days=1)
        oldest = TODAY - timedelta(days=6)

        first = run(self.root, Site([TODAY, older]))
        self.assertTrue(first.ok)
        self.assertEqual(manifest(self.root, failed)["published"], older.isoformat())
        self.assertEqual(
            manifest(self.root, TODAY - timedelta(days=2))["published"],
            older.isoformat(),
        )

        second = run(
            self.root,
            Site(
                [TODAY, failed, inserted, older, oldest],
                failures={official(failed)},
            ),
        )
        self.assertFalse(second.ok)
        self.assertTrue(any(failed.isoformat() in text for text in second.failures))
        self.assertFalse(manifest_exists(self.root, failed))
        self.assertEqual(manifest(self.root, inserted)["published"], inserted.isoformat())
        self.assertIn(inserted, second.written)
        self.assertEqual(
            manifest(self.root, TODAY - timedelta(days=3))["published"],
            older.isoformat(),
        )
        self.assertEqual(
            manifest(self.root, TODAY - timedelta(days=4))["published"],
            older.isoformat(),
        )
        self.assertEqual(
            manifest(self.root, TODAY - timedelta(days=5))["published"],
            oldest.isoformat(),
        )
        self.assertEqual(manifest(self.root, oldest)["published"], oldest.isoformat())
        self.assertIn(oldest, second.written)
        self.assertEqual(manifest(self.root, TODAY)["published"], TODAY.isoformat())

    def test_saved_exact_date_is_not_lowered_past_failed_newer_entry(self):
        exact = TODAY - timedelta(days=3)
        older = TODAY - timedelta(days=6)
        failed = TODAY - timedelta(days=2)

        first = run(self.root, Site([TODAY, exact, older]))
        self.assertTrue(first.ok)
        exact_manifest = manifest(self.root, exact)
        self.assertEqual(exact_manifest["published"], exact.isoformat())

        logs: list[str] = []
        second = run(
            self.root,
            Site([TODAY, failed, older], failures={official(failed)}),
            log=logs.append,
        )
        self.assertFalse(second.ok)
        self.assertEqual(manifest(self.root, exact), exact_manifest)
        self.assertTrue(
            (self.root / "articles" / f"{exact_manifest['sha256']}.html").exists()
        )
        for offset in (1, 2):
            self.assertFalse(
                manifest_exists(self.root, TODAY - timedelta(days=offset))
            )
        for offset in (4, 5):
            self.assertEqual(
                manifest(self.root, TODAY - timedelta(days=offset))["published"],
                older.isoformat(),
            )
        self.assertEqual(second.preserved, ())
        self.assertTrue(any("withdrew day" in text for text in logs))

    def test_same_url_correction_refreshes_every_referencing_manifest(self):
        older = TODAY - timedelta(days=4)
        first = run(self.root, Site([TODAY, older], prices={older: "5.08"}))
        self.assertTrue(first.ok)
        old_sha = manifest(self.root, older)["sha256"]
        for offset in (1, 2, 3):
            self.assertEqual(
                manifest(self.root, TODAY - timedelta(days=offset))["sha256"], old_sha
            )

        second = run(
            self.root,
            Site([TODAY, older], prices={older: "6.00"}),
            recheck_hours=0,
        )
        self.assertTrue(second.ok)
        new_sha = hashlib.sha256(article(older, "6.00")).hexdigest()
        self.assertNotEqual(old_sha, new_sha)
        for target in (
            older,
            TODAY - timedelta(days=1),
            TODAY - timedelta(days=2),
            TODAY - timedelta(days=3),
        ):
            self.assertEqual(manifest(self.root, target)["sha256"], new_sha)
        self.assertTrue((self.root / "articles" / f"{old_sha}.html").exists())
        self.assertTrue((self.root / "articles" / f"{new_sha}.html").exists())

    def test_failed_refresh_preserves_existing_manifests(self):
        older = TODAY - timedelta(days=4)
        first = run(self.root, Site([TODAY, older]))
        self.assertTrue(first.ok)
        older_sha = manifest(self.root, older)["sha256"]
        gap_sha = manifest(self.root, TODAY - timedelta(days=1))["sha256"]

        failing = Site([TODAY, older], failures={official(older)})
        second = run(self.root, failing, recheck_hours=0)
        self.assertFalse(second.ok)
        self.assertEqual(manifest(self.root, older)["sha256"], older_sha)
        self.assertEqual(
            manifest(self.root, TODAY - timedelta(days=1))["sha256"], gap_sha
        )
        self.assertEqual(manifest(self.root, TODAY)["published"], TODAY.isoformat())

    def test_invalid_manifest_is_reported_without_blocking_publication(self):
        path = self.root / "days" / f"{TODAY.isoformat()}.json"
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "target": TODAY.isoformat(),
                    "published": TODAY.isoformat(),
                    "source_url": "https://example.invalid/ntsfgw/zfspjg/content/x.html",
                    "sha256": "0" * 64,
                }
            ),
            encoding="utf-8",
        )

        result = run(self.root, Site([TODAY]))
        self.assertFalse(result.ok)
        self.assertTrue(any("days/" in text for text in result.failures))
        self.assertIn(TODAY, result.written)
        self.assertEqual(manifest(self.root, TODAY)["source_url"], official(TODAY))

    def test_default_window_covers_six_week_first_page_without_pagination(self):
        offsets = sorted({round(index * 42 / 28) for index in range(29)})
        days = [TODAY - timedelta(days=offset) for offset in offsets]
        self.assertEqual(len(days), 29)
        oldest = days[-1]
        self.assertEqual(oldest, TODAY - timedelta(days=42))

        result = run(self.root, Site(days))
        self.assertTrue(result.ok)
        self.assertEqual(manifest(self.root, oldest)["published"], oldest.isoformat())
        self.assertGreaterEqual(len(result.written), 29)


if __name__ == "__main__":
    unittest.main()

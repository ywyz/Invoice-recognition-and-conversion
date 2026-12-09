"""Archive official Nantong food-price bulletins as verified static v1 data.

The output directory is the root served by Caddy:

    articles/<sha256>.html   original response bytes, content addressed
    days/<target>.json       the bulletin applicable on that target day

Each run checks the recent catalogue window, validates article dates with
``prices.parse_bulletin``, publishes every exact date immediately (including
today) and fills only closed gaps between consecutive verified entries.
Failures never remove or replace existing valid public records, but a gap
mapping disproved by a newer dated catalogue entry is withdrawn when no
verified replacement exists.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlsplit

from prices import (
    CATALOG_URL,
    PriceError,
    _catalog_links,
    _download,
    _official_url,
    _read_html,
    parse_bulletin,
)


SCHEMA = 1
MAX_HTML_BYTES = 16 * 1024 * 1024
DEFAULT_WEEKS = 8
DEFAULT_MAX_PAGES = 12
DEFAULT_DELAY = 1.0
DEFAULT_RECHECK_DAYS = 7
DEFAULT_RECHECK_HOURS = 24.0

_MANIFEST_FIELDS = frozenset({"schema", "target", "published", "source_url", "sha256"})
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_CST = timezone(timedelta(hours=8))

Log = Callable[[str], None]


class ArchiveError(PriceError):
    """The archive cannot be updated safely from the available evidence."""


@dataclass(frozen=True)
class CollectionResult:
    written: tuple[date, ...] = ()
    unchanged: tuple[date, ...] = ()
    preserved: tuple[date, ...] = ()
    failures: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.failures


@dataclass(frozen=True)
class _CatalogEntry:
    day: date
    url: str


@dataclass(frozen=True)
class _DayRecord:
    target: date
    published: date
    source_url: str
    sha256: str
    object_path: Path


@dataclass(frozen=True)
class _Article:
    published: date
    source_url: str
    sha256: str
    object_path: Path


@dataclass(frozen=True)
class _Rules:
    today: date
    cutoff: date
    recheck_days: int
    recheck_hours: float


class _Pacer:
    """Space ordinary public requests by at least ``delay`` seconds."""

    def __init__(self, delay: float):
        self.delay = delay
        self._last: float | None = None

    def get(self, url: str):
        if self._last is not None and self.delay > 0:
            remaining = self.delay - (time.monotonic() - self._last)
            if remaining > 0:
                time.sleep(remaining)
        try:
            return _download(url)
        finally:
            self._last = time.monotonic()


def _stderr(message: str) -> None:
    print(message, file=sys.stderr)


def _today() -> date:
    return datetime.now(_CST).date()


def _compact(value: str) -> str:
    return re.sub(r"\s+", "", value)


def _require_https(url: str, *, article: bool) -> str:
    normalized = _official_url(url, article=article)
    if urlsplit(normalized).scheme != "https":
        raise ArchiveError(f"only the official HTTPS site is accepted: {normalized}")
    return normalized


def _source_path(url: str) -> str:
    return urlsplit(url).path


def _ensure_public_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o755)
    if os.name == "posix":
        os.chmod(path, 0o755)


def _ensure_public_file(path: Path | str) -> None:
    if os.name == "posix":
        os.chmod(path, 0o644)


def _prepare(directory: str | os.PathLike[str]) -> tuple[Path, Path]:
    root = Path(directory)
    if root.exists() and not root.is_dir():
        raise ArchiveError(f"output path is not a directory: {root}")
    root.mkdir(parents=True, exist_ok=True)
    articles = root / "articles"
    days = root / "days"
    _ensure_public_dir(articles)
    _ensure_public_dir(days)
    return articles, days


def _read_bounded(path: Path) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(MAX_HTML_BYTES + 1)
    if len(data) > MAX_HTML_BYTES:
        raise ArchiveError(f"{path.name} exceeds the bounded file size")
    return data


def _atomic_write(path: Path, data: bytes) -> bool:
    """Replace ``path`` atomically, skipping identical content."""
    try:
        if path.stat().st_size == len(data) and path.read_bytes() == data:
            _ensure_public_file(path)
            return False
    except FileNotFoundError:
        pass

    descriptor, temporary = tempfile.mkstemp(
        prefix=".price-collector-", dir=str(path.parent)
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        _ensure_public_file(temporary)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return True


def _date_value(value: object, field: str) -> date:
    if not isinstance(value, str) or not _DAY_RE.fullmatch(value):
        raise ArchiveError(f"{field} must be YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ArchiveError(f"{field} is not a valid date") from exc
    if parsed.isoformat() != value:
        raise ArchiveError(f"{field} must be canonical YYYY-MM-DD")
    return parsed


def _sha_value(value: object) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise ArchiveError("sha256 must be 64 lowercase hexadecimal characters")
    return value


def _object_path(articles: Path, sha256: str) -> Path:
    return articles / f"{_sha_value(sha256)}.html"


def _validate_manifest(data: object, path: Path, articles: Path) -> _DayRecord:
    if not isinstance(data, dict) or set(data) != _MANIFEST_FIELDS:
        raise ArchiveError("day manifest must contain exactly the v1 fields")
    if type(data["schema"]) is not int or data["schema"] != SCHEMA:
        raise ArchiveError("day manifest schema must be 1")
    target = _date_value(data["target"], "target")
    published = _date_value(data["published"], "published")
    if path.stem != target.isoformat():
        raise ArchiveError("day manifest target does not match its filename")
    if target < published:
        raise ArchiveError("target cannot predate the published article")
    raw_source = data["source_url"]
    if not isinstance(raw_source, str):
        raise ArchiveError("day manifest source_url must be an official article URL")
    source_url = _require_https(raw_source, article=True)
    if source_url != raw_source:
        raise ArchiveError("day manifest source_url is not canonical")
    sha256 = _sha_value(data["sha256"])
    return _DayRecord(
        target=target,
        published=published,
        source_url=source_url,
        sha256=sha256,
        object_path=_object_path(articles, sha256),
    )


def _load_manifest_file(path: Path, articles: Path) -> _DayRecord:
    try:
        data = json.loads(_read_bounded(path).decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ArchiveError("day manifest is not valid UTF-8 JSON") from exc
    return _validate_manifest(data, path, articles)


def _load_manifests(
    days: Path, articles: Path, failures: list[str], log: Log
) -> dict[date, _DayRecord]:
    records: dict[date, _DayRecord] = {}
    for path in sorted(days.glob("*.json")):
        if not _DAY_RE.fullmatch(path.stem):
            log(f"warning: ignoring non-v1 file days/{path.name}")
            continue
        if path.is_symlink():
            message = f"days/{path.name}: symbolic links are not accepted"
            failures.append(message)
            log(f"error: {message}")
            continue
        try:
            record = _load_manifest_file(path, articles)
        except (PriceError, OSError) as exc:
            message = f"days/{path.name}: {exc}"
            failures.append(message)
            log(f"error: {message}")
            continue
        records[record.target] = record
    return records


def _stored_articles(
    records: dict[date, _DayRecord], failures: list[str], log: Log
) -> dict[tuple[date, str], _Article]:
    articles: dict[tuple[date, str], _Article] = {}
    blocked: set[tuple[date, str]] = set()
    for record in records.values():
        key = (record.published, _source_path(record.source_url))
        if key in blocked:
            continue
        article = _Article(
            published=record.published,
            source_url=record.source_url,
            sha256=record.sha256,
            object_path=record.object_path,
        )
        current = articles.get(key)
        if current is None:
            articles[key] = article
        elif current.sha256 != article.sha256:
            message = (
                f"archive has conflicting stored articles for {record.published} "
                f"at {record.source_url}"
            )
            failures.append(message)
            log(f"error: {message}")
            del articles[key]
            blocked.add(key)
    return articles


def _next_page(soup, page_url: str) -> str | None:
    anchor = soup.find("a", string=lambda value: value and _compact(value) in ("下一页", "下页"))
    if anchor is None:
        return None
    href = (anchor.get("href") or "").strip()
    if not href:
        return None
    if href.startswith("#") or href.lower().startswith("javascript:"):
        raise ArchiveError(f"catalogue pagination at {page_url} needs dynamic controls")
    return _require_https(urljoin(page_url, href), article=False)


def _catalogue(
    *, cutoff: date, max_pages: int, pacer: _Pacer, log: Log
) -> list[_CatalogEntry]:
    entries: list[_CatalogEntry] = []
    by_day: dict[date, str] = {}
    by_url: dict[str, date] = {}
    seen_pages: set[str] = set()
    previous_oldest: date | None = None
    url = _require_https(CATALOG_URL, article=False)

    for page_number in range(1, max_pages + 1):
        if url in seen_pages:
            raise ArchiveError("catalogue pagination repeats a page")
        seen_pages.add(url)
        final_url, raw = pacer.get(url)
        final_url = _require_https(final_url, article=False)
        if final_url in seen_pages and final_url != url:
            raise ArchiveError("catalogue pagination redirects to a repeated page")
        seen_pages.add(final_url)

        soup = _read_html(raw)
        links = _catalog_links(soup, final_url)
        if not links:
            raise ArchiveError(f"catalogue page has no dated bulletins: {final_url}")

        page: list[_CatalogEntry] = []
        for day, link in links:
            link = _require_https(link, article=True)
            if day in by_day:
                raise ArchiveError(f"catalogue lists more than one article for {day}")
            if link in by_url:
                raise ArchiveError(f"catalogue reuses one article for {by_url[link]} and {day}")
            entry = _CatalogEntry(day, link)
            page.append(entry)
            by_day[day] = link
            by_url[link] = day

        page_days = [entry.day for entry in page]
        if any(left <= right for left, right in zip(page_days, page_days[1:])):
            raise ArchiveError("catalogue page is not in strictly descending date order")
        if previous_oldest is not None and page_days[0] >= previous_oldest:
            raise ArchiveError("catalogue pages overlap in date order")
        previous_oldest = page_days[-1]
        entries.extend(page)
        log(f"catalogue page {page_number}: {len(page)} dated articles from {final_url}")

        if page_days[-1] < cutoff:
            break
        next_url = _next_page(soup, final_url)
        if next_url is None:
            break
        url = next_url
    else:
        raise ArchiveError(
            f"catalogue page limit {max_pages} was reached before the requested window"
        )

    recent = [entry for entry in entries if entry.day >= cutoff]
    if not recent:
        raise ArchiveError(f"catalogue has no bulletin since {cutoff.isoformat()}")
    return recent


def _verify_article(
    raw: bytes, source_url: str, expected_day: date, expected_path: str | None = None
) -> str:
    if not raw:
        raise ArchiveError("article response was empty")
    bulletin = parse_bulletin(raw, source_url, expected_date=expected_day)
    source = _require_https(bulletin.url, article=True)
    if _source_path(source) != (expected_path or _source_path(source_url)):
        raise ArchiveError("article source URL does not match the requested page")
    return source


def _reuse_article(article: _Article) -> _Article:
    raw = _read_bounded(article.object_path)
    if hashlib.sha256(raw).hexdigest() != article.sha256:
        raise ArchiveError("stored object content does not match its manifest hash")
    _verify_article(raw, article.source_url, article.published)
    _ensure_public_file(article.object_path)
    return article


def _store_object(articles: Path, raw: bytes) -> tuple[str, Path, bool]:
    sha256 = hashlib.sha256(raw).hexdigest()
    path = _object_path(articles, sha256)
    try:
        same = path.stat().st_size == len(raw) and path.read_bytes() == raw
    except FileNotFoundError:
        same = False
    if same:
        _ensure_public_file(path)
        return sha256, path, False
    _atomic_write(path, raw)
    return sha256, path, True


def _recheck_due(article: _Article, rules: _Rules) -> bool:
    if article.published < rules.today - timedelta(days=rules.recheck_days):
        return False
    if rules.recheck_hours <= 0:
        return True
    try:
        modified = article.object_path.stat().st_mtime
    except OSError:
        return True
    return time.time() - modified >= rules.recheck_hours * 3600


def _manifest_bytes(
    target: date, published: date, source_url: str, sha256: str
) -> bytes:
    payload = {
        "schema": SCHEMA,
        "target": target.isoformat(),
        "published": published.isoformat(),
        "source_url": source_url,
        "sha256": sha256,
    }
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _write_manifest(days: Path, target: date, article: _Article) -> bool:
    _ensure_public_file(article.object_path)
    return _atomic_write(
        days / f"{target.isoformat()}.json",
        _manifest_bytes(target, article.published, article.source_url, article.sha256),
    )


def _collect_article(
    entry: _CatalogEntry,
    stored: dict[tuple[date, str], _Article],
    articles_dir: Path,
    pacer: _Pacer,
    rules: _Rules,
    failures: list[str],
    log: Log,
) -> _Article | None:
    key = (entry.day, _source_path(entry.url))
    previous = stored.get(key)

    if previous is not None and not _recheck_due(previous, rules):
        try:
            return _reuse_article(previous)
        except (OSError, PriceError) as exc:
            log(f"warning: stored article {entry.day} {entry.url}: {exc}")

    try:
        final_url, raw = pacer.get(entry.url)
        final_url = _require_https(final_url, article=False)
        source = _verify_article(raw, final_url, entry.day, _source_path(entry.url))
        sha256, object_path, created = _store_object(articles_dir, raw)
        if previous is not None and previous.sha256 != sha256:
            log(f"corrected article {entry.day} {source}: {previous.sha256} -> {sha256}")
        elif created:
            log(f"archived article {entry.day} {source} sha256 {sha256}")
        else:
            try:
                os.utime(object_path, None)
            except OSError as exc:
                log(f"warning: could not refresh check time for {object_path.name}: {exc}")
        return _Article(entry.day, source, sha256, object_path)
    except (PriceError, OSError) as exc:
        message = f"{entry.day} article {entry.url}: {exc}"
        failures.append(message)
        log(f"error: {message}")
        return None


def _collect_articles(
    entries: list[_CatalogEntry],
    stored: dict[tuple[date, str], _Article],
    articles_dir: Path,
    pacer: _Pacer,
    rules: _Rules,
    failures: list[str],
    log: Log,
) -> dict[date, _Article]:
    validated: dict[date, _Article] = {}
    for entry in entries:
        article = _collect_article(
            entry, stored, articles_dir, pacer, rules, failures, log
        )
        if article is not None:
            validated[entry.day] = article
    return validated


def _desired_manifests(
    entries: list[_CatalogEntry],
    validated: dict[date, _Article],
    rules: _Rules,
) -> dict[date, _Article]:
    desired = dict(validated)
    for newer, older in zip(entries, entries[1:]):
        if newer.day not in validated or older.day not in validated:
            continue
        target = max(older.day + timedelta(days=1), rules.cutoff)
        end = min(newer.day - timedelta(days=1), rules.today - timedelta(days=1))
        while target <= end:
            desired.setdefault(target, validated[older.day])
            target += timedelta(days=1)
    return desired


def _stale_records(
    entries: list[_CatalogEntry],
    records: dict[date, _DayRecord],
    rules: _Rules,
) -> dict[date, _DayRecord]:
    """Gap mappings disproved by a catalogue date after their article."""
    stale: dict[date, _DayRecord] = {}
    for target, record in records.items():
        if not (rules.cutoff <= target <= rules.today):
            continue
        if any(record.published < entry.day <= target for entry in entries):
            stale[target] = record
    return stale


def _manifest_targets(
    desired: dict[date, _Article],
    records: dict[date, _DayRecord],
    validated: dict[date, _Article],
    stale: dict[date, _DayRecord],
    rules: _Rules,
) -> dict[date, _Article]:
    chosen = dict(desired)
    verified = {
        (article.published, article.source_url): article
        for article in validated.values()
    }
    for target, record in records.items():
        if target in chosen or target in stale:
            continue
        if not (rules.cutoff <= target <= rules.today):
            continue
        article = verified.get((record.published, record.source_url))
        if article is not None:
            chosen[target] = article
    return chosen


def _apply_manifests(
    days: Path,
    chosen: dict[date, _Article],
    records: dict[date, _DayRecord],
    failures: list[str],
    log: Log,
) -> tuple[set[date], set[date], set[date]]:
    written: set[date] = set()
    unchanged: set[date] = set()
    preserved: set[date] = set()

    for target, article in sorted(chosen.items()):
        existing = records.get(target)
        if existing is not None:
            if existing.published > article.published:
                preserved.add(target)
                log(
                    f"preserved day {target}: existing article {existing.published} "
                    f"is newer than {article.published}"
                )
                continue
            if (
                existing.published == article.published
                and _source_path(existing.source_url) != _source_path(article.source_url)
                and existing.sha256 != article.sha256
            ):
                message = (
                    f"day {target}: conflicting articles for {article.published} "
                    f"({existing.source_url} and {article.source_url})"
                )
                failures.append(message)
                log(f"error: {message}")
                continue

        if _write_manifest(days, target, article):
            written.add(target)
            log(
                f"published day {target} from article {article.published} "
                f"{article.source_url} sha256 {article.sha256}"
            )
        else:
            unchanged.add(target)
    return written, unchanged, preserved


def _withdraw_stale(
    days: Path,
    stale: dict[date, _DayRecord],
    chosen: dict[date, _Article],
    entries: list[_CatalogEntry],
    log: Log,
) -> None:
    for target, record in sorted(stale.items()):
        if target in chosen:
            continue
        proof = next(
            entry.day for entry in entries if record.published < entry.day <= target
        )
        try:
            (days / f"{target.isoformat()}.json").unlink()
        except FileNotFoundError:
            continue
        log(
            f"withdrew day {target}: catalogue lists {proof} after "
            f"{record.published} and no verified replacement exists"
        )


def collect(
    directory: str | os.PathLike[str],
    *,
    weeks: int = DEFAULT_WEEKS,
    max_pages: int = DEFAULT_MAX_PAGES,
    delay: float = DEFAULT_DELAY,
    recheck_days: int = DEFAULT_RECHECK_DAYS,
    recheck_hours: float = DEFAULT_RECHECK_HOURS,
    log: Log = _stderr,
) -> CollectionResult:
    if weeks < 1:
        raise ArchiveError("weeks must be at least 1")
    if max_pages < 1:
        raise ArchiveError("max_pages must be at least 1")
    if delay < 0:
        raise ArchiveError("delay cannot be negative")
    if recheck_days < 0:
        raise ArchiveError("recheck_days cannot be negative")
    if recheck_hours < 0:
        raise ArchiveError("recheck_hours cannot be negative")

    today = _today()
    rules = _Rules(
        today=today,
        cutoff=today - timedelta(weeks=weeks),
        recheck_days=recheck_days,
        recheck_hours=recheck_hours,
    )
    articles_dir, days_dir = _prepare(directory)
    failures: list[str] = []
    records = _load_manifests(days_dir, articles_dir, failures, log)
    stored = _stored_articles(records, failures, log)
    pacer = _Pacer(delay)

    try:
        catalogue = _catalogue(
            cutoff=rules.cutoff,
            max_pages=max_pages,
            pacer=pacer,
            log=log,
        )
    except PriceError as exc:
        message = f"catalogue: {exc}"
        failures.append(message)
        log(f"error: {message}")
        return CollectionResult(failures=tuple(failures))

    entries = [entry for entry in catalogue if entry.day <= today]
    if not entries:
        message = f"catalogue has no bulletin up to {today.isoformat()}"
        failures.append(message)
        log(f"error: {message}")
        return CollectionResult(failures=tuple(failures))

    validated = _collect_articles(
        entries, stored, articles_dir, pacer, rules, failures, log
    )
    desired = _desired_manifests(entries, validated, rules)
    stale = _stale_records(entries, records, rules)
    chosen = _manifest_targets(desired, records, validated, stale, rules)
    written, unchanged, preserved = _apply_manifests(
        days_dir, chosen, records, failures, log
    )
    _withdraw_stale(days_dir, stale, chosen, entries, log)

    return CollectionResult(
        written=tuple(sorted(written)),
        unchanged=tuple(sorted(unchanged)),
        preserved=tuple(sorted(preserved)),
        failures=tuple(failures),
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Archive official Nantong food-price bulletins into the public v1 layout."
    )
    parser.add_argument("--output", required=True, help="v1 archive root directory")
    parser.add_argument("--weeks", type=int, default=DEFAULT_WEEKS, help="recent-week window")
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES, help="catalogue page bound")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY, help="seconds between requests")
    parser.add_argument("--recheck-days", type=int, default=DEFAULT_RECHECK_DAYS, help="recent article correction window")
    parser.add_argument("--recheck-hours", type=float, default=DEFAULT_RECHECK_HOURS, help="minimum hours between correction checks")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = collect(
            args.output,
            weeks=args.weeks,
            max_pages=args.max_pages,
            delay=args.delay,
            recheck_days=args.recheck_days,
            recheck_hours=args.recheck_hours,
            log=_stderr,
        )
        print(
            f"days: {len(result.written)} written, {len(result.unchanged)} unchanged, "
            f"{len(result.preserved)} preserved, {len(result.failures)} failures"
        )
        return 0 if result.ok else 1
    except (PriceError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

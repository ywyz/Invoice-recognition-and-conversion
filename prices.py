"""Nantong DRC food-price bulletins, with local source snapshots and verified date selection."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urldefrag, urljoin, urlsplit
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup, Comment


CATALOG_URL = "https://fgw.nantong.gov.cn/ntsfgw/zfspjg/zfspjg.html"
_FOLDER = "/ntsfgw/zfspjg/"
_TITLE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日南通市区部分市场主副食品价格")
_MAX_BYTES = 16 * 1024 * 1024


class PriceError(ValueError):
    """A user-readable reason why a price or publication cannot be confirmed."""


class _AccessError(PriceError):
    pass


@dataclass(frozen=True)
class PriceRow:
    name: str
    spec: str
    unit: str
    price: Decimal


@dataclass(frozen=True)
class Bulletin:
    date: date
    url: str
    rows: tuple[PriceRow, ...]


def _text(tag):
    return "".join(tag.stripped_strings).replace("\xa0", "").strip()


def _compact(text):
    return re.sub(r"\s+", "", text)


def _official_url(value, *, article=False):
    value = urldefrag(value.strip()).url
    parsed = urlsplit(value)
    if (parsed.scheme not in ("http", "https")
            or parsed.netloc.lower() != "fgw.nantong.gov.cn"
            or not parsed.path.startswith(_FOLDER)
            or any(part in (".", "..") for part in parsed.path.split("/"))):
        raise PriceError("网址须来自南通市发改委的主副食品价格栏目。")
    if article and not re.fullmatch(_FOLDER + r"content/[\w-]+\.html?", parsed.path):
        raise PriceError("请提供某一天公示文章的官方链接。")
    return "https://fgw.nantong.gov.cn" + parsed.path + ("?" + parsed.query if parsed.query else "")


def _title_date(text):
    match = _TITLE.search(_compact(text))
    if not match:
        return None
    try:
        return date(*(int(group) for group in match.groups()))
    except ValueError as exc:
        raise PriceError("公示标题中的日期无效。") from exc


def _read_html(data):
    if len(data) > _MAX_BYTES:
        raise PriceError("公示网页文件过大，请只导入一篇文章。")
    if isinstance(data, str):
        return BeautifulSoup(data, "html.parser")
    # Saved Edge pages and the live site normally use UTF-8; old articles can use GBK.
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return BeautifulSoup(data.decode(encoding), "html.parser")
        except UnicodeDecodeError:
            continue
    return BeautifulSoup(data, "html.parser")


def _source_url(soup, supplied):
    urls = []
    if supplied:
        urls.append(_official_url(supplied, article=True))
    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        match = re.search(r"saved from url=\(\d+\)(https?://[^\s<>]+)", comment, re.I)
        if match:
            urls.append(_official_url(match.group(1), article=True))
    domains = soup.select("meta[name='SiteDomain' i]")
    for tag in domains:
        origin = urlsplit(tag.get("content", "").strip())
        if (origin.scheme not in ("http", "https") or origin.netloc.lower() != "fgw.nantong.gov.cn"
                or origin.path not in ("", "/") or origin.query or origin.fragment):
            raise PriceError("网页标注的来源站点不是南通市发改委官网。")

    refs = [tag.get("href", "") for tag in soup.select("link[rel~=canonical i]")]
    refs += [tag.get("content", "") for tag in soup.select(
        "meta[property='og:url' i], meta[name='ArticleUrl' i], meta[name='Url' i]")]
    relative = []
    for ref in refs:
        ref = ref.strip()
        if ref.startswith("/") and not ref.startswith("//"):
            relative.append(ref)
        else:
            urls.append(_official_url(ref, article=True))
    if domains or urls:
        for path in relative:
            urls.append(_official_url("https://fgw.nantong.gov.cn" + path, article=True))
    if not urls:
        raise PriceError("网页没有保存原文链接，请粘贴该期公示的官方文章网址后再导入。")
    if len({urlsplit(url).path for url in urls}) != 1:
        raise PriceError("网页标注的原文链接与提供的网址不一致。")
    return urls[0]


def _expanded_rows(table):
    """Expand physical HTML cells, including rowspan/colspan, into table columns."""
    spans = {}
    for tr in table.find_all("tr"):
        if tr.find_parent("table") is not table:
            continue
        values = {col: value for col, (count, value) in spans.items()}
        spans = {col: (count - 1, value) for col, (count, value) in spans.items() if count > 1}
        col = 0
        for td in tr.find_all(["th", "td"], recursive=False):
            try:
                width = int(td.get("colspan", 1))
                height = int(td.get("rowspan", 1))
                if not (1 <= width <= 200 and 1 <= height <= 2000):
                    raise ValueError
            except ValueError as exc:
                raise PriceError("价格表中有无效的合并单元格。") from exc
            while col in values:
                col += 1
            value = _text(td)
            for index in range(col, col + width):
                values[index] = value
                if height > 1:
                    spans[index] = height - 1, value
            col += width
        if values:
            yield [values.get(i, "") for i in range(max(values) + 1)]


def parse_bulletin(data, source_url=None, expected_date=None):
    soup = _read_html(data)
    url = _source_url(soup, source_url)
    titles = [_text(t) for t in soup.select("title, h1, h2, .title, .articleTitle")]
    titles += [t.get("content", "") for t in soup.select("meta[name='ArticleTitle'],meta[property='og:title']")]
    dates = {d for title in titles if (d := _title_date(title))}
    if len(dates) != 1:
        raise PriceError("未找到唯一的“南通市区部分市场主副食品价格”公示标题和日期。")
    published = dates.pop()
    if expected_date is not None and published != expected_date:
        raise PriceError("正文公示日期与栏目列出的日期不一致。")
    rows = []
    for table in soup.find_all("table"):
        columns = None
        for cells in _expanded_rows(table):
            labels = [_compact(v).replace("／", "/") for v in cells]
            required = ("商品", "规格/等级", "计量单位", "平均价")
            if all(label in labels for label in required):
                if any(labels.count(label) != 1 for label in required):
                    raise PriceError("价格表的表头不唯一，需核对官方原表。")
                columns = [labels.index(label) for label in required]
                continue
            if columns is None or max(columns) >= len(cells):
                continue
            name, spec, unit, price = (cells[i].strip() for i in columns)
            if not name or not unit.startswith("元") or price in ("", "-", "—", "/", "…", "暂无"):
                continue
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", price) or Decimal(price) <= 0:
                raise PriceError(f"“{name}”的公示平均价无法确认，请检查网页。")
            rows.append(PriceRow(name, spec, unit, Decimal(price)))
    if not rows:
        raise PriceError("未读到包含商品、规格/等级、计量单位、平均价的官方价格表。")
    return Bulletin(published, url, tuple(rows))


def _catalog_links(soup, base):
    links = []
    for anchor in soup.find_all("a", href=True):
        day = _title_date(anchor.get("title", "")) or _title_date(_text(anchor))
        if not day:
            continue
        url = _official_url(urljoin(base, anchor["href"]), article=True)
        if (day, url) not in links:
            links.append((day, url))
    return links


def _download(url):
    url = _official_url(url)
    try:
        with urlopen(Request(url, headers={"Accept": "text/html"}), timeout=12) as response:
            final_url = _official_url(response.geturl())
            data = response.read(_MAX_BYTES + 1)
            if len(data) > _MAX_BYTES:
                raise PriceError("价格网页过大，读取已停止。")
            return final_url, data
    except HTTPError as exc:
        raise _AccessError(f"官网返回 HTTP {exc.code}，未取得公示。") from exc
    except (TimeoutError, URLError, OSError) as exc:
        raise _AccessError("未能连接南通发改委，当前无法确认公示。") from exc


def _choose(links, target, previous):
    by_day = {}
    for day, url in links:
        if previous is not None and day > previous:
            raise PriceError("栏目日期顺序异常，无法确认最近一期。")
        if day in by_day and url != by_day[day]:
            raise PriceError("官网同一天存在多篇价格公示，需人工确认原文。")
        by_day[day] = url
        previous = day
    for day, url in by_day.items():
        if day <= target:
            today = datetime.now(timezone(timedelta(hours=8))).date()
            if day < target and target >= today:
                raise PriceError("目标日期尚未结束，无法确认当天没有发布。")
            return day, url
    return None


class _BrowserNeeded(Exception):
    pass


def _http_bulletin(target):
    url = CATALOG_URL
    visited = set()
    previous = None
    while url not in visited:
        visited.add(url)
        url, raw = _download(url)
        soup = _read_html(raw)
        links = _catalog_links(soup, url)
        if not links:
            raise _BrowserNeeded
        choice = _choose(links, target, previous)
        if choice:
            day, link = choice
            final_url, data = _download(link)
            return data, parse_bulletin(data, final_url, day)
        previous = links[-1][0]
        more = soup.find("a", string=lambda s: s and _compact(s) in ("下一页", "下页"))
        href = more.get("href", "") if more else ""
        if not href or href.startswith(("#", "javascript:")):
            raise _BrowserNeeded
        url = _official_url(urljoin(url, href))
    raise PriceError("栏目分页重复，无法确认目标日期的公示。")


def _browser_bulletin(target):
    """Read the public, rendered index and navigate its own published pagination controls."""
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as exc:
        raise PriceError("栏目需要本机浏览器翻页，请安装 Playwright 或导入官方 HTML。") from exc
    try:
        with sync_playwright() as driver:
            for channel in ("msedge", "chrome"):
                try:
                    browser = driver.chromium.launch(channel=channel)
                    break
                except Error:
                    continue
            else:
                raise PriceError("没有可启动的本机 Edge 或 Chrome，请使用 HTML 导入。")
            page = browser.new_page()
            page.set_default_timeout(12000)
            response = page.goto(CATALOG_URL, wait_until="domcontentloaded")
            if response and not response.ok:
                raise PriceError(f"本机浏览器访问官网返回 HTTP {response.status}。")
            page.get_by_role("link", name=_TITLE).first.wait_for()
            previous = None
            seen = set()
            while True:
                links = _catalog_links(_read_html(page.content()), _official_url(page.url))
                if not links or tuple(links) in seen:
                    raise PriceError("未找到连续的栏目分页，无法确认目标日期。")
                seen.add(tuple(links))
                choice = _choose(links, target, previous)
                if choice:
                    day, link = choice
                    response = page.goto(link, wait_until="domcontentloaded")
                    if response and not response.ok:
                        raise PriceError(f"公示文章返回 HTTP {response.status}。")
                    page.get_by_text("平均价", exact=True).first.wait_for(state="attached")
                    data = page.content().encode("utf-8")
                    return data, parse_bulletin(data, page.url, day)
                previous = links[-1][0]
                next_link = page.get_by_text(re.compile(r"^\s*(?:下一页|下页)\s*$"), exact=True).last
                if not next_link.count() or not next_link.is_enabled():
                    raise PriceError("已到可读取的栏目末页，没有找到适用公示。")
                old_article = links[0][1]
                next_link.click()
                page.wait_for_function(
                    "(href) => !Array.from(document.links).some(a => a.pathname === new URL(href).pathname)"
                    " && Array.from(document.links).some(a => /日南通市区部分市场主副食品价格/.test(a.textContent || a.title))",
                    arg=old_article)
    except Error as exc:
        raise PriceError("本机浏览器未能读取或翻阅官网价格公示，请检查网络或导入官方 HTML。") from exc


def _fetch_bulletin(target):
    try:
        return _http_bulletin(target)
    except _BrowserNeeded:
        return _browser_bulletin(target)
    except _AccessError as direct_error:
        # Use the installed browser's ordinary public session and system networking.
        try:
            return _browser_bulletin(target)
        except PriceError as browser_error:
            raise PriceError(f"{direct_error} {browser_error}") from browser_error


class PriceStore:
    def __init__(self, directory):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.database = directory / "prices.sqlite3"
        with closing(self._connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS bulletins (
                    day TEXT PRIMARY KEY, url TEXT NOT NULL, html BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS selections (
                    target TEXT PRIMARY KEY, day TEXT NOT NULL REFERENCES bulletins(day)
                );
            """)

    def _connect(self):
        return sqlite3.connect(self.database, timeout=15)

    def _save(self, bulletin, raw, *, target=None):
        with closing(self._connect()) as db, db:
            day = bulletin.date.isoformat()
            db.execute("INSERT INTO bulletins VALUES (?, ?, ?) ON CONFLICT(day) DO UPDATE "
                       "SET url=excluded.url, html=excluded.html", (day, bulletin.url, raw))
            # A newly published/imported date can invalidate a previously verified gap.
            db.execute("DELETE FROM selections WHERE day < ? AND target >= ?", (day, day))
            if target is not None and target != bulletin.date:
                self._record_selection(db, target, bulletin.date)
        return bulletin

    @staticmethod
    def _record_selection(db, target, chosen):
        nearer = db.execute("SELECT MAX(day) FROM bulletins WHERE day > ? AND day <= ?",
                            (chosen.isoformat(), target.isoformat())).fetchone()[0]
        if nearer:
            raise PriceError(f"本机有更接近的公示 {nearer}，请重新确认。")
        db.execute("INSERT OR REPLACE INTO selections(target, day) VALUES (?, ?)",
                   (target.isoformat(), chosen.isoformat()))

    def import_html(self, path, source_url=None):
        with Path(path).open("rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
        bulletin = parse_bulletin(raw, source_url)
        return self._save(bulletin, raw)

    def get(self, day):
        with closing(self._connect()) as db:
            row = db.execute("SELECT url, html FROM bulletins WHERE day=?", (day.isoformat(),)).fetchone()
        return parse_bulletin(row[1], row[0], day) if row else None

    def cached_dates(self):
        with closing(self._connect()) as db:
            return [date.fromisoformat(day) for day, in db.execute("SELECT day FROM bulletins ORDER BY day DESC")]

    def cached_for_delivery(self, delivery_date):
        target = delivery_date - timedelta(days=1)
        bulletin = self.get(target)
        if bulletin:
            return bulletin
        with closing(self._connect()) as db:
            chosen = db.execute("SELECT day FROM selections WHERE target=?", (target.isoformat(),)).fetchone()
        if chosen:
            return self.get(date.fromisoformat(chosen[0]))
        return None

    def fetch(self, delivery_date):
        cached = self.cached_for_delivery(delivery_date)
        if cached:
            return cached
        target = delivery_date - timedelta(days=1)
        raw, bulletin = _fetch_bulletin(target)
        return self._save(bulletin, raw, target=target)

    def select_import(self, delivery_date, bulletin_date, confirmed_gap=False):
        target = delivery_date - timedelta(days=1)
        if bulletin_date > target:
            raise PriceError("公示日期不得晚于送货日前一天。")
        if bulletin_date < target and not confirmed_gap:
            raise PriceError("请先核实中间日期确实未发布公示。")
        bulletin = self.get(bulletin_date)
        if bulletin is None:
            raise PriceError("所选公示尚未导入本机。")
        if bulletin_date < target:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                self._record_selection(db, target, bulletin_date)
        return bulletin

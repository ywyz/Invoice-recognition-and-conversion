"""Evaluate reviewed receipt lines and export school audit workbooks."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import unicodedata
from copy import copy
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.comments import Comment
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties

from receipt import Receipt, ReceiptItem, number


FACE_VALUE_RULE = "票面金额100%"
FRUIT_RULES = {"润思达水果": "0.79", "福汇水果": "0.80"}
_FRUIT_NAMES = (
    "香蕉", "苹果", "富士", "橘", "橙", "葡萄", "阳光玫瑰", "猕猴桃", "梨", "西瓜", "哈密瓜",
    "桃", "草莓", "火龙果", "冬枣", "鲜枣", "桔", "柑", "柚", "桂圆", "圣女果", "小番茄", "芒果",
    "蓝莓", "荔枝", "提子", "车厘子", "甜瓜", "山竹", "菠萝", "凤梨", "榴莲", "石榴", "枇杷", "柿子",
)
_PROCESSED_FRUIT = re.compile(r"汁|醋|酱|果干|片|罐头|果脯|果冻|果泥|果味|果饮|饮料|冻干|葡萄干|(?:干|粉|味)$")
DEFAULT_RULES = {
    name: {"mode": "ratio", "value": value}
    for name, value in [
        ("蔬菜", "0.63"),
        ("水产", "0.83"),
        ("蛋类", "0.84"),
        ("熟鹌鹑蛋", "1.05"),
        ("禽类", "0.84"),
        ("牛肉", "0.78"),
        ("豆制品", "0.78"),
        ("猪产品", "0.79"),
    ]
}
DEFAULT_RULES.update(
    {
        **{name: {"mode": "fruit", "value": value} for name, value in FRUIT_RULES.items()},
        "月日源牛奶": {"mode": "milk", "value": "1.09"},
        "月日源酸奶": {"mode": "milk", "value": "1.15"},
        "天天牛奶": {"mode": "milk", "value": "1.11"},
        "天天酸奶": {"mode": "milk", "value": "1.16"},
        "巴沙鱼": {"mode": "fixed", "value": "13.8"},
        "虾仁": {"mode": "fixed", "value": "38"},
        "约定价": {"mode": "contract", "value": ""},
        FACE_VALUE_RULE: {"mode": "receipt", "value": "100%"},
    }
)


def _compact(s):
    return re.sub(r"[\s*＊]", "", unicodedata.normalize("NFKC", str(s or ""))).lower()


def _supplier(s):
    text = _compact(s)
    for marker in ("润思达", "福汇", "月日源", "天天", "苏食"):
        if marker in text:
            return marker
    return text


def fruit_rule_for_supplier(supplier):
    name = _supplier(supplier) + "水果"
    return name if name in FRUIT_RULES else ""


def supplier_specific_rule(rule):
    return rule in FRUIT_RULES or DEFAULT_RULES.get(rule, {}).get("mode") == "milk"


def infer_rule(name, supplier):
    n, s = _compact(name), _supplier(supplier)
    if any(food in n for food in ("面包", "饼干", "蛋糕", "吐司", "糕点")):
        return FACE_VALUE_RULE
    if any(food in n for food in ("酸奶", "酸牛奶", "牛奶", "鲜奶", "纯奶")):
        if "一鸣" in n and re.fullmatch(r"(?:南通)?日{1,2}源食品有限公司", s):
            s = "月日源"
        kind = "酸奶" if "酸奶" in n or "酸牛奶" in n else "牛奶"
        return s + kind if s in ("月日源", "天天") else FACE_VALUE_RULE
    if "熟" in n and "鹌鹑蛋" in n:
        return "熟鹌鹑蛋"
    for food, key in (
        ("巴沙鱼", "巴沙鱼"),
        ("虾仁", "虾仁"),
        ("鸡蛋", "蛋类"),
        ("鹌鹑蛋", "蛋类"),
        ("鸭蛋", "蛋类"),
        ("牛肉", "牛肉"),
        ("牛腱", "牛肉"),
        ("牛腩", "牛肉"),
        ("豆腐", "豆制品"),
        ("百叶", "豆制品"),
        ("香干", "豆制品"),
        ("百页", "豆制品"),
        ("茶干", "豆制品"),
        ("腐竹", "豆制品"),
        ("素鸡", "豆制品"),
        ("鸡毛菜", "蔬菜"),
        ("猪", "猪产品"),
        ("精肉", "猪产品"),
        ("碎肉", "猪产品"),
        ("排骨", "猪产品"),
        ("仔排", "猪产品"),
        ("鸡", "禽类"),
        ("鸭", "禽类"),
        ("鱼", "水产"),
        ("虾", "水产"),
    ):
        if food in n:
            return key
    if any(fruit in n for fruit in _FRUIT_NAMES):
        if _PROCESSED_FRUIT.search(n):
            return FACE_VALUE_RULE
        return fruit_rule_for_supplier(supplier) or FACE_VALUE_RULE
    if any(
        f in n
        for f in (
            "菜",
            "椒",
            "萝卜",
            "黄瓜",
            "冬瓜",
            "土豆",
            "番茄",
            "西红柿",
            "葱",
            "姜",
            "蒜",
            "莴笋",
            "花椰",
            "菇",
            "茄子",
            "毛豆",
            "豆角",
            "莲藕",
            "秋葵",
            "丝瓜",
            "南瓜",
            "山药",
            "茭白",
            "西兰花",
            "四季豆",
            "豇豆",
            "豆芽",
            "豆苗",
            "茼蒿",
            "芋艿",
            "西葫芦",
            "水芹",
            "西芹",
            "韭黄",
            "春笋",
            "冬笋",
            "红薯",
            "洋芋",
            "马铃薯",
            "莴苣",
            "豌豆",
        )
    ):
        return "蔬菜"
    return FACE_VALUE_RULE


_ALIASES = {
    "西红柿": "番茄",
    "洋芋": "土豆",
    "马铃薯": "土豆",
    "莴苣": "莴笋",
    "花椰菜": "花菜",
    "大蒜头": "蒜头",
}


def _food(s):
    name = _compact(s)
    for a, b in _ALIASES.items():
        name = name.replace(a, b)
    return name


def _fruit_text(text):
    text = unicodedata.normalize("NFKC", str(text or "")).lower()
    return (text.replace("小番茄", "圣女果").replace("橘", "桔").replace("桔子", "桔")
            .replace("橙子", "橙").replace("毫米", "mm").replace("新鲜", "").replace("散装", ""))


def _fruit_terms(text):
    for term in re.split(r"[\s，,、;；:：()（）【】\[\]/＊*]+", _fruit_text(text)):
        if not term or re.fullmatch(r"散称|散称重|称重|按斤称|(?:\d+(?:\.\d+)?)?(?:公斤|千克|克|斤|kg|g|箱|盒|袋|个|份|件)装?", term):
            continue
        # Tickets may print “一级红富士” while the source prints “红富士一级”.
        yield from (part for part in re.split(r"(国产|进口|有机|[特一二三]级)", term) if part)


def _fruit_term_matches(term, name, grade):
    # A bulletin may put the fruit in the name and its cultivar/origin in its grade,
    # or may use a cultivar as its name. Every ticket qualifier must be accounted for.
    if term in name or term in grade:
        return True
    if name in term:
        before, after = term.split(name, 1)
        return before in grade and after in grade
    return False


def fruit_candidates(name, spec, reference, bulletin_rows, *, reference_unit=None):
    """Match product and variety across the published name and specification fields.

    A printed reference price can never establish a variety. Keep all varieties
    consistent with the ticket, including those with a unit that needs review.
    """
    name_terms = tuple(_fruit_terms(name))
    if not name_terms or _PROCESSED_FRUIT.search(_compact(name)):
        return []
    wanted = (*name_terms, *_fruit_terms(spec))
    matches = []
    for row in bulletin_rows:
        canonical = _compact(_fruit_text(row.name))
        if _PROCESSED_FRUIT.search(_compact(row.name)):
            continue
        if not any(fruit in row.name for fruit in _FRUIT_NAMES) and canonical not in name_terms:
            continue
        # “非新疆库尔勒香梨” explicitly excludes that cultivar/origin.
        grade = _compact(_fruit_text(row.spec)).partition("非")[0]
        if canonical and all(_fruit_term_matches(term, canonical, grade) for term in wanted):
            matches.append(row)
    return matches


def _unit(s):
    s = _compact(s).replace("元/", "").replace("人民币/", "")
    if s in ("500克", "500g", "市斤", "斤"):
        return "斤", Decimal(1)
    if s in ("千克", "公斤", "kg", "1000克", "1000g"):
        return "斤", Decimal(2)
    if s in ("克", "g"):
        return "斤", Decimal(".002")
    return s, Decimal(1)


def recommend(name, spec, reference, bulletin_rows, unit="斤", *, reference_unit=None):
    """Return compatible candidates. The reviewer chooses the actual official record."""
    wanted = _food(name)
    combined = (wanted + _food(spec)).replace("剥皮", "去皮")
    reference = number(reference)
    base_unit, factor = _unit(reference_unit or unit)
    comparable = reference / factor if reference is not None and reference > 0 else None
    matches = []
    for row in bulletin_rows:
        canonical, grade = _food(row.name), _food(row.spec)
        description = (canonical + grade).replace("剥皮", "去皮")
        if canonical == "鲜牛肉" and grade == "腱子肉":
            description += "牛腱"
        if canonical == "蒜头" and grade in ("干", "干,新鲜一级"):
            description += "带皮蒜头"
        row_unit, row_factor = _unit(row.unit)
        if row_unit != base_unit or not wanted or not canonical:
            continue
        if not (
            wanted == canonical
            or (len(canonical) > 1 and canonical in wanted)
            or (len(wanted) > 1 and wanted in canonical)
            or (wanted in description and len(wanted) > 1)
        ):
            continue
        qualifiers = (
            "进口",
            "国产",
            "有机",
            "带皮",
            "去皮",
            "草鸡蛋",
            "洋鸡蛋",
            "牛腱",
            "牛腩",
            "牛里脊",
            "活",
            "冷冻",
        )
        if any(q in combined and q not in description for q in qualifiers):
            continue
        if any(
            a in combined and b in description
            for a, b in (
                ("国产", "进口"),
                ("去皮", "带皮"),
                ("带皮", "去皮"),
                ("洋鸡蛋", "草鸡蛋"),
                ("鲜", "冷冻"),
                ("冷冻", "活"),
            )
        ):
            continue
        price = number(row.price)
        if price is None or price <= 0:
            continue
        price /= row_factor
        if comparable and abs(price - comparable) <= comparable * Decimal(".05"):
            order = (0, abs(price - comparable), price)
        else:
            order = (1, price, price)
        matches.append((order, row))
    return [row for _, row in sorted(matches, key=lambda match: match[0])]


@dataclass(frozen=True)
class MarketQuote:
    price: Decimal
    unit: str
    source: str

    def __post_init__(self):
        if not self.source.strip():
            raise ValueError("请填写手工市场价的来源。")
        if not self.price.is_finite() or self.price <= 0 or not self.unit.startswith("元/") or not self.unit[2:].strip():
            raise ValueError("请输入大于 0 的市场价，并选择对应的计价单位。")

    def compatible_with(self, unit):
        return _unit(self.unit)[0] == _unit(unit)[0]

    def applies_to(self, mode):
        return mode == "ratio"

    def description(self):
        return f"{self.source}（手工录入）：{self.price} {self.unit}"


@dataclass(frozen=True)
class RetailQuote(MarketQuote):
    source: str = field(default="大润发优鲜", init=False)

    def applies_to(self, mode):
        return mode in ("fruit", "retail")


@dataclass(frozen=True)
class Evaluation:
    rule_key: str
    unit: str
    quantity: Decimal | None
    price: Decimal | None
    market_price: Decimal | None
    ratio: Decimal | None
    limit: Decimal | None
    status: str
    total: Decimal | None
    difference: Decimal | None
    excess: Decimal | None
    retail_quote: MarketQuote | None = None


def _money(value):
    return value.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)


def _millilitres(spec, unit, name):
    if unit not in ("盒", "瓶", "袋", "杯", "包"):
        return None
    volumes = set()
    for field in (spec, name):
        text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", field or "")).lower()
        # A range or multi-pack needs the reviewer to establish a single unit's volume.
        if re.search(r"(?:[×*x]\d|\d[×*x]|\d[-~至]\d)", text):
            return None
        for match in re.finditer(r"(?<![\d.])(\d+(?:\.\d+)?)(ml|毫升|l|升)(?![a-z])(?:/(.))?", text):
            if match[3] and match[3] != unit:
                return None
            volumes.add(Decimal(match[1]) * (1000 if match[2] in ("l", "升") else 1))
    if len(volumes) != 1:
        return None
    volume = next(iter(volumes))
    return volume if volume > 0 else None


def evaluate(item, supplier, rule_key, rules, market_price=None, market_unit=None, contract_price=None, *, retail_quote=None):
    """Keep the unit limit exact; round only settlement and each positive excess to fen."""
    unit, factor = _unit(item.unit)
    quantity, price = number(item.quantity), number(item.price)
    amount = number(item.amount)
    if item.price is None and quantity is not None and quantity > 0 and amount is not None and amount >= 0:
        implied = _money(amount / quantity)
        if implied * quantity == amount:
            price = implied
    quantity = quantity * factor if quantity is not None else None
    price = price / factor if price is not None else None
    rule = rules.get(rule_key, {})
    mode, value = rule.get("mode"), number(rule.get("value"))
    # A listed fruit cannot use a supermarket quote even if its bulletin price is blank.
    if retail_quote is not None and (not retail_quote.applies_to(mode)
                                      or (mode == "fruit" and market_price is not None)):
        retail_quote = None
    if retail_quote:
        market_price, market_unit = retail_quote.price, retail_quote.unit
    elif mode == "retail":
        market_price = market_unit = None
    elif hasattr(market_price, "unit"):
        market_unit, market_price = market_price.unit or "", market_price.price
    official_unit, official_factor = _unit(unit if market_unit is None else market_unit)
    market = number(market_price)
    market = market / official_factor if market and market > 0 and official_unit and official_unit == unit else None
    if mode == "receipt":
        if price is None and amount is not None and quantity is not None and quantity > 0:
            price = amount / quantity
        if (not unit or quantity is None or quantity <= 0 or price is None or price < 0
                or amount is None or amount < 0):
            return Evaluation(rule_key, unit, quantity, price, None, None, None, "待核", None, None, None)
        return Evaluation(rule_key, unit, quantity, price, None, None, price, "√", _money(amount),
                          Decimal(0), Decimal(0))
    ratio = limit = None
    if mode in ("ratio", "fruit", "retail") and value and value > 0:
        ratio = value
        if market is not None:
            limit = market * ratio
    elif mode == "fixed" and unit == "斤":
        limit = value
    elif mode == "milk" and value and (ml := _millilitres(item.spec, unit, item.name)):
        limit = value * ml / 100
    elif mode == "contract":
        limit = number(contract_price)
        if limit is None:
            limit = value
    if limit is not None and limit <= 0:
        limit = None
    complete = bool(unit and quantity is not None and quantity > 0 and price is not None and price >= 0)
    total = _money(price * quantity) if complete else None
    difference = price - limit if complete and limit is not None else None
    excess = _money(max(Decimal(0), difference) * quantity) if difference is not None else None
    status = "待核" if difference is None else ("×" if difference > 0 else "√")
    return Evaluation(
        rule_key, unit, quantity, price, market, ratio, limit, status, total, difference, excess,
        retail_quote,
    )


@dataclass
class LedgerRow:
    receipt: Receipt
    item: ReceiptItem
    evaluation: Evaluation
    note: str = ""
    official_url: str = ""
    confirmed: bool = True
    pending_reason: str = ""


@dataclass
class ExportReport:
    added: int = 0
    skipped: int = 0
    replaced: int = 0
    conflicts: list[str] = field(default_factory=list)
    pending: int = 0


_SHEETS = ("学生", "教职工")
STATISTICS_TEMPLATE = Path(__file__).resolve().parent / "assets" / "statistics-template.xlsx"
_HEADERS = (
    "序号",
    "日期",
    "供应商",
    "品名",
    "规定下浮率",
    "当日市场价",
    "按要求下浮后价格",
    "送货价",
    "是否符合下浮",
    "当日供货量",
    "合计",
    "差价",
    "超出金额",
    "备注",
)


def _day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    match = re.fullmatch(r"(20\d{2})[./-](\d{1,2})[./-](\d{1,2})", str(value or "").strip())
    if match:
        try:
            return date(*map(int, match.groups()))
        except ValueError:
            pass
    return None


def _value(cell, cached):
    if cell.data_type != "f":
        return number(cell.value)
    val = number(cached[cell.coordinate].value)
    if val is not None:
        return val
    match = re.fullmatch(r"=\s*(\d+(?:\.\d+)?)\s*(?:([*/])\s*(\d+(?:\.\d+)?))?\s*", cell.value)
    if not match:
        return None
    val = Decimal(match[1])
    if not match[2]:
        return val
    operand = Decimal(match[3])
    return val * operand if match[2] == "*" else (val / operand if operand else None)


def _name(s):
    name = _food(s)
    aliases = {"光明高品鲜牛奶": "牛奶", "月日源虾仁": "虾仁"}
    return aliases.get(name, name)


def _identities(rec, photo_hashes):
    r, line = rec.receipt, rec.item.line_no
    if r.source and r.source not in photo_hashes:
        try:
            with Path(r.source).open("rb") as stream:
                photo_hashes[r.source] = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError:
            photo_hashes[r.source] = None
    digest = photo_hashes.get(r.source)
    photo = hashlib.sha256(f"{digest}|{line}".encode()).hexdigest() if digest else None

    def legacy(supplier, number):
        if not number and not digest:
            return None
        key = "票号|" + number if number else "照片|" + digest
        return hashlib.sha256(f"{_supplier(supplier)}|{key}|{line}".encode()).hexdigest()

    current = legacy(r.supplier, r.number)
    aliases = {legacy(supplier, number) for supplier, number in r.identity_history}
    return current, photo, aliases - {None, current}


def _markers(comment):
    text = comment.text if comment else ""
    marker = re.search(r"^receipt-line-id: ([0-9a-f]{64})$", text, re.M)
    photos = set(re.findall(r"^receipt-photo-line-id: ([0-9a-f]{64})$", text, re.M))
    return marker[1] if marker else None, photos


def _claim(sheet, n, current, photo, note):
    cell = sheet.cell(n, 14)
    marker, photos = _markers(cell.comment)
    if not current or (current == marker and (not photo or photo in photos)):
        return
    lines = cell.comment.text.splitlines() if cell.comment else []
    if marker:
        lines.remove("receipt-line-id: " + marker)
    elif note:
        lines.append(note)
    lines.append("receipt-line-id: " + current)
    if photo and photo not in photos:
        lines.append("receipt-photo-line-id: " + photo)
    cell.comment = Comment("\n".join(lines), cell.comment.author if cell.comment else "食材核价")


def _locations(book, rec, current, photo, aliases):
    by_id, by_name = [], []
    for title in _SHEETS:
        sheet = book[title]
        for n in range(4, sheet.max_row + 1):
            marker, photos = _markers(sheet.cell(n, 14).comment)
            if marker or photos:
                # An earlier OCR ticket number may accidentally identify another
                # ticket. Use that weaker fallback only on pre-photo-ID workbooks.
                if photo in photos or (marker and (marker == current or (not photos and marker in aliases))):
                    by_id.append((title, n))
                continue
            if (
                _day(sheet.cell(n, 2).value) == _day(rec.receipt.date)
                and _supplier(sheet.cell(n, 3).value) == _supplier(rec.receipt.supplier)
                and _name(sheet.cell(n, 4).value) == _name(rec.item.name)
            ):
                by_name.append((title, n))
    return by_id or by_name, len(by_id) > 1


def _uses_market(sheet, n):
    cell = sheet.cell(n, 7)
    return cell.data_type == "f" and bool(re.search(rf"(?<![A-Z])\$?F\$?{n}\b", cell.value, re.I))


def _cap(sheet, n, cached):
    cell = sheet.cell(n, 7)
    if cell.value == _face_limit_formula(n):
        return _value(sheet.cell(n, 8), cached) if _value(sheet.cell(n, 11), cached) is not None else None
    if _uses_market(sheet, n):
        market = _value(sheet.cell(n, 6), cached)
        if market is None or market <= 0:
            return None
        expression = cell.value.upper().replace("$", "").replace(" ", "")
        products = (f"E{n}*F{n}", f"F{n}*E{n}")
        if any(
            expression == "=" + p or expression.startswith("=IF(") and p in expression for p in products
        ):
            ratio = _value(sheet.cell(n, 5), cached)
            return market * ratio if ratio is not None else None
    return _value(cell, cached)


def _manual_price_note(cell):
    comment = cell.comment
    return comment.text if comment and comment.author == "食材核价" and "（手工录入）：" in comment.text else None


def _differences(sheet, n, cached, rec):
    e, r = rec.evaluation, rec.receipt
    checks = [
        ("分表", sheet.title, r.group),
        ("日期", _day(sheet.cell(n, 2).value), _day(r.date)),
        ("供应商", _supplier(sheet.cell(n, 3).value), _supplier(r.supplier)),
        ("品名", _name(sheet.cell(n, 4).value), _name(rec.item.name)),
        ("送货价", _value(sheet.cell(n, 8), cached), e.price),
        ("供货量", _value(sheet.cell(n, 10), cached), e.quantity),
    ]
    comment = sheet.cell(n, 14).comment
    if comment and _markers(comment)[0]:
        old_number = re.search(r"^单据编号：(.*)$", comment.text, re.M)
        if old_number:
            checks.append(("单据编号", old_number[1], r.number))
    if e.ratio is not None:
        checks.extend(
            [
                ("折扣系数", _value(sheet.cell(n, 5), cached), e.ratio),
                ("市场价", _value(sheet.cell(n, 6), cached), e.market_price),
            ]
        )
        old_quote = _manual_price_note(sheet.cell(n, 6))
        if old_quote or e.retail_quote:
            checks.append(("市场价来源", old_quote, e.retail_quote.description() if e.retail_quote else None))
    checks.append(("价格上限", _cap(sheet, n, cached), e.limit))
    total = _value(sheet.cell(n, 11), cached)
    if total is not None:
        checks.append(("合计", _money(total), _money(e.total) if e.total is not None else None))
    def display(v):
        return "空/待核" if v is None else str(v)

    return [f"{label} {display(old)} → {display(new)}" for label, old, new in checks if old != new]


def _next(sheet):
    used = [
        n
        for n in range(4, sheet.max_row + 1)
        if any(sheet.cell(n, c).value is not None for c in (2, 3, 4))
    ]
    n = max(used, default=3) + 1
    if n > sheet.max_row:
        for col in range(1, 15):
            sheet.cell(n, col)._style = copy(sheet.cell(n - 1, col)._style)
        sheet.row_dimensions[n].height = sheet.row_dimensions[n - 1].height
    return n


def _write_text(cell, value):
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"


def _face_limit_formula(n):
    return f'=IF(AND(ISNUMBER(H{n}),ISNUMBER(K{n})),H{n},"")'


def _formulas(sheet, n, require_market=False):
    extra = f",ISNUMBER(F{n}),F{n}>0" if require_market else ""
    limit_check = ">=" if sheet.cell(n, 7).value == _face_limit_formula(n) else ">"
    complete = f"AND(ISNUMBER(H{n}),H{n}>=0,ISNUMBER(G{n}),G{n}{limit_check}0,ISNUMBER(J{n}),J{n}>0{extra})"
    sheet.cell(n, 9).value = f'=IF({complete},IF(H{n}>G{n},"×","√"),"待核")'
    sheet.cell(n, 12).value = f'=IF(ISNUMBER(G{n}),IF({complete},H{n}-G{n},""),"")'
    sheet.cell(n, 13).value = f'=IF({complete},ROUND(MAX(0,H{n}-G{n})*J{n},2),"")'


def _write(sheet, n, rec, identity=None, photos=(), *, metadata_column=14,
           status="", reason="", face_amount=None, preserve_formats=False):
    r, i, e = rec.receipt, rec.item, rec.evaluation
    if not sheet.cell(n, 1).value:
        numbers = (
            [
                c.value
                for row in sheet.iter_rows(min_row=4, max_row=n - 1, max_col=1)
                for c in row
                if isinstance(c.value, int)
            ]
            if n > 4
            else []
        )
        sheet.cell(n, 1).value = max(numbers, default=0) + 1
    sheet.cell(n, 2).value = _day(r.date)
    for col, text in [(3, r.supplier), (4, i.name), (14, rec.note)]:
        _write_text(sheet.cell(n, col), text or None)
    sheet.cell(n, 5).value = e.ratio
    market_cell = sheet.cell(n, 6)
    market_cell.value = e.market_price
    market_cell.hyperlink = rec.official_url if e.market_price is not None and e.ratio is not None and not e.retail_quote and rec.official_url else None
    if e.retail_quote:
        market_cell.comment = Comment(e.retail_quote.description(), "食材核价")
    elif _manual_price_note(market_cell):
        market_cell.comment = None
    if market_cell.hyperlink:
        link_font = copy(market_cell.font)
        link_font.color = "0563C1"
        link_font.underline = "single"
        market_cell.font = link_font
    sheet.cell(n, 7).value = (
        f'=IF(AND(ISNUMBER(E{n}),ISNUMBER(F{n}),F{n}>0),E{n}*F{n},"")'
        if e.ratio is not None
        else e.limit
    )
    sheet.cell(n, 8).value = e.price
    sheet.cell(n, 10).value = e.quantity
    sheet.cell(n, 11).value = f'=IF(AND(ISNUMBER(H{n}),ISNUMBER(J{n})),ROUND(H{n}*J{n},2),"")'
    if e.rule_key == FACE_VALUE_RULE:
        sheet.cell(n, 7).value = _face_limit_formula(n)
        sheet.cell(n, 11).value = e.total
    if preserve_formats:
        # The lower template rows carry a General ratio format; use the header-row
        # percentage format for the ratios we actually populate.
        if e.ratio is not None and sheet.cell(n, 5).number_format == "General":
            sheet.cell(n, 5).number_format = sheet.cell(4, 5).number_format
    else:
        sheet.cell(n, 2).number_format = "yyyy.mm.dd"
        sheet.cell(n, 5).number_format = "0.00%"
        sheet.cell(n, 11).number_format = "#,##0.00"
        for c in (6, 7, 8, 12):
            sheet.cell(n, c).number_format = "0.00####"
        sheet.cell(n, 13).number_format = "#,##0.00"
    _formulas(sheet, n)
    comment = [f"核价规则：{e.rule_key}", f"计价单位：{e.unit}"]
    if status:
        comment.append("核对状态：" + status)
    if reason:
        comment.append("待核原因：" + reason)
    if face_amount is not None:
        comment.append("票面金额：" + str(face_amount))
    if rec.official_url and e.market_price is not None and e.ratio is not None and not e.retail_quote:
        comment.append("市场价来源：" + rec.official_url)
    if r.number:
        comment.append("单据编号：" + r.number)
    if identity:
        comment.append("receipt-line-id: " + identity)
    comment.extend("receipt-photo-line-id: " + key for key in sorted(photos))
    sheet.cell(n, metadata_column).comment = Comment("\n".join(comment), "食材核价")


def _output_path(destination, allow_existing):
    destination = Path(destination).resolve()
    try:
        same_as_template = os.path.samefile(destination, STATISTICS_TEMPLATE)
    except OSError:
        same_as_template = os.path.normcase(str(destination)) == os.path.normcase(str(STATISTICS_TEMPLATE))
    if same_as_template:
        raise ValueError("输出文件不能覆盖内置统计表模板。")
    if destination.exists() and not allow_existing:
        raise FileExistsError("输出文件已存在，请选择新文件名。")
    if destination.suffix.lower() != ".xlsx":
        raise ValueError("输出文件须使用 .xlsx 扩展名。")
    return destination


def _validate_record(rec):
    r = rec.receipt
    if r.group not in _SHEETS or not _day(r.date) or not r.supplier or not rec.item.name:
        raise ValueError("导出前请核对用餐对象、送货日期、供应商和品名。")


def _publish_workbook(book, destination, overwrite):
    book.calculation.fullCalcOnLoad = True
    book.calculation.calcMode = "auto"
    fd, temp = tempfile.mkstemp(suffix=".xlsx", dir=destination.parent)
    os.close(fd)
    try:
        book.save(temp)
        if overwrite:
            os.replace(temp, destination)
        elif os.name == "nt":
            # A same-volume rename on Windows fails if the destination exists.
            os.rename(temp, destination)
        else:
            os.link(temp, destination)
    finally:
        Path(temp).unlink(missing_ok=True)


def _export_reason(rec):
    if rec.pending_reason:
        return rec.pending_reason
    missing = [label for value, label in (
        (rec.receipt.group in _SHEETS, "用餐对象"), (_day(rec.receipt.date), "送货日期"),
        (rec.receipt.supplier.strip(), "供应商"), (rec.item.name.strip(), "品名"),
    ) if not value]
    if missing:
        return "请核对" + "、".join(missing) + "。"
    return "核价依据不完整。" if rec.evaluation.excess is None else ""


def _copy_sheet_layout(source, target):
    """Copy the view settings openpyxl's copy_worksheet leaves behind."""
    target.views = copy(source.views)
    target.print_title_rows = source.print_title_rows
    target.print_title_cols = source.print_title_cols
    target.freeze_panes = source.freeze_panes
    target.auto_filter = copy(source.auto_filter)


def _pending_sheet(book):
    source = book[_SHEETS[0]]
    sheet = book.copy_worksheet(source)
    sheet.title = "待分表"
    _copy_sheet_layout(source, sheet)
    sheet.sheet_view.tabSelected = False
    sheet["A1"] = "待分表食材价格核查统计表"
    return sheet


def _extend_detail_rows(sheet, last_row):
    """Extend the blank detail area once, only when the template is too short."""
    start = sheet.max_row + 1
    if last_row < start:
        return
    styles = [copy(sheet.cell(4, col)._style) for col in range(1, 15)]
    height = sheet.row_dimensions[4].height
    hidden = sheet.row_dimensions[4].hidden
    outline = sheet.row_dimensions[4].outlineLevel
    for row in range(start, last_row + 1):
        for col, style in enumerate(styles, 1):
            sheet.cell(row, col)._style = copy(style)
        dimension = sheet.row_dimensions[row]
        dimension.height = height
        dimension.hidden = hidden
        dimension.outlineLevel = outline


def _print_layout(sheet, last_row):
    last_row = max(3, last_row)
    sheet.print_area = f"A1:N{last_row}"
    sheet.page_setup.scale = None
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    properties = sheet.sheet_properties.pageSetUpPr
    if properties is None:
        properties = PageSetupProperties()
        sheet.sheet_properties.pageSetUpPr = properties
    properties.fitToPage = True


def export_statistics(destination, records, *, overwrite=False):
    """Export every batch line onto the school's bundled blank workbook."""
    destination = _output_path(destination, overwrite)
    records = list(records)
    book = load_workbook(STATISTICS_TEMPLATE)
    pending = 0
    try:
        missing = [title for title in _SHEETS if title not in book]
        if missing:
            raise ValueError(f"统计表模板缺少“{'、'.join(missing)}”工作表。")
        if any(rec.receipt.group not in _SHEETS for rec in records):
            _pending_sheet(book)
        counts = dict.fromkeys(book.sheetnames, 0)
        for rec in records:
            group = rec.receipt.group if rec.receipt.group in _SHEETS else "待分表"
            counts[group] += 1
        for sheet in book:
            _extend_detail_rows(sheet, 3 + counts[sheet.title])
        next_rows = dict.fromkeys(book.sheetnames, 4)
        for rec in records:
            group = rec.receipt.group if rec.receipt.group in _SHEETS else "待分表"
            sheet = book[group]
            n = next_rows[group]
            next_rows[group] += 1
            sheet.cell(n, 1).value = n - 3
            reason = _export_reason(rec)
            if reason:
                pending += 1
                status = "已人工核对，待核价" if rec.confirmed else "待核（未人工核对）"
            else:
                status = "已人工核对" if rec.confirmed else "自动核价（未人工核对）"
            _write(
                sheet, n, rec, metadata_column=4, status=status, reason=reason,
                face_amount=number(rec.item.amount), preserve_formats=True,
            )
            if reason:
                if rec.evaluation.limit is None:
                    sheet.cell(n, 7).value = None
                sheet.cell(n, 9).value = "待核"
                sheet.cell(n, 11).value = rec.evaluation.total
                sheet.cell(n, 12).value = None
                sheet.cell(n, 13).value = None
        for sheet in book:
            _print_layout(sheet, 3 + counts[sheet.title])
        _publish_workbook(book, destination, overwrite)
    finally:
        book.close()
    return ExportReport(added=len(records), pending=pending)


def export_workbook(
    source, destination, records, replace_conflicts=False, *, dry_run=False, overwrite=False
):
    """Copy an existing workbook, resolving historical conflicts only on request."""
    source = Path(source).resolve()
    destination = _output_path(destination, dry_run or overwrite)
    if destination == source:
        raise ValueError("请选择与原表不同的输出文件。")
    book = load_workbook(source)
    cached = load_workbook(source, data_only=True)
    report = ExportReport()
    photo_hashes = {}
    try:
        for title in _SHEETS:
            if title not in book:
                raise ValueError(f"工作簿缺少“{title}”工作表。")
            sheet = book[title]
            for c, header in enumerate(_HEADERS, 1):
                if not str(sheet.cell(3, c).value or "").startswith(header):
                    raise ValueError(f"{title}表 {get_column_letter(c)}3 与模板表头不符。")
        for rec in records:
            r = rec.receipt
            _validate_record(rec)
            identity, photo, aliases = _identities(rec, photo_hashes)
            photos = {photo} if photo else set()
            places, ambiguous = _locations(book, rec, identity, photo, aliases)
            correct = [(t, n) for t, n in places if t == r.group]
            differences = {(t, n): _differences(book[t], n, cached[t], rec) for t, n in places}
            matching = [(t, n) for t, n in correct if not differences[(t, n)]]
            if len(matching) == 1 and not ambiguous:
                title, n = matching[0]
                _claim(book[title], n, identity, photo, rec.note)
                _formulas(book[title], n, require_market=_uses_market(book[title], n))
                if book[title].cell(n, 11).value is None:
                    book[title].cell(
                        n, 11
                    ).value = f'=IF(AND(ISNUMBER(H{n}),ISNUMBER(J{n})),ROUND(H{n}*J{n},2),"")'
                report.skipped += 1
                continue
            if places:
                eligible = places if ambiguous else (correct or places)
                where = "；".join(
                    f"{t}第{n}行（{'，'.join(differences[t, n]) or '重复候选'}）" for t, n in eligible
                )
                details = f"{r.date} {r.group} {rec.item.name}：{where}"
                confirmed = replace_conflicts is True or (
                    isinstance(replace_conflicts, (set, list, tuple)) and details in replace_conflicts
                )
                if len(eligible) != 1 or not confirmed:
                    report.conflicts.append(details)
                    continue
                old_title, old_n = eligible[0]
                photos.update(_markers(book[old_title].cell(old_n, 14).comment)[1])
                if old_title == r.group:
                    n = old_n
                else:
                    for c in range(2, 15):
                        book[old_title].cell(old_n, c).value = None
                        book[old_title].cell(old_n, c).comment = None
                    n = _next(book[r.group])
                report.replaced += 1
            else:
                n = _next(book[r.group])
                report.added += 1
            _write(book[r.group], n, rec, identity, photos)
        if dry_run:
            return report
        # Correct the historical template's signed M=J*L formula on the exported copy.
        for title in _SHEETS:
            sheet = book[title]
            for n in range(4, sheet.max_row + 1):
                has_data = any(sheet.cell(n, c).value is not None for c in (2, 3, 4, 8, 10))
                if has_data or (
                    sheet.cell(n, 13).data_type == "n" and sheet.cell(n, 13).value is not None
                ):
                    _formulas(sheet, n, require_market=_uses_market(sheet, n))
        _publish_workbook(book, destination, overwrite)
    finally:
        cached.close()
        book.close()
    return report

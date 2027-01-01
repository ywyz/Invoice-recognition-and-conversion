"""Read photographed delivery tickets. All recognitions are editable drafts."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from statistics import median

import local_ocr


def clean_item_name(name):
    # Remove decorative stars while keeping pack sizes such as 120g*10.
    return re.sub(r"(?<![0-9a-zA-Z克斤袋盒包])[*＊]|[*＊](?!\d)", "", name).strip()


_UNITS = {
    "斤", "市斤", "千克", "公斤", "kg", "克", "g", "袋", "盒", "箱", "包", "瓶",
    "个", "件", "份", "提", "罐", "桶", "条", "把", "捆", "板", "排", "只", "枚",
    "支", "听", "壶", "筐", "框", "棵", "根", "颗", "粒", "片", "张", "套", "组",
    "打", "扎", "束", "篮",
}

_SIGNATURE = re.compile(
    r"^(?:教师|老师|园方|园长|验收[人员]?|收货[人员]?|送货[人员]?|制单[人员]?|"
    r"复核[人员]?|审核[人员]?|经手[人员]?|负责[人员]?|保管[人员]?|司秤[人员]?|"
    r"过磅[人员]?|统计[人员]?|会计|出纳|厨师)"
    r"(?:[（(]?(?:签字|签名)[）)]?)?[：:]?$"
)
_FOOTER = re.compile(
    r"^(?:整单合计|大写金额|每页小计|总金额合计|合计|公共信息|行政|备注|签字|签名|"
    r"送货日期|配送日期|配送时间|交货日期|订单日期|下单日期|单据日期|单据时间|出库日期|发货日期)"
)
_REFERENCE_REMARK = re.compile(r"(?:发改委|市场价|参考价|官网价|原价|折前|元\s*[/／]\s*斤)")
_AMBIGUOUS_CODE_TOKEN = re.compile(r"^[0-9０-９]{5,}[A-Za-zＡ-Ｚａ-ｚ]$")
_CODE_TOKEN = re.compile(
    r"^(?:[0-9０-９]{5,}[A-Za-zＡ-Ｚａ-ｚ]?|[A-Za-zＡ-Ｚａ-ｚ]+[0-9０-９]{5,})$"
)


def _is_unit(text):
    value = text.strip()
    return value in _UNITS or value.lower() in ("kg", "g", "ｋｇ")


def _is_signature(text):
    value = text.strip()
    return bool(_SIGNATURE.match(value) or re.match(r"^(?:教师|老师|教工)[：:]", value)) or "签字" in value or "签名" in value


def _is_non_item_text(text):
    value = text.strip()
    return (
        not value
        or _is_signature(value)
        or bool(_FOOTER.match(value))
        or bool(_REFERENCE_REMARK.search(value))
    )


def _name_text(raw):
    """Keep the printed product name, dropping only a long leading item code."""
    text = re.sub(r"^[\s\u3000]+", "", clean_item_name(raw))
    if not text or re.fullmatch(r"[0-9０-９\s\u3000.,，]+", text):
        return "", False
    # A ten-digit item code can be glued to a product whose own name starts with a number.
    match = re.match(
        r"^[0-9０-９]{10}"
        r"([0-9０-９]+(?:[.．][0-9０-９]+)?(?:ml|mL|ML|L|l|kg|KG|Kg|g|G|毫克|毫升|升|克|斤|两|"
        r"号|度|寸|层|级|代|枚|只|个|袋|盒|瓶|包|箱|份|支|条|片|粒|颗|根|把|捆|板|排|张|套|组|打|听|罐|桶|壶|篮|筐|框).*)$",
        text,
    )
    if match:
        return match.group(1).strip(), False
    match = re.match(r"^[0-9０-９]{5,}([A-Za-zＡ-Ｚａ-ｚ])([\u4e00-\u9fff].*)$", text)
    if match:
        return match.group(2).strip(), True
    match = re.match(r"^[0-9０-９]{5,}(.+)$", text)
    if match:
        text = match.group(1)
    return text.strip(), False


def _group_label(texts):
    text = "\n".join(t for t in texts if not _is_signature(t))
    staff = bool(re.search(r"教师|教工|教职工|[（(]师[）)]", text))
    student = "学生" in text or bool(
        re.search(r"幼儿园幼儿|[（(]儿[）)]|(?:^|\n)幼儿(?:\n|$)", text)
    )
    if staff and not student:
        return "教职工"
    if student and not staff:
        return "学生"
    return ""


@dataclass
class ReceiptItem:
    name: str = ""
    unit: str = ""
    quantity: Decimal | None = None
    price: Decimal | None = None
    amount: Decimal | None = None
    reference: Decimal | None = None
    spec: str = ""
    line_no: int = 0
    reference_unit: str = ""
    discount: Decimal | None = None
    discount_source: str = ""


_LOWER_LABELS = {"下浮率", "下浮幅度", "下浮比例", "下浮"}
_DISCOUNT_LABEL_RE = re.compile(
    r"^(折扣率|折扣比例|折扣系数|折扣|下浮率|下浮幅度|下浮比例|下浮)\s*[:：]?\s*"
)


def _discount_magnitude(text, *, allow_bare=False):
    value = text.strip()
    if not value:
        return None
    try:
        if match := re.fullmatch(r"(\d+(?:\.\d+)?)\s*%", value):
            result = Decimal(match[1]) / Decimal(100)
            return result if 0 <= result <= 1 else None
        if match := re.fullmatch(r"(\d+(?:\.\d+)?)\s*折", value):
            result = Decimal(match[1]) / Decimal(10)
            return result if 0 <= result <= 1 else None
        if re.fullmatch(r"\d+(?:\.\d+)?", value):
            result = Decimal(value)
            if 0 <= result <= 1:
                return result
            if allow_bare and result <= 100:
                return result / Decimal(100)
            return None
    except InvalidOperation:
        return None
    return None


def normalize_discount(value, *, kind=None, allow_bare=False):
    """Normalize a printed discount ratio or reduction to a fraction (72% -> 0.72)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        if not value.is_finite() or value < 0:
            return None
        if value <= 1:
            magnitude = value
        elif allow_bare and value <= 100:
            magnitude = value / Decimal(100)
        else:
            return None
    elif isinstance(value, (int, float)):
        return normalize_discount(str(value), kind=kind, allow_bare=allow_bare)
    else:
        text = unicodedata.normalize("NFKC", str(value)).strip()
        if not text:
            return None
        found_kind = None
        match = _DISCOUNT_LABEL_RE.match(text)
        if match:
            found_kind = "lower" if match[1] in _LOWER_LABELS else "discount"
            text = text[match.end():].strip()
            allow_bare = True
        if kind and found_kind and kind != found_kind:
            return None
        kind = kind or found_kind or "discount"
        magnitude = _discount_magnitude(text, allow_bare=allow_bare)
    if magnitude is None:
        return None
    result = Decimal(1) - magnitude if kind == "lower" else magnitude
    if not result.is_finite() or result < 0 or result > 1:
        return None
    return result


def discount_text(value):
    """Format a normalized discount fraction for review hints (0.72 -> 72%)."""
    ratio = value if isinstance(value, Decimal) else normalize_discount(value)
    if ratio is None:
        return ""
    text = format((ratio * Decimal(100)).normalize(), "f")
    return text.rstrip("0").rstrip(".") + "%" if "." in text else text + "%"


def discount_notice(item, system_ratio):
    """Return the review hint when ticket evidence differs from the system setting."""
    discount = getattr(item, "discount", None)
    if discount is not None and not isinstance(discount, Decimal):
        discount = normalize_discount(discount)
    ratio = system_ratio if isinstance(system_ratio, Decimal) else number(system_ratio)
    if ratio is None:
        ratio = normalize_discount(system_ratio)
    if discount is None or ratio is None or discount == ratio:
        return ""
    return f"票面 {discount_text(discount)}，系统 {discount_text(ratio)}，请复核"


@dataclass
class Receipt:
    date: date | None = None
    supplier: str = ""
    group: str = ""
    number: str = ""
    text: str = ""
    items: list[ReceiptItem] = field(default_factory=list)
    source: str = ""
    warnings: list[str] = field(default_factory=list)
    identity_history: tuple[tuple[str, str], ...] = ()

    def prior_headers_for(self, supplier, number):
        """Remember earlier OCR headers of this source for matching legacy workbook IDs."""
        old = (self.supplier, self.number)
        if self.source and old != (supplier, number) and old not in self.identity_history:
            return (*self.identity_history, old)
        return self.identity_history


def number(value):
    if value is None or str(value).strip() == "":
        return None
    try:
        result = Decimal(str(value).strip().replace("，", ",").replace(",", ""))
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


@dataclass
class Token:
    x: float
    y: float
    width: float
    height: float
    text: str
    confidence: float


def tokens_from_boxes(boxes):
    tokens = []
    for box, text, confidence in boxes:
        xs, ys = zip(*box)
        tokens.append(
            Token(
                sum(xs) / 4,
                sum(ys) / 4,
                max(xs) - min(xs),
                max(ys) - min(ys),
                re.sub(r"\s+", "", text),
                confidence,
            )
        )
    return tokens


_HEADERS = {
    "name": ("府品名", "商品名称", "商品名", "项目名称", "品名"),
    "quantity": ("数量", "主计量"),
    "price": ("结算单价", "单位价格", "单价"),
    "amount": ("结算金额", "金额"),
    "unit": ("单位", "品牌单位"),
    "spec": ("规格型号", "规格", "加工规格"),
    "reference": ("发改委价", "市场/官网价格", "市场/官网价", "官网价格", "市场价"),
    "discount": ("折扣率", "折扣比例", "折扣", "下浮率", "下浮幅度", "下浮比例"),
}


def _headers(tokens):
    """Find one foreground header band with left-to-right quantity, price, amount."""
    best = {}
    for name in (t for t in tokens if t.text in _HEADERS["name"]):
        near = sorted(
            (
                t
                for t in tokens
                if t.x > name.x and abs(t.y - name.y) <= max(3 * name.height, 0.17 * (t.x - name.x))
            ),
            key=lambda t: t.x,
        )
        group = {"name": name}
        for field_name in ("quantity", "price", "amount", "unit", "spec", "reference", "discount"):
            lower = group.get({"price": "quantity", "amount": "price"}.get(field_name), name).x
            token = next(
                (t for t in near if t.x > lower and t.text.replace("／", "/") in _HEADERS[field_name]),
                None,
            )
            if token:
                group[field_name] = token
        if all(k in group for k in ("quantity", "price", "amount")) and len(group) > len(best):
            best = group
    return best


def _date(text):
    for year, month, day in re.findall(r"(20\d{2})[年./-](\d{1,2})[月./-](\d{1,2})", text):
        try:
            return date(int(year), int(month), int(day))
        except ValueError:
            continue
    return None


_PRINTED_DATE = r"20\d{2}[年./-]\d{1,2}[月./-]\d{1,2}"
_DATE_LABELS = (r"送货日期|配送日期|配送时间|交货日期", r"订单日期|下单日期|单据日期|单据时间|出库日期|发货日期")
_RANGE_SEP = r"[～~〜至到—–-]"


def _labeled_days(text, labels, *, same_day_range=False):
    prefix = re.compile(rf"(?:{labels})[：:\s]*")
    days = set()
    pending = False
    for match in prefix.finditer(text):
        rest = text[match.end():]
        first_match = re.match(rf"({_PRINTED_DATE})日?", rest)
        if not first_match:
            if re.match(r"[0-9０-９]", rest):
                pending = True
            continue
        first = _date(first_match.group(1))
        after = rest[first_match.end():]
        range_match = re.match(
            rf"(?:\s+\d{{1,2}}[:：]\d{{2}}(?:[:：]\d{{2}})?)?\s*({_RANGE_SEP})\s*", after
        )
        if range_match and range_match.group(1) == "-":
            tail = after[range_match.end():]
            if re.match(r"\d{1,2}[:：]\d{2}", tail) or (
                tail and not re.match(r"[0-9０-９]", tail)
            ):
                range_match = None
        if not range_match:
            if first:
                days.add(first)
            else:
                pending = True
            continue
        second_text = after[range_match.end():]
        second_match = re.match(rf"({_PRINTED_DATE})日?", second_text)
        if not second_match:
            pending = True
            continue
        second = _date(second_match.group(1))
        trailing = second_text[second_match.end():]
        trailing_range = re.match(rf"\s*({_RANGE_SEP})\s*", trailing)
        if trailing_range and trailing_range.group(1) == "-" and re.match(
            r"\d{1,2}[:：]\d{2}", trailing[trailing_range.end():]
        ):
            trailing_range = None
        if trailing_range:
            pending = True
        elif first and second and same_day_range and first == second:
            days.add(first)
        else:
            pending = True
    return days, pending


def labeled_date(text, *, foreground=False):
    """Prefer the ticket's delivery date, then its document date. Reject ambiguous dates."""
    text = re.sub(rf"({_DATE_LABELS[0]})[：:\s]+(?=20\d{{2}})", r"\1：", text)
    if foreground:
        # A weekly menu may remain visible behind a ticket. Its date range does not
        # date the delivery. An explicitly labelled delivery range is still considered.
        kept = []
        delivery_label = _DATE_LABELS[0]
        for line in text.splitlines():
            if re.search(rf"{_PRINTED_DATE}日?\s*{_RANGE_SEP}", line):
                if not re.search(rf"(?:{delivery_label})", line):
                    continue
            kept.append(line)
        text = "\n".join(kept)
    days, pending = _labeled_days(text, _DATE_LABELS[0], same_day_range=True)
    if pending or len(days) > 1:
        return None
    if days:
        return days.pop()
    days, pending = _labeled_days(text, _DATE_LABELS[1])
    if pending or len(days) > 1:
        return None
    if days:
        return days.pop()
    if not foreground:
        return None
    days = set()
    for match in re.finditer(rf"(?:^|\n)日期[：:\s]*({_PRINTED_DATE})日?", text):
        value = _date(match.group(1))
        if value:
            days.add(value)
    if days:
        return days.pop() if len(days) == 1 else None
    days = {_date(s) for s in re.findall(rf"({_PRINTED_DATE})", text)}
    days.discard(None)
    if len(days) == 1:
        return days.pop()
    return None


def photo_date_hint(source):
    # Dates in camera or WeChat filenames can prompt a check, but cannot date a receipt.
    match = re.match(r"(?:微信图片[_-]?|IMG[_-]|PXL[_-])((?:20)\d{6})(?=\d{6}|[_ .-]|$)",
                     Path(source).stem, re.IGNORECASE)
    if match:
        try:
            return date.fromisoformat(match[1])
        except ValueError:
            pass
    return None


_REMARK_PREFIX = re.compile(r"^(?:鲜|冷鲜|冷冻|冻|国产|进口|带皮|去皮|精选|精品|特级|一级|新鲜)+")
_RATE_NUM = r"\d+(?:\.\d+)?"
_REMARK_UNIT_TAIL = re.compile(r"\s*(?:元|斤|克|公斤|千克|个|袋|盒|箱|包|/|／)")


def _discount_aliases(name):
    clean = re.sub(r"[\s*＊]+", "", name or "")
    if len(clean) < 2:
        return ()
    aliases = {clean}
    if re.search(r"牛腱|牛肉|牛腩|牛里脊", clean):
        aliases.add("牛肉")
    elif not re.search(r"牛|羊|鸡|鸭|肉松|猪猪包", clean) and re.search(
            r"猪肉|五花肉|[前后]腿肉|筒骨|排骨|肋排|肋条肉|精瘦肉|里脊肉", clean):
        aliases.add("猪肉")
    stripped = _REMARK_PREFIX.sub("", clean)
    if len(stripped) >= 2:
        aliases.add(stripped)
    return tuple(sorted(aliases, key=len, reverse=True))


def _remark_value(match, line, *, kind, allow_bare):
    raw = match[1].strip()
    if not raw:
        return None
    if not any(mark in raw for mark in ("%", "％", "折")) and _REMARK_UNIT_TAIL.match(line[match.end():]):
        return None
    return normalize_discount(raw, kind=kind, allow_bare=allow_bare)


def _apply_remark_discounts(items, tokens, warnings):
    pending = items
    if not pending:
        return
    aliases = {id(item): _discount_aliases(item.name) for item in pending}
    found = {id(item): set() for item in pending}
    ambiguous = set()
    # Keep separate OCR boxes separate. A line quantity beside a product
    # name cannot supply the value of a discount printed elsewhere.
    lines = [line.strip() for t in tokens for line in t.text.splitlines() if line.strip()]
    # A single-item invoice may print the literal multiplier beside its
    # published reference. Never derive a ratio from amounts or pack sizes.
    if len(items) == 1 and items[0].reference is not None:
        item = items[0]
        for index, line in enumerate(lines):
            price, sep, factor = re.sub(r"\s+", "", line).replace("×", "*").partition("*")
            if not sep or not re.fullmatch(r"0\.\d+", factor):
                continue
            label = lines[index - 1] if index else ""
            if "平均价" not in label or not any(a in label for a in aliases[id(item)]):
                continue
            if number(price) == item.reference and (ratio := normalize_discount(factor)):
                found[id(item)].add(ratio)
    for line in lines:
        for item in pending:
            for alias in aliases[id(item)]:
                escaped = re.escape(alias)
                patterns = (
                    (rf"{escaped}\s*[:：=＝]?\s*(?:折扣率|折扣比例|折扣系数|折扣)\s*[:：]?\s*"
                     rf"({_RATE_NUM}\s*(?:[%％]|折)?)", "discount", True),
                    (rf"{escaped}\s*[:：=＝]?\s*(?:下浮率|下浮幅度|下浮比例|下浮)\s*[:：]?\s*"
                     rf"({_RATE_NUM}\s*(?:[%％])?)", "lower", True),
                    (rf"{escaped}\s*[:：=＝]?\s*({_RATE_NUM}\s*(?:[%％]|折))", "discount", False),
                )
                for pattern, kind, allow_bare in patterns:
                    for match in re.finditer(pattern, line):
                        value = _remark_value(match, line, kind=kind, allow_bare=allow_bare)
                        if value is not None:
                            found[id(item)].add(value)
                bare = re.search(
                    rf"{escaped}\s*[:：=＝]?\s*(\d{{1,3}})"
                    r"(?![\d.．%％折元斤克个袋盒箱包/／]|\s*(?:折扣|下浮))",
                    line,
                )
                if bare:
                    ambiguous.add(id(item))
        if len(items) == 1 and re.match(r"^(?:备注[：:]?\s*)?(?:折扣|下浮)", line):
            item = pending[0]
            for pattern, kind, allow_bare in (
                (rf"(?:折扣率|折扣比例|折扣系数|折扣)\s*[:：]?\s*({_RATE_NUM}\s*(?:[%％]|折)?)",
                 "discount", True),
                (rf"(?:下浮率|下浮幅度|下浮比例|下浮)\s*[:：]?\s*({_RATE_NUM}\s*(?:[%％])?)",
                 "lower", True),
            ):
                for match in re.finditer(pattern, line):
                    value = _remark_value(match, line, kind=kind, allow_bare=allow_bare)
                    if value is not None:
                        found[id(item)].add(value)
    for item in pending:
        values = found[id(item)]
        if item.discount is not None:
            if not values or values == {item.discount}:
                continue
            values.add(item.discount)
        if len(values) == 1:
            item.discount = values.pop()
            item.discount_source = "备注"
        elif len(values) > 1:
            item.discount = None
            item.discount_source = "比例待辨认"
            message = f"第 {item.line_no} 行备注中的票面折扣率存在冲突，未录入，请对照原图确认。"
            if message not in warnings:
                warnings.append(message)
        elif id(item) in ambiguous:
            item.discount_source = "比例待辨认"
            message = f"第 {item.line_no} 行备注中的票面比例缺少百分号或折扣/下浮说明，未录入折扣率，请对照原图确认。"
            if message not in warnings:
                warnings.append(message)


def parse_tokens(tokens: list[Token], source="") -> Receipt:
    result = Receipt(source=str(source), text="\n".join(t.text for t in tokens))
    suppliers = (
        ("润思达", "润思达"),
        ("福汇", "福汇经贸"),
        ("月日源", "月日源"),
        ("天食品科技", "天天食品"),
        ("天天食品", "天天食品"),
        ("江苏省苏食", "苏食肉品"),
        ("肉类-苏食", "苏食肉品"),
    )
    heads = _headers(tokens)
    if not heads:
        ordered = sorted(tokens, key=lambda t: (t.y, t.x))
        lines = [t.text for t in ordered]
        joined = "\n".join(lines)
        for line in lines:
            for marker, supplier in suppliers:
                if marker in line:
                    result.supplier = supplier
        result.date = labeled_date(joined)  # No table to anchor unlabelled dates.
        result.group = _group_label(lines)
        match = re.search(r"(?:订单编号|单据编号|据编号|订单号|号)[：:]?([a-zA-Z0-9-]{6,})", joined)
        if match:
            result.number = match[1]
        result.warnings.append("未找到完整商品表头，请对照原图补录。")
        if not result.date or not result.group or not result.supplier:
            result.warnings.append("请核对票据日期、供应商和用餐对象。")
        result.warnings.append("未识别出有效明细，请对照原图补录。")
        return result
    anchor = heads["name"]
    quantities = heads["quantity"]
    h = median(t.height for t in heads.values())
    slope = (heads["amount"].y - anchor.y) / (heads["amount"].x - anchor.x)

    def level(t):
        return t.y - anchor.y - slope * (t.x - anchor.x)

    header_top = -12 * h
    title_levels = [level(t) for t in tokens if header_top < level(t) < 0
                    and re.search(r"(?:销售单|送货单|配送单|出库单|调拨单)", t.text)]
    if title_levels:
        # A second sheet behind the ticket can show a menu date or a different group.
        header_top = max(title_levels) - h * 0.55
    preamble = [t.text for t in tokens if -12 * h < level(t) < h * 0.45]
    foreground = [t.text for t in tokens if header_top < level(t) < h * 0.45]
    # Prefer the last supplier printed before the table; sheets below can show through.
    for line in preamble:
        for marker, supplier in suppliers:
            if marker in line:
                result.supplier = supplier
    header_text = "\n".join(preamble)
    result.date = labeled_date("\n".join(foreground).replace("配送日十间", "配送时间"), foreground=True)
    group_tokens = [
        t.text for t in tokens if header_top < level(t) < 2.7 * h and not _is_signature(t.text)
    ]
    # Some tickets put the diner in a separate cell left of the first item.
    if any(t.text == "教师" and t.x < anchor.x and h * .45 < level(t) < h * 2.7
           and any(abs(level(q) - level(t)) < h * .65 and number(q.text) is not None
                   and abs(q.x - quantities.x) < quantities.width for q in tokens) for t in tokens):
        group_tokens.append("教职工")
    result.group = _group_label(group_tokens)
    match = re.search(r"(?:订单编号|单据编号|据编号|订单号|号)[：:]?([a-zA-Z0-9-]{6,})", header_text)
    if match:
        result.number = match[1]

    end = min(
        (
            level(t)
            for t in tokens
            if level(t) > h * 0.9
            and re.match(r"整单合计|大写金额|每页小计|总金额合计|合计|公共信息|行政[：:]?", t.text)
        ),
        default=float("inf"),
    )
    data = [t for t in tokens if h * 0.45 < level(t) < end - h * 0.22]
    gap = min(quantities.x - anchor.x, heads["price"].x - quantities.x)
    # Right-side columns stay registered after mild camera perspective skew.
    if "unit" in heads:
        gap = min(gap, quantities.x - heads["unit"].x) if heads["unit"].x < quantities.x else gap
    qty_tokens = sorted(
        (t for t in data if abs(t.x - quantities.x) < gap * 0.46 and number(t.text) is not None),
        key=level,
    )
    discount_kind = None
    if "discount" in heads:
        label = heads["discount"].text.replace("／", "/")
        discount_kind = "lower" if label in _LOWER_LABELS else "discount"
    for idx, qty in enumerate(qty_tokens):
        vertical = h * 1.1
        if len(qty_tokens) > 1:
            vertical = min(
                vertical, 0.49 * min(abs(level(q) - level(qty)) for q in qty_tokens if q is not qty)
            )
        row = [t for t in data if abs(level(t) - level(qty)) <= vertical]
        discount_token = discount = None
        if "discount" in heads:
            center = heads["discount"].x
            spacing = min(abs(t.x - center) for t in heads.values() if t is not heads["discount"])
            candidates = []
            for token in row:
                if abs(token.x - center) < spacing * 0.57:
                    value = normalize_discount(token.text, kind=discount_kind, allow_bare=True)
                    if value is not None:
                        candidates.append((abs(token.x - center), token, value))
            if candidates:
                _, discount_token, discount = min(candidates, key=lambda item: item[0])

        def at(col, numeric=False):
            if col not in heads:
                return None
            center = heads[col].x
            spacing = min(abs(t.x - center) for t in heads.values() if t is not heads[col])
            candidates = [
                t
                for t in row
                if abs(t.x - center) < spacing * 0.57 and (not numeric or number(t.text) is not None)
            ]
            return min(candidates, key=lambda t: abs(t.x - center), default=None)

        if anchor.text == "项目名称":
            # Keep the full name cell, including its centre and slightly right of centre.
            right = (anchor.x + min(t.x for t in heads.values() if t.x > anchor.x)) / 2
            claimed = {id(qty)}
            for col in ("unit", "spec", "price", "amount", "reference"):
                token = at(col, col in ("price", "amount", "reference"))
                if token is not None:
                    claimed.add(id(token))
            if discount_token is not None:
                claimed.add(id(discount_token))
            parts = []
            ambiguous_code = False
            for t in sorted(row, key=lambda t: t.x):
                value = t.text.strip()
                if (
                    id(t) in claimed
                    or t.x >= right
                    or _is_non_item_text(value)
                    or _is_unit(value)
                    or number(value) is not None
                ):
                    continue
                if _AMBIGUOUS_CODE_TOKEN.fullmatch(value):
                    ambiguous_code = True
                    continue
                if _CODE_TOKEN.fullmatch(value) or re.fullmatch(r"[一二三四五六七八九十百]+", value):
                    continue
                if not (
                    re.search(r"[\u4e00-\u9fffA-Za-zＡ-Ｚａ-ｚ]", value)
                    or re.search(r"[*×/／（）()]", value)
                ):
                    continue
                parts.append(value)
            name_text, prefix_ambiguous = _name_text("".join(parts))
            if ambiguous_code or prefix_ambiguous:
                result.warnings.append(
                    f"第 {idx + 1} 行货号末位疑似字母，品名边界需要核对，请对照原图复核。"
                )
        else:
            name = at("name")
            name_text, _ = _name_text(name.text) if name else ("", False)
        if name_text == "士豆":
            name_text = "土豆"
            result.warnings.append(f"第 {idx + 1} 行将“士豆”识别为常用品名“土豆”，请对照原图。")
        unit_token = at("unit")
        if unit_token is not None and _is_unit(unit_token.text):
            unit = unit_token.text
        else:
            unit = next((t.text for t in row if _is_unit(t.text)), "")
        if not unit and "unit" in heads:
            # A single tall OCR box can span several rows, e.g. 袋包斤.
            # Use the physical row centre, not the index of successfully parsed quantities.
            for block in data:
                if (not re.fullmatch(r"[斤袋盒包箱瓶个]{2,}", block.text)
                        or abs(block.x - heads["unit"].x) >= gap * .5):
                    continue
                position = ((level(qty) - level(block)) / max(1, block.height) + .5) * len(block.text)
                if len(set(block.text)) == 1 and -.5 <= position <= len(block.text) + .5:
                    unit = block.text[0]
                elif block.height >= h * 1.6 and 0 <= position < len(block.text):
                    unit = block.text[int(position)]
                if unit:
                    break
        spec = at("spec")
        price, amount, reference = (
            at(field_name, True) for field_name in ("price", "amount", "reference")
        )
        item = ReceiptItem(
            name_text,
            unit,
            number(qty.text),
            number(price.text) if price else None,
            number(amount.text) if amount else None,
            number(reference.text) if reference else None,
            spec.text if spec else "",
            idx + 1,
            unit,
            discount,
            "折扣率列" if discount is not None else "",
        )
        if item.reference is not None and heads["reference"].text == "发改委价":
            item.reference_unit = "斤" if any("（斤）" in t.text and
                abs(t.x - heads["reference"].x) < h for t in tokens) else ""
        if item.reference is None and len(qty_tokens) == 1:
            remark = (
                re.search(
                    r"(?:发改委|市场价|参考价|官网价[格]?|原价|折前)\s*[：:]?\s*([\d.]+)\s*元?",
                    result.text,
                )
                or re.search(r"([\d.]+)\s*元?\s*[/／]\s*斤", result.text)
                or re.search(r"([\d.]+)[*×]0\.\d+", result.text)
            )
            if remark and number(remark[1]) is not None:
                item.reference = number(remark[1])
                per_jin = re.search(r"元\s*[/／]?\s*斤|\n斤(?:猪|牛|羊)肉", result.text)
                item.reference_unit = "斤" if per_jin else item.unit
        if not name_text or len(name_text) == 1 or not unit or item.price is None or item.amount is None:
            result.warnings.append(f"第 {idx + 1} 行的品名、单位或金额需要核对。")
        elif (item.price * item.quantity).quantize(Decimal(".01"), ROUND_HALF_UP) != item.amount:
            result.warnings.append(f"第 {idx + 1} 行数量乘单价与票载金额不一致。")
        result.items.append(item)
    if not result.items:
        result.warnings.append("未识别出有效明细，请对照原图补录。")
    _apply_remark_discounts(result.items, tokens, result.warnings)
    if not result.supplier and any("一鸣" in item.name for item in result.items):
        alias = re.search(r"(?:^|[：:\s])((?:南通)?日{1,2}源食品有限公司)(?=$|[\s（(]|销售单|出库单|送货单|配送单)",
                          header_text, re.M)
        if alias:
            result.supplier = alias[1]
    if not result.date or not result.group or not result.supplier:
        result.warnings.append("请核对票据日期、供应商和用餐对象。")
    total_match = re.search(r"整单合计[：:]([\d.]+)", result.text)
    if total_match and result.items and all(i.amount is not None for i in result.items):
        if sum(i.amount for i in result.items) != number(total_match[1]):
            result.warnings.append("明细合计与整单合计不一致，请核对缺行或金额。")
    return result


def _score(receipt):
    return (
        bool(receipt.items),
        sum(bool(i.name and i.price is not None and i.amount is not None) for i in receipt.items),
        bool(receipt.date),
        bool(receipt.supplier),
    )


def _read_crop(image, token, left, right):
    """Re-read one OCR box with surrounding context, independently of the table grid."""
    import cv2

    height, width = image.shape[:2]
    x0 = max(0, int(token.x - token.width * (0.5 + left)))
    x1 = min(width, int(token.x + token.width * (0.5 + right)))
    y0 = max(0, int(token.y - token.height * 0.62))
    y1 = min(height, int(token.y + token.height * 0.62))
    if x1 <= x0 or y1 <= y0:
        return ""
    crop = cv2.resize(image[y0:y1, x0:x1], None, fx=2, fy=2)
    result, _ = local_ocr.ocr(crop, use_det=False, use_cls=False)
    return result[0][0] if result else ""


def _recover_cells(image, tokens, draft, heads):
    """Re-read missing cells optically. Use printed totals only as a cross-check."""
    if not heads:
        return draft
    anchor, qty, amount = (heads[key] for key in ("name", "quantity", "amount"))
    slope = (amount.y - anchor.y) / (amount.x - anchor.x)
    height = median(t.height for t in heads.values())

    def cell(column, row, width):
        head = heads[column]
        y = row.y + (head.x - row.x) * slope
        return Token(head.x, y, head.height * width, head.height, "", 0)

    def at_amount(row):
        pos = cell("amount", row, 1)
        return next((t for t in tokens if abs(t.x - amount.x) < amount.width * .65
                     and abs(t.y - pos.y) < height * .7 and number(t.text) is not None), None)

    if not draft.items:
        # Only recover a lone missing quantity next to a complete price and amount.
        prices = [t for t in tokens if abs(t.x - heads["price"].x) < heads["price"].width * .65
                  and t.y > heads["price"].y + .5 * height and number(t.text) is not None]
        if len(prices) != 1 or not (total := at_amount(prices[0])):
            return draft
        probe = cell("quantity", prices[0], 1.4)
        probe.text = _read_crop(image, probe, .01, .01)
        value = number(probe.text)
        if (not value or value <= 0 or value != number(_read_crop(
                image, cell("quantity", prices[0], 1.8), .01, .01))
                or (number(prices[0].text) * value).quantize(Decimal(".01"), ROUND_HALF_UP) != number(total.text)):
            return draft
        candidate = parse_tokens([*tokens, probe], draft.source)
        if len(candidate.items) != 1 or not candidate.items[0].name:
            return draft
        candidate.warnings.append(f"数量局部重读为 {value}，请对照原图复核。")
        draft = candidate

    for item in draft.items:
        if item.name and item.unit:
            continue
        if item.quantity is None or item.amount is None or item.price is None:
            continue
        rows = [t for t in tokens if t.y > qty.y and abs(t.x - qty.x) < qty.width * .75
                and number(t.text) == item.quantity and (total := at_amount(t))
                and number(total.text) == item.amount]
        if len(rows) != 1:
            continue
        row = rows[0]
        for key, widths in (("unit", (1.3, 1.8)), ("name", (3.2, 4.1))):
            if key not in heads or getattr(item, key):
                continue
            values = {clean_item_name(_read_crop(image, cell(key, row, w), .01, .01)) for w in widths}
            if len(values) != 1:
                continue
            value = values.pop()
            if key == "unit" and not _is_unit(value):
                continue
            if key == "name" and (not re.fullmatch(r"[一-龥]{2,9}", value) or _is_non_item_text(value)):
                continue
            setattr(item, key, value)
            draft.warnings.append(f"第 {item.line_no} 行局部重读为“{value}”，请核对原图。")
    return draft


def _refine(image, tokens, draft):
    heads = _headers(tokens)
    draft = _recover_cells(image, tokens, draft, heads)
    if not draft.items:
        return draft
    if not draft.group:
        customer = next((t for t in tokens if "幼儿园" in t.text and t.y < heads["name"].y), None)
        if customer:
            text = _read_crop(image, customer, 0.1, 0.55)
            if re.search(r"[（(]师[）)]", text):
                draft.group = "教职工"
            elif re.search(r"[（(]儿[）)]", text):
                draft.group = "学生"
    # A second optical read can resolve confusable characters in a coded meat item.
    # Require the same item code and a single differing glyph. Never infer it from a price.
    if len(draft.items) == 1 and heads["name"].text == "项目名称":
        item = draft.items[0]
        for token in tokens:
            code = re.fullmatch(r"([0-9]{9}[0-9A-Za-z])" + re.escape(item.name), token.text)
            if not code or not (item.name.startswith("牛") or "筒骨" in item.name):
                continue
            reread = _read_crop(image, token, .02, .12)
            if not reread.startswith(code[1][:9]):
                continue
            name, _ = _name_text(reread)
            if (name in ("牛腱", "带肉后筒骨") and len(name) == len(item.name)
                    and sum(a != b for a, b in zip(name, item.name)) == 1):
                draft.warnings.append(f"品名从“{item.name}”局部重读为“{name}”，请对照原图复核。")
                item.name = name
            break
    for item in draft.items:
        if (
            item.price is None
            or not item.quantity
            or item.amount is None
            or (item.price * item.quantity).quantize(Decimal(".01"), ROUND_HALF_UP) == item.amount
        ):
            continue
        # A second optical reading must also reconcile against the printed quantity and amount.
        head = heads["price"]
        candidates = [
            t
            for t in tokens
            if number(t.text) == item.price
            and t.y > head.y
            and abs(t.x - head.x) < max(head.width * 0.7, head.height * 2)
        ]
        if len(candidates) != 1:
            continue
        alternative = number(_read_crop(image, candidates[0], 0.1, 0.2))
        if (
            alternative is not None
            and (alternative * item.quantity).quantize(Decimal(".01"), ROUND_HALF_UP) == item.amount
        ):
            warning = f"第 {item.line_no} 行数量乘单价与票载金额不一致。"
            if warning in draft.warnings:
                draft.warnings.remove(warning)
            draft.warnings.append(
                f"第 {item.line_no} 行局部重读单价为 {alternative}，与票载金额相符，请复核。"
            )
            item.price = alternative
    if draft.group and draft.date and draft.supplier:
        warning = "请核对票据日期、供应商和用餐对象。"
        if warning in draft.warnings:
            draft.warnings.remove(warning)
    return draft


def recognize(path) -> Receipt:
    path = Path(path).resolve()
    import numpy as np
    from PIL import Image, ImageOps

    with Image.open(path) as original:
        im = ImageOps.exif_transpose(original).convert("RGB")
    if im.height > im.width:
        im = im.transpose(Image.Transpose.ROTATE_90)
    best = None
    for rotation in (0, 180, 90, 270):
        facing = im if not rotation else im.rotate(rotation, expand=True)
        image = np.array(facing)[:, :, ::-1].copy()
        result, _ = local_ocr.ocr(image)
        tokens = tokens_from_boxes(result or [])
        draft = _refine(image, tokens, parse_tokens(tokens, path))
        if best is None or _score(draft) > _score(best):
            best = draft
        if draft.items and draft.date and draft.supplier:
            break
    return best

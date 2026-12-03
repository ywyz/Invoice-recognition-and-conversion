"""Read photographed delivery tickets. All recognitions are editable drafts."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import lru_cache
from pathlib import Path
from statistics import median


def clean_item_name(name):
    return name.replace("*", "").replace("＊", "").strip()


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
    "name": ("商品名称", "商品名", "项目名称", "品名"),
    "quantity": ("数量", "主计量"),
    "price": ("结算单价", "单位价格", "单价"),
    "amount": ("结算金额", "金额"),
    "unit": ("单位", "品牌单位"),
    "spec": ("规格型号", "规格", "加工规格"),
    "reference": ("市场/官网价格", "市场/官网价", "官网价格", "市场价"),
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
        for field_name in ("quantity", "price", "amount", "unit", "spec", "reference"):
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


def labeled_date(text, *, foreground=False):
    """Prefer the ticket's delivery date, then its document date. Reject ambiguous dates."""
    patterns = [rf"(?:{labels})[：:\s]*({_PRINTED_DATE})" for labels in _DATE_LABELS]
    if foreground:
        # A weekly menu may remain visible behind a ticket. Its date range does not
        # date the delivery. Keep times and weekdays attached to single dates.
        text = "\n".join(s for s in text.splitlines() if not re.search(rf"{_PRINTED_DATE}日?[～~至到—-]", s))
        patterns.extend([rf"(?:^|\n)日期[：:\s]*({_PRINTED_DATE})", rf"({_PRINTED_DATE})"])
    for pattern in patterns:
        days = {_date(s) for s in re.findall(pattern, text)}
        days.discard(None)
        if days:
            return days.pop() if len(days) == 1 else None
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


def parse_tokens(tokens: list[Token], source="") -> Receipt:
    result = Receipt(source=str(source), text="\n".join(t.text for t in tokens))
    heads = _headers(tokens)
    if not heads:
        result.warnings.append("未找到完整商品表头，请对照原图补录。")
        return result
    anchor = heads["name"]
    quantities = heads["quantity"]
    h = median(t.height for t in heads.values())
    slope = (heads["amount"].y - anchor.y) / (heads["amount"].x - anchor.x)

    def level(t):
        return t.y - anchor.y - slope * (t.x - anchor.x)

    header_top = -12 * h
    title_levels = [level(t) for t in tokens if header_top < level(t) < 0
                    and re.search(r"(?:销售单|送货单|配送单|出库单)$", t.text)]
    if title_levels:
        # A second sheet behind the ticket can show a menu date or a different group.
        header_top = max(title_levels) - h * 0.55
    preamble = [t.text for t in tokens if -12 * h < level(t) < h * 0.45]
    foreground = [t.text for t in tokens if header_top < level(t) < h * 0.45]
    # Prefer the last supplier printed before the table; sheets below can show through.
    suppliers = (
        ("润思达", "润思达"),
        ("福汇", "福汇经贸"),
        ("月日源", "月日源"),
        ("天食品科技", "天天食品"),
        ("天天食品", "天天食品"),
        ("江苏省苏食", "苏食肉品"),
        ("肉类-苏食", "苏食肉品"),
    )
    for line in preamble:
        for marker, supplier in suppliers:
            if marker in line:
                result.supplier = supplier
    header_text = "\n".join(preamble)
    result.date = labeled_date("\n".join(foreground), foreground=True)
    group_text = "\n".join(
        t.text for t in tokens if max(-9 * h, header_top) < level(t) < 2.7 * h and not re.match(r"教师[：:]", t.text)
    )
    staff = bool(re.search(r"教师|教职工|[（(]师[）)]", group_text))
    student = "学生" in foreground or bool(re.search(r"幼儿园幼儿|[（(]儿[）)]|(?:^|\n)幼儿(?:\n|$)", group_text))
    if staff and not student:
        result.group = "教职工"
    elif student and not staff:
        result.group = "学生"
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
    qty_tokens = sorted(
        (t for t in data if abs(t.x - quantities.x) < gap * 0.46 and number(t.text) is not None),
        key=level,
    )
    for idx, qty in enumerate(qty_tokens):
        vertical = h * 1.1
        if len(qty_tokens) > 1:
            vertical = min(
                vertical, 0.49 * min(abs(level(q) - level(qty)) for q in qty_tokens if q is not qty)
            )
        row = [t for t in data if abs(level(t) - level(qty)) <= vertical]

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

        name = at("name")
        if anchor.text == "项目名称" and (name is None or number(name.text) is not None):
            name = next(
                (t for t in row if t.x < anchor.x and re.fullmatch(r"\d{5,}[\u4e00-\u9fff]+", t.text)),
                None,
            )
        name_text = re.sub(r"^[\s\d]+", "", clean_item_name(name.text)) if name else ""
        if name_text == "士豆":
            name_text = "土豆"
            result.warnings.append(f"第 {idx + 1} 行将“士豆”识别为常用品名“土豆”，请对照原图。")
        unit = next(
            (
                t.text
                for t in row
                if t.text in ("斤", "kg", "千克", "公斤", "袋", "盒", "箱", "包", "瓶", "个", "克")
            ),
            "",
        )
        if not unit and "unit" in heads:
            unit = next(
                (
                    t.text[0]
                    for t in data
                    if re.fullmatch(r"(斤){2,}", t.text)
                    and abs(t.x - heads["unit"].x) < gap * 0.5
                    and abs(qty.y - t.y) < t.height * 0.55 + h
                ),
                "",
            )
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
        )
        if item.reference is None and len(qty_tokens) == 1:
            remark = re.search(r"发改委([\d.]+)元?", result.text) or re.search(
                r"([\d.]+)[*×]0\.\d+", result.text
            )
            if remark:
                item.reference = number(remark[1])
                per_jin = re.search(r"元[/／]?斤|\n斤(?:猪|牛|羊)肉", result.text)
                item.reference_unit = "斤" if per_jin else item.unit
        if not name_text or len(name_text) == 1 or not unit or item.price is None or item.amount is None:
            result.warnings.append(f"第 {idx + 1} 行的品名、单位或金额需要核对。")
        elif (item.price * item.quantity).quantize(Decimal(".01"), ROUND_HALF_UP) != item.amount:
            result.warnings.append(f"第 {idx + 1} 行数量乘单价与票载金额不一致。")
        result.items.append(item)
    if not result.items:
        result.warnings.append("未识别出有效明细，请对照原图补录。")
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


@lru_cache(maxsize=1)
def _engine():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR(intra_op_num_threads=3, inter_op_num_threads=1, det_limit_side_len=1700)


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
    result, _ = _engine()(crop, use_det=False, use_cls=False)
    return result[0][0] if result else ""


def _refine(image, tokens, draft):
    if not draft.items:
        return draft
    heads = _headers(tokens)
    if not draft.group:
        customer = next((t for t in tokens if "幼儿园" in t.text and t.y < heads["name"].y), None)
        if customer:
            text = _read_crop(image, customer, 0.1, 0.55)
            if re.search(r"[（(]师[）)]", text):
                draft.group = "教职工"
            elif re.search(r"[（(]儿[）)]", text):
                draft.group = "学生"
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
        result, _ = _engine()(image)
        tokens = tokens_from_boxes(result or [])
        draft = _refine(image, tokens, parse_tokens(tokens, path))
        if best is None or _score(draft) > _score(best):
            best = draft
        if draft.items and draft.date and draft.supplier:
            break
    return best

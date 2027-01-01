"""Pure product classification and public-bulletin candidate matching.

Pork products are compared by cut, processing state (fresh/frozen, skin, bone,
meat on bone) and unit.  A candidate is auto-selectable only when the ticket and
the bulletin prove the same complete specification.  Anything weaker is kept in
``review`` so an old caller of ``recommend`` can never adopt a single weak
candidate automatically.  The original ticket name is never modified.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal

from item_names import match_name
from receipt import number

_NON_PORK_ANIMALS = ("牛", "羊", "鸡", "鸭", "鹅", "鱼", "虾", "蟹", "兔", "驴", "鸽")
_PROCESSED_FOOD = re.compile(
    r"面包|饼干|蛋糕|吐司|糕点|月饼|肉松|肉脯|肉干|香肠|火腿|培根|午餐肉|肉丸|贡丸|"
    r"肉饼|肉馅|水饺|饺子|馄饨|包子|小笼|烧卖|肉粽|粽|肉串|烤肠|肉罐头|罐头|"
    r"猪猪包|肉包|豆沙包|红豆包|奶黄包|馒头|花卷"
)

_ALIASES = {
    "西红柿": "番茄",
    "洋芋": "土豆",
    "马铃薯": "土豆",
    "莴苣": "莴笋",
    "花椰菜": "花菜",
    "大蒜头": "蒜头",
}

_RIBS = {"排骨", "肋排", "仔排", "小排", "大排", "猪排"}


def _compact(value):
    return re.sub(r"[\s*＊]", "", unicodedata.normalize("NFKC", str(value or ""))).lower()


def _normalized(value):
    """Use T2's match_name so trailing F markers are comparison-only."""
    return _compact(match_name(str(value or "")))


def food_key(value):
    name = _normalized(value)
    for old, new in _ALIASES.items():
        name = name.replace(old, new)
    return name


def unit_key(value):
    """Same unit conversion as ledger._unit: (base unit, factor to jin)."""
    text = _compact(value).replace("元/", "").replace("人民币/", "")
    if text in ("500克", "500g", "市斤", "斤"):
        return "斤", Decimal(1)
    if text in ("千克", "公斤", "kg", "1000克", "1000g"):
        return "斤", Decimal(2)
    if text in ("克", "g"):
        return "斤", Decimal(".002")
    return text, Decimal(1)


def is_processed_food(value):
    return bool(_PROCESSED_FOOD.search(_compact(value)))


# Longest terms are checked first.  Bare 后腿/前腿 and generic 猪肉 are fallbacks,
# so “鲜猪肉＋规格五花肉” resolves to 五花肉 instead of the category name.
_PRIMARY_CUTS = (
    ("后腿精瘦肉", "精瘦肉"), ("前腿精瘦肉", "精瘦肉"),
    ("后腿瘦肉", "精瘦肉"), ("前腿瘦肉", "精瘦肉"),
    ("后筒骨", "筒骨"), ("前筒骨", "筒骨"), ("筒子骨", "筒骨"),
    ("五花肉", "五花肉"),
    ("肋条肉", "肋条肉"), ("肋条", "肋条肉"),
    ("后腿肉", "后腿肉"), ("前腿肉", "前腿肉"),
    ("精瘦肉", "精瘦肉"), ("精肉", "精瘦肉"), ("瘦肉", "精瘦肉"),
    ("里脊肉", "里脊肉"), ("里脊", "里脊肉"),
    ("夹心肉", "夹心肉"),
    ("碎肉", "碎肉"),
    ("筒骨", "筒骨"),
    ("猪排骨", "排骨"), ("排骨", "排骨"),
    ("肋排", "肋排"), ("仔排", "仔排"), ("小排", "小排"),
    ("大排", "大排"), ("猪排", "猪排"),
    ("猪肝", "猪肝"), ("猪爪", "猪爪"), ("猪肚", "猪肚"), ("猪腰", "猪腰"),
    ("猪蹄", "猪蹄"), ("猪脚", "猪蹄"), ("蹄膀", "蹄膀"), ("蹄髈", "蹄膀"),
)
_FALLBACK_CUTS = (("后腿", "后腿肉"), ("前腿", "前腿肉"), ("猪肉", "猪肉"))

_REMOVE_TOKENS = (
    "不带骨", "不带皮", "带皮", "有皮", "去皮", "无皮", "剥皮", "去骨", "带骨", "有骨",
    "无骨", "冷冻", "速冻", "冷鲜", "冰鲜", "新鲜", "带肉", "有肉", "无肉", "去肉",
    "后腿", "前腿", "部位", "猪肉", "猪", "肉", "鲜", "冻",
)
_REMOVE_TOKENS = tuple(sorted(_REMOVE_TOKENS, key=len, reverse=True))


@dataclass(frozen=True)
class _Cut:
    category: str
    term: str
    generic_lean: bool = False
    ambiguous: bool = False


def _extract_cut(text):
    matches = [(term, category) for term, category in _PRIMARY_CUTS if term in text]
    if matches:
        length = max(len(term) for term, _ in matches)
        longest = [(term, category) for term, category in matches if len(term) == length]
        categories = {category for _, category in longest}
        term, category = longest[0]
        generic = (term in ("精肉", "瘦肉")) and not any(
            full in text for full in ("精瘦肉", "后腿精瘦肉", "前腿精瘦肉", "后腿瘦肉", "前腿瘦肉")
        )
        return _Cut(category, term, generic, len(categories) > 1)
    for term, category in _FALLBACK_CUTS:
        if term in text:
            return _Cut(category, term)
    return None


def _read_attrs(text):
    attrs = {}
    if "带皮" in text or "有皮" in text:
        attrs["skin"] = "带皮"
    elif any(word in text for word in ("去皮", "无皮", "剥皮", "不带皮")):
        attrs["skin"] = "去皮"
    if any(word in text for word in ("去骨", "无骨", "不带骨")):
        attrs["bone"] = "去骨"
    elif "带骨" in text or "有骨" in text:
        attrs["bone"] = "带骨"
    if "冷冻" in text or "速冻" in text or "冻" in text:
        attrs["fresh"] = "冷冻"
    elif any(word in text for word in ("冷鲜", "冰鲜", "新鲜", "鲜")):
        attrs["fresh"] = "鲜"
    if "带肉" in text or "有肉" in text:
        attrs["meat"] = "带肉"
    elif any(word in text for word in ("去肉", "无肉")):
        attrs["meat"] = "去肉"
    if "后筒骨" in text:
        attrs["area"] = "后筒骨"
    elif "前筒骨" in text:
        attrs["area"] = "前筒骨"
    elif "后腿" in text:
        attrs["area"] = "后腿"
    elif "前腿" in text:
        attrs["area"] = "前腿"
    return attrs


def _unknown_text(text, term):
    rest = text.replace(term, "") if term else text
    for token in _REMOVE_TOKENS:
        rest = rest.replace(token, "")
    rest = re.sub(r"[\s，,、;；:：()（）\[\]【】/\\\-—*＊]+", "", rest)
    return rest


@dataclass(frozen=True)
class _Parsed:
    category: str | None
    term: str = ""
    generic_lean: bool = False
    ambiguous: bool = False
    attrs: dict = field(default_factory=dict)
    unknown: str = ""


def _parse(name, spec=""):
    text = _normalized(name) + _normalized(spec)
    text = text.replace("不带皮", "去皮").replace("不带骨", "去骨")
    if any(re.search(left, text) and re.search(right, text) for left, right in (
            ("[带有]皮", "[无去剥]皮"), ("[带有]骨", "[去无]骨"), ("前腿", "后腿"),
            ("前筒骨", "后筒骨"), ("[带有]肉", "[去无]肉"), ("鲜", "冻"))):
        return _Parsed(None, ambiguous=True)
    cut = _extract_cut(text)
    if cut is None:
        return _Parsed(None, attrs=_read_attrs(text), unknown=_unknown_text(text, ""))
    return _Parsed(
        cut.category, cut.term, cut.generic_lean, cut.ambiguous, _read_attrs(text),
        _unknown_text(text, cut.term),
    )


def _is_pork_text(text):
    if not text or is_processed_food(text):
        return False
    if any(animal in text for animal in _NON_PORK_ANIMALS):
        return False
    return "猪" in text or _extract_cut(text) is not None


def is_pork_product(name):
    """Classify by explicit 猪 or a pork-specific cut; processed food and other
    animals (including 牛羊排骨) are excluded.  Classification is not approval."""
    return _is_pork_text(_normalized(name))


def is_pork_query(name, spec=""):
    return _is_pork_text(_normalized(name) + _normalized(spec))


def _cut_relation(ticket, row):
    tc, rc = ticket.category, row.category
    if tc == rc:
        return "same", []
    if tc == "猪肉" or rc == "猪肉":
        if tc == "猪肉":
            return "review", [f"票面仅写猪肉，公示为{rc}，需人工确认具体部位"]
        return "review", [f"公示仅写猪肉，票面为{tc}，需人工确认具体部位"]
    if tc in _RIBS and rc in _RIBS:
        if "排骨" in (tc, rc):
            return "review", [f"票面为{tc}，公示为{rc}，排类具体部位需人工确认"]
        return "reject", []
    if {tc, rc} == {"后腿肉", "精瘦肉"}:
        if ticket.attrs.get("area") and ticket.attrs.get("area") == row.attrs.get("area"):
            return "review", [f"票面为{tc}，公示为{rc}，同部位不同加工状态，需人工确认"]
        return "reject", []
    return "reject", []


def _compare_attrs(ticket, row):
    """Return (compatible, auto_ok, reasons).  Conflicting explicit states are
    incompatible; any unspecified state on either side needs human review."""
    reasons = []
    auto_ok = True

    def compare(key, label, t_only, r_only):
        nonlocal auto_ok
        t, r = ticket.attrs.get(key), row.attrs.get(key)
        if t and r and t != r:
            return f"票面“{t}”与公示“{r}”冲突"
        if t and not r:
            auto_ok = False
            reasons.append(t_only.format(t=t))
        elif r and not t:
            auto_ok = False
            reasons.append(r_only.format(t=r))
        return ""

    conflict = compare(
        "skin", "皮",
        "票面为{t}，公示规格未注明{t}，需人工确认",
        "公示为{t}，票面未注明{t}，不推测规格",
    )
    if conflict:
        return False, False, [conflict]
    conflict = compare(
        "bone", "骨",
        "票面为{t}，公示未注明{t}，需人工确认",
        "公示为{t}，票面未注明{t}，不推测规格",
    )
    if conflict:
        return False, False, [conflict]
    if (ticket.attrs.get("skin") == "去皮" and not ticket.attrs.get("bone")
            and row.attrs.get("bone") == "去骨"):
        reasons.append("去皮不代表去骨，不推测去骨规格")
    conflict = compare(
        "fresh", "鲜冻",
        "票面为{t}品，公示未注明鲜/冷冻，需人工确认",
        "公示为{t}品，票面未注明鲜/冷冻，不推测规格",
    )
    if conflict:
        return False, False, [conflict]
    conflict = compare(
        "meat", "带肉",
        "票面注明{t}，公示未注明，需人工确认",
        "公示注明{t}，票面未注明，不推测规格",
    )
    if conflict:
        return False, False, [conflict]
    conflict = compare(
        "area", "部位",
        "票面注明{t}，公示未注明部位，需人工确认",
        "公示注明{t}，票面未注明部位，不推测规格",
    )
    if conflict:
        return False, False, [conflict]
    return True, auto_ok, reasons


def _candidate_check(ticket, row):
    """Return (accepted, auto_ok, reasons, conflict_note)."""
    relation, cut_reasons = _cut_relation(ticket, row)
    if relation == "reject":
        return False, False, [], ""
    reasons = list(cut_reasons)
    compatible, attr_ok, attr_reasons = _compare_attrs(ticket, row)
    if not compatible:
        return False, False, [], attr_reasons[0]
    reasons.extend(attr_reasons)
    auto_ok = attr_ok and relation == "same"
    if ticket.generic_lean:
        auto_ok = False
        reasons.append("票面仅写精肉/瘦肉，不能确定具体部位，仅作建议")
    if ticket.unknown:
        auto_ok = False
        reasons.append(f"票面含未核对字样“{ticket.unknown}”（疑似错字/OCR），仅作建议，请核对原件")
    if row.unknown:
        auto_ok = False
        reasons.append(f"公示含未核对说明“{row.unknown}”")
    return True, auto_ok, list(dict.fromkeys(reasons)), ""


def _order(price, comparable):
    if price is None or price <= 0:
        return (2, Decimal(0), Decimal(0))
    if comparable and abs(price - comparable) <= comparable * Decimal(".05"):
        return (0, abs(price - comparable), price)
    return (1, price, price)


def _legacy_match(name, spec, reference, bulletin_rows, unit, reference_unit):
    wanted = food_key(name)
    combined = (wanted + food_key(spec)).replace("剥皮", "去皮")
    reference = number(reference)
    base_unit, _ = unit_key(unit)
    ref_unit, factor = unit_key(reference_unit or unit)
    comparable = reference / factor if ref_unit == base_unit and reference and reference > 0 else None
    matches = []
    for row in bulletin_rows:
        canonical, grade = food_key(row.name), food_key(row.spec)
        if _is_pork_text(_normalized(row.name) + _normalized(row.spec)):
            continue
        description = (canonical + grade).replace("剥皮", "去皮")
        if canonical == "鲜牛肉" and grade == "腱子肉":
            description += "牛腱"
        if canonical == "蒜头" and grade in ("干", "干,新鲜一级"):
            description += "带皮蒜头"
        row_unit, row_factor = unit_key(row.unit)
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
            "进口", "国产", "有机", "带皮", "去皮", "草鸡蛋", "洋鸡蛋",
            "牛腱", "牛腩", "牛里脊", "活", "冷冻",
        )
        if any(q in combined and q not in description for q in qualifiers):
            continue
        if any(
            a in combined and b in description
            for a, b in (
                ("国产", "进口"), ("去皮", "带皮"), ("带皮", "去皮"),
                ("洋鸡蛋", "草鸡蛋"), ("鲜", "冷冻"), ("冷冻", "活"),
            )
        ):
            continue
        price = number(row.price)
        if price is None or price <= 0:
            continue
        price /= row_factor
        matches.append((_order(price, comparable), row))
    return [row for _, row in sorted(matches, key=lambda match: match[0])]


@dataclass(frozen=True)
class ProductCandidate:
    """A bulletin row that needs human review, with the reason it is not auto."""
    row: object
    reason: str = ""

    def __getattr__(self, name):
        return getattr(self.row, name)


@dataclass(frozen=True)
class ProductMatch:
    """Explicit automatic item, review candidates and explanations.

    ``auto`` holds rows whose full specification is proven; ``selected`` is the
    single row that may be adopted automatically (None when weak or multiple
    candidates exist).  Original names and bulletin rows are never modified.
    """
    auto: tuple = ()
    review: tuple = ()
    reason: str = ""

    @property
    def selected(self):
        return self.auto[0] if len(self.auto) == 1 and not self.review else None

    @property
    def auto_row(self):
        return self.selected

    @property
    def review_rows(self):
        return tuple(candidate.row for candidate in self.review)

    @property
    def candidates(self):
        return tuple(self.auto) + self.review_rows

    @property
    def needs_review(self):
        return bool(self.review) or len(self.auto) != 1


def _match_pork(name, spec, reference, bulletin_rows, unit, reference_unit):
    ticket = _parse(name, spec)
    if ticket.ambiguous:
        return ProductMatch(reason="票面部位或加工状态冲突，请核对品名与规格。")
    if ticket.category is None:
        return ProductMatch(reason="未识别到具体猪产品部位，请核对品名与规格。")
    display = "｜".join(part for part in (str(name or "").strip(), str(spec or "").strip()) if part)
    reference = number(reference)
    base_unit, _ = unit_key(unit)
    ref_unit, factor = unit_key(reference_unit or unit)
    comparable = reference / factor if ref_unit == base_unit and reference and reference > 0 else None
    entries = []
    excluded = []
    for row in bulletin_rows:
        if not is_pork_query(row.name, row.spec):
            continue
        parsed = _parse(row.name, row.spec)
        if parsed.category is None:
            continue
        row_unit, row_factor = unit_key(row.unit)
        if row_unit != base_unit:
            excluded.append(f"“{row.name}｜{row.spec}”计价单位“{row.unit}”与票面单位不一致")
            continue
        accepted, auto_ok, reasons, conflict = _candidate_check(ticket, parsed)
        if not accepted:
            if conflict:
                excluded.append(f"“{row.name}｜{row.spec}”{conflict}")
            continue
        price = number(row.price)
        if price is None or price <= 0:
            auto_ok = False
            reasons.append("公示暂无均价，仅作候选，不自动核准")
            normalized_price = None
        else:
            normalized_price = price / row_factor
        if not auto_ok and not reasons:
            reasons.append("规格未完全确认，需人工核对")
        entries.append((_order(normalized_price, comparable), row, auto_ok, reasons))
    entries.sort(key=lambda entry: entry[0])
    auto = tuple(row for _, row, auto_ok, _ in entries if auto_ok)
    review = tuple(
        ProductCandidate(
            row,
            (f"票面“{display}”：" if display else "") + "；".join(reasons),
        )
        for _, row, auto_ok, reasons in entries if not auto_ok
    )
    if not entries:
        reason = "未找到部位、状态和计价单位相符的公示品种。"
        if excluded:
            reason += "已排除：" + "；".join(dict.fromkeys(excluded)) + "。"
        return ProductMatch(reason=reason)
    if len(auto) == 1 and not review:
        return ProductMatch(auto, (), "唯一完全匹配项，可自动采用公示价。")
    if len(auto) > 1:
        reason = "有多个完全匹配的公示候选，需人工选定，不自动核准。"
    elif auto and review:
        reason = "存在需人工确认或规格不完全一致的候选，不自动核准。"
    else:
        reason = "未找到可自动采用的公示项，以下候选需人工确认：" + "；".join(
            dict.fromkeys(candidate.reason for candidate in review)
        )
    return ProductMatch(auto, review, reason)


def match_product(name, spec, reference, bulletin_rows, unit="斤", *, reference_unit=None):
    """Return ``ProductMatch(auto, review, reason)`` for a receipt line.

    ``auto`` rows are fully proven and may be adopted only when ``selected`` is
    not None (exactly one auto row and no competing review candidate).  Weak
    candidates live in ``review`` with their reasons; reference price only
    orders candidates and never turns a suggestion into an automatic choice.
    """
    if is_processed_food(_compact(name) + _compact(spec)):
        return ProductMatch(reason="加工食品，不按鲜猪肉匹配公示品种。")
    if is_pork_query(name, spec):
        return _match_pork(name, spec, reference, bulletin_rows, unit, reference_unit)
    rows = tuple(_legacy_match(name, spec, reference, bulletin_rows, unit, reference_unit))
    if not rows:
        return ProductMatch(reason="未匹配到公示品种。")
    return ProductMatch(rows, (), "沿用现有品种匹配。")


def recommend_rows(match):
    """Safe legacy list view: a unique weak candidate is never returned singly."""
    if not match.auto and not match.review:
        return []
    if len(match.auto) == 1 and not match.review:
        return list(match.auto)
    if not match.auto and len(match.review) == 1:
        return []
    return list(match.candidates)

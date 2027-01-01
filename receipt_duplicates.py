"""Detect duplicate photo files and same-number receipt conflicts without mutating rows.

All messages are safe to show to reviewers: they contain Ticket source file names,
row/line locations, item names, quantities and amounts, but never image data,
content digests or other sensitive details. Comparison never deletes or merges rows.
"""
from __future__ import annotations

import hashlib
import unicodedata
from collections import Counter, OrderedDict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from item_names import match_name

_CHUNK = 1024 * 1024


def file_digest(path):
    """Return the SHA-256 digest of an existing file, or None when it cannot be read."""
    try:
        with Path(path).open("rb") as stream:
            digest = hashlib.sha256()
            while True:
                chunk = stream.read(_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()
    except (OSError, TypeError, ValueError):
        return None


def _resolved(path):
    try:
        return str(Path(path).resolve())
    except (OSError, RuntimeError, TypeError, ValueError):
        return str(path)


def _display_name(path):
    try:
        name = Path(str(path)).name
    except (TypeError, ValueError):
        name = ""
    return name or str(path)


@dataclass(frozen=True)
class DuplicateGroup:
    kept: str
    copies: tuple[str, ...] = ()
    already_imported: bool = False


@dataclass(frozen=True)
class ImportPlan:
    process_paths: tuple[str, ...] = ()
    new_paths: tuple[str, ...] = ()
    recheck_paths: tuple[str, ...] = ()
    duplicate_groups: tuple[DuplicateGroup, ...] = ()

    @property
    def skipped_paths(self):
        return tuple(copy for group in self.duplicate_groups for copy in group.copies)

    @property
    def skip_count(self):
        return sum(len(group.copies) for group in self.duplicate_groups)


def plan_import(files, *, existing_sources=(), recheck_all=False):
    """New copies are skipped. An explicit recheck still sends each distinct image once."""
    paths = list(dict.fromkeys(_resolved(f) for f in files if f and str(f).strip()))
    existing = set() if recheck_all else {_resolved(f) for f in existing_sources if f}
    prior = {}
    for path in existing:
        digest = file_digest(path)
        if digest:
            prior.setdefault(digest, path)
    groups, seen = {}, {}
    new_paths, recheck_paths, process_paths = [], [], []
    for path in paths:
        digest = file_digest(path)
        recheck = recheck_all or path in existing
        kept = seen.get(digest) or (None if recheck else prior.get(digest))
        if kept:
            groups.setdefault((kept, kept in existing), []).append(path)
            continue
        if digest:
            seen[digest] = path
        (recheck_paths if recheck else new_paths).append(path)
        process_paths.append(path)

    duplicate_groups = tuple(
        DuplicateGroup(kept=kept, copies=tuple(copies), already_imported=already)
        for (kept, already), copies in groups.items()
    )
    return ImportPlan(
        process_paths=tuple(process_paths),
        new_paths=tuple(new_paths),
        recheck_paths=tuple(recheck_paths),
        duplicate_groups=duplicate_groups,
    )


def duplicate_message(plan, *, skipped=True):
    """Describe skipped copies using file names only; never include a digest."""
    groups = getattr(plan, "duplicate_groups", ())
    count = sum(len(group.copies) for group in groups)
    if not count:
        return ""
    if skipped:
        lines = [f"发现 {count} 个字节相同的副本照片，已跳过重复识别（原文件未删除）："]
    else:
        lines = [f"发现 {count} 个字节相同的副本照片（本次保留全部识别，原文件未删除，可删除重复行）："]
    for group in groups:
        kept = _display_name(group.kept)
        copies = "、".join(_display_name(copy) for copy in group.copies)
        if group.already_imported:
            lines.append(f"与已导入的 {kept} 字节相同：{copies}")
        else:
            lines.append(f"{kept} 的副本：{copies}")
    return "\n".join(lines)


def duplicate_summary(plan, *, skipped=True):
    count = getattr(plan, "skip_count", 0)
    if not count:
        return ""
    if skipped:
        return f"已跳过 {count} 张字节相同的副本（原文件未删除）"
    return f"发现 {count} 张字节相同的副本照片（原文件未删除）"


@dataclass(frozen=True)
class TicketNotice:
    kind: str
    message: str
    rows: tuple[int, ...] = ()
    sources: tuple[str, ...] = ()
    severity: str = "info"

    @property
    def blocking(self):
        return self.kind == "conflict"


def _normalize_text(value):
    return "".join(unicodedata.normalize("NFKC", str(value or "")).split()).casefold()


def _number(value):
    if value is None or str(value).strip() == "":
        return None
    try:
        result = Decimal(str(value).strip().replace("，", ",").replace(",", ""))
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def _normalize_day(value):
    if isinstance(value, date):
        return "" if value == date.min else value.isoformat()
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return text
    return "" if parsed == date.min else parsed.isoformat()


def _normalize_unit(value):
    text = _normalize_text(value)
    return {"kg": "千克", "公斤": "千克", "千克": "千克"}.get(text, text)


def _item_key(item):
    if item is None:
        return ("", "", "", None, None, None)
    return (
        match_name(getattr(item, "name", "")),
        _normalize_text(getattr(item, "spec", "")),
        _normalize_unit(getattr(item, "unit", "")),
        _number(getattr(item, "quantity", None)),
        _number(getattr(item, "price", None)),
        _number(getattr(item, "amount", None)),
    )


def _source_key(source):
    text = str(source or "").strip()
    if not text:
        return ""
    return _resolved(text).casefold()


def _rows_label(rows):
    numbers = [str(index + 1) for index in rows]
    return ("第 " + "、".join(numbers) + " 行") if numbers else "当前批次"


def _file_label(source):
    name = _display_name(source) if source else ""
    return name or "无原图"


def _ticket_label(ticket):
    return f"{_rows_label(ticket.rows)}（{_file_label(ticket.source)}）"


@dataclass
class _Ticket:
    receipt: object
    rows: tuple[int, ...]
    items: tuple[tuple[int, object], ...]
    source: str
    source_key: str
    supplier: str
    supplier_label: str
    number: str
    number_label: str
    day: str
    group: str
    group_label: str
    counter: Counter


def _supplier_key(value):
    key = _normalize_text(value)
    aliases = {"江苏省苏食肉品有限公司": "苏食肉品", "苏食": "苏食肉品"}
    return aliases.get(key, key)


def _build_tickets(rows):
    grouped = OrderedDict()
    for index, row in enumerate(rows):
        receipt = getattr(row, "receipt", None)
        if receipt is not None:
            entry = grouped.setdefault(id(receipt), {"receipt": receipt, "rows": [], "items": []})
            if index not in entry["rows"]:
                entry["rows"].append(index)
            item = getattr(row, "item", None)
            if item is not None:
                entry["items"].append((index, item))
            continue
        # Also accept Receipt objects directly for simple programmatic checks.
        receipt = row
        entry = grouped.setdefault(id(receipt), {"receipt": receipt, "rows": [], "items": []})
        if index not in entry["rows"]:
            entry["rows"].append(index)
        for item in getattr(receipt, "items", ()) or ():
            entry["items"].append((index, item))
    tickets = []
    for entry in grouped.values():
        receipt = entry["receipt"]
        source = str(getattr(receipt, "source", "") or "").strip()
        supplier_label = str(getattr(receipt, "supplier", "") or "").strip()
        number_label = str(getattr(receipt, "number", "") or "").strip()
        group_label = str(getattr(receipt, "group", "") or "").strip()
        counter = Counter(_item_key(item) for _, item in entry["items"])
        tickets.append(_Ticket(
            receipt=receipt,
            rows=tuple(entry["rows"]),
            items=tuple(entry["items"]),
            source=source,
            source_key=_source_key(source),
            supplier=_supplier_key(supplier_label),
            supplier_label=supplier_label,
            number=_normalize_text(number_label),
            number_label=number_label,
            day=_normalize_day(getattr(receipt, "date", None)),
            group=_normalize_text(group_label),
            group_label=group_label,
            counter=counter,
        ))
    return tickets


def _format_number(value):
    return "（空）" if value is None else str(value)


def _item_display(item):
    name = str(getattr(item, "name", "") or "").strip() or "未识别品名"
    quantity = _number(getattr(item, "quantity", None))
    unit = str(getattr(item, "unit", "") or "").strip()
    amount = _number(getattr(item, "amount", None))
    quantity_text = f"数量 {_format_number(quantity)}"
    if unit and quantity is not None:
        quantity_text += f" {unit}"
    spec = f" {item.spec}" if item.spec else ""
    return f"{name}{spec} {quantity_text}，单价 {_format_number(item.price)}，金额 {_format_number(amount)}"


def _item_location(row_index, item):
    line_no = getattr(item, "line_no", 0) if item is not None else 0
    if line_no:
        return f"第 {row_index + 1} 行（票内第 {line_no} 行）"
    return f"第 {row_index + 1} 行"


def _header_text(ticket, *, include_group=True, include_supplier=True, include_day=True):
    parts = [f"供应商 {ticket.supplier_label or '（空）'}",
             f"单号 {ticket.number_label or '（空）'}",
             f"送货日期 {ticket.day or '（空）'}"]
    if include_group:
        parts.append(f"分表 {ticket.group_label or '（空）'}")
    if not include_supplier:
        parts = parts[1:]
    if not include_day:
        parts = [part for part in parts if not part.startswith("送货日期")]
    return "，".join(parts)


def _diff_item_lines(ticket, other_counter):
    remaining = Counter(_item_key(item) for _, item in ticket.items)
    remaining.subtract(other_counter)
    lines = []
    for row_index, item in ticket.items:
        key = _item_key(item)
        if remaining.get(key, 0) > 0:
            remaining[key] -= 1
            lines.append(f"{_item_location(row_index, item)} {_item_display(item)}")
    return lines


def _sources(*tickets):
    result = []
    for ticket in tickets:
        name = _file_label(ticket.source)
        if name not in result:
            result.append(name)
    return tuple(result)


def _combined_rows(*tickets):
    return tuple(sorted({row for ticket in tickets for row in ticket.rows}))


def _compare_pair(a, b):
    if not a.day or not b.day:
        return [TicketNotice("unknown_day", f"同号票据缺送货日，请核对 {_ticket_label(a)} 与 {_ticket_label(b)}。",
                             _combined_rows(a, b), _sources(a, b), "warning")]
    rows = _combined_rows(a, b)
    sources = _sources(a, b)
    if not a.number or not b.number:
        # Without a number, only an identical-detail photo warning is safe; never
        # create a blocking same-number conflict or claim a same-number relation.
        if a.number or b.number or a.day != b.day or a.group != b.group:
            return []
        if a.counter and a.counter == b.counter:
            kind = "duplicate_photo" if a.source_key and a.source_key == b.source_key else "reshoot"
            if kind == "duplicate_photo":
                message = (f"同一照片原图被重复加入：{_header_text(a)}；"
                           f"{_ticket_label(a)} 与 {_ticket_label(b)} 明细一致。已保留，未自动删除。")
                return [TicketNotice(kind, message, rows, sources, "warning")]
            message = (f"疑似同一单据重拍：{_header_text(a)}，明细一致；"
                       f"{_ticket_label(a)} 与 {_ticket_label(b)}。已保留双方，请人工确认，未自动删除。")
            return [TicketNotice(kind, message, rows, sources, "warning")]
        return []
    if a.day != b.day:
        message = (f"同号不同送货日：供应商 {a.supplier_label}，单号 {a.number_label}；"
                   f"{_ticket_label(a)}（{a.day}）与 {_ticket_label(b)}（{b.day}）送货日期不同，"
                   "按不同送货日分别保留。")
        return [TicketNotice("different_date", message, rows, sources)]
    if a.group and b.group and a.group != b.group:
        message = (f"同号不同分表：{_header_text(a, include_group=False)}；"
                   f"{_ticket_label(a)}（{a.group_label}）与 {_ticket_label(b)}（{b.group_label}）分表不同，"
                   "按不同分表分别保留。")
        return [TicketNotice("different_group", message, rows, sources)]
    if a.counter == b.counter:
        if a.source_key and a.source_key == b.source_key:
            message = (f"同一照片原图被重复加入：{_header_text(a)}；"
                       f"{_ticket_label(a)} 与 {_ticket_label(b)} 明细一致。已保留，未自动删除。")
            return [TicketNotice("duplicate_photo", message, rows, sources, "warning")]
        message = (f"疑似同一单据重拍：{_header_text(a)}，明细一致；"
                   f"{_ticket_label(a)} 与 {_ticket_label(b)}。已保留双方，请人工确认，未自动删除。")
        return [TicketNotice("reshoot", message, rows, sources, "warning")]
    header = (f"同号冲突：{_header_text(a)} 的票据明细不一致（{_ticket_label(a)} 与 {_ticket_label(b)}）。"
              "保留双方，不自动相加或覆盖。")
    details = []
    for ticket, other in ((a, b), (b, a)):
        lines = _diff_item_lines(ticket, other.counter)
        if lines:
            details.extend(f"  {line}" for line in lines)
        else:
            details.append(f"  {_ticket_label(ticket)} 无对应明细行")
    return [TicketNotice("conflict", "\n".join([header, *details]), rows, sources, "conflict")]


def compare_drafts(rows):
    """Compare draft rows/receipts and return notices without changing any row."""
    tickets = _build_tickets(list(rows))
    buckets = OrderedDict()
    for ticket in tickets:
        if not ticket.supplier:
            continue
        if ticket.number:
            key = ("number", ticket.supplier, ticket.number)
        elif ticket.day and ticket.group:
            key = ("unnumbered", ticket.supplier, ticket.day, ticket.group)
        else:
            continue
        buckets.setdefault(key, []).append(ticket)
    notices = []
    for bucket in buckets.values():
        for left in range(len(bucket)):
            for right in range(left + 1, len(bucket)):
                notices.extend(_compare_pair(bucket[left], bucket[right]))
    notices.sort(key=lambda notice: (notice.rows[0] if notice.rows else 0, notice.kind))
    return notices


def blocking_conflicts(notices):
    return [notice for notice in notices if notice.kind == "conflict"]


def conflict_warning(notices):
    conflicts = blocking_conflicts(notices)
    if not conflicts:
        return ""
    details = "\n".join(notice.message for notice in conflicts)
    if len(details) > 600:
        details = details[:600] + "…\n其余差异请在“查看批次提示”中核对。"
    return f"发现 {len(conflicts)} 组同号冲突，明细不一致。保留双方，不自动相加。\n{details}"


def notice_summary(notices):
    labels = (
        ("duplicate_photo", "重复照片"),
        ("reshoot", "疑似重拍"),
        ("conflict", "同号冲突"),
        ("different_group", "不同分表"),
        ("different_date", "不同送货日"),
        ("unknown_day", "同号待核日期"),
    )
    counts = Counter(notice.kind for notice in notices)
    return "、".join(f"{label} {counts[kind]} 组" for kind, label in labels if counts[kind])


# Convenient alias for callers that pass receipts rather than Draft rows.
compare_receipts = compare_drafts

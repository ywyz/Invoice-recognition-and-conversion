"""Compare one photo with the current drafts and apply only the reviewer's choices."""
from __future__ import annotations

import os
import unicodedata
import tkinter as tk
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from tkinter import messagebox, ttk

from item_names import match_name
from ledger import supplier_specific_rule
from receipt import Receipt, ReceiptItem


HEADERS = {"date": "送货日期", "supplier": "供应商", "group": "分表", "number": "单号"}
FIELDS = {
    "name": "商品名称", "spec": "规格", "unit": "单位", "quantity": "数量",
    "price": "结算单价", "amount": "票面金额", "reference": "折前参考价",
    "reference_unit": "参考价单位", "discount": "票面折扣率",
}


def _name(value):
    return "".join(unicodedata.normalize("NFKC", value or "").split()).lstrip("*").casefold()


def _row_label(item):
    return f"第 {item.line_no} 行 {item.name or '未识别品名'}"


def _summary(item):
    return "　".join(f"{label} {getattr(item, key)}" for key, label in FIELDS.items()
                     if getattr(item, key) not in ("", None)) or "空白行"


def _unit_key(unit):
    key = unicodedata.normalize("NFKC", unit or "").strip().casefold()
    return {"公斤": "kg", "千克": "kg", "市斤": "斤", "克": "g"}.get(key, key)


def _typo(left, right):
    if len(left) != len(right) or len(left) < 3 or left[0] != right[0] or left[-1] != right[-1]:
        return False
    # Keep grade, preparation and packaging differences for explicit pairing.
    changes = [(a, b) for a, b in zip(left, right) if a != b]
    if len(changes) != 1 or any(c.isascii() for c in changes[0]):
        return False
    return all((part in left) == (part in right) for part in (
        "带皮", "去皮", "去骨", "带骨", "前", "后", "鲜", "冷冻", "进口", "国产", "有机"
    ))


def match_items(drafts, ai):
    """Match unique names even if OCR reordered rows; physical lines need independent evidence."""
    original = [d.item for d in drafts]
    proposed = ai.items
    current_names = [_name(i.name) for i in original]
    ai_names = [_name(i.name) for i in proposed]
    current_counts, ai_counts = Counter(current_names), Counter(ai_names)
    unique = {name: j for j, name in enumerate(ai_names) if name and ai_counts[name] == 1}
    matches = {i: unique[n] for i, n in enumerate(current_names) if current_counts[n] == 1 and n in unique}
    if list(matches.values()) != sorted(matches.values()):
        return matches
    available = set(range(len(proposed))) - set(matches.values())
    current_lines = Counter(i.line_no for i in original)
    ai_lines = Counter(i.line_no for i in proposed)
    for i, item in enumerate(original):
        if i in matches or not item.line_no or current_lines[item.line_no] != 1 or ai_lines[item.line_no] != 1:
            continue
        j = next((j for j in available if proposed[j].line_no == item.line_no), None)
        if j is None:
            continue
        candidate = proposed[j]
        empty_placeholder = len(original) == 1 and all(getattr(item, k) in ("", None) for k in FIELDS)
        same_numbers = sum(getattr(item, k) is not None and getattr(item, k) == getattr(candidate, k)
                           for k in ("quantity", "price", "amount"))
        left, right = current_names[i], ai_names[j]
        similar = not left or _typo(left, right)
        # A partially read name can be repaired only on its matching physical line.
        # Repeated names remain for explicit pairing by the reviewer.
        if empty_placeholder or (similar and same_numbers >= 2 and current_counts[left] == ai_counts[right] == 1
                                 and (not item.unit or not candidate.unit or _unit_key(item.unit) == _unit_key(candidate.unit))):
            matches[i] = j
            available.remove(j)

    # New equivalence pairing runs only after the original reliable rules. It
    # requires unique canonical names plus independent line, numeric and unit
    # evidence; conflicts stay for the reviewer's manual pairing.
    current_keys = [match_name(i.name) for i in original]
    ai_keys = [match_name(i.name) for i in proposed]
    key_counts, ai_key_counts = Counter(current_keys), Counter(ai_keys)
    equivalents = {}
    for i, item in enumerate(original):
        if i in matches:
            continue
        key = current_keys[i]
        if (not key or key_counts[key] != 1 or ai_key_counts[key] != 1 or not item.line_no
                or current_lines[item.line_no] != 1 or ai_lines[item.line_no] != 1):
            continue
        j = next((j for j in sorted(available) if proposed[j].line_no == item.line_no
                  and ai_keys[j] == key), None)
        if j is None:
            continue
        candidate = proposed[j]
        if (item.quantity is None or item.quantity != candidate.quantity or
                item.amount is None or item.amount != candidate.amount or
                not _unit_key(item.unit) or _unit_key(item.unit) != _unit_key(candidate.unit)):
            continue
        equivalents[i] = j
    if equivalents:
        trial = {**matches, **equivalents}
        ordered = [trial[k] for k in sorted(trial)]
        if ordered == sorted(ordered):
            matches = trial
    return matches


@dataclass(frozen=True)
class Difference:
    kind: str
    local_index: int | None
    ai_index: int | None
    field: str
    label: str
    current: str
    proposed: str

    @property
    def selectable(self):
        return self.kind in ("header", "field", "new")


def differences(drafts, ai, matches):
    rows = []
    seen_headers = set()
    for i, draft in enumerate(drafts):
        old = draft.receipt
        if id(old) not in seen_headers:
            seen_headers.add(id(old))
            for key, label in HEADERS.items():
                value, observed = getattr(old, key), getattr(ai, key)
                if observed not in ("", None) and value != observed:
                    rows.append(Difference("header", i, None, key, f"票头 · {label}",
                                           str(value or "（空）"), str(observed)))
        item = draft.item
        if i not in matches:
            rows.append(Difference("local", i, None, "", _row_label(item), _summary(item), "未匹配，本行保留"))
            continue
        j = matches[i]
        for key, label in FIELDS.items():
            value, observed = getattr(item, key), getattr(ai.items[j], key)
            if observed not in ("", None) and value != observed:
                rows.append(Difference("field", i, j, key, f"{_row_label(item)} · {label}",
                                       "（空）" if value in ("", None) else str(value), str(observed)))
    matched = set(matches.values())
    for j, item in enumerate(ai.items):
        if j not in matched:
            rows.append(Difference("new", None, j, "", f"候选新增 · {_row_label(item)}",
                                   "（无对应行）", _summary(item)))
    return rows


def apply_differences(drafts, ai: Receipt, choices, matches):
    """Return fresh drafts with shared receipt headers. Preserve existing workbook line IDs."""
    selected = [choice for choice in choices if choice.selectable]
    if not selected:
        return None
    header_updates, item_updates, additions = {}, {}, set()
    for diff in selected:
        if diff.kind == "header":
            key = id(drafts[diff.local_index].receipt)
            header_updates.setdefault(key, {})[diff.field] = getattr(ai, diff.field)
        elif diff.kind == "field":
            item = ai.items[diff.ai_index]
            updates = item_updates.setdefault(diff.local_index, {})
            updates[diff.field] = getattr(item, diff.field)
            if diff.field == "discount":
                updates["discount_source"] = getattr(item, "discount_source", "") or "AI"
        else:
            additions.add(diff.ai_index)

    headers, output = {}, []
    for i, draft in enumerate(drafts):
        old = draft.receipt
        updates = header_updates.get(id(old), {})
        if id(old) not in headers:
            warnings = list(dict.fromkeys([*old.warnings, *(f"DeepSeek：{w}" for w in ai.warnings)]))
            history = old.prior_headers_for(updates.get("supplier", old.supplier), updates.get("number", old.number))
            headers[id(old)] = replace(old, **updates, items=[], warnings=warnings, identity_history=history)
        receipt = headers[id(old)]
        fields = item_updates.get(i, {})
        item = replace(draft.item, **fields)
        receipt.items.append(item)
        changes = {"receipt": receipt, "item": item}
        if fields or updates:
            changes.update(result=None, confirmed=False, official_url="")
            if ("date" in updates or "supplier" in updates or
                    {"name", "spec", "unit", "reference", "reference_unit"}.intersection(fields)):
                changes.update(official_name="", official_key=(), notice="")
            item_changed = bool({"name", "spec", "unit"}.intersection(fields))
            if "supplier" in updates or item_changed:
                changes.update(contract="")
                if item_changed or not draft.explicit_rule or supplier_specific_rule(draft.rule):
                    changes.update(rule="", explicit_rule=False)
            if "date" in updates or "supplier" in updates or item_changed:
                changes.update(retail_quote=None, skip_official=False)
                if draft.retail_quote or draft.official_name or draft.official_key:
                    changes.update(notice="AI 复核修改了商品或票据信息，原市场价依据已清除，请重新核对。")
        output.append(replace(draft, **changes))

    # Preallocate even unselected rows, so picking one candidate never renumbers another.
    used = {draft.item.line_no for draft in drafts}
    next_id = max(used | {item.line_no for item in ai.items}, default=0) + 1
    matched = set(matches.values())
    for j, candidate in enumerate(ai.items):
        if j in matched:
            continue
        line_id = candidate.line_no
        if line_id <= 0 or line_id in used:
            line_id = next_id
            next_id += 1
        used.add(line_id)
        if j in additions:
            item = replace(candidate, line_no=line_id)
            if item.discount is not None and not item.discount_source:
                item = replace(item, discount_source="AI")
            receipt = output[0].receipt
            receipt.items.append(item)
            output.append(type(drafts[0])(receipt, item))
    return output


def review_suggestion(parent, drafts, ai):
    """Show one photo's proposals. Closing or skipping returns None."""
    matches = match_items(drafts, ai)
    result = None
    checked = set()
    rows = []
    locals_free, ai_free = [], []
    window = tk.Toplevel(parent)
    window.title(f"DeepSeek 票据复核 · {Path(drafts[0].receipt.source).name}")
    window.transient(parent)
    window.geometry("940x600")
    window.minsize(670, 430)
    window.columnconfigure(0, weight=1)
    window.rowconfigure(1, weight=1)

    toolbar = ttk.Frame(window, padding=8)
    toolbar.grid(row=0, column=0, sticky="ew")
    status = tk.StringVar(window)
    ttk.Label(toolbar, textvariable=status).pack(side="left")

    def open_image():
        try:
            os.startfile(drafts[0].receipt.source)
        except OSError as exc:
            messagebox.showerror("无法打开原图", str(exc), parent=window)

    ttk.Button(toolbar, text="查看原图", command=open_image).pack(side="right")
    container = ttk.Frame(window, padding=(8, 0))
    container.grid(row=1, column=0, sticky="nsew")
    container.columnconfigure(0, weight=1)
    container.rowconfigure(0, weight=1)
    tree = ttk.Treeview(container, columns=("keep", "field", "local", "ai"), show="headings", selectmode="browse")
    for key, label, width in (("keep", "采用", 50), ("field", "票面行与字段", 230),
                              ("local", "当前草稿", 285), ("ai", "DeepSeek 建议", 285)):
        tree.heading(key, text=label)
        tree.column(key, width=width, minwidth=40, stretch=key != "keep")
    ybar = ttk.Scrollbar(container, orient="vertical", command=tree.yview)
    xbar = ttk.Scrollbar(container, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
    tree.grid(row=0, column=0, sticky="nsew")
    ybar.grid(row=0, column=1, sticky="ns")
    xbar.grid(row=1, column=0, sticky="ew")
    details = tk.Text(window, height=3, wrap="char", state="disabled", padx=6)
    details.grid(row=2, column=0, sticky="ew", padx=8, pady=(5, 0))

    def show_detail(_event=None):
        sel = tree.selection()
        detail = ""
        if sel:
            values = tree.item(sel[0], "values")
            detail = f"{values[1]}\n当前草稿　{values[2]}\nDeepSeek　{values[3]}"
        details.configure(state="normal")
        details.delete("1.0", "end")
        details.insert("1.0", detail)
        details.configure(state="disabled")

    tree.bind("<<TreeviewSelect>>", show_detail)
    align = ttk.Frame(window, padding=(8, 5))
    align.grid(row=3, column=0, sticky="w")
    ttk.Label(align, text="手工对应").pack(side="left")
    current_choice = ttk.Combobox(align, state="readonly", width=21)
    current_choice.pack(side="left", padx=4)
    remote_choice = ttk.Combobox(align, state="readonly", width=21)
    remote_choice.pack(side="left", padx=4)

    def render():
        rows[:] = differences(drafts, ai, matches)
        checked.intersection_update(rows)
        tree.delete(*tree.get_children())
        for i, diff in enumerate(rows):
            mark = ("☑" if diff in checked else "☐") if diff.selectable else "—"
            tree.insert("", "end", iid=str(i), values=(mark, diff.label, diff.current, diff.proposed))
        for i, warning in enumerate(ai.warnings):
            tree.insert("", "end", iid=f"w{i}", values=("—", "识别提示", "", warning))
        count = sum(d.selectable for d in rows)
        status.set(f"草稿 {len(drafts)} 行，DeepSeek {len(ai.items)} 行，可选建议 {count} 项。"
                   + ("点击“采用”列勾选。" if count else "没有可采用的改动。"))
        locals_free[:] = [i for i in range(len(drafts)) if i not in matches]
        matched = set(matches.values())
        ai_free[:] = [j for j in range(len(ai.items)) if j not in matched]
        if locals_free and ai_free:
            current_choice["values"] = ["草稿 " + _row_label(drafts[i].item) for i in locals_free]
            remote_choice["values"] = ["AI " + _row_label(ai.items[j]) for j in ai_free]
            current_choice.current(0)
            remote_choice.current(0)
            align.grid()
        else:
            align.grid_remove()
        show_detail()

    def pair():
        i, j = current_choice.current(), remote_choice.current()
        if i >= 0 and j >= 0:
            matches[locals_free[i]] = ai_free[j]
            render()

    def reset_pairs():
        matches.clear()
        matches.update(match_items(drafts, ai))
        render()

    ttk.Button(align, text="按同一商品对比", command=pair).pack(side="left", padx=3)
    actions = ttk.Frame(window, padding=8)
    actions.grid(row=4, column=0, sticky="ew")

    def toggle(iid):
        if not iid or not iid.isdigit():
            return
        row = rows[int(iid)]
        if row.selectable:
            checked.symmetric_difference_update([row])
            tree.set(iid, "keep", "☑" if row in checked else "☐")

    def click(event):
        if tree.identify_region(event.x, event.y) == "cell" and tree.identify_column(event.x) == "#1":
            toggle(tree.identify_row(event.y))

    tree.bind("<Button-1>", click)
    tree.bind("<space>", lambda _: toggle(tree.focus()))

    def select_all():
        checked.update(d for d in rows if d.selectable)
        render()

    def clear():
        checked.clear()
        render()

    def accept():
        nonlocal result
        result = apply_differences(drafts, ai, checked, matches)
        window.destroy()

    ttk.Button(actions, text="全选建议", command=select_all).pack(side="left")
    ttk.Button(actions, text="清空勾选", command=clear).pack(side="left", padx=4)
    ttk.Button(actions, text="恢复自动对应", command=reset_pairs).pack(side="left")
    ttk.Button(actions, text="采用勾选建议", command=accept).pack(side="right")
    ttk.Button(actions, text="跳过本张", command=window.destroy).pack(side="right", padx=4)
    window.bind("<Escape>", lambda _: window.destroy())
    render()
    window.grab_set()
    window.wait_window()
    return result

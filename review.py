"""Human review of receipt fields, official matches and workbook differences."""
from __future__ import annotations

import os
import sqlite3
import threading
import tkinter as tk
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText
from tkinterdnd2 import COPY, REFUSE_DROP

from PIL import Image, ImageOps, ImageTk

import local_ocr

from audit_grid import AuditGrid, action_bar
from deepseek_compare import review_suggestion
from deepseek_receipt import DeepSeekError, recognize_deepseek
from ledger import (Evaluation, LedgerRow, MarketQuote, RetailQuote, evaluate, export_statistics, fruit_candidates,
                    fruit_rule_for_supplier, infer_rule, match_product, supplier_specific_rule)
from product_match import is_processed_food
from receipt import Receipt, ReceiptItem, discount_notice, discount_text, number, photo_date_hint, recognize
from receipt_duplicates import (blocking_conflicts, compare_drafts, conflict_warning, duplicate_message,
                                duplicate_summary, notice_summary, plan_import)

PHOTO_SUFFIXES = (".jpg", ".jpeg", ".png", ".bmp", ".webp")
PHOTO_TYPES = [("票据照片", " ".join("*" + ext for ext in PHOTO_SUFFIXES)), ("全部文件", "*.*")]

@dataclass
class Draft:
    receipt: Receipt
    item: ReceiptItem
    rule: str = ""
    result: Evaluation | None = None
    note: str = ""
    contract: str = ""
    official_name: str = ""
    confirmed: bool = False
    official_url: str = ""
    retail_quote: MarketQuote | None = None
    explicit_rule: bool = False
    official_key: tuple = ()
    notice: str = ""
    skip_official: bool = False


def decimal_field(text, title, *, optional=False):
    if not text.strip() and optional:
        return None
    try:
        value = Decimal(text.strip())
        if not value.is_finite() or value < 0:
            raise ValueError
        return value
    except (InvalidOperation, ValueError):
        raise ValueError(f"{title}须为非负数。") from None


def unclassified_evidence(item, mode, explicit):
    """A fallback face-value rule needs review when the ticket suggests discounted pricing."""
    if mode != "receipt" or explicit:
        return ""
    if item.discount is not None and item.discount != 1:
        return f"票面折扣率为 {discount_text(item.discount)}，但未识别核价品类，请核对原图和规则。"
    if item.discount_source == "比例待辨认":
        return "票面比例未读清且未识别核价品类，请核对原图和规则。"
    if ("一鸣" in item.name and any(kind in item.name for kind in ("牛奶", "鲜奶", "酸奶"))
            and not is_processed_food(item.name)):
        return "未能按供应商匹配奶制品规则，请对照原图核对供应商和规则。"
    if item.reference is not None:
        return "票面列有参考价但未识别核价品类，请核对品名和规则。"
    return ""


def discount_review(item, rule, rules):
    setting = rules.get(rule, {})
    if setting.get("mode") not in ("ratio", "fruit"):
        return ""
    if not item.discount and item.discount_source == "比例待辨认":
        return "票面比例未读清，请核对原图。"
    return discount_notice(item, setting.get("value"))


def field_issue(day, supplier, group, item, rule, rules, contract, note, result):
    missing = []
    if not isinstance(day, date) or day == date.min:
        missing.append("送货日期")
    if not supplier.strip():
        missing.append("供应商")
    if group not in ("学生", "教职工"):
        missing.append("学生或教职工分表")
    if missing:
        return "请补全" + "、".join(missing) + "。"
    if not item.name.strip() or not item.unit.strip() or rule not in rules:
        return "请补全商品名称、单位和核价规则。"
    if number(item.quantity) is None or number(item.quantity) <= 0:
        return "票面数量须大于 0。"
    mode = rules[rule]["mode"]
    if mode == "fruit" and supplier_specific_rule(rule) and (expected := fruit_rule_for_supplier(supplier)) and rule != expected:
        return f"供应商与所选水果规则不符，请使用“{expected}”。"
    for value, label in ((item.price, "票面结算单价"), (item.amount, "票面金额"), (item.reference, "票载参考价")):
        if value is not None and (number(value) is None or number(value) < 0):
            return f"{label}须为非负数。"
    if mode == "receipt" and item.amount is None:
        return "按票面金额结算时须填写票面金额。"
    if result.price is None:
        return "请填写票面结算单价。"
    if mode == "contract" and contract is not None and not note.strip():
        return "使用约定价时请在备注中写明依据。"
    if result.retail_quote and not result.retail_quote.compatible_with(item.unit):
        return f"{result.retail_quote.source}市场价与票面单位无法换算，请核对计价单位。"
    return ""


def assess_fields(day, supplier, group, item, rule, rules, official, contract, note, retail_quote=None):
    mode = rules.get(rule, {}).get("mode")
    result = evaluate(item, supplier, rule, rules, market_price=official if mode in ("ratio", "fruit") else None,
                      contract_price=contract, retail_quote=retail_quote)
    issue = field_issue(day, supplier, group, item, rule, rules, contract, note, result)
    return result, issue


def checked_evaluation(day, supplier, group, item, rule, rules, official, contract, note, retail_quote=None):
    result, issue = assess_fields(day, supplier, group, item, rule, rules, official, contract, note, retail_quote)
    if issue:
        raise ValueError(issue)
    return result


def amount_mismatch(item):
    quantity, price, amount = map(number, (item.quantity, item.price, item.amount))
    return (quantity is not None and price is not None and amount is not None
            and (quantity * price).quantize(Decimal(".01"), rounding=ROUND_HALF_UP) != amount)


def make_market_quote(mode, value, unit, source=None):
    if not value.strip():
        return None
    price = decimal_field(value, "市场价")
    if mode in ("fruit", "retail"):
        return RetailQuote(price, unit)
    if mode == "ratio":
        return MarketQuote(price, unit, (source or "").strip() or "手工市场价")
    raise ValueError("此规则不使用市场价，请先选择公示比例或水果规则。")


def official_label(row):
    price = f"{row.price} {row.unit}" if row.price is not None else "暂无均价"
    return f"{row.name}　{row.spec}　{price}"


def official_identity(day, row):
    """Locate a chosen bulletin row by delivery day, name, spec and unit, never price."""
    return (day, str(row.name or ""), str(row.spec or ""), str(row.unit or ""))


def _identity_from_label(label):
    parts = str(label or "").split("　")
    if len(parts) < 3:
        return None
    name, spec, tail = parts[0], "　".join(parts[1:-1]), parts[-1]
    if tail == "暂无均价":
        return name, spec, ""
    unit = tail.split(" ", 1)[1] if " " in tail else ""
    return name, spec, unit


def locate_official(key, label, day, rows):
    """Return (row, issue) for a stored official selection against current rows."""
    if key:
        if len(key) != 4 or key[0] != day:
            return None, "上次选择的公示品种送货日期已变更，请重新核对。"
        wanted = tuple(key[1:])
        matches = [b for b in rows if (str(b.name or ""), str(b.spec or ""), str(b.unit or "")) == wanted]
        if len(matches) == 1:
            return matches[0], ""
        if len(matches) > 1:
            return None, "所选公示品种存在多条同名同规格同单位记录，请重新核对。"
        return None, "上次选择的公示品种已撤回或规格、单位已变更，请重新核对。"
    exact = [b for b in rows if official_label(b) == label]
    if len(exact) == 1:
        return exact[0], ""
    if len(exact) > 1:
        return None, "所选公示品种存在多条同名同规格同单位记录，请重新核对。"
    parsed = _identity_from_label(label)
    if parsed:
        name, spec, unit = parsed
        matches = [
            b for b in rows
            if str(b.name or "") == name and str(b.spec or "") == spec
            and (not unit or str(b.unit or "") == unit)
        ]
        if len(matches) == 1:
            return matches[0], ""
        if len(matches) > 1:
            return None, "所选公示品种存在多条同名同规格同单位记录，请重新核对。"
    return None, "上次选择的公示品种已撤回或规格、单位已变更，请重新核对。"


class Review:
    def __init__(self, app, parent, table):
        self.app, self.parent = app, parent
        self.rows = []
        self.import_notices = []
        self.notices = []
        self.table = table
        action_bar(parent, [("本机识别照片", self.add_images), ("DeepSeek 识别照片", self.deepseek_files),
                            ("手工补行", self.add_row), ("获取本批公示", self.fetch_batch),
                            ("导出统计表", self.export)], self.toolbar_action)
        self.grid = AuditGrid(self, parent)
        self.tree = self.grid.tree
        action_bar(parent, [("查看整张原图", self.open_image), ("DeepSeek 复核所选照片", self.deepseek_selected),
                            ("获取当前行市价", self.fetch_current_price), ("全选", self.select_all),
                            ("批量核对", self.batch_review), ("批量删除", self.remove)], self.toolbar_action)
        self.notice_button = ttk.Button(parent, text="查看批次提示", command=self.show_notices)
        self.summary = tk.StringVar(value="可选择或拖入照片。双击单元格可修改，点击行右侧“核对”可查看原图。")
        ttk.Label(parent, textvariable=self.summary, wraplength=940).pack(anchor="w", pady=6)

    def show_notices(self):
        window = tk.Toplevel(self.app.root)
        window.title("批次提示 · 待核明细和重复票据")
        window.transient(self.app.root)
        body = ScrolledText(window, wrap="word", width=80, height=18, padx=10, pady=8)
        body.pack(fill="both", expand=True)
        body.insert("1.0", "\n\n".join(self.import_notices + [n.message for n in self.notices] + self.pending_details))
        body.config(state="disabled")
        ttk.Button(window, text="关闭", command=window.destroy).pack(pady=6)

    def toolbar_action(self, action):
        # A valid pending cell must reach the model before an action reads the selection.
        selected = self.tree.selection()
        focused = self.tree.focus()
        if not self.grid.commit():
            return
        if len(selected) > 1:
            self.tree.selection_set(selected)
            self.tree.focus(focused)
        action()

    def selected(self):
        sel = self.tree.selection()
        focus = self.tree.focus()
        if focus in sel:
            return int(focus)
        return int(sel[0]) if sel else None

    def refresh(self, index=None):
        bulletins, previews = {}, []
        excess = Decimal(0)
        pending = confirmed = confirmed_pending = 0
        self.notices = compare_drafts(self.rows)
        self.pending_details = []
        disputed = {i for notice in self.notices if notice.kind in ("conflict", "reshoot", "duplicate_photo")
                    for i in notice.rows}
        for i, row in enumerate(self.rows):
            displayed, reason = self.preview_line(row, bulletins=bulletins)
            bulletin = bulletins.get(row.receipt.date) or self.app.by_delivery.get(row.receipt.date)
            previews.append((row, displayed, reason, bulletin))
            confirmed += displayed.confirmed
            if reason or displayed.result.excess is None:
                pending += 1
                self.pending_details.append(
                    f"第 {i + 1} 行　{row.item.name or '待补品名'}　{row.receipt.date or '缺送货日'}\n"
                    f"{reason or '核价依据不足，请对照原图。'}")
                confirmed_pending += displayed.confirmed
            elif i not in disputed:
                excess += displayed.result.excess
        self.grid.render(previews, index)
        summary = (f"共 {len(self.rows)} 行，已人工核对 {confirmed} 行。可核价明细试算超额合计 {excess:,.2f} 元。"
                   f"待核价 {pending} 行，其中 {confirmed_pending} 行已核对票面、待核价。")
        if self.notices:
            summary += " " + notice_summary(self.notices) + "。"
        if disputed:
            summary += f"涉及 {len(disputed)} 行，暂不自动相加。"
        if not self.rows:
            self.import_notices = []
        if getattr(self, "notice_button", None):
            if self.notices or self.import_notices or self.pending_details:
                self.notice_button.pack(anchor="w", pady=(0, 4))
            else:
                self.notice_button.pack_forget()
        issues = sum(bool(discount_review(d.item, shown.rule, self.app.rules)) and not shown.confirmed
                     for d, shown, _, _ in previews)
        if issues:
            summary += f" {issues} 行票面比例需复核。"
        self.summary.set(summary)

    def append(self, receipt):
        for item in receipt.items or [ReceiptItem(line_no=1)]:
            self.rows.append(Draft(receipt, item))

    def add_images(self):
        files = filedialog.askopenfilenames(title="选择送货单、销售单或出库单照片",
                 filetypes=PHOTO_TYPES)
        self.local_files(files)

    def drop_images(self, event):
        if self.app.busy or self.app.root.grab_current() is not None:
            return REFUSE_DROP
        paths = (Path(name) for name in self.app.root.tk.splitlist(event.data))
        files = [path for path in paths if path.suffix.lower() in PHOTO_SUFFIXES and path.is_file()]
        if not files:
            self.app.status.set("请拖入 JPG、PNG、BMP 或 WebP 格式的票据照片。")
            return REFUSE_DROP
        if not self.grid.commit():
            return REFUSE_DROP
        # End the native drop operation before opening any modal dialogs.
        self.app.root.after(0, self.import_dropped, files)
        return COPY

    def import_dropped(self, files):
        if self.app.busy or self.app.root.grab_current() is not None:
            return
        mode = self.app.drop_mode.get()
        if mode not in ("local", "deepseek"):
            window = tk.Toplevel(self.app.root)
            window.title("选择拖入照片的默认识别方式")
            window.transient(self.app.root)
            window.grab_set()
            ttk.Label(window, text="以后拖入的照片将使用此方式，可在“规则与更新”修改。",
                      padding=12).pack()
            buttons = ttk.Frame(window, padding=(12, 0, 12, 12))
            buttons.pack()
            def choose(value):
                self.app.drop_mode.set(value)
                self.app.save_drop_mode()
                window.destroy()
            ttk.Button(buttons, text="本机识别", command=lambda: choose("local")).pack(side="left", padx=4)
            ttk.Button(buttons, text="DeepSeek 识别", command=lambda: choose("deepseek")).pack(side="left", padx=4)
            ttk.Button(buttons, text="取消", command=window.destroy).pack(side="left", padx=4)
            window.wait_window()
            mode = self.app.drop_mode.get()
        if mode in ("local", "deepseek"):
            self.app.tabs.select(self.app.audit_tab)
            if mode == "deepseek":
                self.deepseek_batch(files)
            else:
                self.local_files(files)

    def local_files(self, files):
        existing = {r.receipt.source for r in self.rows if r.receipt.source}
        plan = plan_import(files, existing_sources=existing)
        files = plan.new_paths
        notice = duplicate_message(plan)
        status_note = duplicate_summary(plan)
        self.import_notices = [notice] if notice else []
        if not files:
            if notice:
                self.refresh()
                self.app.status.set(status_note or notice)
            return
        def work():
            receipts = []
            for i, f in enumerate(files, 1):
                self.app.queue.put(("status", None,
                    f"本机识别 {i}/{len(files)} · {local_ocr.backend_label()}　{Path(f).name}"))
                try:
                    receipts.append(recognize(f))
                except Exception as exc:
                    receipts.append(Receipt(source=f, warnings=[f"识别失败，请对照照片补录。{exc}"]))
            return receipts, local_ocr.backend_label()
        def done(outcome):
            receipts, label = outcome
            for r in receipts:
                self.append(r)
            self.refresh()
            completed = f"本机识别完成 {len(receipts)} 张 · {label}"
            if status_note:
                completed += f"；{status_note}"
            self.app.status.set(completed)
            Review.schedule_price_jobs(self, (r.date for r in receipts), force=True)
        self.app.run("正在启动本机识别…", work, done)

    def add_row(self):
        i = self.selected()
        receipt = self.rows[i].receipt if i is not None else Receipt()
        number = max((d.item.line_no for d in self.rows if d.receipt is receipt), default=0) + 1
        self.rows.append(Draft(receipt, ReceiptItem(line_no=number)))
        self.refresh(len(self.rows) - 1)
        self.edit()

    def select_all(self):
        self.tree.selection_set(self.tree.get_children())

    def remove(self):
        indices = sorted(map(int, self.tree.selection()), reverse=True)
        if indices and messagebox.askyesno("批量删除", f"从当前批次删除所选的 {len(indices)} 行？",
                                             parent=self.app.root):
            for index in indices:
                self.rows.pop(index)
            self.refresh()
            self.schedule_price_jobs([])

    def batch_conflicts(self, indices=None):
        conflicts = blocking_conflicts(compare_drafts(self.rows))
        if indices is not None:
            selected = set(indices)
            conflicts = [notice for notice in conflicts if selected.intersection(notice.rows)]
        return conflicts

    def batch_review(self):
        indices = sorted(map(int, self.tree.selection()))
        if not indices:
            messagebox.showinfo("批量核对", "请选择要核对的明细。", parent=self.app.root)
            return
        if self.app.busy:
            messagebox.showinfo("任务进行中", self.app.status.get(), parent=self.app.root)
            return
        conflicts = self.batch_conflicts(indices)
        conflict_ack = True
        if conflicts:
            conflict_ack = bool(messagebox.askyesno(
                "同号冲突",
                conflict_warning(conflicts)
                + "\n\n是否确认已核对上述冲突并继续批量核对？保留双方，不自动相加或覆盖。",
                parent=self.app.root, default=messagebox.NO))
        conflict_rows = {row for notice in conflicts for row in notice.rows}
        dialog = tk.Toplevel(self.app.root)
        dialog.title(f"批量核对 · 已选 {len(indices)} 行")
        dialog.transient(self.app.root)
        dialog.grab_set()
        body = ttk.Frame(dialog, padding=10)
        body.pack(fill="both", expand=True)
        bar = ttk.Frame(body)
        bar.pack(fill="x")
        ttk.Label(bar, text="所选行的核价规则").pack(side="left")
        per_row = "沿用各行规则"
        rule_box = ttk.Combobox(bar, values=(per_row, *self.app.rules), state="readonly")
        rule_box.set(per_row)
        rule_box.pack(side="left", padx=6)
        preview = self.table(body, [("line","行",40), ("name","票面品名",125), ("rule","规则",110),
            ("official","价格依据",175), ("total","合计",75), ("excess","超额",75), ("state","核对结果",235)])
        status = tk.StringVar(dialog)
        footer = ttk.Frame(body)
        footer.pack(fill="x")
        ttk.Label(footer, textvariable=status).pack(side="left")
        ready = {}
        def confirm():
            for index, draft in ready.items():
                self.rows[index] = draft
            dialog.destroy()
            self.refresh()
            self.tree.selection_set([str(i) for i in indices])
        accept = ttk.Button(footer, text="确认可核对行", command=confirm)
        accept.pack(side="right")
        ttk.Button(footer, text="取消", command=dialog.destroy).pack(side="right", padx=6)
        def render(_=None):
            ready.clear()
            preview.delete(*preview.get_children())
            bulletins = {}
            for i in indices:
                draft = self.rows[i]
                rule = draft.rule or infer_rule(draft.item.name, draft.receipt.supplier)
                if rule_box.get() != per_row:
                    rule = rule_box.get()
                if not conflict_ack and i in conflict_rows:
                    preview.insert("", "end", values=(i + 1, draft.item.name, rule, "", "", "",
                                                      discount_review(draft.item, rule, self.app.rules)
                                                      + " 同号冲突未确认，不能批量核对。"))
                    continue
                label = total = excess = ""
                try:
                    reviewed = self.batch_line(draft, rule, explicit=rule_box.get() != per_row, bulletins=bulletins)
                    ready[i] = reviewed
                    label, total, excess = reviewed.official_name, reviewed.result.total, reviewed.result.excess
                    if reviewed.retail_quote:
                        label = reviewed.retail_quote.description()
                    state = reviewed.result.status
                except (ValueError, InvalidOperation) as exc:
                    state = str(exc)
                warning = discount_review(draft.item, rule, self.app.rules)
                if warning and warning not in state:
                    state = warning + "。" + state
                preview.insert("", "end", values=(i + 1, draft.item.name, rule, label, total, excess, state))
            status_text = f"可确认 {len(ready)} 行，需单独核对 {len(indices) - len(ready)} 行。"
            if conflicts and not conflict_ack:
                status_text += " 同号冲突未确认，涉及行已阻止批量核对。"
            status.set(status_text)
            accept.configure(state="normal" if ready else "disabled")
        rule_box.bind("<<ComboboxSelected>>", render)
        render()

    def _official_for(self, draft, mode, bulletins):
        receipt, item = draft.receipt, draft.item
        day = receipt.date
        if mode not in ("ratio", "fruit") or (mode == "ratio" and draft.retail_quote and draft.retail_quote.applies_to(mode)):
            return None, None, ""
        if not isinstance(day, date) or day == date.min:
            return None, None, "请补全送货日期。"
        if day not in bulletins:
            try:
                bulletins[day] = self.app.by_delivery.get(day) or self.app.store.cached_for_delivery(day)
            except (sqlite3.Error, OSError, ValueError) as exc:
                bulletins[day] = None
                return None, None, f"无法读取 {day} 对应的公示：{exc}"
        bulletin = bulletins[day]
        if bulletin is None:
            if mode == "fruit":
                return None, None, f"送货日 {day} 缺少公示，请先获取或导入该期以核实水果品种。"
            return None, None, f"送货日 {day} 缺少公示或手工市场价。"
        if mode == "ratio" and draft.skip_official:
            return bulletin, None, "已选择暂不采用公示品种。可手选公示品种、获取当前行市价或填写手工价。"
        rows = bulletin.listed_rows
        if draft.official_name or getattr(draft, "official_key", ()):
            official, issue = locate_official(
                getattr(draft, "official_key", ()), draft.official_name, day, rows
            )
            return bulletin, official, issue
        ref_unit = item.reference_unit or item.unit
        if mode == "fruit":
            candidates = fruit_candidates(item.name, item.spec, item.reference, rows,
                                          reference_unit=ref_unit)
            if len(candidates) == 1:
                return bulletin, candidates[0], ""
            if candidates:
                return bulletin, None, "有多个公示候选，请单独选定。"
            # Only a checked bulletin with no matching fruit can use the supermarket fallback.
            return bulletin, None, ""
        match = match_product(item.name, item.spec, item.reference, rows,
                              unit=item.unit, reference_unit=ref_unit)
        if match.selected is not None:
            return bulletin, match.selected, ""
        reason = match.reason or "未找到可自动采用的公示项，请选定品种或填写市场价。"
        if match.candidates:
            if len(match.candidates) > 1 and "多个" not in reason:
                reason = "有多个公示候选，请单独选定。" + (" " + reason if reason else "")
            return bulletin, None, reason
        return bulletin, None, reason

    def _assess_draft(self, draft, rule, bulletins):
        receipt, item = draft.receipt, draft.item
        mode = self.app.rules.get(rule, {}).get("mode")
        bulletin, official, basis_issue = self._official_for(draft, mode, bulletins)
        contract, contract_issue = None, ""
        if mode == "contract":
            try:
                contract = decimal_field(draft.contract, "约定价", optional=True)
            except ValueError as exc:
                contract_issue = str(exc)
        quote = draft.retail_quote
        if mode == "fruit" and (basis_issue or not isinstance(quote, RetailQuote)):
            quote = None
        try:
            result, issue = assess_fields(receipt.date, receipt.supplier, receipt.group, item, rule, self.app.rules,
                                          official, contract, draft.note, quote)
            mismatch = amount_mismatch(item)
        except (InvalidOperation, OverflowError):
            result = Evaluation(rule, item.unit, None, None, None, None, None, "待核", None, None, None)
            issue, mismatch = "票面数值超出可计算范围，请核对。", False
        if mismatch:
            issue = "数量 × 单价与票面金额不同，请单独核对。"
        issue = issue or contract_issue or basis_issue
        if mode == "fruit" and not issue and result.market_price is None:
            if official is not None:
                if official.price is None:
                    issue = f"该期已列“{official.name}”，尚无公示均价。"
                else:
                    issue = f"已匹配公示“{official.name}”，公示单位与票面单位无法换算。"
            elif not quote:
                issue = "该期无匹配水果，请录入同品种、同规格的大润发优鲜市场价。"
        if mode == "ratio" and not issue and official is not None and result.market_price is None:
            if official.price is None:
                issue = f"该期已列“{official.name}”，尚无公示均价。"
            else:
                issue = f"已匹配公示“{official.name}”，公示单位与票面单位无法换算。"
        if not issue and result.excess is None:
            issue = self._missing_basis(mode)
        evidence = discount_review(item, rule, self.app.rules)
        if evidence:
            issue = evidence + ("。" + issue if issue else "")
        issue = issue or unclassified_evidence(item, mode, draft.explicit_rule)
        if draft.notice and draft.notice not in issue:
            issue = draft.notice + (" " + issue if issue else "")
        if issue:
            amount = number(item.amount)
            total = result.total
            if amount is not None and amount >= 0:
                total = amount
            if mismatch:
                total = None
            result = replace(result, status="待核", total=total, difference=None, excess=None)
        official_mode = mode in ("ratio", "fruit")
        url = bulletin.url if official and result.market_price is not None and official_mode else ""
        key = official_identity(receipt.date, official) if official and official_mode else ()
        return replace(
            draft, rule=rule, result=result,
            official_name=official_label(official) if official and official_mode else "",
            official_url=url, retail_quote=result.retail_quote, official_key=key,
        ), issue

    @staticmethod
    def _missing_basis(mode):
        return {"retail": "请录入大润发优鲜市场价。", "milk": "请核对每个计价单位的牛奶容量。",
                "contract": "请填写约定价和依据。", "fixed": "请核对固定上限及票面单位。",
                "ratio": "请核对市场价、计价单位及核价系数。"}.get(mode, "核价依据不足，请单独核对。")

    def preview_line(self, draft, *, bulletins=None):
        """Compute a display row without editing the receipt or granting human confirmation."""
        rule = draft.rule or infer_rule(draft.item.name, draft.receipt.supplier)
        mode = self.app.rules.get(rule, {}).get("mode")
        bulletins = {} if bulletins is None else bulletins
        if draft.confirmed and draft.result is not None:
            if mode == "ratio" and draft.retail_quote and draft.retail_quote.applies_to(mode):
                return draft, self._missing_basis(mode) if draft.result.excess is None else ""
            if mode in ("ratio", "fruit"):
                display, reason = self._assess_draft(draft, rule, bulletins)
                # A reviewed price remains valid only while its selected official row
                # (or retail basis) and resulting price are unchanged.
                if (draft.result.market_price, draft.result.limit, draft.official_url,
                        draft.result.retail_quote, draft.official_name) != (
                        display.result.market_price, display.result.limit, display.official_url,
                        display.result.retail_quote, display.official_name):
                    return replace(display, confirmed=False), reason
                if mode == "ratio" and not draft.retail_quote:
                    return draft, reason if draft.result.excess is None else ""
                return replace(draft, retail_quote=draft.result.retail_quote), reason if draft.result.excess is None else ""
            if draft.official_name or draft.official_url:
                return replace(draft, official_name="", official_url="", official_key=()), (
                    self._missing_basis(mode) if draft.result.excess is None else ""
                )
            return draft, self._missing_basis(mode) if draft.result.excess is None else ""
        display, reason = self._assess_draft(draft, rule, bulletins)
        return display, reason

    def batch_line(self, draft, rule, *, explicit=False, bulletins=None):
        chosen = explicit or (rule == draft.rule and draft.explicit_rule)
        display, reason = self._assess_draft(replace(draft, explicit_rule=chosen), rule,
                                             {} if bulletins is None else bulletins)
        if reason:
            raise ValueError(reason)
        return replace(display, confirmed=True, notice="")

    def fruit_price_edit_hint(self, row):
        bulletin, official, issue = self._official_for(row, "fruit", {})
        if official:
            return f"该水果采用当期公示“{official.name}”的价格。可点击右侧“核对”查看或选择公示规格。"
        return issue if bulletin else ""

    def open_image(self):
        i = self.selected()
        if i is not None and self.rows[i].receipt.source:
            os.startfile(self.rows[i].receipt.source)

    def update_header(self, receipt, day, supplier, group, number):
        previous = receipt.date, receipt.supplier, receipt.group, receipt.number
        if previous == (day, supplier, group, number):
            return
        date_changed = day != receipt.date
        supplier_changed = supplier != receipt.supplier
        basis_changed = supplier_changed or date_changed
        receipt.identity_history = receipt.prior_headers_for(supplier, number)
        receipt.date, receipt.supplier, receipt.group, receipt.number = day, supplier, group, number
        for row in self.rows:
            if row.receipt is not receipt:
                continue
            row.confirmed, row.result, row.official_url = False, None, ""
            if basis_changed:
                had_price = bool(row.retail_quote or row.official_name or row.official_key)
                row.skip_official = False
                row.retail_quote, row.official_name, row.official_key = None, "", ()
                if had_price:
                    row.notice = "送货日期或供应商已变更，原市场价依据已清除，请重新核对。"
            if supplier_changed:
                row.contract = ""
                if not row.explicit_rule or supplier_specific_rule(row.rule):
                    row.rule = infer_rule(row.item.name, supplier)
                    row.explicit_rule = False
        if date_changed:
            self.schedule_price_jobs([day], force=True)

    def apply_inline_edit(self, index, field, value, *, unit=None, source=None):
        """Commit one list cell; receipt header fields are shared by all its items."""
        if self.app.busy:
            raise ValueError("请等待当前任务完成后再修改明细。")
        row = self.rows[index]
        receipt, item = row.receipt, row.item
        value = value.strip()
        if field in ("date", "supplier", "group", "number"):
            header = {key: getattr(receipt, key) for key in ("date", "supplier", "group", "number")}
            if field == "date":
                try:
                    value = date.fromisoformat(value) if value else None
                    if value == date.min:
                        raise ValueError
                except ValueError:
                    raise ValueError("请按 YYYY-MM-DD 填写送货日期。") from None
            if field == "group" and value not in ("", "学生", "教职工"):
                raise ValueError("请选择学生或教职工，尚不确定可留空。")
            header[field] = value
            self.update_header(receipt, header["date"], header["supplier"], header["group"], header["number"])
            self.refresh(index)
            return
        numeric = {"quantity":"数量", "price":"送货单价", "amount":"票面金额", "reference":"票载参考价"}
        if field in numeric or field in ("name", "spec", "unit", "reference_unit"):
            if field in numeric:
                value = decimal_field(value, numeric[field], optional=True)
                if field == "quantity" and value is not None and value <= 0:
                    raise ValueError("数量须大于 0。")
            if getattr(item, field) == value:
                return
            setattr(item, field, value)
            if field in ("name", "spec", "unit"):
                had_price = bool(row.retail_quote or row.official_name or row.official_key)
                row.skip_official = False
                row.retail_quote, row.contract = None, ""
                row.official_name, row.official_key = "", ()
                if field == "name" and not row.explicit_rule:
                    row.rule = infer_rule(item.name, receipt.supplier)
                if had_price:
                    label = {"name": "商品名称", "spec": "规格", "unit": "票面单位"}[field]
                    row.notice = f"{label}已变更，原市场价依据已清除，请重新核对。"
        elif field == "market_price":
            mode = self.app.rules.get(row.rule or infer_rule(item.name, receipt.supplier), {}).get("mode")
            if mode == "fruit" and (hint := self.fruit_price_edit_hint(row)):
                raise ValueError(hint)
            if value and not item.unit.strip():
                raise ValueError("请先填写票面单位，再填写市场价。")
            quote = make_market_quote(mode, value, unit or ("元/" + item.unit if item.unit else "元/斤"), source)
            if quote and not quote.compatible_with(item.unit):
                raise ValueError("市场价单位与票面单位无法换算，请核对计价单位。")
            if quote == row.retail_quote and (quote is not None or mode != "ratio"):
                return
            had_quote = row.retail_quote
            row.retail_quote, row.official_name, row.official_key = quote, "", ()
            row.skip_official = mode == "ratio" and quote is None
            if quote is None:
                row.notice = ("手工市场价" if had_quote else "公示价") + "已清除，请重新核对。"
            else:
                row.notice = ""
        elif field == "rule":
            if value not in self.app.rules:
                raise ValueError("请从列表中选择核价规则。")
            if row.rule != value:
                had_price = bool(row.retail_quote or row.official_name or row.official_key)
                row.skip_official = False
                row.retail_quote, row.official_name, row.official_key, row.contract = None, "", (), ""
                if had_price:
                    row.notice = "核价规则已变更，原市场价依据已清除，请重新核对。"
            row.rule, row.explicit_rule = value, True
        elif field in ("contract", "note"):
            if field == "contract":
                decimal_field(value, "约定价", optional=True)
            if getattr(row, field) == value:
                return
            setattr(row, field, value)
        else:
            raise ValueError("此列不支持直接修改。")
        row.confirmed, row.result, row.official_url = False, None, ""
        self.refresh(index)

    def deepseek_files(self):
        files = filedialog.askopenfilenames(title="选择要用 DeepSeek 识别的照片，可多选", filetypes=PHOTO_TYPES)
        if files:
            self.deepseek_batch(files)

    def deepseek_selected(self):
        sources = [self.rows[int(i)].receipt.source for i in self.tree.selection()]
        if not any(sources):
            messagebox.showinfo("DeepSeek 复核", "请选择带原图的明细。按 Ctrl 或 Shift 可选多张票据。", parent=self.app.root)
            return
        # Explicit re-review of imported photos must never be blocked by duplicate checks.
        self.deepseek_batch((s for s in sources if s), recheck=True)

    def deepseek_batch(self, sources, *, recheck=False):
        if self.app.busy:
            messagebox.showinfo("任务进行中", self.app.status.get(), parent=self.app.root)
            return
        paths = list(dict.fromkeys(str(Path(src).resolve()) for src in sources))
        if not paths:
            return
        existing = {str(Path(r.receipt.source).resolve()) for r in self.rows if r.receipt.source}
        plan = plan_import(paths, existing_sources=existing, recheck_all=recheck)
        skipped_count = plan.skip_count
        files = plan.process_paths
        notice = duplicate_message(plan)
        if not files:
            if notice:
                self.import_notices = [notice]
                self.refresh()
                self.app.status.set(duplicate_summary(plan) or notice)
            return
        files = [Path(path) for path in files]
        count = len(files)
        confirm = (f"将发送 {count} 张不同的整张票据照片给 DeepSeek 识别，费用按您的 API 账户计。"
                   "\n已有明细的差异由您选择是否采用。")
        if plan.recheck_paths:
            confirm += f"\n其中 {len(plan.recheck_paths)} 张为重新识别。"
        if skipped_count:
            confirm += "\n" + duplicate_summary(plan)
        if not messagebox.askyesno("发送照片给 DeepSeek", confirm, parent=self.app.root):
            return
        if not self.app.deepseek_key and not self.app.configure_deepseek():
            return
        self.import_notices = [notice] if notice else []
        api_key = self.app.deepseek_key
        stop = threading.Event()
        progress = tk.Toplevel(self.app.root)
        progress.title("DeepSeek 批量识别")
        progress.transient(self.app.root)
        progress.grab_set()
        ttk.Label(progress, textvariable=self.app.status, padding=14, wraplength=500).pack(fill="x")
        def cancel():
            stop.set()
            cancel_button.configure(text="等待当前照片返回…", state="disabled")
        cancel_button = ttk.Button(progress, text="停止后续照片", command=cancel)
        cancel_button.pack(padx=14, pady=(0, 12))
        progress.protocol("WM_DELETE_WINDOW", cancel)

        def work():
            results, errors = [], []
            for index, source in enumerate(files, 1):
                if stop.is_set():
                    break
                self.app.queue.put(("status", None, f"DeepSeek 正在识别 {index}/{count}　{source.name}"))
                try:
                    receipt = recognize_deepseek(str(source), api_key)
                    if not receipt.items:
                        raise ValueError("未读到商品明细，请查看原图。")
                    results.append((source, receipt))
                except (ValueError, OSError, RuntimeError) as exc:
                    errors.append(f"{source.name}　{exc}")
                    if isinstance(exc, DeepSeekError) and exc.stop_batch:
                        break
                except Exception:
                    errors.append(f"{source.name}　未能处理这张照片，请对照原图或重新选择文件。")
            return results, errors

        def done(outcome):
            progress.destroy()
            results, errors = outcome
            new_count = 0
            revised = 0
            new_dates, changed_dates = set(), set()
            for source, receipt in results:
                positions = [i for i, d in enumerate(self.rows) if d.receipt.source and Path(d.receipt.source) == source]
                if not positions:
                    self.append(receipt)
                    new_count += 1
                    new_dates.add(receipt.date)
                    continue
                drafts = [self.rows[i] for i in positions]
                old_day = drafts[0].receipt.date
                changed = review_suggestion(self.app.root, drafts, receipt)
                if changed is not None:
                    for i, replacement in zip(positions, changed):
                        self.rows[i] = replacement
                    last = positions[-1] + 1
                    self.rows[last:last] = changed[len(positions):]
                    revised += 1
                    changed_dates.update(d.receipt.date for d in changed if d.receipt.date != old_day)
            self.refresh()
            unprocessed = count - len(results) - len(errors)
            summary = (f"DeepSeek 已识别 {len(results)}/{count} 张，新增 {new_count} 张草稿，"
                       f"已采纳差异 {revised} 张。失败 {len(errors)} 张，未处理 {unprocessed} 张。")
            if skipped_count:
                summary += f" {duplicate_summary(plan)}"
            self.app.status.set(summary)
            if errors:
                self.show_deepseek_errors(summary, errors)
            if new_count or revised:
                self.schedule_price_jobs(new_dates | changed_dates, force=bool(new_count))

        def failed(message):
            progress.destroy()
            messagebox.showerror("DeepSeek 识别未完成", message, parent=self.app.root)
        self.app.run("正在准备照片…", work, done, failed)

    def show_deepseek_errors(self, summary, errors):
        window = tk.Toplevel(self.app.root)
        window.title("DeepSeek 识别结果")
        window.transient(self.app.root)
        ttk.Label(window, text=summary, padding=8, wraplength=620).pack(anchor="w")
        details = ScrolledText(window, width=70, height=min(12, len(errors) * 2 + 1), wrap="word")
        details.insert("1.0", "\n".join(errors))
        details.configure(state="disabled")
        details.pack(fill="both", expand=True, padx=8)
        ttk.Button(window, text="关闭", command=window.destroy).pack(anchor="e", padx=8, pady=8)

    def price_changed(self, day):
        for row in self.rows:
            mode = self.app.rules.get(row.rule, {}).get("mode")
            if row.receipt.date != day or mode not in ("ratio", "fruit"):
                continue
            if mode == "ratio" and row.retail_quote and row.retail_quote.applies_to("ratio"):
                continue
            if mode == "fruit" and row.retail_quote is not None:
                row.confirmed, row.result, row.official_url = False, None, ""
                continue
            if not row.confirmed and row.result is None and not row.official_url:
                continue
            display, reason = self.preview_line(row, bulletins={})
            if display.confirmed:
                continue
            row.confirmed = False
            row.result = None
            row.official_url = ""
        self.refresh()

    def rule_changed(self, rule):
        for row in self.rows:
            if row.rule == rule:
                row.confirmed = False
                row.result = None
                row.official_url = ""
        self.refresh()

    def schedule_price_jobs(self, dates=None, *, force=False, manual=False):
        manager = getattr(self.app, "price_jobs", None)
        if manager is not None:
            return manager.schedule_from_review(self, dates=dates, force=force, manual=manual)

    def fetch_batch(self):
        if self.app.busy:
            messagebox.showinfo("任务进行中", self.app.status.get(), parent=self.app.root)
            return
        if not self.schedule_price_jobs(force=True, manual=True):
            self.app.tabs.select(self.app.price_tab)

    def edit(self):
        i = self.selected()
        if i is not None:
            self.edit_index(i)

    def edit_index(self, index):
        self.tree.selection_set(str(index))
        self.tree.focus(str(index))
        Editor(self, index)

    def fetch_current_price(self):
        if not self.grid.commit():
            return
        index = self.selected()
        if index is None:
            self.app.status.set("请先选择要获取市场价的明细。")
            return
        draft = self.rows[index]
        rule = draft.rule or infer_rule(draft.item.name, draft.receipt.supplier)
        mode = self.app.rules.get(rule, {}).get("mode")
        if mode == "retail":
            self.grid.begin_edit(index, "market_price")
            self.app.status.set("请填写同品种、同规格的大润发优鲜报价和计价单位。")
            return
        if mode not in ("ratio", "fruit"):
            self.app.status.set(f"“{rule}”按自身规则计算，无需获取市场价。")
            return
        day = draft.receipt.date
        if not day or day == date.min:
            self.app.status.set("请先在送货日期列填写有效日期。")
            self.grid.begin_edit(index, "date")
            return
        def basis():
            item = draft.item
            return (draft.receipt.date, draft.receipt.supplier, draft.rule, item.name, item.spec,
                    item.unit, item.reference, item.reference_unit, draft.retail_quote, draft.official_name,
                    draft.skip_official, draft.official_key)
        original_basis = basis()
        prior = self.app.price_snapshot()

        def apply(bulletin):
            self.app.assign(day, bulletin)
            pos = next((i for i, current in enumerate(self.rows) if current is draft), None)
            if pos is None or basis() != original_basis:
                return
            if mode == "fruit":
                _, official, issue = self._official_for(draft, mode, {day: bulletin})
                self.refresh()
                if not official and not issue:
                    if self.selected() == pos:
                        self.grid.begin_edit(pos, "market_price")
                    self.app.status.set(f"{bulletin.date} 公示无匹配水果，请填写大润发优鲜同品种、同规格的报价。")
                elif issue:
                    self.app.status.set(issue + " 可点击行右侧“核对”选择品种。")
                else:
                    self.app.status.set(f"已匹配 {bulletin.date} 公示：{official_label(official)}")
                return
            had_quote = draft.retail_quote is not None
            restore = had_quote or draft.skip_official
            candidate = replace(
                draft, retail_quote=None, confirmed=False, result=None, notice="", skip_official=False,
                official_name="" if had_quote else draft.official_name,
                official_url="" if had_quote else draft.official_url,
                official_key=() if had_quote else draft.official_key,
            )
            display, reason = self.preview_line(candidate, bulletins={day: bulletin})
            if display.result.market_price is not None and display.official_url:
                if restore:
                    # Only an explicit, successful request may undo a manual price or refusal.
                    draft.skip_official = False
                    draft.retail_quote = draft.result = None
                    draft.official_name = display.official_name
                    draft.official_key = display.official_key
                    draft.official_url = display.official_url
                    draft.confirmed = False
                    draft.notice = ""
                self.app.status.set(f"已匹配 {bulletin.date} 公示：{display.official_name}"
                                    + ("（已恢复公示价，原手工报价已清除）" if had_quote else ""))
            else:
                self.app.status.set(f"{bulletin.date} 公示已就绪。{reason} 可点击行右侧“核对”选择品种。")
            self.refresh()

        def work():
            try:
                return self.app.store.fetch(day), None
            except (ValueError, OSError, sqlite3.Error) as exc:
                return None, str(exc)

        def done(outcome):
            bulletin, error = outcome
            self.app.sync_price_cache(prior)
            if error is not None:
                self.app.status.set(error)
                messagebox.showerror("处理未完成", error, parent=self.app.root)
                return
            apply(bulletin)

        self.app.run(f"正在获取送货日 {day} 的官方市场价…", work, done)

    def export(self):
        if not self.rows or not self.grid.commit():
            return
        conflicts = self.batch_conflicts()
        if conflicts:
            if not messagebox.askyesno(
                    "同号冲突",
                    conflict_warning(conflicts)
                    + "\n\n保留双方且不自动相加。是否仍按当前各行原样导出？",
                    parent=self.app.root, default=messagebox.NO):
                self.app.status.set("导出已取消：存在未确认的同号冲突。")
                return
        target = filedialog.asksaveasfilename(title="保存食材价格核查统计表", parent=self.app.root,
            initialfile=f"食材价格核查-{date.today()}.xlsx", defaultextension=".xlsx",
            filetypes=[("Excel 工作簿","*.xlsx")], confirmoverwrite=True)
        if not target:
            return
        records = []
        bulletins = {}
        for draft in self.rows:
            display_row, reason = self.preview_line(draft, bulletins=bulletins)
            records.append(LedgerRow(replace(display_row.receipt), replace(display_row.item), display_row.result,
                                     display_row.note, display_row.official_url, display_row.confirmed, reason))
        allow_overwrite = Path(target).exists()
        def display(report):
            messagebox.showinfo("导出完成", f"已导出 {report.added} 行，其中 {report.pending} 行待核。\n{target}",
                                parent=self.app.root)
        self.app.run("正在生成 Excel 统计表…",
                     lambda: export_statistics(target, records, overwrite=allow_overwrite), display)


class Editor:
    def __init__(self, review, index):
        self.review, self.app, self.index = review, review.app, index
        self.row = review.rows[index]
        r, p = self.row.receipt, self.row.item
        self.win = tk.Toplevel(self.app.root)
        self.win.title(f"核对明细　{p.name or '待补品名'}")
        self.win.transient(self.app.root)
        self.win.grab_set()
        width = min(1050, self.win.winfo_screenwidth() - 24)
        height = min(670, self.win.winfo_screenheight() - 92)
        self.win.geometry(f"{width}x{height}")
        self.fields = {}
        self.options = {}
        self.source_key = None
        self.basis_notice = ""
        self.picture = None
        pane = ttk.Panedwindow(self.win, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=10, pady=10)
        left, form_panel = ttk.Frame(pane), ttk.Frame(pane)
        pane.add(left, weight=1)
        pane.add(form_panel, weight=1)
        viewport = tk.Canvas(form_panel, width=470, highlightthickness=0, yscrollincrement=12)
        scroll = ttk.Scrollbar(form_panel, orient="vertical", command=viewport.yview)
        viewport.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        viewport.pack(side="left", fill="both", expand=True)
        right = ttk.Frame(viewport)
        form_window = viewport.create_window(0, 0, anchor="nw", window=right)
        viewport.bind("<Configure>", lambda e: viewport.itemconfigure(form_window, width=e.width))
        right.bind("<Configure>", lambda _: viewport.configure(scrollregion=viewport.bbox("all")))

        def scroll_form(event):
            if str(event.widget).startswith(str(viewport)) and event.delta:
                steps = max(1, abs(event.delta) // 120)
                viewport.yview_scroll(-steps if event.delta > 0 else steps, "units")
                return "break"

        def show_focused_field(event):
            if not str(event.widget).startswith(str(right) + "."):
                return
            top = event.widget.winfo_rooty() - right.winfo_rooty()
            bottom = top + event.widget.winfo_height()
            visible_top = viewport.canvasy(0)
            visible_height = viewport.winfo_height()
            if top < visible_top:
                viewport.yview_moveto(top / right.winfo_height())
            elif bottom > visible_top + visible_height:
                viewport.yview_moveto((bottom - visible_height + 12) / right.winfo_height())

        self.win.bind("<MouseWheel>", scroll_form)
        self.win.bind("<FocusIn>", show_focused_field)
        self.canvas = tk.Canvas(left, highlightthickness=0, width=420, height=330)
        self.canvas.pack(fill="both", expand=True)
        if r.source:
            try:
                with Image.open(r.source) as im:
                    self.picture = ImageOps.exif_transpose(im).convert("RGB")
                self.canvas.bind("<Configure>", self.paint)
                self.canvas.bind("<Double-1>", lambda _: os.startfile(r.source))
            except OSError:
                pass
        actions = ttk.Frame(left)
        actions.pack(fill="x")
        if self.picture:
            ttk.Button(actions, text="旋转原图", command=self.rotate).pack(side="left")
            ttk.Button(actions, text="放大查看", command=lambda: os.startfile(r.source)).pack(side="left")
        ttk.Label(left, text="　".join(r.warnings), style="Warning.TLabel", wraplength=410).pack(anchor="w")
        right.columnconfigure(1, weight=1)
        fields = [("date","送货日期",r.date),("supplier","供应商",r.supplier),("group","分表",r.group),
                  ("number","单号",r.number),("name","商品名称",p.name),("spec","规格",p.spec),
                  ("unit","票面单位",p.unit),("quantity","票面数量",p.quantity),("price","票面结算单价",p.price),
                  ("amount","票面金额",p.amount),("reference","票载折前参考价",p.reference),
                  ("reference_unit","参考价单位",p.reference_unit),("rule","核价规则", self.row.rule or infer_rule(p.name,r.supplier)),
                  ("contract","约定价（重量按斤）",self.row.contract),("note","补充依据或备注",self.row.note)]
        for n,(key,label,value) in enumerate(fields):
            ttk.Label(right,text=label).grid(row=n,column=0,sticky="w",padx=3,pady=1)
            var = tk.StringVar(value="" if value is None else str(value))
            self.fields[key] = var
            options = {"group":("学生","教职工"),"rule":tuple(self.app.rules)}
            if key in options:
                widget = ttk.Combobox(right,textvariable=var,values=options[key],state="readonly")
                widget.bind("<MouseWheel>", scroll_form)
            else:
                widget = ttk.Entry(right,textvariable=var)
            widget.grid(row=n,column=1,sticky="ew",padx=3,pady=1)
        self.pad = pad = ttk.Frame(right)
        pad.grid(row=len(fields),column=0,columnspan=2,sticky="ew",pady=(5,0))
        ttk.Button(pad,text="匹配公示商品",command=self.load_options).pack(side="left")
        ttk.Button(pad,text="手工选择其他公示品种",command=self.choose_official).pack(side="left", padx=5)
        self.choice = ttk.Combobox(right,state="readonly")
        self.choice.bind("<MouseWheel>", scroll_form)
        self.choice.grid(row=len(fields)+1,column=0,columnspan=2,sticky="ew",pady=4)
        self.quote_panel = retail = ttk.Frame(right)
        retail.grid(row=len(fields)+2, column=0, columnspan=2, sticky="ew", pady=5)
        price_label = ttk.Label(retail)
        price_label.grid(row=0, column=0, sticky="w")
        quote = self.row.retail_quote
        self.fields["retail_price"] = tk.StringVar(value=str(quote.price) if quote else "")
        self.fields["retail_unit"] = tk.StringVar(value=quote.unit if quote else "元/斤")
        ttk.Entry(retail, width=12, textvariable=self.fields["retail_price"]).grid(row=0, column=1, padx=5)
        retail_unit = ttk.Combobox(retail, width=8, textvariable=self.fields["retail_unit"], state="readonly")
        retail_unit.bind("<MouseWheel>", scroll_form)
        retail_unit.grid(row=0, column=2, sticky="w")
        self.fields["market_source"] = tk.StringVar(value=quote.source if quote else "手工市场价")
        source_label = ttk.Label(retail, text="手填报价来源")
        source_label.grid(row=1, column=0, sticky="w")
        source_entry = ttk.Entry(retail, width=22, textvariable=self.fields["market_source"])
        source_entry.grid(row=1, column=1, columnspan=2, sticky="ew", padx=5)
        self.choice.bind("<<ComboboxSelected>>", self.clear_manual_quote)

        def update_units(*_):
            units = ["元/斤", "元/公斤", "元/克"]
            item_unit = self.value("unit").removeprefix("元/")
            if item_unit and "元/" + item_unit not in units:
                units.append("元/" + item_unit)
            if quote and quote.compatible_with(item_unit) and quote.unit not in units:
                units.append(quote.unit)
            retail_unit["values"] = units
            if self.value("retail_unit") not in units:
                self.fields["retail_unit"].set("元/" + item_unit if item_unit else "元/斤")

        def update_price_source(*_):
            mode = self.app.rules.get(self.value("rule"), {}).get("mode")
            if mode == "retail":
                pad.grid_remove()
                self.choice.grid_remove()
                retail.grid()
                price_label.configure(text="大润发优鲜市场价")
                source_label.grid_remove()
                source_entry.grid_remove()
            elif mode in ("ratio", "fruit"):
                pad.grid()
                self.choice.grid()
                retail.grid()
                if mode == "fruit":
                    price_label.configure(text="大润发优鲜市场价")
                    source_label.grid_remove()
                    source_entry.grid_remove()
                else:
                    price_label.configure(text="手工市场价（优先）")
                    source_label.grid()
                    source_entry.grid()
            else:
                pad.grid_remove()
                self.choice.grid_remove()
                retail.grid_remove()
            self.load_options()

        update_units()
        self.fields["unit"].trace_add("write", update_units)
        self.hint = tk.StringVar()
        ttk.Label(right,textvariable=self.hint,wraplength=480).grid(row=len(fields)+3,column=0,columnspan=2,sticky="w")

        def note(text):
            self.basis_notice = text
            if hasattr(self, "preview"):
                self.preview.set(text)
            current = self.hint.get()
            if text not in current:
                self.hint.set(text + (" " + current if current else ""))

        self.notify_price_cleared = note

        def field_changed(*_):
            had_quote = bool(self.value("retail_price"))
            had_official = bool(self.choice.get() and self.choice.get() in self.options)
            self.clear_manual_quote()
            self.options = {}
            self.choice.set("")
            if self.app.rules.get(self.value("rule"), {}).get("mode") in ("ratio", "fruit"):
                self.load_options()
            if had_quote or had_official:
                note("商品信息已变更，原市场价依据已清除，请重新核对。")

        for field in ("date", "supplier", "name", "spec", "unit"):
            self.fields[field].trace_add("write", field_changed)
        self.explicit_rule = self.row.explicit_rule
        suggesting = False

        def rule_selected(*_):
            had_quote = bool(self.value("retail_price"))
            had_official = bool(self.choice.get() and self.choice.get() in self.options)
            self.explicit_rule = not suggesting
            self.clear_manual_quote()
            update_price_source()
            if had_quote or had_official:
                note("核价规则已变更，原市场价依据已清除，请重新核对。")

        def update_suggested_rule(supplier_changed):
            nonlocal suggesting
            self.fields["contract"].set("")
            if self.explicit_rule and not (supplier_changed and supplier_specific_rule(self.value("rule"))):
                return
            self.explicit_rule = False
            suggested = infer_rule(self.value("name"), self.value("supplier"))
            if suggested != self.value("rule"):
                suggesting = True
                try:
                    self.fields["rule"].set(suggested)
                finally:
                    suggesting = False

        def manual_price_changed(*_):
            mode = self.app.rules.get(self.value("rule"), {}).get("mode")
            if mode == "ratio" and self.value("retail_price"):
                if self.choice.get() in self.options and self.choice.get() != "暂不采用公示品种":
                    self.choice.set("暂不采用公示品种")
                self.basis_notice = ""

        self.fields["rule"].trace_add("write", rule_selected)
        self.fields["supplier"].trace_add("write", lambda *_: update_suggested_rule(True))
        self.fields["name"].trace_add("write", lambda *_: update_suggested_rule(False))
        self.fields["retail_price"].trace_add("write", manual_price_changed)
        update_price_source()
        mode = self.app.rules.get(self.value("rule"), {}).get("mode")
        if self.bulletin and mode in ("ratio", "fruit") and (
                not quote or mode == "fruit") and (self.row.official_name or self.row.official_key):
            try:
                day = date.fromisoformat(self.value("date"))
            except ValueError:
                day = None
            official, issue = locate_official(
                self.row.official_key, self.row.official_name, day, self.official_rows()
            )
            if official is not None:
                self.set_official(official)
                if official_label(official) != self.row.official_name:
                    self.notify_price_cleared(
                        f"公示价格或内容已变更：{self.row.official_name} → {official_label(official)}，请复核并重新确认。"
                    )
            else:
                self.choice.set("请选择公示品种" if mode == "fruit" else "暂不采用公示品种")
                self.hint.set(issue)
                self.notify_price_cleared(issue)
        if mode == "ratio" and (quote or self.row.skip_official):
            self.choice.set("暂不采用公示品种")
            self.hint.set("正在使用手工市场价。选择公示品种将清除手工报价。" if quote
                          else "已选择暂不采用公示品种。可选择公示品种或填写手工报价。")
        if self.row.notice:
            self.notify_price_cleared(self.row.notice)
        bottom = ttk.Frame(self.win,padding=(10,4,10,10))
        bottom.pack(side="bottom", fill="x", before=pane)
        self.preview = tk.StringVar()
        def update_discount(*_):
            warning = discount_review(p, self.value("rule"), self.app.rules)
            self.preview.set(warning or (f"票面折扣率 {discount_text(p.discount)}（{p.discount_source}）"
                                         if p.discount is not None else ""))
        self.fields["rule"].trace_add("write", update_discount)
        update_discount()
        ttk.Label(bottom,textvariable=self.preview,wraplength=650).pack(side="left",fill="x",expand=True)
        ttk.Button(bottom,text="试算",command=lambda:self.calculate(False)).pack(side="left",padx=4)
        ttk.Button(bottom,text="确认这一行",command=lambda:self.calculate(True)).pack(side="left")
        self.win.bind("<Escape>",lambda _: self.win.destroy())

    def paint(self, _=None):
        if self.picture:
            im = self.picture.copy()
            w,h = self.canvas.winfo_width(),self.canvas.winfo_height()
            im.thumbnail((max(1,w),max(1,h)))
            self.photo = ImageTk.PhotoImage(im)
            self.canvas.delete("all")
            self.canvas.create_image(w//2,h//2,image=self.photo)

    def rotate(self):
        self.picture = self.picture.transpose(Image.Transpose.ROTATE_270)
        self.paint()

    def value(self,key):
        return self.fields[key].get().strip()

    def match_key(self):
        return tuple(self.value(k) for k in ("date", "name", "spec", "unit"))

    def _set_hint(self, text):
        if self.basis_notice and self.basis_notice not in text:
            text = self.basis_notice + " " + text
        self.hint.set(text)

    def current_bulletin(self, day):
        if day and day > date.min:
            return self.app.by_delivery.get(day) or self.app.store.cached_for_delivery(day)
        return None

    def official_rows(self):
        return self.bulletin.listed_rows if self.bulletin else ()

    def load_options(self):
        self.source_key = self.match_key()
        self.options = {}
        self.bulletin = None
        mode = self.app.rules.get(self.value("rule"), {}).get("mode")
        if mode == "fruit":
            self.quote_panel.grid_remove()
        if mode not in ("ratio", "fruit", "retail"):
            self.choice.set("")
            self.choice["values"] = ()
            self._set_hint("此规则按自身规则计算，不使用公示或市场价。如需选择公示品种，请先切换为比例规则或水果规则。")
            return
        if mode == "retail":
            self.choice.set("")
            self.choice["values"] = ()
            self._set_hint("按送货日大润发优鲜的同品种、同规格价格核对。留空可将本行保存为待核。")
            return
        try:
            day = date.fromisoformat(self.value("date"))
        except ValueError:
            day = None
        try:
            self.bulletin = self.current_bulletin(day)
        except (sqlite3.Error, OSError, ValueError) as exc:
            self.choice.set("")
            self.choice["values"] = ()
            self._set_hint(f"无法读取送货日 {day} 对应的公示：{exc}")
            return
        empty = "暂不采用公示品种"
        if self.bulletin:
            ref = self.value("reference")
            try:
                ref = decimal_field(ref, "票载参考价", optional=True)
            except ValueError:
                ref = None
            ref_unit = self.value("reference_unit") or self.value("unit")
            rows = self.official_rows()
            if mode == "fruit":
                items = fruit_candidates(self.value("name"), self.value("spec"), ref, rows,
                                         reference_unit=ref_unit)
                for b in items:
                    self.options[official_label(b)] = b
                if items:
                    self.clear_manual_quote()
                    empty = "请选择公示品种"
                    if len(items) > 1:
                        self._set_hint(
                            f"{self.bulletin.date} 公示有多个候选，请对照票面选定品种、规格。"
                        )
                    elif items[0].price is None:
                        self._set_hint(f"{self.bulletin.date} 公示已列出该品种，暂无均价。")
                    else:
                        self._set_hint(f"{self.bulletin.date} 公示。请核对商品规格后确认。")
                else:
                    self.quote_panel.grid()
                    self._set_hint(
                        f"{self.bulletin.date} 公示未匹配到同品种。可手选公示品种，或填写大润发优鲜同品种、同规格的价格。"
                    )
                self.choice["values"] = list(self.options) if self.options else [empty]
                pick = len(items) == 1
                self.choice.set(next(iter(self.options)) if pick else empty)
                return
            match = match_product(self.value("name"), self.value("spec"), ref, rows,
                                  unit=self.value("unit"), reference_unit=ref_unit)
            for b in match.candidates:
                self.options[official_label(b)] = b
            if match.selected is not None:
                pick = official_label(match.selected)
                self._set_hint(
                    f"{self.bulletin.date} 公示。{match.reason or '请核对商品规格后确认。'}"
                )
            else:
                pick = empty
                reason = match.reason or "未找到可自动采用的公示项，请人工选定或填写市场价。"
                if len(match.candidates) > 1 and "多个" not in reason:
                    reason = "有多个公示候选，请单独选定。" + (" " + reason if reason else "")
                if not match.candidates and "市场价" not in reason:
                    reason += " 可手工选择公示品种或填写市场价。"
                if match.candidates:
                    reason = "建议核对 " + official_label(match.candidates[0]) + "。 " + reason
                self._set_hint(f"{self.bulletin.date} 公示。{reason}")
            self.choice["values"] = ["暂不采用公示品种", *self.options]
            self.choice.set(pick)
            return
        if day and day > date.min:
            self._set_hint(f"送货日 {day} 尚无可用公示，应核查 {day - timedelta(days=1)} 或已核实的最近一期。请核对票面年份。")
        else:
            self._set_hint("请按票面填写完整送货日期（YYYY-MM-DD）。")
        self.choice["values"] = [empty, *self.options]
        self.choice.set(empty)

    def clear_manual_quote(self, *_):
        self.fields["retail_price"].set("")
        self.fields["market_source"].set("手工市场价")

    def set_official(self, official):
        mode = self.app.rules.get(self.value("rule"), {}).get("mode")
        if mode not in ("ratio", "fruit"):
            self.notify_price_cleared("此规则不使用公示品种，请先切换为比例规则或水果规则。")
            return
        had_quote = bool(self.value("retail_price"))
        label = official_label(official)
        self.clear_manual_quote()
        self.options[label] = official
        if mode == "fruit":
            self.choice["values"] = list(self.options)
            self.quote_panel.grid_remove()
            self.hint.set(f"{self.bulletin.date} 公示已列出该品种，暂无均价。" if official.price is None else
                          f"{self.bulletin.date} 公示。请核对商品规格后确认。")
        else:
            self.choice["values"] = ["暂不采用公示品种", *self.options]
            self.hint.set(f"{self.bulletin.date} 公示。请核对商品规格后确认。")
        self.choice.set(label)
        if had_quote:
            self.notify_price_cleared("已改用公示品种，原手工市场价已清除，请核对后确认。")

    def choose_official(self):
        mode = self.app.rules.get(self.value("rule"), {}).get("mode")
        if mode not in ("ratio", "fruit"):
            if mode != "retail":
                self._set_hint("此规则不使用公示品种，请先切换为比例规则或水果规则。")
            return
        if self.source_key != self.match_key() or not self.bulletin:
            self.load_options()
        if not self.bulletin:
            if self.app.rules.get(self.value("rule"), {}).get("mode") == "retail":
                return
            current = self.value("date")
            candidates = {d.receipt.date for d in self.review.rows if d.receipt.date}
            photo_day = photo_date_hint(self.row.receipt.source)
            if photo_day:
                candidates.add(photo_day)
            other_years = sorted(d for d in candidates if str(d)[4:] == current[4:] and str(d) != current)
            suggestion = str(other_years[0]) if len(other_years) == 1 else current
            prompt = self.hint.get()
            if suggestion != current:
                prompt += f"\n本批或照片文件名中有同月日的 {suggestion}。"
            entered = simpledialog.askstring("核对送货日期", prompt + "\n请对照原图填写送货日期，再选择该日的公示品种。",
                                             initialvalue=suggestion, parent=self.win)
            if entered is None:
                return
            try:
                corrected = date.fromisoformat(entered.strip())
                if corrected == date.min:
                    raise ValueError
            except ValueError:
                messagebox.showerror("送货日期无效", "请按 YYYY-MM-DD 填写票面日期。", parent=self.win)
                return
            self.fields["date"].set(corrected.isoformat())
            self.load_options()
            if not self.bulletin:
                messagebox.showinfo("该日公示待获取", self.hint.get() + "\n可在价格页预取或导入离线公示缓存。", parent=self.win)
                return
        dialog = tk.Toplevel(self.win)
        dialog.title(f"选择公示品种 · {self.bulletin.date}")
        dialog.transient(self.win)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=10)
        frame.pack(fill="both", expand=True)
        bar = ttk.Frame(frame)
        bar.pack(fill="x")
        ttk.Label(bar, text="搜索品名、规格或单位").pack(side="left")
        search = tk.StringVar(dialog)
        entry = ttk.Entry(bar, textvariable=search)
        entry.pack(side="left", fill="x", expand=True, padx=(7, 0))
        tree = self.review.table(frame, [("name","品种",120), ("spec","规格",190),
                                         ("unit","单位",90), ("price","公示均价",80)])
        rows = self.official_rows()
        def refresh(*_):
            terms = search.get().casefold().split()
            tree.delete(*tree.get_children())
            for index, row in enumerate(rows):
                if all(term in official_label(row).casefold() for term in terms):
                    tree.insert("", "end", iid=str(index),
                                values=(row.name, row.spec, row.unit, row.price if row.price is not None else "暂无均价"))
            first = tree.get_children()
            if first:
                tree.selection_set(first[0])
        def close():
            dialog.destroy()
            self.win.grab_set()
        def select(_=None):
            selection = tree.selection()
            if selection:
                self.set_official(rows[int(selection[0])])
                close()
        footer = ttk.Frame(frame)
        footer.pack(fill="x")
        ttk.Button(footer, text="采用所选品种", command=select).pack(side="right")
        ttk.Button(footer, text="取消", command=close).pack(side="right", padx=6)
        tree.bind("<Double-1>", select)
        dialog.bind("<Return>", select)
        dialog.bind("<Escape>", lambda _: close())
        dialog.protocol("WM_DELETE_WINDOW", close)
        search.trace_add("write", refresh)
        refresh()
        entry.focus_set()

    def calculate(self, commit):
        try:
            rule = self.value("rule")
            mode = self.app.rules.get(rule, {}).get("mode")
            if self.source_key != self.match_key():
                self.load_options()
                if self.options and (mode == "fruit" or (mode == "ratio" and not self.value("retail_price"))):
                    self.preview.set("字段已修改，已重新匹配。请核对公示候选项。")
                    return
            day = date.fromisoformat(self.value("date"))
            supplier, group, name, unit = [self.value(k) for k in ("supplier","group","name","unit")]
            if mode == "fruit" or (mode == "ratio" and not self.value("retail_price")):
                if self.app.busy:
                    self.preview.set("当前任务进行中，请在完成后核对公示价。")
                    return
                if self.current_bulletin(day) != self.bulletin:
                    self.load_options()
                    self.preview.set("此送货日的公示已更新，请重新核对品种和价格后确认。")
                    return
            p = replace(self.row.item,name=name,unit=unit,spec=self.value("spec"),
                        reference_unit=self.value("reference_unit"))
            for k,label in [("price","票面结算单价"),("quantity","票面数量"),("amount","票面金额"),("reference","票载参考价")]:
                setattr(p,k,decimal_field(self.value(k),label,optional=k in ("price","amount","reference")))
            choice_label = self.choice.get()
            official = self.options.get(choice_label) if mode in ("ratio", "fruit") else None
            if mode not in ("ratio", "fruit") and choice_label in self.options and choice_label != "暂不采用公示品种":
                raise ValueError("此规则不使用公示品种，请先切换为比例规则或水果规则。")
            contract = decimal_field(self.value("contract"),"约定价",optional=True)
            note = self.value("note")
            quote = None
            if mode != "fruit" or not self.options:
                quote = make_market_quote(mode, self.value("retail_price"), self.value("retail_unit"), self.value("market_source"))
            if quote and mode != "fruit":
                official = None
            if official is not None:
                _, issue = locate_official(official_identity(day, official), choice_label, day, self.official_rows())
                if issue:
                    raise ValueError(issue)
            if mode == "fruit" and self.options and official is None:
                raise ValueError("请核对公示品种和规格后再确认。")
            if unclear := unclassified_evidence(p, mode, self.explicit_rule):
                self.preview.set(unclear)
                if not commit or not messagebox.askyesno(
                        "核对核价规则", unclear + "确认该商品按票面金额 100% 结算？",
                        parent=self.win, default=messagebox.NO):
                    return
                self.explicit_rule = True
            basis = None if mode == "fruit" and not self.bulletin else quote
            ev = checked_evaluation(day, supplier, group, p, rule, self.app.rules, official, contract, note, basis)
            source = f"{basis.source} {ev.market_price} 元/{ev.unit}　" if basis else ""
            if mode == "ratio" and official is not None:
                if ev.market_price is not None:
                    source = f"{self.bulletin.date} 公示 {official_label(official)}　"
                elif official.price is None:
                    source = f"{self.bulletin.date} 公示已列出“{official.name}”，暂无均价。"
                else:
                    source = f"公示单位 {official.unit} 与票面单位 {unit} 无法换算。"
            elif mode == "ratio" and not basis and official is None:
                source = self.hint.get() + " "
            if mode == "fruit":
                if official and ev.market_price is not None:
                    source = f"{self.bulletin.date} 公示 {ev.market_price} 元/{ev.unit}　"
                elif official and official.price is None:
                    source = f"{self.bulletin.date} 公示已列出该品种，暂无均价。"
                elif official:
                    source = f"公示单位 {official.unit} 与票面单位 {unit} 无法换算。"
                elif not self.bulletin or self.options:
                    source = self.hint.get() + " "
            if self.basis_notice and self.basis_notice not in source:
                source = self.basis_notice + "　" + source
            warning = discount_review(p, rule, self.app.rules)
            if warning:
                source = warning + "　" + source
            self.preview.set(f"{ev.status}　{source}送货 {ev.price}　上限 {ev.limit if ev.limit is not None else '待核'}　"
                             f"合计 {ev.total}　"
                             f"超出 {ev.excess if ev.excess is not None else '待核'}")
            if not commit:
                return
            if warning and not messagebox.askyesno(
                    "核对票面比例", warning + "。\n确认已对照原图，并继续按系统设定核价？",
                    parent=self.win, default=messagebox.NO):
                return
            if amount_mismatch(p):
                if not messagebox.askyesno("金额不一致","数量 × 单价与票面金额不同。确认已对照原图，仍采用当前数值？",parent=self.win):
                    return
            r = self.row.receipt
            self.review.update_header(r, day, supplier, group, self.value("number"))
            label = official_label(official) if official and mode in ("ratio", "fruit") else ""
            url = self.bulletin.url if label and self.bulletin and ev.market_price is not None else ""
            key = official_identity(day, official) if official and mode in ("ratio", "fruit") else ()
            self.review.rows[self.index] = Draft(
                r, p, rule, ev, note, self.value("contract"), label, True, url, quote,
                self.explicit_rule, key, "",
                skip_official=bool(mode == "ratio" and not quote and not official
                                   and (self.options or self.row.skip_official)),
            )
            self.review.refresh(self.index)
            self.win.destroy()
        except (ValueError,TypeError,InvalidOperation,sqlite3.Error,OSError) as exc:
            messagebox.showerror("无法核价",str(exc),parent=self.win)

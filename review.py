"""Human review of receipt fields, official matches and workbook differences."""
from __future__ import annotations

import os
import threading
import tkinter as tk
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText

from PIL import Image, ImageOps, ImageTk

from deepseek_compare import review_suggestion
from deepseek_receipt import DeepSeekError, recognize_deepseek
from ledger import LedgerRow, evaluate, export_workbook, infer_rule, recommend
from receipt import Receipt, ReceiptItem, recognize

PHOTO_TYPES = [("票据照片", "*.jpg *.jpeg *.png *.bmp *.webp"), ("全部文件", "*.*")]

@dataclass
class Draft:
    receipt: Receipt
    item: ReceiptItem
    rule: str = ""
    result: object = None
    note: str = ""
    contract: str = ""
    official_name: str = ""
    confirmed: bool = False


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


class Review:
    def __init__(self, app, parent, table):
        self.app, self.parent = app, parent
        self.rows = []
        bar = ttk.Frame(parent)
        bar.pack(fill="x")
        for label, action in [("本机识别照片", self.add_images), ("DeepSeek 识别照片", self.deepseek_files), ("手工补行", self.add_row),
                              ("获取本批公示", self.fetch_batch), ("核对所选行", self.edit),
                              ("导出统计表副本", self.export)]:
            ttk.Button(bar, text=label, command=action).pack(side="left", padx=(0, 5))
        self.tree = table(parent, [("date","送货日期",94),("supplier","供应商",116),
            ("group","分表",62),("name","品名",130),("qty","数量",54),("unit","单位",48),
            ("price","送货价",68),("result","达标",54),("state","复核状态",100)])
        self.tree.configure(selectmode="extended")
        self.tree.bind("<Double-1>", lambda _: self.edit())
        tools = ttk.Frame(parent)
        tools.pack(fill="x")
        for label, action in [("查看整张原图", self.open_image), ("DeepSeek 复核所选照片", self.deepseek_selected),
                              ("百度重识别当前照片", self.cloud),
                              ("移除所选行", self.remove)]:
            ttk.Button(tools, text=label, command=action).pack(side="left", padx=(0, 5))
        self.summary = tk.StringVar(value="请选择一批照片。识别后的行可双击核对。")
        ttk.Label(parent, textvariable=self.summary).pack(anchor="w", pady=8)

    def selected(self):
        sel = self.tree.selection()
        focus = self.tree.focus()
        if focus in sel:
            return int(focus)
        return int(sel[0]) if sel else None

    def refresh(self, index=None):
        self.tree.delete(*self.tree.get_children())
        for i, row in enumerate(self.rows):
            r, p = row.receipt, row.item
            self.tree.insert("", "end", iid=str(i), values=(r.date or "", r.supplier, r.group, p.name,
                "" if p.quantity is None else str(p.quantity), p.unit, "" if p.price is None else str(p.price),
                row.result.status if row.result else "", "已核对" if row.confirmed else "需核对"))
        if index is not None and index < len(self.rows):
            self.tree.selection_set(str(index))
            self.tree.see(str(index))
        checked = [row.result for row in self.rows if row.confirmed and row.result]
        excess = sum((r.excess for r in checked if r.excess is not None), Decimal(0))
        pending = sum(r.excess is None for r in checked)
        self.summary.set(f"共 {len(self.rows)} 行，票面已核对 {len(checked)} 行。"
                         f"已核价部分超额合计 {excess:,.2f} 元，另有 {pending} 行已核对票面、待核价。")

    def append(self, receipt):
        for item in receipt.items or [ReceiptItem(line_no=1)]:
            self.rows.append(Draft(receipt, item))

    def add_images(self):
        files = filedialog.askopenfilenames(title="选择送货单、销售单或出库单照片",
                 filetypes=PHOTO_TYPES)
        existing = {r.receipt.source for r in self.rows}
        files = [str(Path(f).resolve()) for f in files if str(Path(f).resolve()) not in existing]
        if not files:
            return
        def work():
            receipts = []
            for i, f in enumerate(files, 1):
                self.app.queue.put(("status", None, f"本机识别 {i}/{len(files)}　{Path(f).name}"))
                try:
                    receipts.append(recognize(f))
                except Exception as exc:
                    receipts.append(Receipt(source=f, warnings=[f"识别失败，请对照照片补录。{exc}"]))
            return receipts
        def done(receipts):
            for r in receipts:
                self.append(r)
            self.refresh()
        self.app.run("正在启动本机识别…", work, done)

    def add_row(self):
        i = self.selected()
        receipt = self.rows[i].receipt if i is not None else Receipt()
        number = max((d.item.line_no for d in self.rows if d.receipt is receipt), default=0) + 1
        self.rows.append(Draft(receipt, ReceiptItem(line_no=number)))
        self.refresh(len(self.rows) - 1)
        self.edit()

    def remove(self):
        i = self.selected()
        if i is not None and messagebox.askyesno("移除明细", "从当前批次移除这一行？原图和 Excel 文件会保留。"):
            self.rows.pop(i)
            self.refresh()

    def open_image(self):
        i = self.selected()
        if i is not None and self.rows[i].receipt.source:
            os.startfile(self.rows[i].receipt.source)

    def deepseek_files(self):
        files = filedialog.askopenfilenames(title="选择要用 DeepSeek 识别的照片，可多选", filetypes=PHOTO_TYPES)
        if files:
            self.deepseek_batch(files)

    def deepseek_selected(self):
        sources = [self.rows[int(i)].receipt.source for i in self.tree.selection()]
        if not any(sources):
            messagebox.showinfo("DeepSeek 复核", "请选择带原图的明细。按 Ctrl 或 Shift 可选多张票据。", parent=self.app.root)
            return
        self.deepseek_batch(s for s in sources if s)

    def deepseek_batch(self, sources):
        if self.app.busy:
            messagebox.showinfo("任务进行中", self.app.status.get(), parent=self.app.root)
            return
        files = list(dict.fromkeys(Path(src).resolve() for src in sources))
        if not files:
            return
        count = len(files)
        if not messagebox.askyesno("发送照片给 DeepSeek",
                f"将选中的 {count} 张整张票据照片发送给 DeepSeek 识别？费用按您的 API 账户计。"
                "\n同一照片只发送一次，已有明细的差异由您选择是否采用。", parent=self.app.root):
            return
        if not self.app.deepseek_key and not self.app.configure_deepseek():
            return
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
            for source, receipt in results:
                positions = [i for i, d in enumerate(self.rows) if d.receipt.source and Path(d.receipt.source) == source]
                if not positions:
                    self.append(receipt)
                    new_count += 1
                    continue
                drafts = [self.rows[i] for i in positions]
                changed = review_suggestion(self.app.root, drafts, receipt)
                if changed is not None:
                    for i, replacement in zip(positions, changed):
                        self.rows[i] = replacement
                    last = positions[-1] + 1
                    self.rows[last:last] = changed[len(positions):]
                    revised += 1
            self.refresh()
            unprocessed = count - len(results) - len(errors)
            summary = (f"DeepSeek 已识别 {len(results)}/{count} 张，新增 {new_count} 张草稿，"
                       f"已采纳差异 {revised} 张。失败 {len(errors)} 张，未处理 {unprocessed} 张。")
            self.app.status.set(summary)
            if errors:
                self.show_deepseek_errors(summary, errors)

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

    def cloud(self):
        i = self.selected()
        if i is None or not self.rows[i].receipt.source:
            return
        r = self.rows[i].receipt
        if not messagebox.askyesno("使用百度智能云", f"将 {Path(r.source).name} 发往百度 OCR 重新识别？"
                "\n服务商可能按次收费；成功后本张照片的草稿将由新结果替换。"):
            return
        key = os.getenv("BAIDU_OCR_API_KEY") or simpledialog.askstring("百度 OCR", "API Key（仅本次使用）", show="*")
        if not key:
            return
        secret = os.getenv("BAIDU_OCR_SECRET_KEY") or simpledialog.askstring("百度 OCR", "Secret Key（仅本次使用）", show="*")
        if not secret:
            return
        def done(new):
            if not new.items:
                messagebox.showwarning("云端未返回商品明细", "已保留本机草稿，请对照照片核对。")
                return
            self.rows = [d for d in self.rows if d.receipt.source != r.source]
            self.append(new)
            self.refresh()
        self.app.run("云端识别所选照片…", lambda: recognize(r.source, backend="cloud", api_key=key, secret_key=secret), done)

    def price_changed(self, day):
        for row in self.rows:
            if row.receipt.date == day and self.app.rules.get(row.rule, {}).get("mode") == "ratio":
                row.confirmed = False
                row.result = None
        self.refresh()

    def rule_changed(self, rule):
        for row in self.rows:
            if row.rule == rule:
                row.confirmed = False
                row.result = None
        self.refresh()

    def fetch_batch(self):
        days = sorted({row.receipt.date for row in self.rows if row.receipt.date})
        if not days:
            self.app.tabs.select(self.app.price_tab)
            return
        def work():
            result, errors = {}, []
            for day in days:
                try:
                    result[day] = self.app.store.fetch(day)
                except ValueError as exc:
                    errors.append(f"{day}　{exc}")
            return result, errors
        def done(pair):
            result, errors = pair
            for day, bulletin in result.items():
                self.app.assign(day, bulletin)
            if errors:
                messagebox.showwarning("部分公示待获取", "\n".join(errors) + "\n可在“发改委价格表”导入官网网页。")
            self.app.status.set(f"已匹配 {len(result)} 个送货日，{len(errors)} 个日期待核。")
        self.app.run("正在按送货日期查询本机缓存和官方栏目…", work, done)

    def edit(self):
        i = self.selected()
        if i is not None:
            Editor(self, i)

    def export(self):
        if not self.rows:
            return
        if any(not d.confirmed for d in self.rows):
            messagebox.showwarning("还有票面明细未核对", "请先双击核对识别字段。缺公示价的行可按“待核”保存。")
            return
        source = filedialog.askopenfilename(title="选择已有的学生、教职工统计表", filetypes=[("Excel 工作簿","*.xlsx")])
        if not source:
            return
        target = filedialog.asksaveasfilename(title="另存核价结果", initialdir=str(Path(source).parent),
            initialfile=f"{Path(source).stem}-核查-{date.today()}.xlsx", defaultextension=".xlsx",
            filetypes=[("Excel 工作簿","*.xlsx")], confirmoverwrite=True)
        if not target:
            return
        if Path(source).resolve() == Path(target).resolve():
            messagebox.showerror("请选择副本文件名", "目标文件与原统计表相同。")
            return
        records = [LedgerRow(d.receipt, d.item, d.result, d.note) for d in self.rows]
        allow_overwrite = Path(target).exists()
        def display(report):
            messagebox.showinfo("导出完成", f"新增 {report.added} 行，重复 {report.skipped} 行，更正 {report.replaced} 行，"
                                f"保留原记录的差异 {len(report.conflicts)} 项。\n{target}")
        def write(chosen):
            self.app.run("正在生成 Excel 副本…", lambda: export_workbook(source, target, records,
                         replace_conflicts=chosen, overwrite=allow_overwrite), display)
        def preview(report):
            if not report.conflicts:
                write(set())
                return
            dialog = tk.Toplevel(self.app.root)
            dialog.title("核对与原表有差异的记录")
            dialog.transient(self.app.root)
            dialog.grab_set()
            ttk.Label(dialog, text="选择要在副本中更正的记录。未选项目保留原值。", padding=8).pack(anchor="w")
            frame = ttk.Frame(dialog, padding=8)
            frame.pack(fill="both", expand=True)
            choices = tk.Listbox(frame, selectmode="multiple", width=92, height=min(15, len(report.conflicts)),
                                 exportselection=False)
            scroll = ttk.Scrollbar(frame, command=choices.yview)
            horizontal = ttk.Scrollbar(frame, orient="horizontal", command=choices.xview)
            choices.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
            frame.columnconfigure(0, weight=1)
            frame.rowconfigure(0, weight=1)
            choices.grid(row=0, column=0, sticky="nsew")
            scroll.grid(row=0, column=1, sticky="ns")
            horizontal.grid(row=1, column=0, sticky="ew")
            for msg in report.conflicts:
                choices.insert("end", msg)
            def accept():
                chosen = {choices.get(i) for i in choices.curselection()}
                dialog.destroy()
                write(chosen)
            ttk.Button(dialog, text="按所选项目导出", command=accept).pack(side="right", padx=8, pady=8)
            ttk.Button(dialog, text="取消", command=dialog.destroy).pack(side="right", pady=8)
        self.app.run("正在核对 Excel 旧记录…", lambda: export_workbook(source, target, records, dry_run=True), preview)


class Editor:
    def __init__(self, review, index):
        self.review, self.app, self.index = review, review.app, index
        self.row = review.rows[index]
        r, p = self.row.receipt, self.row.item
        self.win = tk.Toplevel(self.app.root)
        self.win.title(f"核对明细　{p.name or '待补品名'}")
        self.win.transient(self.app.root)
        self.win.grab_set()
        self.win.geometry("1050x670")
        self.fields = {}
        self.options = {}
        self.source_key = None
        self.picture = None
        pane = ttk.Panedwindow(self.win, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=10, pady=10)
        left, right = ttk.Frame(pane), ttk.Frame(pane)
        pane.add(left, weight=1)
        pane.add(right, weight=1)
        self.canvas = tk.Canvas(left, background="#e9edec", highlightthickness=0, width=420, height=330)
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
        ttk.Label(left, text="　".join(r.warnings), foreground="#8c490f", wraplength=410).pack(anchor="w")
        right.columnconfigure(1, weight=1)
        fields = [("date","送货日期",r.date),("supplier","供应商",r.supplier),("group","分表",r.group),
                  ("number","单号",r.number),("name","商品名称",p.name),("spec","规格",p.spec),
                  ("unit","票面单位",p.unit),("quantity","票面数量",p.quantity),("price","票面结算单价",p.price),
                  ("amount","票面金额",p.amount),("reference","票载折前参考价",p.reference),
                  ("reference_unit","参考价单位",p.reference_unit),("rule","核价规则", self.row.rule or infer_rule(p.name,r.supplier)),
                  ("contract","约定价（重量按斤）",self.row.contract),("note","补充依据或备注",self.row.note.split("｜公示")[0])]
        for n,(key,label,value) in enumerate(fields):
            ttk.Label(right,text=label).grid(row=n,column=0,sticky="w",padx=3,pady=1)
            var = tk.StringVar(value="" if value is None else str(value))
            self.fields[key] = var
            options = {"group":("学生","教职工"),"rule":tuple(self.app.rules)}
            if key in options:
                widget = ttk.Combobox(right,textvariable=var,values=options[key],state="readonly")
            else:
                widget = ttk.Entry(right,textvariable=var)
            widget.grid(row=n,column=1,sticky="ew",padx=3,pady=1)
        pad = ttk.Frame(right)
        pad.grid(row=len(fields),column=0,columnspan=2,sticky="ew",pady=(5,0))
        ttk.Button(pad,text="匹配公示商品",command=self.load_options).pack(side="left")
        self.all_rows = tk.BooleanVar()
        ttk.Checkbutton(pad,text="手工选择其他公示品种",variable=self.all_rows,command=self.load_options).pack(side="left")
        self.choice = ttk.Combobox(right,state="readonly")
        self.choice.grid(row=len(fields)+1,column=0,columnspan=2,sticky="ew",pady=4)
        self.hint = tk.StringVar()
        ttk.Label(right,textvariable=self.hint,wraplength=480).grid(row=len(fields)+2,column=0,columnspan=2,sticky="w")
        self.load_options()
        if self.row.official_name in self.options:
            self.choice.set(self.row.official_name)
        bottom = ttk.Frame(self.win,padding=(10,4,10,10))
        bottom.pack(fill="x")
        self.preview = tk.StringVar()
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
        return tuple(self.value(k) for k in ("date","name","spec","unit","reference","reference_unit"))

    def load_options(self):
        self.source_key = self.match_key()
        self.options = {}
        self.bulletin = None
        try:
            day = date.fromisoformat(self.value("date"))
            self.bulletin = self.app.by_delivery.get(day)
            if self.bulletin is None:
                self.bulletin = self.app.store.cached_for_delivery(day)
                if self.bulletin:
                    self.app.by_delivery[day] = self.bulletin
        except ValueError:
            pass
        if self.bulletin:
            ref = self.value("reference")
            try:
                ref = decimal_field(ref,"票载参考价",optional=True)
            except ValueError:
                ref = None
            items = recommend(self.value("name"), self.value("spec"), ref, self.bulletin.rows,
                              reference_unit=self.value("reference_unit") or self.value("unit"))
            if self.all_rows.get():
                items = list(self.bulletin.rows)
            for b in items:
                self.options[f"{b.name}　{b.spec}　{b.price} {b.unit}"] = b
            self.hint.set(f"{self.bulletin.date} 公示。请核对商品规格后确认。")
        else:
            self.hint.set("此送货日尚无可用公示。可先按待核登记，或在主界面获取公示。")
        empty = "暂不采用公示品种"
        self.choice["values"] = [empty,*self.options]
        pick = (self.options and not self.all_rows.get()
                and (len(self.options)==1 or bool(self.value("reference"))))
        self.choice.set(next(iter(self.options)) if pick else empty)

    def calculate(self, commit):
        try:
            if self.source_key != self.match_key():
                self.load_options()
                if self.options:
                    self.preview.set("字段已修改，已重新匹配。请核对公示候选项。")
                    return
            day = date.fromisoformat(self.value("date"))
            supplier, group, name, unit, rule = [self.value(k) for k in ("supplier","group","name","unit","rule")]
            if not supplier or group not in ("学生","教职工") or not name or not unit or rule not in self.app.rules:
                raise ValueError("请补全供应商、分表、商品名称、单位和核价规则。")
            p = replace(self.row.item,name=name,unit=unit,spec=self.value("spec"),
                        reference_unit=self.value("reference_unit"))
            for k,label in [("price","票面结算单价"),("quantity","票面数量"),("amount","票面金额"),("reference","票载参考价")]:
                setattr(p,k,decimal_field(self.value(k),label,optional=k in ("amount","reference")))
            if p.quantity <= 0:
                raise ValueError("票面数量须大于 0。")
            official = self.options.get(self.choice.get())
            contract = decimal_field(self.value("contract"),"约定价",optional=True)
            note = self.value("note")
            mode = self.app.rules[rule]["mode"]
            if mode == "contract" and contract is not None and not note:
                raise ValueError("使用约定价时请在备注中写明依据。")
            ev = evaluate(p,supplier,rule,self.app.rules,market_price=official if mode=="ratio" else None,
                          contract_price=contract)
            self.preview.set(f"{ev.status}　送货 {ev.price}　上限 {ev.limit if ev.limit is not None else '待核'}　"
                             f"超出 {ev.excess if ev.excess is not None else '待核'}")
            if not commit:
                return
            from decimal import ROUND_HALF_UP
            if p.amount is not None and (p.quantity*p.price).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP) != p.amount:
                if not messagebox.askyesno("金额不一致","数量 × 单价与票面金额不同。确认已对照原图，仍采用当前数值？",parent=self.win):
                    return
            r = self.row.receipt
            header = (day,supplier,group,self.value("number"))
            if header != (r.date,r.supplier,r.group,r.number):
                r.identity_history = r.prior_headers_for(supplier, self.value("number"))
                r.date,r.supplier,r.group,r.number = header
                for other in self.review.rows:
                    if other.receipt is r:
                        other.confirmed=False
                        other.result=None
            label = self.choice.get() if official and mode=="ratio" else ""
            if label:
                note += f"｜公示 {self.bulletin.date} {official.name} {official.spec} {official.price}{official.unit} {self.bulletin.url}"
            self.review.rows[self.index] = Draft(r,p,rule,ev,note,self.value("contract"),label,True)
            self.review.refresh(self.index)
            self.win.destroy()
        except (ValueError,TypeError,InvalidOperation) as exc:
            messagebox.showerror("无法核价",str(exc),parent=self.win)

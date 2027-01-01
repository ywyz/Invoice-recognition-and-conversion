"""Editable receipt table with a fixed column of per-row review buttons."""

import tkinter as tk
from tkinter import font, ttk


COLUMNS = (
    ("name", "品名", 112), ("quantity", "数量", 60), ("unit", "单位", 48),
    ("price", "送货单价", 74), ("amount", "票面金额", 78), ("market_price", "市场价", 108),
    ("limit", "核价上限", 100), ("total", "核算金额", 78), ("excess", "超出金额", 78), ("status", "达标", 50),
    ("state", "核对状态", 218), ("source", "市场价来源", 200), ("rule", "核价规则", 120),
    ("date", "送货日期", 105), ("supplier", "供应商", 140), ("group", "分表", 65),
    ("spec", "规格", 110), ("number", "单号", 116), ("reference", "票载参考价", 92),
    ("reference_unit", "参考价单位", 94), ("contract", "约定单价", 86), ("note", "备注", 155),
)
READ_ONLY = {"limit", "total", "excess", "status", "state", "source"}


def decimal_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def row_values(draft, displayed, reason, bulletin):
    receipt, item, result = draft.receipt, draft.item, displayed.result
    quote = displayed.retail_quote
    market, source, cap = "", "", ""
    if result.market_price is not None:
        if quote:
            market = f"{decimal_text(quote.price)} {quote.unit}"
            source = f"{quote.source}（手工）"
        else:
            market = f"{decimal_text(result.market_price)} 元/{result.unit}"
            if displayed.official_url:
                published = getattr(bulletin, "date", None)
                origin = f"{published} 公示" if published else "发改委公示"
                source = f"{origin} · {displayed.official_name}"
            elif displayed.official_name:
                source = f"发改委公示 · {displayed.official_name}"
    if not market:
        if quote:
            source = f"{quote.source}（手工报价，未采用）"
        elif draft.retail_quote and draft.retail_quote.applies_to("fruit") and reason:
            source = f"备用报价 {decimal_text(draft.retail_quote.price)} {draft.retail_quote.unit}（尚未采用）"
        elif displayed.official_name:
            source = f"发改委公示 · {displayed.official_name}（未采用）"
    if result.limit is not None:
        cap = f"{decimal_text(result.limit)} 元/{result.unit}"
    state = "已核对" if displayed.confirmed else "自动试算"
    if reason:
        state = ("已核对票面 · " if displayed.confirmed else "待核 · ") + reason
        if not displayed.confirmed and reason.startswith("票面 ") and "请复核" in reason:
            state = reason.split("请复核", 1)[0] + "请复核"
    return (
        item.name, decimal_text(item.quantity), item.unit, decimal_text(item.price),
        decimal_text(item.amount), market, cap, decimal_text(result.total), decimal_text(result.excess), result.status, state,
        source, displayed.rule, receipt.date or "", receipt.supplier, receipt.group,
        item.spec, receipt.number, decimal_text(item.reference), item.reference_unit,
        draft.contract, draft.note,
    )


def action_bar(parent, actions, invoke):
    bar = ttk.Frame(parent)
    bar.pack(fill="x")
    buttons = [ttk.Button(bar, text=label, command=lambda fn=action: invoke(fn)) for label, action in actions]
    def arrange(event):
        width = event.width
        x = y = 0
        height = max(b.winfo_reqheight() for b in buttons)
        for button in buttons:
            w = button.winfo_reqwidth()
            if x and x+w > width:
                x, y = 0, y+height+3
            button.place(x=x, y=y, width=min(width, w), height=height)
            x += w+5
        if bar.winfo_reqheight() != y+height:
            bar.configure(height=y+height)
    bar.bind("<Configure>", arrange)


class AuditGrid:
    def __init__(self, review, parent):
        self.review = review
        panel = ttk.Frame(parent)
        panel.pack(fill="both", expand=True, pady=5)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(0, weight=1)
        style = ttk.Style(panel)
        height = max(25, font.nametofont("TkDefaultFont").metrics("linespace") + 7)
        style.configure("Audit.Treeview", rowheight=height)
        style.configure("RowAudit.TButton", padding=(3, 0))
        self.tree = tree = ttk.Treeview(panel, columns=[c[0] for c in COLUMNS], show="headings",
                                        selectmode="extended", style="Audit.Treeview")
        self.labels = {key: label for key, label, _ in COLUMNS}
        for key, label, width in COLUMNS:
            tree.heading(key, text=label)
            tree.column(key, width=width, minwidth=40, stretch=False, anchor="w")
        self.buttons = []
        self.gutter = ttk.Frame(panel, width=max(59, font.nametofont("TkDefaultFont").measure("核对") + 20))
        self.gutter.grid(row=0, column=1, sticky="ns")
        self.heading = ttk.Label(self.gutter, text="操作", anchor="center")
        self.heading.place(x=0, y=0, relwidth=1)
        tree.grid(row=0, column=0, sticky="nsew")
        ybar = ttk.Scrollbar(panel, command=tree.yview)
        ybar.grid(row=0, column=2, sticky="ns")
        xbar = ttk.Scrollbar(panel, orient="horizontal", command=tree.xview)
        xbar.grid(row=1, column=0, sticky="ew")
        self.layout_job = None
        self.edit_field = None
        self.entry = None
        self.tray = ttk.Frame(panel)
        tree.configure(yscrollcommand=lambda a,b: self.scrolled(ybar,a,b),
                       xscrollcommand=lambda a,b: self.scrolled(xbar,a,b))
        tree.bind("<Configure>", self.schedule_layout)
        tree.bind("<Map>", self.schedule_layout)
        tree.bind("<Button-1>", self.click)
        tree.bind("<Double-1>", self.double_click)
        tree.bind("<F2>", self.keyboard_edit)
        tree.bind("<Return>", lambda _: self.open_focused())
        self.last_field = "name"
        self.displayed = []
        self.records = []

    def scrolled(self, bar, start, end):
        bar.set(start, end)
        self.schedule_layout()

    def schedule_layout(self, _=None):
        if self.layout_job is None:
            self.layout_job = self.review.app.root.after_idle(self.layout)

    def layout(self):
        self.layout_job = None
        tree = self.tree
        count = 0
        if self.records and tree.winfo_ismapped():
            # Find the first visible item, then position each button from Tk's actual row rectangle.
            top = next((item for y in range(0, tree.winfo_height(), 3) if (item := tree.identify_row(y))), "")
            for i in range(int(top) if top else len(self.records), len(self.records)):
                box = tree.bbox(str(i))
                if not box:
                    break
                _, y, _, height = box
                if count == 0:
                    self.heading.place_configure(height=y)
                if count == len(self.buttons):
                    button = ttk.Button(self.gutter, text="核对", style="RowAudit.TButton", takefocus=False)
                    button.configure(command=lambda b=button: self.open_button(b))
                    self.buttons.append(button)
                button = self.buttons[count]
                button.place(x=0, y=y, relwidth=1, height=height)
                count += 1
        for button in self.buttons[count:]:
            button.place_forget()
        if self.entry is not None:
            self.position_entry()

    def open_button(self, button):
        y = button.winfo_y() + button.winfo_height() // 2
        iid = self.tree.identify_row(y)
        if iid and self.commit():
            self.review.edit_index(int(iid))

    def open_focused(self):
        index = self.review.selected()
        if index is not None and self.commit():
            self.review.edit_index(index)
        return "break"

    def cell(self, event):
        if self.tree.identify_region(event.x, event.y) != "cell":
            return None, None
        item = self.tree.identify_row(event.y)
        col = self.tree.identify_column(event.x)
        return (int(item), COLUMNS[int(col[1:]) - 1][0]) if item and col else (None, None)

    def click(self, event):
        index, field = self.cell(event)
        if self.edit_field and (index,field) != (self.edit_index,self.edit_field) and not self.commit():
            return "break"
        if field and field not in READ_ONLY:
            self.last_field = field

    def double_click(self, event):
        index, field = self.cell(event)
        if index is not None:
            if field in READ_ONLY:
                self.review.edit_index(index)
            else:
                self.begin_edit(index, field)
        return "break"

    def keyboard_edit(self, _=None):
        index = self.review.selected()
        if index is not None:
            self.begin_edit(index, self.last_field)
        return "break"

    def render(self, previews, index):
        tree = self.tree
        selected = {id(self.records[int(i)]) for i in tree.selection() if int(i) < len(self.records)}
        old_focus = tree.focus()
        focused = self.records[int(old_focus)] if old_focus and int(old_focus) < len(self.records) else None
        top = tree.yview()[0]
        self.records = list(self.review.rows)
        self.displayed = []
        tree.delete(*tree.get_children())
        for i, (row, displayed, reason, bulletin) in enumerate(previews):
            self.displayed.append(displayed)
            tree.insert("", "end", iid=str(i), values=row_values(row, displayed, reason, bulletin))
        if index is not None and 0 <= index < len(self.records):
            tree.selection_set(str(index))
            tree.focus(str(index))
            tree.see(str(index))
        else:
            tree.selection_set([str(i) for i, row in enumerate(self.records) if id(row) in selected])
            for i, row in enumerate(self.records):
                if row is focused:
                    tree.focus(str(i))
                    break
            tree.yview_moveto(top)
        if self.edit_field:
            position = next((i for i, row in enumerate(self.records) if row is self.edit_draft), None)
            if position is None:
                self.cancel()
            else:
                self.edit_index = position
        self.schedule_layout()

    def show_cell(self, index, field):
        tree = self.tree
        tree.see(str(index))
        tree.update_idletasks()
        x, _, width, _ = tree.bbox(str(index), field) or (0, 0, 0, 0)
        if x < 0 or x + width > tree.winfo_width() or not width:
            widths = [tree.column(key, "width") for key, _, _ in COLUMNS]
            column = next(i for i,c in enumerate(COLUMNS) if c[0] == field)
            tree.xview_moveto(sum(widths[:column]) / sum(widths))
            tree.update_idletasks()

    def begin_edit(self, index, field):
        if self.edit_field and not self.commit():
            return
        draft = self.review.rows[index]
        displayed = self.displayed[index]
        mode = self.review.app.rules.get(displayed.rule, {}).get("mode")
        if field == "market_price":
            if mode not in ("ratio", "retail", "fruit"):
                self.review.app.status.set("当前规则不使用市场价。可在规则列修改核价方式。")
                return
            if mode == "fruit" and (hint := self.review.fruit_price_edit_hint(draft)):
                self.review.app.status.set(hint)
                return
        self.show_cell(index, field)
        self.tree.selection_set(str(index))
        self.tree.focus(str(index))
        self.edit_index, self.edit_field, self.edit_draft = index, field, draft
        self.last_field = field
        initial = self.tree.set(str(index), field)
        self.tray.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        ttk.Label(self.tray, text=f"第 {index+1} 行 · {self.labels[field]}").pack(side="left", padx=(0, 6))
        self.edit_unit = self.edit_source = None
        if field == "market_price":
            quote = draft.retail_quote if mode == "fruit" else displayed.retail_quote
            result = displayed.result
            initial = decimal_text(quote.price if quote else result.market_price)
            default_unit = quote.unit if quote else f"元/{result.unit or draft.item.unit or '斤'}"
            self.edit_unit = tk.StringVar(self.tray, value=default_unit)
            units = list(dict.fromkeys([default_unit, "元/斤", "元/公斤", "元/克", "元/个", "元/袋", "元/盒", "元/箱"]))
            ttk.Combobox(self.tray, textvariable=self.edit_unit, values=units, width=9).pack(side="left")
            source = "大润发优鲜" if mode in ("fruit", "retail") else getattr(quote, "source", "手工市场价")
            self.edit_source = tk.StringVar(self.tray, value=source)
            ttk.Label(self.tray, text="来源").pack(side="left", padx=(8, 3))
            ttk.Entry(self.tray, textvariable=self.edit_source, width=15,
                      state="readonly" if mode in ("fruit", "retail") else "normal").pack(side="left")
        self.value = tk.StringVar(self.tree, value=initial)
        if field in ("group", "rule"):
            choices = ("学生", "教职工") if field=="group" else tuple(self.review.app.rules)
            self.entry = ttk.Combobox(self.tree, textvariable=self.value, values=choices, state="readonly")
            self.entry.bind("<<ComboboxSelected>>", lambda _: self.commit())
        else:
            self.entry = ttk.Entry(self.tree, textvariable=self.value)
        self.initial = self.inputs()
        self.entry.bind("<Return>", lambda _: self.commit_key())
        self.entry.bind("<Escape>", lambda _: self.cancel_key())
        ttk.Button(self.tray, text="保存", command=self.commit).pack(side="left", padx=(8, 4))
        ttk.Button(self.tray, text="取消", command=self.cancel).pack(side="left")
        self.position_entry()
        self.entry.focus_set()
        self.entry.selection_range(0, "end")

    def position_entry(self):
        box = self.tree.bbox(str(self.edit_index), self.edit_field)
        if not box:
            self.entry.place_forget()
            return
        x, y, w, h = box
        left, right = max(0, x), min(self.tree.winfo_width(), x+w)
        if right <= left:
            self.entry.place_forget()
        else:
            self.entry.place(x=left, y=y, width=right-left, height=h)

    def inputs(self):
        return (self.value.get(), self.edit_unit.get() if self.edit_unit else None,
                self.edit_source.get() if self.edit_source else None)

    def commit_key(self):
        self.commit()
        return "break"

    def cancel_key(self):
        self.cancel()
        return "break"

    def commit(self):
        if not self.edit_field:
            return True
        value, unit, source = self.inputs()
        try:
            if self.inputs() != self.initial:
                self.review.apply_inline_edit(self.edit_index, self.edit_field, value, unit=unit, source=source)
        except ValueError as exc:
            self.review.app.status.set(str(exc))
            self.entry.focus_set()
            return False
        self.cancel()
        return True

    def cancel(self):
        if self.entry is not None:
            if self.entry.tk.call("focus") == str(self.entry):
                self.tree.focus_set()
            self.entry.destroy()
        self.edit_field = self.entry = None
        for child in self.tray.winfo_children():
            child.destroy()
        self.tray.grid_remove()

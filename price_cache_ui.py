"""Prefetch official prices on a connected PC and transfer them to an offline PC."""

from datetime import date
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from prices import delivery_range


class PriceCacheWindow:
    def __init__(self, app):
        self.app = app
        self.window = tk.Toplevel(app.root)
        self.window.title("离线公示缓存")
        self.window.transient(app.root)
        self.window.protocol("WM_DELETE_WINDOW", self.window.withdraw)
        panel = ttk.Frame(self.window, padding=12)
        panel.pack(fill="both", expand=True)
        line = ttk.Frame(panel)
        line.pack(fill="x")
        self.start = tk.StringVar(value=app.day.get())
        self.end = tk.StringVar(value=app.day.get())
        for label, variable in (("送货起日", self.start), ("送货止日", self.end)):
            ttk.Label(line, text=label).pack(side="left")
            ttk.Entry(line, width=13, textvariable=variable).pack(side="left", padx=(4, 10))
        ttk.Button(line, text="按日期预取", command=self.fetch_range).pack(side="left", padx=4)
        self.retry = ttk.Button(line, text="重试失败日期", command=self.retry_failed, state="disabled")
        self.retry.pack(side="left")
        self.results = {}
        grid = ttk.Frame(panel)
        grid.pack(fill="both", expand=True, pady=10)
        self.table = ttk.Treeview(grid, columns=("delivery", "published", "status"), show="headings", height=12)
        for col, label, width in (("delivery", "送货日期", 115), ("published", "采用公示", 115), ("status", "预取结果", 380)):
            self.table.heading(col, text=label)
            self.table.column(col, width=width, anchor="w")
        self.table.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(grid, orient="vertical", command=self.table.yview)
        scroll.pack(side="right", fill="y")
        self.table.configure(yscrollcommand=scroll.set)
        actions = ttk.Frame(panel)
        actions.pack(fill="x")
        ttk.Button(actions, text="导出缓存包", command=self.export).pack(side="left")
        ttk.Button(actions, text="导入缓存包", command=self.import_file).pack(side="left", padx=6)
        ttk.Label(panel, textvariable=app.status, wraplength=590).pack(anchor="w", pady=(8, 0))

    def fetch_range(self):
        try:
            start, end = (date.fromisoformat(v.get().strip()) for v in (self.start, self.end))
            days = delivery_range(start, end)
        except ValueError:
            messagebox.showerror("日期范围无效", "请按 YYYY-MM-DD 填写送货起止日期，结束日期须等于或晚于开始日期。",
                                 parent=self.window)
            return
        self.fetch(days, reset=True)

    def retry_failed(self):
        self.fetch([day for day, result in self.results.items() if result.published is None], reset=False)

    def fetch(self, days, *, reset):
        if self.app.busy:
            messagebox.showinfo("任务进行中", self.app.status.get(), parent=self.window)
            return
        prior = self.app.price_snapshot()
        if reset:
            self.results.clear()
            self.table.delete(*self.table.get_children())
        self.retry.configure(state="disabled")

        def progress(day):
            self.app.queue.put(("status", None, f"正在预取送货日 {day} 的公示…"))

        def record(result):
            self.results[result.delivery] = result
            item = result.delivery.isoformat()
            values = (item, result.published or "待获取", result.status)
            if self.table.exists(item):
                self.table.item(item, values=values)
            else:
                self.table.insert("", "end", iid=item, values=values)
            self.table.see(item)

        def completed(result):
            self.app.queue.put(("progress", record, result))

        def done(_):
            self.app.sync_price_cache(prior)
            failed = sum(r.published is None for r in self.results.values())
            self.retry.configure(state="normal" if failed else "disabled")
            self.app.status.set(f"预取完成，{len(self.results) - failed} 个送货日可离线使用，{failed} 个失败。")
        self.app.run("正在预取公示…", lambda: self.app.store.prefetch(days, progress, completed), done)

    def export(self):
        path = filedialog.asksaveasfilename(parent=self.window, title="保存全部已缓存公示与日期对应关系",
            initialfile=f"南通公示缓存-{date.today()}.zip", defaultextension=".zip", filetypes=[("公示缓存包", "*.zip")])
        if path:
            self.app.run("正在导出公示缓存包…", lambda: self.app.store.export_cache(path),
                         lambda count: self.app.status.set(f"已导出 {count} 期公示及日期对应关系至 {path}"))

    def import_file(self):
        path = filedialog.askopenfilename(parent=self.window, title="导入其他电脑导出的公示缓存包",
                                          filetypes=[("公示缓存包", "*.zip")])
        if path:
            prior = self.app.price_snapshot()
            def done(result):
                count, skipped = result
                self.app.sync_price_cache(prior)
                summary = f"已合并 {count} 期公示及日期对应关系。"
                if skipped:
                    summary += f"本机有更新的公示，已跳过 {skipped} 条旧对应关系。"
                self.app.status.set(summary)
            self.app.run("正在校验并合并公示缓存包…", lambda: self.app.store.import_cache(path), done)

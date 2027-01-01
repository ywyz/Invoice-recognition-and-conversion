"""Windows desktop entry point for the ingredient price audit."""
from __future__ import annotations

import json
import os
import queue
import sqlite3
import threading
import tkinter as tk
import webbrowser
from datetime import date, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinterdnd2 import DND_FILES, TkinterDnD

from credentials import load_key, save_key
from appearance import apply_theme
from ledger import DEFAULT_RULES, FRUIT_RULES
from prices import CATALOG_URL, PriceStore
from price_cache_ui import PriceCacheWindow
from price_jobs import PriceJobManager
from review import Review
from updater import apply_update, check_update, download_update
from version import (COPYRIGHT_NOTICE, DISCLAIMER, PUBLISHER, REPOSITORY,
                     UPDATE_GUIDE, VERSION)


def read_settings(path):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def table(parent, columns, height=12):
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True, pady=5)
    tree = ttk.Treeview(frame, columns=[c[0] for c in columns], show="headings",
                        selectmode="browse", height=height)
    for key, label, width in columns:
        tree.heading(key, text=label)
        tree.column(key, width=width, anchor="w")
    bar = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=bar.set)
    tree.pack(side="left", fill="both", expand=True)
    bar.pack(side="right", fill="y")
    return tree


class App:
    def __init__(self, root, home):
        self.root = root
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.home / "settings.json"
        self.settings = read_settings(self.settings_file)
        self.key_file = self.home / "deepseek-key.dpapi"
        self.load_deepseek_key()
        self.store = PriceStore(self.home / "prices")
        self.by_delivery = {}
        self.active = None
        self.active_delivery = None
        self.queue = queue.Queue()
        self.busy = False
        root.title(f"食材价格核查  {VERSION}")
        root.geometry("1100x750")
        root.minsize(850, 600)
        root.option_add("*Font", "{Microsoft YaHei UI} 10")
        self.night = tk.BooleanVar(root, value=self.settings.get("night_mode", False))
        apply_theme(root, self.night.get())
        outer = ttk.Frame(root, padding=12)
        outer.pack(fill="both", expand=True)
        self.tabs = ttk.Notebook(outer)
        self.tabs.pack(fill="both", expand=True)
        self.price_tab = ttk.Frame(self.tabs, padding=12)
        self.audit_tab = ttk.Frame(self.tabs, padding=12)
        self.config_tab = ttk.Frame(self.tabs, padding=12)
        for tab, title in [(self.audit_tab, "票据核价"), (self.price_tab, "发改委价格表"),
                           (self.config_tab, "规则与更新")]:
            self.tabs.add(tab, text=title)
        self.status = tk.StringVar(value="就绪")
        footer = ttk.Frame(outer)
        footer.pack(fill="x", pady=(6, 0))
        ttk.Checkbutton(footer, text="夜间模式", variable=self.night,
                        command=self.change_theme).pack(side="right", padx=(8, 0))
        ttk.Label(footer, textvariable=self.status, wraplength=745).pack(side="left", fill="x", expand=True)
        self.build_prices()
        self.review = Review(self, self.audit_tab, table)
        self.price_jobs = PriceJobManager(self)
        self.refresh_price_jobs()
        self.build_settings()
        TkinterDnD.require(root)
        outer.drop_target_register(DND_FILES)
        outer.dnd_bind("<<Drop>>", self.review.drop_images)
        self.refresh_cache()
        self.root.after(100, self.poll)
        if self.settings.get("auto_update", True):
            self.root.after(1400, self.startup_check)

    def save_settings(self):
        temporary = self.settings_file.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.settings, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, self.settings_file)

    def change_theme(self):
        apply_theme(self.root, self.night.get())
        self.settings["night_mode"] = self.night.get()
        self.save_settings()

    def open_releases(self, tag=None, parent=None):
        url = f"https://github.com/{REPOSITORY}/releases"
        if tag:
            url += f"/tag/{tag}"
        try:
            if webbrowser.open(url):
                return
        except Exception:
            pass
        simpledialog.askstring("打开官方页面", "无法启动浏览器，请复制以下官方地址：",
                               initialvalue=url, parent=parent or self.root)

    def show_about(self):
        win = tk.Toplevel(self.root)
        win.title("关于食材价格核查")
        win.transient(self.root)
        win.geometry("720x540")
        win.minsize(420, 300)
        win.rowconfigure(0, weight=1)
        win.columnconfigure(0, weight=1)
        body = tk.Text(win, wrap="word", padx=12, pady=10)
        scroll = ttk.Scrollbar(win, orient="vertical", command=body.yview)
        body.configure(yscrollcommand=scroll.set)
        body.grid(row=0, column=0, sticky="nsew", padx=(12, 0), pady=(12, 0))
        scroll.grid(row=0, column=1, sticky="ns", padx=(0, 12), pady=(12, 0))
        parts = [f"食材价格核查  {VERSION}", f"发布者：{PUBLISHER}",
                 f"版权说明\n{COPYRIGHT_NOTICE}", f"免责条款\n{DISCLAIMER}",
                 f"更新方式\n{UPDATE_GUIDE}",
                 f"官方发布页\nhttps://github.com/{REPOSITORY}/releases"]
        body.insert("1.0", "\n\n".join(parts))
        body.configure(state="disabled")
        ttk.Button(win, text="关闭", command=win.destroy).grid(
            row=1, column=0, columnspan=2, pady=12)
        win.bind("<Escape>", lambda _: win.destroy())
        win.grab_set()
        body.focus_set()

    def run(self, title, work, done, on_error=None):
        if self.busy:
            messagebox.showinfo("任务进行中", self.status.get(), parent=self.root)
            return
        self.busy = True
        self.status.set(title)

        def worker():
            try:
                result = work()
                self.queue.put(("done", done, result))
            except Exception as exc:
                self.queue.put(("error", on_error, str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        try:
            while True:
                event, callback, value = self.queue.get_nowait()
                if event == "status":
                    self.status.set(value)
                    continue
                if event == "progress":
                    callback(value)
                    continue
                if event == "update":
                    if value:
                        self.offer_update(value)
                    continue
                self.busy = False
                if event == "error":
                    self.status.set(value)
                    if callback:
                        callback(value)
                    else:
                        messagebox.showerror("处理未完成", value, parent=self.root)
                else:
                    self.status.set("就绪")
                    callback(value)
        except queue.Empty:
            pass
        except (ValueError, OSError, RuntimeError) as exc:
            self.status.set(str(exc))
            messagebox.showerror("处理未完成", str(exc), parent=self.root)
        finally:
            jobs = getattr(self, "price_jobs", None)
            if jobs is not None and not self.busy:
                try:
                    jobs.pump()
                except tk.TclError:
                    pass
            try:
                self.root.after(100, self.poll)
            except tk.TclError:
                pass

    def build_prices(self):
        top = ttk.Frame(self.price_tab)
        top.pack(fill="x")
        ttk.Label(top, text="送货日期").pack(side="left")
        self.day = tk.StringVar(value=date.today().isoformat())
        ttk.Entry(top, textvariable=self.day, width=14).pack(side="left", padx=6)
        ttk.Button(top, text="获取官方价格", command=self.fetch_day).pack(side="left")
        ttk.Button(top, text="导入公示网页", command=self.import_html).pack(side="left", padx=6)
        ttk.Button(top, text="离线公示缓存", command=self.open_price_cache).pack(side="left")
        self.price_cache_window = None
        ttk.Button(top, text="打开官网", command=lambda: webbrowser.open(CATALOG_URL)).pack(side="right")
        second = ttk.Frame(self.price_tab)
        second.pack(fill="x", pady=(12, 4))
        ttk.Label(second, text="已保存的公示").pack(side="left")
        self.cached = ttk.Combobox(second, state="readonly", width=14)
        self.cached.pack(side="left", padx=6)
        self.cached.bind("<<ComboboxSelected>>", lambda _: self.view_cached())
        ttk.Button(second, text="用于该送货日", command=self.use_cached).pack(side="left")
        ttk.Label(second, text="查找商品").pack(side="left", padx=(18, 4))
        self.search = tk.StringVar()
        ttk.Entry(second, textvariable=self.search, width=18).pack(side="left")
        self.search.trace_add("write", lambda *_: self.draw_prices())
        self.source = tk.StringVar(value="导入票据后自动按送货日获取公示，也可以手工输入送货日期取价。")
        self.source_label = ttk.Label(self.price_tab, textvariable=self.source, style="Link.TLabel",
                                      cursor="hand2", wraplength=950)
        self.source_label.pack(anchor="w")
        self.source_label.bind("<Button-1>", lambda _: self.active and webbrowser.open(self.active.url))
        jobs = ttk.Frame(self.price_tab)
        jobs.pack(fill="x", pady=(8, 0))
        job_bar = ttk.Frame(jobs)
        job_bar.pack(fill="x")
        ttk.Label(job_bar, text="按送货日自动取价　·　点击日期查看下方公示明细").pack(side="left")
        self.price_job_retry = ttk.Button(job_bar, text="重试失败日期",
                                          command=self.retry_failed_prices, state="disabled")
        self.price_job_retry.pack(side="right")
        self.price_job_cancel = ttk.Button(job_bar, text="取消取价",
                                           command=self.cancel_price_jobs, state="disabled")
        self.price_job_cancel.pack(side="right", padx=6)
        self.price_job_summary = tk.StringVar(value="尚未安排自动取价。")
        ttk.Label(jobs, textvariable=self.price_job_summary, wraplength=920).pack(anchor="w")
        self.price_job_table = table(jobs, [("delivery", "送货日", 105), ("target", "目标日", 105),
                                            ("published", "采用公示日", 105), ("state", "状态", 110),
                                            ("error", "失败原因", 380)], height=4)
        self.price_job_table.bind("<ButtonRelease-1>", lambda e: self.view_price_job(
            self.price_job_table.identify_row(e.y)))
        self.price_job_table.bind("<Return>", lambda _: self.view_price_job(self.price_job_table.focus()))
        self.prices = table(self.price_tab, [("name", "商品", 200), ("spec", "规格 / 等级", 290),
                                            ("unit", "计量单位", 160), ("price", "公示平均价", 150)])

    def delivery_day(self):
        try:
            return date.fromisoformat(self.day.get().strip())
        except ValueError:
            messagebox.showerror("日期格式", "请按 YYYY-MM-DD 填写送货日期。", parent=self.root)

    def refresh_cache(self):
        self.cached["values"] = [d.isoformat() for d in self.store.cached_dates()]

    def view_cached(self):
        if self.cached.get():
            self.display(self.store.get(date.fromisoformat(self.cached.get())))

    def display(self, bulletin, delivery=None):
        if bulletin is None:
            return
        self.active = bulletin
        self.active_delivery = delivery
        self.cached.set(bulletin.date.isoformat())
        self.source.set(f"{bulletin.date} 公示　共 {len(bulletin.listed_rows)} 项　·　查看官方原文")
        self.draw_prices()

    def draw_prices(self):
        self.prices.delete(*self.prices.get_children())
        if self.active:
            query = self.search.get().strip()
            for item in self.active.listed_rows:
                if query in item.name + item.spec:
                    price = str(item.price) if item.price is not None else "暂无均价"
                    self.prices.insert("", "end", values=(item.name, item.spec, item.unit, price))

    def assign(self, day, bulletin):
        previous = self.by_delivery.get(day)
        self.by_delivery[day] = bulletin
        self.refresh_cache()
        self.display(bulletin, delivery=day)
        if previous != bulletin:
            self.review.price_changed(day)
        self.status.set(f"送货日 {day} 已采用 {bulletin.date} 公示，共 {len(bulletin.listed_rows)} 项。")

    def retry_failed_prices(self):
        jobs = getattr(self, "price_jobs", None)
        if jobs is not None:
            jobs.retry_failed()

    def cancel_price_jobs(self):
        jobs = getattr(self, "price_jobs", None)
        if jobs is not None:
            jobs.cancel()

    def view_price_job(self, iid):
        if not iid:
            return
        day = date.fromisoformat(iid)
        job = self.price_jobs.jobs.get(day)
        if job is None:
            return
        self.day.set(iid)
        bulletin = self.by_delivery.get(day)
        if bulletin is not None:
            self.display(bulletin, delivery=day)
        else:
            # Never leave the last day's prices visible under a different date.
            self.active, self.active_delivery = None, day
            self.cached.set("")
            self.source.set(f"送货日 {day}　{job.status}　{job.error}")
            self.draw_prices()

    def refresh_price_jobs(self):
        jobs = getattr(self, "price_jobs", None)
        table = getattr(self, "price_job_table", None)
        if jobs is None or table is None:
            return
        try:
            selected = set(table.selection())
            records = jobs.records()
            table.delete(*table.get_children())
            for job in records:
                iid = job.delivery.isoformat()
                values = (iid, job.target.isoformat(),
                          job.published.isoformat() if job.published else "待获取",
                          job.status, job.error)
                table.insert("", "end", iid=iid, values=values)
            keep = [iid for iid in table.get_children() if iid in selected]
            if keep:
                table.selection_set(keep)
                table.focus(keep[0])
                table.see(keep[0])
            elif self.active is None and self.active_delivery is None and self.day.get() == date.today().isoformat():
                # Show the first available result without overwriting a manually entered date.
                first = next((j for j in records if j.delivery in self.by_delivery), None)
                if first:
                    iid = first.delivery.isoformat()
                    table.selection_set(iid)
                    table.focus(iid)
                    self.view_price_job(iid)
            self.price_job_retry.configure(
                state="normal" if any(job.can_retry for job in records) else "disabled")
            self.price_job_cancel.configure(
                state="normal" if jobs.busy_pending else "disabled")
            self.price_job_summary.set(jobs.summary_text())
        except tk.TclError:
            pass

    def apply_price_bulletin(self, day, bulletin):
        """Refresh this delivery only. Keep an unrelated price-page selection intact."""
        previous = self.by_delivery.get(day)
        if bulletin is None:
            self.by_delivery.pop(day, None)
        else:
            self.by_delivery[day] = bulletin
        if previous != bulletin:
            self.review.price_changed(day)
        self.refresh_cache()
        if self.active_delivery == day or (self.active_delivery is None and self.active and
                                           self.active.date in {b.date for b in (previous, bulletin) if b}):
            App._refresh_active_price(self)

    def fetch_day(self):
        day = self.delivery_day()
        if day:
            prior = self.price_snapshot()
            def done(bulletin):
                self.sync_price_cache(prior)
                self.assign(day, bulletin)
            def failed(error):
                self.sync_price_cache(prior)
                messagebox.showwarning("公示待获取", error + "\n请稍后再点“获取官方价格”重试。")
            self.run(f"正在读取 {day} 对应的公示，未缓存时会自动同步…", lambda: self.store.fetch(day),
                     done, failed)

    def open_price_cache(self):
        if self.price_cache_window is None:
            self.price_cache_window = PriceCacheWindow(self)
        self.price_cache_window.window.deiconify()
        self.price_cache_window.window.lift()

    def price_snapshot(self):
        days = {r.receipt.date for r in self.review.rows if r.receipt.date} | set(self.by_delivery)
        snapshot = {}
        for day in days:
            current = self.by_delivery.get(day)
            if current is None:
                try:
                    current = self.store.cached_for_delivery(day)
                except (sqlite3.Error, OSError, ValueError):
                    current = None
            snapshot[day] = current
        return snapshot

    def sync_price_cache(self, prior):
        for day, old in prior.items():
            try:
                current = self.store.cached_for_delivery(day)
            except (sqlite3.Error, OSError):
                continue
            except ValueError:
                current = None
            if current:
                self.by_delivery[day] = current
            else:
                self.by_delivery.pop(day, None)
            if current != old:
                self.review.price_changed(day)
        self.refresh_cache()
        App._refresh_active_price(self)

    def _refresh_active_price(self):
        if self.active_delivery is not None:
            day = self.active_delivery
            current = self.by_delivery.get(day)
            if current is None:
                self.active = None
                self.active_delivery = None
                self.cached.set("")
                self.source.set(f"送货日 {day} 暂无可用公示，请重新获取或导入。")
                self.draw_prices()
            else:
                self.display(current, delivery=day)
        elif self.active:
            try:
                current = self.store.get(self.active.date)
            except (sqlite3.Error, OSError):
                current = self.active
            if current is None:
                self.active = None
                self.cached.set("")
                self.source.set("已保存的公示已不可用，请重新获取或导入。")
                self.draw_prices()
            else:
                self.display(current)

    def import_html(self):
        path = filedialog.askopenfilename(title="导入官方价格文章",
                                          filetypes=[("官网网页", "*.html *.htm"), ("所有文件", "*.*")])
        if not path:
            return

        def imported(bulletin):
            affected = {row.receipt.date for row in self.review.rows if row.receipt.date}
            for day in affected | set(self.by_delivery):
                if bulletin.date > day - timedelta(days=1):
                    continue
                prior = self.by_delivery.get(day)
                if prior is not None and prior.date > bulletin.date:
                    continue
                current = self.store.cached_for_delivery(day)
                if prior != current or (prior is None and current is None):
                    if current:
                        self.by_delivery[day] = current
                    else:
                        self.by_delivery.pop(day, None)
                    self.review.price_changed(day)
            self.refresh_cache()
            self.display(bulletin)
            self.status.set("公示已保存。选择送货日期后点“用于该送货日”。")

        def missing_source(error):
            if not any(word in error for word in ("网址", "链接", "来源")):
                messagebox.showerror("导入未完成", error)
                return
            url = simpledialog.askstring("原文链接", error + "\n粘贴该期发改委文章的网址。", parent=self.root)
            if url:
                self.run("正在校验公示网页…", lambda: self.store.import_html(path, url.strip()), imported)

        self.run("正在读取公示网页…", lambda: self.store.import_html(path), imported, missing_source)

    def use_cached(self):
        day = self.delivery_day()
        if not day or not self.active:
            return
        selected = self.active.date
        gap = selected < day - timedelta(days=1)
        if gap and not messagebox.askyesno("确认最近一期",
                f"请核对官方栏目：从 {selected} 之后到送货日前一天均未发布价格吗？\n"
                "网络访问失败不能作为未发布的依据。", parent=self.root):
            return
        try:
            bulletin = self.store.select_import(day, selected, confirmed_gap=gap)
            self.assign(day, bulletin)
        except ValueError as exc:
            messagebox.showerror("无法采用该期", str(exc))

    def build_settings(self):
        self.rules = {**DEFAULT_RULES, **self.settings.get("rules", {})}
        for name in FRUIT_RULES:
            self.rules[name] = {**self.rules[name], "mode": "fruit"}
        ttk.Label(self.config_tab, text="核价规则").pack(anchor="w")
        self.rule_list = table(self.config_tab, [("name","规则",250),("mode","计算方式",250),
                                                 ("value","系数 / 固定价",180)], 10)
        self.rule_labels = {"ratio":"公示均价 × 系数", "milk":"每 100 毫升", "fixed":"固定上限",
                            "contract":"园方约定价", "receipt":"按票面金额结算",
                            "fruit":"当期公示优先，无匹配用大润发优鲜价 × 系数",
                            "retail":"大润发优鲜市场价 × 系数"}
        self.show_rules()
        self.rule_list.bind("<Double-1>", lambda _: self.change_rule())
        ttk.Button(self.config_tab, text="修改所选规则", command=self.change_rule).pack(anchor="w")
        credentials = ttk.Frame(self.config_tab)
        credentials.pack(fill="x", pady=(14, 0))
        ttk.Button(credentials, text="设置 DeepSeek API Key", command=self.configure_deepseek).pack(side="left")
        self.key_state = tk.StringVar(value=self.deepseek_key_state())
        ttk.Label(credentials, textvariable=self.key_state).pack(side="left", padx=10)
        drop_options = ttk.Frame(self.config_tab)
        drop_options.pack(fill="x", pady=(10, 0))
        ttk.Label(drop_options, text="拖入照片默认使用").pack(side="left")
        self.drop_mode = tk.StringVar(value=self.settings.get("drop_mode", ""))
        for mode, label in [("local", "本机识别"), ("deepseek", "DeepSeek 识别")]:
            ttk.Radiobutton(drop_options, text=label, variable=self.drop_mode, value=mode,
                            command=self.save_drop_mode).pack(side="left", padx=6)
        line = ttk.Frame(self.config_tab)
        line.pack(fill="x", pady=18)
        self.auto = tk.BooleanVar(value=self.settings.get("auto_update", True))
        ttk.Checkbutton(line, text="启动时检查更新", variable=self.auto, command=self.toggle_update).pack(side="left")
        ttk.Button(line, text="检查更新", command=self.manual_check).pack(side="left", padx=10)
        ttk.Label(line, text=f"当前版本 {VERSION}").pack(side="left")
        ttk.Button(line, text="查看更新说明",
                   command=self.open_releases).pack(side="left", padx=(10, 0))
        ttk.Button(line, text="关于食材价格核查",
                   command=self.show_about).pack(side="left", padx=(6, 0))

    def save_drop_mode(self):
        self.settings["drop_mode"] = self.drop_mode.get()
        self.save_settings()

    def load_deepseek_key(self):
        try:
            saved = load_key(self.key_file)
            self.key_notice = "密钥已保存在此 Windows 账户" if saved else ""
        except (OSError, ValueError):
            saved = ""
            self.key_notice = "已保存的密钥无法读取，可重新设置"
        self.deepseek_key = saved or os.getenv("DEEPSEEK_API_KEY", "").strip()

    def deepseek_key_state(self):
        if self.key_notice:
            return self.key_notice
        return "使用环境变量中的密钥" if self.deepseek_key else "首次识别时可输入密钥"

    def configure_deepseek(self):
        value = simpledialog.askstring("DeepSeek API Key",
            "输入 DeepSeek 开放平台 API Key，将加密保存到当前 Windows 账户。\n"
            "留空并确定可清除已保存的密钥。清除后仍可使用 DEEPSEEK_API_KEY 环境变量。",
            show="*", parent=self.root)
        if value is None:
            return False
        try:
            save_key(self.key_file, value.strip())
        except (OSError, ValueError):
            messagebox.showerror("无法保存密钥", "请检查当前账户是否可访问应用数据目录和 Windows 数据保护服务。",
                                 parent=self.root)
            return False
        self.load_deepseek_key()
        self.key_state.set(self.deepseek_key_state())
        return bool(self.deepseek_key)

    def show_rules(self):
        self.rule_list.delete(*self.rule_list.get_children())
        for name, rule in self.rules.items():
            self.rule_list.insert("", "end", iid=name, values=(name, self.rule_labels.get(rule["mode"], rule["mode"]), rule["value"]))

    def change_rule(self):
        from decimal import Decimal, InvalidOperation
        sel = self.rule_list.selection()
        if not sel:
            return
        name = sel[0]
        rule = self.rules[name]
        if rule["mode"] == "receipt":
            messagebox.showinfo("票面金额100%", "无约定价商品可在明细中选用此固定规则，按票面金额全额结算。")
            return
        if rule["mode"] == "contract":
            messagebox.showinfo("约定价", "请在每条商品的核对窗口中填入有依据的约定价。")
            return
        value = simpledialog.askstring(name, "输入新系数或单位上限，修改后须重新核对已选用此规则的行。",
                                       initialvalue=str(rule["value"]))
        if value is None:
            return
        try:
            number = Decimal(value.strip())
            if not number.is_finite() or number <= 0:
                raise ValueError
        except (ValueError, InvalidOperation):
            messagebox.showerror("数值无效", "请输入大于 0 的有限数值。")
            return
        self.rules = {**self.rules, name: {**rule, "value": str(number)}}
        self.settings["rules"] = self.rules
        self.save_settings()
        self.show_rules()
        self.review.rule_changed(name)

    def toggle_update(self):
        self.settings["auto_update"] = self.auto.get()
        self.save_settings()

    def startup_check(self):
        def check():
            try:
                release = check_update(REPOSITORY, VERSION)
            except Exception:
                return
            self.queue.put(("update", None, release))
        threading.Thread(target=check, daemon=True).start()

    def manual_check(self):
        self.run("正在检查 GitHub 发布版本…", lambda: check_update(REPOSITORY, VERSION),
                 lambda r: self.offer_update(r) if r else messagebox.showinfo("检查更新", "当前已是最新版本。"))

    def offer_update(self, release):
        if self.busy or self.root.grab_current() is not None:
            self.root.after(3000, lambda: self.offer_update(release))
            return
        win = tk.Toplevel(self.root)
        win.title("发现新版本")
        win.transient(self.root)
        win.geometry("620x320")
        ttk.Label(win, text=f"发现新版本 {release.version}",
                  font=("{Microsoft YaHei UI}", 14, "bold")).pack(
                      anchor="w", padx=16, pady=(16, 8))
        ttk.Label(win, justify="left", wraplength=580, text=(
            f"当前版本：{VERSION}\n最新版本：{release.version}\n"
            f"安装包：{release.name}（{release.size / (1024 * 1024):.1f} MB）\n\n"
            "可先查看本版更新说明，再决定是否下载。下载完成后会校验 SHA-256 和 "
            "Windows 代码签名，验证通过后才会启动安装程序。")).pack(anchor="w", padx=16)
        accept = tk.BooleanVar(self.root, value=False)

        def choose(download):
            accept.set(download)
            win.destroy()

        actions = ttk.Frame(win)
        actions.pack(side="bottom", fill="x", padx=16, pady=16)
        ttk.Button(actions, text="查看本版更新说明",
                   command=lambda: self.open_releases(release.tag, win)).pack(side="left")
        ttk.Button(actions, text="下载更新",
                   command=lambda: choose(True)).pack(side="right")
        ttk.Button(actions, text="取消",
                   command=lambda: choose(False)).pack(side="right", padx=(0, 8))
        win.bind("<Escape>", lambda _: choose(False))
        win.protocol("WM_DELETE_WINDOW", lambda: choose(False))
        win.grab_set()
        win.wait_window()
        if not accept.get():
            return
        last = [-1]
        def progress(n, total):
            percent = int(n * 100 / total)
            if percent > last[0]:
                last[0] = percent
                self.queue.put(("status", None, f"正在下载 {release.version}　{percent}%"))
        def ready(path):
            if messagebox.askyesno("更新已下载", "现在安装并退出？请先导出需要保留的票据结果。"):
                try:
                    apply_update(release, path)
                except Exception as exc:
                    messagebox.showerror("无法安装更新", str(exc))
                    return
                self.root.destroy()
        self.run("正在下载更新…", lambda: download_update(release, self.home / "updates", progress), ready)


def main():
    root = tk.Tk()
    try:
        app_home = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "InvoiceAudit"
        App(root, app_home)
        root.mainloop()
    except Exception as exc:
        messagebox.showerror("启动失败", str(exc), parent=root)
        raise


if __name__ == "__main__":
    main()

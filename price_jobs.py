"""Background bulletin jobs for the delivery dates in the current review batch."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from tkinter import messagebox


MARK = " · 自动取价"
WAITING = "等待获取"
STARTING = "获取中"
PRELOADED = "先显示缓存"
SUCCESS = ("已获取", "已更新", "已有缓存")
FAILED = "失败"
CANCELLED = "已取消"
PENDING = (WAITING, STARTING, PRELOADED)


@dataclass
class PriceJob:
    delivery: date
    target: date
    status: str = WAITING
    error: str = ""
    published: date | None = None

    @property
    def failed(self):
        return self.status == FAILED

    @property
    def can_retry(self):
        return self.status in (FAILED, CANCELLED)


def _positions(numbers):
    if len(numbers) == 1:
        return str(numbers[0])
    if numbers == list(range(numbers[0], numbers[-1] + 1)):
        return f"{numbers[0]}-{numbers[-1]}"
    return ",".join(map(str, numbers))


def collect_delivery_dates(review):
    """Return sorted valid delivery days and reasons for tickets without one."""
    days = set()
    issues = []
    tickets, lookup = [], {}
    for index, row in enumerate(getattr(review, "rows", ()) or ()):
        receipt = getattr(row, "receipt", None)
        if receipt is None:
            continue
        key = id(receipt)
        if key not in lookup:
            lookup[key] = len(tickets)
            tickets.append((receipt, []))
        tickets[lookup[key]][1].append(index + 1)
    for receipt, positions in tickets:
        day = getattr(receipt, "date", None)
        if isinstance(day, date) and day != date.min:
            days.add(day)
            continue
        reason = "缺少送货日期" if not day else "送货日期无效"
        issues.append(f"{reason}（第 {_positions(positions)} 行），未自动取价")
    return sorted(days), issues


class PriceJobManager:
    """Only the Tk thread owns job state. App.run serializes one fetch at a time."""

    def __init__(self, app):
        self.app = app
        self.jobs = {}
        self.issues = []
        self._running = None
        self._base_status = ""
        self._manual = False

    def records(self):
        return [self.jobs[k] for k in sorted(self.jobs)]

    @property
    def busy_pending(self):
        return any(job.status in PENDING for job in self.jobs.values())

    @property
    def active(self):
        return self._running is not None or self.busy_pending

    def schedule_from_review(self, review, *, dates=None, force=False, manual=False):
        days, self.issues = collect_delivery_dates(review)
        # Replacing/removing a job invalidates its in-flight callback, including A -> B -> A.
        self.jobs = {d: self.jobs[d] for d in days if d in self.jobs}
        requested = set(days if dates is None else dates)
        if not self.active:
            self._base_status = self.app.status.get().split(MARK, 1)[0]
        self._manual |= manual
        count = 0
        for day in days:
            if day not in requested:
                continue
            old = self.jobs.get(day)
            if old and (old.status in PENDING or not force):
                continue
            job = self.jobs[day] = PriceJob(day, day - timedelta(days=1))
            # Review already displays a cached price before by_delivery is populated.
            # Its first load must not invalidate an existing confirmation.
            prior = self.app.by_delivery.get(day)
            if prior is None:
                try:
                    prior = self.app.store.cached_for_delivery(day)
                except (sqlite3.Error, OSError, ValueError):
                    prior = None
            if prior is not None:
                self.app.by_delivery[day] = prior
                job.published = prior.date
                job.status = PRELOADED
            count += 1
        self.app.refresh_price_jobs()
        if not self.active:
            self._manual = False
            if self.issues:
                self._report()
        else:
            self.pump()
        return count

    def pump(self):
        if self._running is not None or self.app.busy:
            return
        job = next((j for j in self.records() if j.status in (WAITING, PRELOADED)), None)
        if job is None:
            return
        self._running = job
        job.status = STARTING
        self.app.refresh_price_jobs()
        self.app.run(f"正在获取送货日 {job.delivery} 的公示…",
                     lambda: self.app.store.fetch(job.delivery),
                     lambda bulletin: self._finish(job, bulletin),
                     lambda error: self._finish(job, None, error))

    def _finish(self, job, bulletin, error=""):
        self._running = None
        day = job.delivery
        if job is self.jobs.get(day) and job.status == STARTING:
            before = self.app.by_delivery.get(day)
            if bulletin is None:
                job.status, job.error = FAILED, error or "未能获取公示"
                # An offline cache may still be valid. A revoked bulletin must disappear.
                try:
                    bulletin = self.app.store.cached_for_delivery(day)
                except (sqlite3.Error, OSError):
                    bulletin = before
                except ValueError:
                    bulletin = None
            else:
                job.status = "已有缓存" if before == bulletin else "已更新" if before else "已获取"
            job.published = bulletin.date if bulletin else None
            self.app.apply_price_bulletin(day, bulletin)
        elif day in self.app.by_delivery:
            # Cancellation can stop later requests, but cannot undo a revocation
            # already committed by an in-flight fetch. Discard its return value.
            try:
                current = self.app.store.cached_for_delivery(day)
            except (sqlite3.Error, OSError):
                current = self.app.by_delivery[day]
            except ValueError:
                current = None
            if current != self.app.by_delivery[day]:
                self.app.apply_price_bulletin(day, current)
                if day in self.jobs:
                    self.jobs[day].published = current.date if current else None
        self.app.refresh_price_jobs()
        if self.busy_pending:
            self.pump()
            return
        self._report()
        manual, self._manual = self._manual, False
        errors = [f"{j.delivery}　{j.error}" for j in self.records() if j.failed]
        if manual and errors:
            messagebox.showwarning("部分公示待获取", "\n".join(errors), parent=self.app.root)

    def cancel(self):
        changed = False
        for job in self.records():
            if job.status in PENDING:
                job.status = CANCELLED
                changed = True
        self.app.refresh_price_jobs()
        self._report()
        return changed

    def retry_failed(self):
        return self.retry()

    def retry(self, day=None):
        dates = [j.delivery for j in self.records() if j.can_retry and day in (None, j.delivery)]
        return self.schedule_from_review(self.app.review, dates=dates, force=True)

    def _report(self):
        self.app.status.set(self._base_status + MARK + "　" + self.summary_text())

    def summary_text(self):
        rows = self.records()
        parts = []
        if self.issues:
            parts.append(self.issues[0] if len(self.issues) == 1 else f"{len(self.issues)} 张票据缺少有效送货日，未自动取价")
        if not rows:
            if not self.issues:
                parts.append("尚未安排自动取价。")
            return "；".join(parts)
        ok = sum(job.status in SUCCESS for job in rows)
        failed = sum(job.status == FAILED for job in rows)
        canceled = sum(job.status == CANCELLED for job in rows)
        pending = sum(job.status in PENDING for job in rows)
        counts = [f"{len(rows)} 个送货日", f"{ok} 个已获取"]
        if pending:
            counts.append(f"{pending} 个待获取")
        if failed:
            counts.append(f"{failed} 个失败")
        if canceled:
            counts.append(f"{canceled} 个已取消")
        parts.append("，".join(counts))
        return "；".join(parts)

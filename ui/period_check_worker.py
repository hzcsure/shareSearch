"""报告期档案「一键体检」worker（docs/44 §3.6）：后台线程只读扫描，只 stat。

为什么独立成文件（与 ``ui/screen_worker.py`` 同因）：``sqlite3`` 连接只能在创建
它的线程里用；页面持有的是主线程连接，体检必须自建连接并在 ``run()`` 的
``finally`` 里关掉。

硬约束（docs/44 D7 / I7）：

* **读**：``sqlite3.connect(f"file:{path}?mode=ro", uri=True)``，**不执行任何
  PRAGMA 写操作**（不碰 ``PeriodArchiveStore._connect()``，它会 ``journal_mode=WAL``）；
* **只 stat**：不算哈希、不读文件内容、不写库、不删任何登记；结果只通过
  ``done(CheckReport)`` 交回页面内存；
* **取消**：``cancel()`` 只置一个 bool，项间检查；取消走
  ``failed({"code": "E04", ...})``（不发 ``done``）。

错误码（页面 ``_on_check_failed`` 据此分流）：

* ``E01`` 数据库不存在；
* ``E02`` 报告期格式无效 / 打开或读取数据库失败；
* ``E03`` 体检过程意外异常；
* ``E04`` 用户取消（文案带「已检查 k/N」）。
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal

from core import report_period as rp
from core.applog import get_logger
from core.period_archive import (
    CHECK_CHANGED,
    CHECK_COPY_MISSING,
    CHECK_MISSING,
    CHECK_OK,
    CheckReport,
    classify_check_target,
    fetch_check_targets,
    resolve_hosted_root,
)

log = get_logger("period_check")


def _now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class PeriodCheckWorker(QObject):
    """只读体检 worker：自建 ``mode=ro`` 连接，只 stat，不读内容/不算哈希/不写库。"""

    done = Signal(object)      # CheckReport
    failed = Signal(object)    # {"code": "E01"|"E02"|"E03"|"E04", "message": str}
    progress = Signal(object)  # {"done": int, "total": int, "text": str}

    def __init__(
        self,
        db_path: str | Path,
        *,
        end_date: str = "",
        scope: str = "period",
        hosted_root: str | Path | None = None,
        slow_threshold_s: float = 1.0,
        progress_every: int = 50,
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self._db_path = db_path
        self._end_date = str(end_date or "")
        self._scope = str(scope or "period")
        self._hosted_root = hosted_root
        self._slow_threshold_s = float(slow_threshold_s)
        self._progress_every = max(1, int(progress_every or 1))
        self._cancelled = False

    def cancel(self) -> None:
        """请求取消：只置标志（GIL 下安全），项间生效。"""
        self._cancelled = True

    # ---- 内部 ----
    def _fail(self, code: str, message: str) -> None:
        self.failed.emit({"code": code, "message": message})

    def run(self) -> None:
        """同步执行一次体检；任何路径都恰好 emit 一次 ``done`` 或 ``failed``。"""
        t0 = time.perf_counter()
        conn: sqlite3.Connection | None = None
        try:
            end = ""
            if self._scope == "period":
                try:
                    end = rp.to_iso(self._end_date)
                except ValueError:
                    self._fail("E02", f"报告期格式无效：{self._end_date}")
                    return
            p = Path(self._db_path)
            if not p.is_file():
                self._fail("E01", f"数据库不存在：{p}")
                return
            root = resolve_hosted_root(p, self._hosted_root)
            try:
                # 只读 URI 连接：不执行任何 PRAGMA 写操作（含 journal_mode）
                conn = sqlite3.connect(
                    f"file:{p.as_posix()}?mode=ro", uri=True, timeout=15.0
                )
            except sqlite3.Error as exc:
                self._fail("E02", f"打开数据库失败：{exc}")
                return
            targets = fetch_check_targets(conn, end if self._scope == "period" else "")
            total = len(targets)
            report = CheckReport(
                scope=self._scope,
                end_date=end if self._scope == "period" else "",
                checked_at=_now_text(),
                total=total,
                periods=len({t.end_date for t in targets}),
            )
            last_emit = time.perf_counter()
            for i, target in enumerate(targets, 1):
                # 项间取消检查（前置 cancel 也在此生效 → 已检查 0/N）
                if self._cancelled:
                    self._fail("E04", f"已取消体检（已检查 {i - 1}/{total}）")
                    return
                item_t0 = time.perf_counter()
                item = classify_check_target(target, root)
                elapsed = time.perf_counter() - item_t0
                if elapsed > self._slow_threshold_s:
                    item.slow = True
                report.items[target.id] = item
                if item.state == CHECK_OK:
                    report.ok += 1
                elif item.state == CHECK_MISSING:
                    report.missing += 1
                elif item.state == CHECK_CHANGED:
                    report.changed += 1
                elif item.state == CHECK_COPY_MISSING:
                    report.copy_missing += 1
                if item.slow and len(report.slow) < 20:
                    report.slow.append(f"{os.path.basename(target.path)}（{elapsed:.1f}s）")
                now = time.perf_counter()
                if (
                    i == 1
                    or i % self._progress_every == 0
                    or (now - last_emit) >= 0.1
                ):
                    self.progress.emit(
                        {"done": i, "total": total, "text": f"正在体检 {i}/{total}…"}
                    )
                    last_emit = now
            report.elapsed_s = round(time.perf_counter() - t0, 3)
            self.done.emit(report)
        except sqlite3.Error as exc:
            self._fail("E02", f"读取数据库失败：{exc}")
        except Exception as exc:  # noqa: BLE001 - 兜底：任何意外都走 E03 文案
            log.exception("报告期体检异常：%s", exc)
            self._fail("E03", f"体检异常：{exc}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

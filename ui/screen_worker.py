"""筛选页的 `QThread` worker：只在后台线程里读库、取数、计算。

为什么必须独立成文件而不是塞进页面：`sqlite3` 的连接**只能在创建它的线程里用**，
页面里的连接是主线程的；worker 必须自建只读连接并在 `done`/`failed` 之前关掉。
把它单独放，是为了让「连接生命周期」和「界面状态」两件事互不纠缠。

勾选「叠加当日实时」时的执行顺序（**刷新在前、扫描在后**）：

    open_ro → data_signature → load_base（拿 data_end）
      → refresh_context()：12 批取数 → 落库 → 内存快照构造 LiveContext
      → build_meta（live_date 决定日历要不要多一天）
      → run_screen（扫描 + 判定）

刷新放在 `load_base` 之后而不是更早：状态判定需要 `data_end` 才能区分
`same_day` / `stale` / `intraday`，拿不到截止日的刷新等于不知道该不该采用。

取消：`cancel()` 只置一个 bool（GIL 下安全）。刷新阶段在**每批之间**检查
（12 批、约 0.3s 一批，响应 ≤0.4s）；扫描阶段在每个 20 交易日块边界与每 400 只票处检查。
"""
from __future__ import annotations

import time
from typing import Callable

from PySide6.QtCore import QObject, Signal

from core.applog import get_logger
from core.screen_engine import ScreenProgress, ScreenResult, run_screen
from core.screen_live import load_live, refresh_context
from core.screen_query import (
    MetaBase,
    ScreenCondition,
    ScreenError,
    build_meta,
    data_signature,
    load_base,
    open_ro,
)

log = get_logger("screen")


class ScreenWorker(QObject):
    """一次筛选任务。信号一律传 Python 对象，界面侧不再解析字符串。"""

    done = Signal(object)          # ScreenResult
    failed = Signal(object)        # {"code", "message"}
    progress = Signal(object)      # ScreenProgress
    base_ready = Signal(object)    # MetaBase（供页面缓存，下次免 5s 读池）

    def __init__(
        self,
        cond: ScreenCondition,
        db_path: str,
        live_path: str,
        base: MetaBase | None = None,
        l1_names: dict[str, str] | None = None,
        refresher: Callable[..., object] | None = None,
    ) -> None:
        super().__init__()
        self._cond = cond
        self._db_path = db_path
        self._live_path = live_path
        self._base = base
        self._l1_names = dict(l1_names or {})
        self._cancelled = False
        self._t0 = time.perf_counter()
        #: 仅自检注入：离线环境不能真发 12 批请求。生产走 `refresh_context`。
        self._refresher = refresher

    # ---- 外部 ----
    def cancel(self) -> None:
        self._cancelled = True

    # ---- 内部 ----
    def _emit(self, p: ScreenProgress) -> None:
        self.progress.emit(p)

    def _should_cancel(self) -> bool:
        return self._cancelled

    def _on_quote_batch(self, done: int, total: int, elapsed: float) -> None:
        """刷新进度。**取消在这里抛**：`QuoteClient.fetch_all` 的 `on_progress`
        在每批的 try 之外调用，所以异常能干净地穿过取数循环。"""
        if self._cancelled:
            raise ScreenError("E04", f"已取消（实时刷新第 {done}/{total} 批）")
        self.progress.emit(ScreenProgress(
            phase="quote", done=done, total=total, elapsed=elapsed,
        ))

    def _live_context(self, data_end: str) -> tuple[object, float]:
        """返回 (LiveContext, 刷新耗时)。未勾选时不取数、也不读库。"""
        if not self._cond.include_live:
            return load_live(self._live_path, False, data_end), 0.0
        started = time.perf_counter()
        refresh = self._refresher or refresh_context
        ctx = refresh(
            self._live_path, data_end,
            on_batch=self._on_quote_batch, should_cancel=self._should_cancel,
        )
        return ctx, time.perf_counter() - started

    def run(self) -> None:
        conn = None
        try:
            conn = open_ro(self._db_path)
            sig = data_signature(conn)
            base = self._base
            # 数据签名变了（库里新增一天 / 当日行数变化）就必须重读池子：
            # 否则新增的票永远进不了结果，而且没有任何报错。
            if base is None or base.signature != sig:
                self.progress.emit(ScreenProgress(phase="meta", done=0, total=1))
                base = load_base(conn, sig)
                self.base_ready.emit(base)
            live, quote_s = self._live_context(base.data_end)
            meta = build_meta(
                base, self._cond,
                live_date=live.date if live.usable else "",
                l1_names=self._l1_names,
            )
            res = run_screen(
                conn, self._cond, meta, live,
                on_progress=self._emit, should_cancel=self._should_cancel,
            )
            res.live_note = live.note
            if live.gap_hint:
                res.live_note = f"{res.live_note}；{live.gap_hint}" if res.live_note else live.gap_hint
            res.quote_refresh = quote_s
            res.cached = False
            self.done.emit(res)
        except ScreenError as exc:
            if exc.code == "E04":
                log.info("筛选已取消 · %s", exc.message)
            else:
                log.warning("筛选失败 %s · %s", exc.code, exc.message)
            self.failed.emit(exc.as_dict())
        except Exception as exc:                     # noqa: BLE001 - 兜底必须有
            log.exception("筛选异常")
            self.failed.emit({"code": "E09", "message": f"筛选异常：{exc}"})
        finally:
            if conn is not None:
                conn.close()
            log.debug("worker 结束 · %.2fs", time.perf_counter() - self._t0)

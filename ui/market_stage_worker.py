"""「市场阶段」页的 QThread worker：只在后台线程里读库、计算。

与 `ui/screen_worker.py` 同样的硬约束：`sqlite3` 连接**只能在创建它的线程里
使用**，所以页面不持有连接；worker 在 `run()` 里 `open_ro` 并在 `finally`
关掉，页面只负责信号与界面状态。

四个 worker：

* `StageWorker`：读库（必要时 load_base / 刷新市值分档 / 算日级特征）→
  调 `core.market_stage.compute_stage`；
* `ScanBaselineWorker`：对 20 次固定扫描序列跑 `compute_scan_baseline`
  （约数十秒，必须后台 + 可取消；同参阶段结果可复用第 20 次扫描）；
* `NSensWorker`（P1-a）：固定 M=22，N∈{22,41,59,83} 的 N 敏感性
  （约 16–30s，后台 + 可取消；N=83 可复用当前阶段结果）；
* `ScanHitsWorker`（P1-b）：按扫描次 k 下钻命中明细（1 次 `run_screen`；
  k=20 且同参阶段结果可 0 引擎复用）。

取消：`cancel()` 只置 bool；`should_cancel` 直接透传进 `run_screen` /
`compute_daily_features`（引擎内部高频检查，取消 <0.5s 生效）。
"""
from __future__ import annotations

import time
from typing import Callable

from PySide6.QtCore import QObject, Signal

from core.applog import get_logger
from core.market_stage import (
    BASE_DATE,
    DEFAULT_M,
    DEFAULT_N,
    DEFAULT_THRESHOLD,
    NS_SENS_NS,
    build_tier_snapshot,
    compute_daily_features,
    compute_n_sensitivity,
    compute_scan_baseline,
    compute_scan_hits,
    compute_stage,
)
from core.screen_query import ScreenError, data_signature, load_base, open_ro

log = get_logger("stage")


class StageWorker(QObject):
    """一次市场阶段计算（可选刷新市值分档）。"""

    done = Signal(object)          # {"result", "base", "tier", "daily_raw"}
    failed = Signal(object)        # {"code", "message"}
    progress = Signal(object)      # str 或 ScreenProgress
    base_ready = Signal(object)    # MetaBase（供页面缓存，下次免 load_base）

    def __init__(
        self,
        db_path: str,
        params: dict,
        base=None,
        tier=None,
        daily_raw: dict | None = None,
        refresh_tier: bool = False,
    ) -> None:
        super().__init__()
        self._db_path = db_path
        self._params = dict(params or {})
        self._base = base
        self._tier = tier
        self._daily_raw = daily_raw
        self._refresh_tier = bool(refresh_tier)
        self._cancelled = False
        self._t0 = time.perf_counter()

    # ---- 外部 ----
    def cancel(self) -> None:
        self._cancelled = True

    # ---- 内部 ----
    def _should_cancel(self) -> bool:
        return self._cancelled

    def _check_cancel(self, where: str) -> None:
        if self._cancelled:
            raise ScreenError("E04", f"已取消（{where}）")

    def run(self) -> None:
        conn = None
        try:
            self._check_cancel("开始前")
            conn = open_ro(self._db_path)
            sig = data_signature(conn)
            base = self._base
            base_changed = base is None or base.signature != sig
            if base_changed:
                base = load_base(conn, sig)
                self.base_ready.emit(base)
            self._check_cancel("读取股票池后")

            tier = self._tier
            if base_changed:
                # 数据签名变了：旧的分档快照与日级特征都可能过期，必须重算
                tier = None
                self._daily_raw = None
            if self._refresh_tier or tier is None:
                tier = build_tier_snapshot(
                    conn, base, None, latest=self._refresh_tier
                )
            self._check_cancel("读取市值分档后")

            raw = self._daily_raw
            if raw is None:
                pool = {c for c in base.codes if c not in base.delisted}
                dates = [d for d in base.calendar if BASE_DATE <= d <= base.data_end]
                if not dates:
                    raise ScreenError(
                        "E08",
                        f"数据截止 {base.data_end} 早于指数基期 {BASE_DATE}，无法计算市场特征",
                    )
                raw = compute_daily_features(
                    conn, pool, dates,
                    on_progress=lambda i, total: self.progress.emit(
                        f"正在计算日级市场特征 {i}/{total} 日…"
                    ),
                    should_cancel=self._should_cancel,
                )
            self._check_cancel("引擎计算前")

            result = compute_stage(
                conn, base, tier,
                m=int(self._params.get("m", DEFAULT_M)),
                n=int(self._params.get("n", DEFAULT_N)),
                threshold=float(self._params.get("threshold", DEFAULT_THRESHOLD)),
                daily_raw=raw,
                on_progress=lambda p: self.progress.emit(p),
                should_cancel=self._should_cancel,
            )
            self.done.emit({
                "result": result, "base": base, "tier": tier, "daily_raw": raw,
            })
        except ScreenError as exc:
            if exc.code == "E04":
                log.info("市场阶段已取消 · %s", exc.message)
            else:
                log.warning("市场阶段失败 %s · %s", exc.code, exc.message)
            self.failed.emit(exc.as_dict())
        except Exception as exc:                       # noqa: BLE001 - 兜底必须有
            log.exception("市场阶段异常")
            self.failed.emit({"code": "E09", "message": f"市场阶段异常：{exc}"})
        finally:
            if conn is not None:
                conn.close()
            log.debug("stage worker 结束 · %.2fs", time.perf_counter() - self._t0)


class ScanBaselineWorker(QObject):
    """20 次固定扫描序列（M=k+2, N=4k+3）的扫描级基线。"""

    done = Signal(object)          # ScanBaselineResult
    failed = Signal(object)        # {"code", "message"}
    progress = Signal(object)      # str

    def __init__(
        self,
        db_path: str,
        base,
        tier,
        params: dict | None = None,
        daily_raw: dict | None = None,
        stage_result=None,
    ) -> None:
        super().__init__()
        self._db_path = db_path
        self._base = base
        self._tier = tier
        self._params = dict(params or {})
        self._daily_raw = daily_raw
        self._stage_result = stage_result
        self._cancelled = False
        self._t0 = time.perf_counter()

    # ---- 外部 ----
    def cancel(self) -> None:
        self._cancelled = True

    # ---- 内部 ----
    def _should_cancel(self) -> bool:
        return self._cancelled

    def _check_cancel(self, where: str) -> None:
        if self._cancelled:
            raise ScreenError("E04", f"已取消（{where}）")

    def run(self) -> None:
        conn = None
        try:
            self._check_cancel("开始前")
            if self._base is None or self._tier is None:
                raise ScreenError("E01", "尚无基础数据 · 请先完成一次市场阶段计算")
            conn = open_ro(self._db_path)
            raw = self._daily_raw
            if raw is None:
                pool = {c for c in self._base.codes if c not in self._base.delisted}
                dates = [
                    d for d in self._base.calendar
                    if BASE_DATE <= d <= self._base.data_end
                ]
                if not dates:
                    raise ScreenError(
                        "E08",
                        f"数据截止 {self._base.data_end} 早于指数基期 {BASE_DATE}，无法计算市场特征",
                    )
                raw = compute_daily_features(
                    conn, pool, dates,
                    on_progress=lambda i, total: self.progress.emit(
                        f"正在计算日级市场特征 {i}/{total} 日…"
                    ),
                    should_cancel=self._should_cancel,
                )
            self._check_cancel("扫描基线计算前")
            result = compute_scan_baseline(
                conn, self._base, self._tier,
                daily_raw=raw,
                on_progress=lambda p: self.progress.emit(p),
                should_cancel=self._should_cancel,
                stage_result=self._stage_result,
            )
            self.done.emit(result)
        except ScreenError as exc:
            if exc.code == "E04":
                log.info("扫描级基线已取消 · %s", exc.message)
            else:
                log.warning("扫描级基线失败 %s · %s", exc.code, exc.message)
            self.failed.emit(exc.as_dict())
        except Exception as exc:                       # noqa: BLE001 - 兜底必须有
            log.exception("扫描级基线异常")
            self.failed.emit({"code": "E09", "message": f"扫描级基线异常：{exc}"})
        finally:
            if conn is not None:
                conn.close()
            log.debug("scan baseline worker 结束 · %.2fs", time.perf_counter() - self._t0)


class NSensWorker(QObject):
    """N 敏感性（P1-a）：固定 M=22，N∈{22,41,59,83} 的日级事件率表。

    ``done`` 信号载荷 = ``NSensResult``；``failed`` = ``{"code","message"}``。
    线程内 ``open_ro`` → 计算 → ``finally`` 关连接；数据签名与页面不符时拒绝
    （E05，提示先【重新计算】），避免拿过期结果与旧 tier 混用。
    """

    done = Signal(object)          # NSensResult
    failed = Signal(object)        # {"code", "message"}
    progress = Signal(object)      # str / ScreenProgress

    def __init__(
        self,
        db_path: str,
        base,
        tier,
        daily_raw: dict | None = None,
        params: dict | None = None,
        stage_result=None,
    ) -> None:
        super().__init__()
        self._db_path = db_path
        self._base = base
        self._tier = tier
        self._daily_raw = daily_raw
        self._params = dict(params or {})
        self._stage_result = stage_result
        self._cancelled = False
        self._t0 = time.perf_counter()

    # ---- 外部 ----
    def cancel(self) -> None:
        self._cancelled = True

    # ---- 内部 ----
    def _should_cancel(self) -> bool:
        return self._cancelled

    def _check_cancel(self, where: str) -> None:
        if self._cancelled:
            raise ScreenError("E04", f"已取消（{where}）")

    def run(self) -> None:
        conn = None
        try:
            self._check_cancel("开始前")
            if self._base is None or self._tier is None:
                raise ScreenError("E01", "尚无基础数据 · 请先完成一次市场阶段计算")
            conn = open_ro(self._db_path)
            sig = data_signature(conn)
            if getattr(self._base, "signature", None) != sig:
                raise ScreenError("E05", "数据已变化 · 请先点【重新计算】后再计算 N 敏感性")
            self._check_cancel("读取数据签名后")

            raw = self._daily_raw
            if raw is None:
                pool = {c for c in self._base.codes if c not in self._base.delisted}
                dates = [
                    d for d in self._base.calendar
                    if BASE_DATE <= d <= self._base.data_end
                ]
                if not dates:
                    raise ScreenError(
                        "E08",
                        f"数据截止 {self._base.data_end} 早于指数基期 {BASE_DATE}，无法计算市场特征",
                    )
                raw = compute_daily_features(
                    conn, pool, dates,
                    on_progress=lambda i, total: self.progress.emit(
                        f"正在计算日级市场特征 {i}/{total} 日…"
                    ),
                    should_cancel=self._should_cancel,
                )
            self._check_cancel("N 敏感性计算前")

            n_values = self._params.get("n_values") or NS_SENS_NS
            result = compute_n_sensitivity(
                conn, self._base, self._tier,
                daily_raw=raw,
                threshold=float(self._params.get("threshold", DEFAULT_THRESHOLD)),
                stage_result=self._stage_result,
                on_progress=lambda p: self.progress.emit(p),
                should_cancel=self._should_cancel,
                n_values=n_values,
            )
            self.done.emit(result)
        except ScreenError as exc:
            if exc.code == "E04":
                log.info("N 敏感性已取消 · %s", exc.message)
            else:
                log.warning("N 敏感性失败 %s · %s", exc.code, exc.message)
            self.failed.emit(exc.as_dict())
        except Exception as exc:                       # noqa: BLE001 - 兜底必须有
            log.exception("N 敏感性异常")
            self.failed.emit({"code": "E09", "message": f"N 敏感性异常：{exc}"})
        finally:
            if conn is not None:
                conn.close()
            log.debug("nsens worker 结束 · %.2fs", time.perf_counter() - self._t0)


class ScanHitsWorker(QObject):
    """按扫描次 k 下钻命中明细（P1-b）：按需单次 ``compute_scan_hits``。

    ``done`` 信号载荷 = ``ScanHitDetail``；``k=20`` 且传了同参 ``stage_result``
    时 0 引擎复用（``detail.reused=True``）。
    """

    done = Signal(object)          # ScanHitDetail
    failed = Signal(object)        # {"code", "message"}
    progress = Signal(object)      # str / ScreenProgress

    def __init__(
        self,
        db_path: str,
        base,
        tier,
        k: int,
        daily_raw: dict | None = None,
        stage_result=None,
        params: dict | None = None,
    ) -> None:
        super().__init__()
        self._db_path = db_path
        self._base = base
        self._tier = tier
        self._k = k
        self._daily_raw = daily_raw
        self._stage_result = stage_result
        self._params = dict(params or {})
        self._cancelled = False
        self._t0 = time.perf_counter()

    # ---- 外部 ----
    def cancel(self) -> None:
        self._cancelled = True

    # ---- 内部 ----
    def _should_cancel(self) -> bool:
        return self._cancelled

    def _check_cancel(self, where: str) -> None:
        if self._cancelled:
            raise ScreenError("E04", f"已取消（{where}）")

    def run(self) -> None:
        conn = None
        try:
            self._check_cancel("开始前")
            if self._base is None or self._tier is None:
                raise ScreenError("E01", "尚无基础数据 · 请先完成一次市场阶段计算")
            conn = open_ro(self._db_path)
            sig = data_signature(conn)
            if getattr(self._base, "signature", None) != sig:
                raise ScreenError("E05", "数据已变化 · 请先点【重新计算】后再查看扫描明细")
            self._check_cancel("读取数据签名后")
            detail = compute_scan_hits(
                conn, self._base, self._tier, self._k,
                daily_raw=self._daily_raw,
                from_stage=self._stage_result,
                on_progress=lambda p: self.progress.emit(p),
                should_cancel=self._should_cancel,
            )
            self.done.emit(detail)
        except ScreenError as exc:
            if exc.code == "E04":
                log.info("扫描命中明细已取消 · %s", exc.message)
            else:
                log.warning("扫描命中明细失败 %s · %s", exc.code, exc.message)
            self.failed.emit(exc.as_dict())
        except Exception as exc:                       # noqa: BLE001 - 兜底必须有
            log.exception("扫描命中明细异常")
            self.failed.emit({"code": "E09", "message": f"扫描命中明细异常：{exc}"})
        finally:
            if conn is not None:
                conn.close()
            log.debug("scan hits worker 结束 · %.2fs", time.perf_counter() - self._t0)

"""报告期档案「数值评估」后台 worker（Tushare 取数 + 行业中位数 + 22 项评估不阻塞 UI）。

``PeriodEvalWorker`` 是 ``QObject`` + ``run`` 槽（由弹窗自建 ``QThread`` 移入线程执行），
内部调用 ``core.period_eval.evaluate_stock`` 完成：取数（5 接口 × 3 个年报期）→ 落事实表
→ 按需补齐申万行业负债率分位 → 22 项评估落 ``period_eval_item``。

取消：``cancel()`` 只置 bool，取数 / 行业中位数逐只之间检查；取消走
``failed({"code": "E04", ...})``（已落库的事实与评估项保留，不写回档案）；
其它异常走 ``failed({"code": "E03", ...})``。
"""
from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QObject, Signal

from core.applog import get_logger
from core.period_eval import evaluate_stock
from core.period_import import PeriodImportCancelled

log = get_logger("period_eval_worker")


class PeriodEvalWorker(QObject):
    """单只股票 × 年报期的数值评估 worker。"""

    done = Signal(object)      # evaluate_stock 返回的 dict
    failed = Signal(object)    # {"code": "E03"|"E04", "message": str}
    progress = Signal(object)  # {"phase", "done", "total", "api", "end_date", ...}

    def __init__(
        self,
        store: Any,
        ts_code: str,
        end_date: str,
        *,
        poster: Callable[..., list[dict[str, Any]]] | None = None,
        params: Any = None,
        swmap: Any = None,
        write_archive: bool = False,
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self._store = store
        self._ts_code = str(ts_code or "")
        self._end_date = str(end_date or "")
        self._poster = poster
        self._params = params
        self._swmap = swmap
        self._write_archive = bool(write_archive)
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        try:
            result: dict[str, Any] = evaluate_stock(
                self._store,
                self._ts_code,
                self._end_date,
                poster=self._poster,
                params=self._params,
                swmap=self._swmap,
                write_archive=self._write_archive,
                progress=self._emit_progress,
                should_cancel=lambda: self._cancelled,
            )
        except PeriodImportCancelled as exc:
            self.failed.emit({"code": "E04", "message": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001 —— 槽函数不往外抛
            log.exception("数值评估异常 %s %s", self._ts_code, self._end_date)
            self.failed.emit({"code": "E03", "message": f"数值评估异常：{exc}"})
            return
        self.done.emit(result)

    def _emit_progress(self, payload: dict[str, Any]) -> None:
        self.progress.emit(payload)

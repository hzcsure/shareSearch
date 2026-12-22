"""报告期档案「结构化导入 / 批量建档」后台 worker（Tushare 网络请求不阻塞 UI）。

两个 worker 都是 ``QObject`` + ``run`` 槽（经 ``TablePage._run_worker`` / 弹窗自建
``QThread`` 移入线程执行）：

* ``PeriodImportWorker``：单个「股票 × 报告期」导入，结果 ``ImportBundle``；
* ``PeriodBatchWorker``：按代码清单批量建档（逐只导入并保存），结果 ``BatchResult``。

取消：``cancel()`` 只置 bool，在来源 / 股票之间检查；单只导入取消走
``failed({"code": "E04", ...})``，批量取消由 ``batch_create_archives`` 正常返回
``BatchResult(cancelled=True)``（已完成的档案保留，未执行的标「已取消」）。
"""
from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QObject, Signal

from core.applog import get_logger
from core.period_import import (
    ImportBundle,
    PeriodImportCancelled,
    batch_create_archives,
    fetch_period_info,
)

log = get_logger("period_import_worker")


class PeriodImportWorker(QObject):
    """单只股票的结构化导入 worker。"""

    done = Signal(object)      # ImportBundle
    failed = Signal(object)    # {"code": "E03"|"E04", "message": str}
    progress = Signal(object)  # {"done", "total", "api", "label", "text"}

    def __init__(
        self,
        ts_code: str,
        end_date: str,
        *,
        poster: Callable[[str, dict[str, Any]], list[dict[str, Any]]] | None = None,
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self._ts_code = str(ts_code or "")
        self._end_date = str(end_date or "")
        self._poster = poster
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        try:
            bundle: ImportBundle = fetch_period_info(
                self._ts_code,
                self._end_date,
                poster=self._poster,
                progress=self._emit_progress,
                should_cancel=lambda: self._cancelled,
            )
        except PeriodImportCancelled as exc:
            self.failed.emit({"code": "E04", "message": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001 —— 槽函数不往外抛
            log.exception("结构化导入异常 %s %s", self._ts_code, self._end_date)
            self.failed.emit({"code": "E03", "message": f"导入异常：{exc}"})
            return
        self.done.emit(bundle)

    def _emit_progress(self, payload: dict[str, Any]) -> None:
        self.progress.emit(payload)


class PeriodBatchWorker(QObject):
    """批量建档 worker：逐只导入并保存（默认自动导入）。"""

    done = Signal(object)      # BatchResult
    failed = Signal(object)    # {"code": "E03", "message": str}
    progress = Signal(object)  # {"done", "total", "code", "text"}

    def __init__(
        self,
        store: Any,
        end_date: str,
        codes: list[str],
        *,
        auto_import: bool = True,
        poster: Callable[[str, dict[str, Any]], list[dict[str, Any]]] | None = None,
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self._store = store
        self._end_date = str(end_date or "")
        self._codes = list(codes or [])
        self._auto_import = bool(auto_import)
        self._poster = poster
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        try:
            result = batch_create_archives(
                self._store,
                self._end_date,
                self._codes,
                auto_import=self._auto_import,
                poster=self._poster,
                progress=self._emit_progress,
                should_cancel=lambda: self._cancelled,
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("批量建档异常 %s", self._end_date)
            self.failed.emit({"code": "E03", "message": f"批量建档异常：{exc}"})
            return
        self.done.emit(result)

    def _emit_progress(self, payload: dict[str, Any]) -> None:
        self.progress.emit(payload)

"""十大股东 · 报告期管理对话框（docs/33 §11.5 S4C）：期次一览 + 按期回填 / 刷新。

与股东户数的 ``ui/holder_period_dialog.py`` 同壳**不同源**：

* 只读 ``top10_period_stat`` / ``top10_board``（经 ``Top10Store.period_catalog``）；
* 回填只走 ``Top10Store.ingest_period``（经 ``Top10PeriodBackfillWorker`` 后台线程）；
* **不 import** ``core.holder_num`` / ``ui.holders_page`` / ``ui.holder_period_dialog``，
  **不读写**任何 ``holder_*`` 表（统计与股东户数彻底分开）。

回填完成后发 ``periods_changed`` 让主页面零请求重读本地库；运行中禁止关闭 /
刷新（取消走同一枚按钮，当前页返回后停止、本期不写入）。
"""
from __future__ import annotations

from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QThread, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSizePolicy,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from core import report_period as rp
from core.applog import get_logger
from core.top10_holder import (
    DATASET_FLOATHOLDERS,
    DATASET_LABELS,
    PeriodCoverage,
    Top10Store,
)
from ui.table_page import clip, friendly_error
from ui.top10_page import Top10PeriodBackfillWorker

log = get_logger("top10_dialog")

#: 期次表列：(键, 标题, 宽度)。合计 814px，对话框 1040px 内无横向滚动。
PERIOD_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("end_date", "报告期", 92),
    ("kind", "类型", 78),
    ("deadline", "法定截止", 88),
    ("state", "回填状态", 112),
    ("coverage", "沪深覆盖", 92),
    ("raw_rows", "原始行数", 88),
    ("multi", "多公告", 68),
    ("max_ann", "最晚公告", 88),
    ("fetched_at", "最近回填", 108),
)
PERIOD_KEYS = [c[0] for c in PERIOD_COLUMNS]

# 状态与着色：全市场绿 / 样本（或警示）琥珀 / 未回填灰 / 回填中蓝
STATE_FULL = "全市场"
STATE_SAMPLE = "样本"
STATE_NONE = "未回填"
STATE_RUNNING = "回填中"

STATE_COLORS = {
    STATE_FULL: QColor("#188038"),
    STATE_SAMPLE: QColor("#b06000"),
    STATE_NONE: QColor("#9aa0a6"),
    STATE_RUNNING: QColor("#1a73e8"),
}
MUTED = QColor("#9aa0a6")

#: 表格里靠中排的文本列（数值列右对齐）
_CENTER_KEYS = {"end_date", "kind", "deadline", "state", "max_ann", "fetched_at"}
#: 只有「已回填」才可能有值的列（未回填整列显示占位灰）
_PLACEHOLDER_KEYS = {"coverage", "raw_rows", "multi", "max_ann", "fetched_at"}


# ---------------------------------------------------------------- 纯函数
def period_state(cov: PeriodCoverage, universe: int, running_end: str = "") -> str:
    """一期的回填状态：回填中 / 未回填 / 全市场 / 样本（顺序敏感）。"""
    if running_end and cov.end_date == running_end:
        return STATE_RUNNING
    if cov.boards <= 0:
        return STATE_NONE
    if cov.is_full_market(universe):
        return STATE_FULL
    return STATE_SAMPLE


def _kind_label(end_date: str) -> str:
    kind = rp.kind_of(end_date)
    return rp.KIND_LABELS.get(kind, kind)


def period_cell(cov: PeriodCoverage, key: str, universe: int, running_end: str = "") -> str:
    """期次表一格显示文案（缺失统一 ``—``；未回填的数值列也显示 ``—``）。"""
    if key == "end_date":
        return cov.end_date
    if key == "kind":
        return _kind_label(cov.end_date)
    if key == "deadline":
        return rp.deadline_of(cov.end_date) or "—"
    if key == "state":
        return period_state(cov, universe, running_end)
    if key == "coverage":
        return f"{cov.shsz_stocks} 只" if cov.boards > 0 else "—"
    if key == "raw_rows":
        return str(cov.raw_rows) if cov.raw_rows > 0 else "—"
    if key == "multi":
        return str(cov.multi_ann_codes) if cov.raw_rows > 0 else "—"
    if key == "max_ann":
        return cov.max_ann_date or "—"
    if key == "fetched_at":
        return cov.fetched_at or "—"
    return ""


def period_tooltip(cov: PeriodCoverage, universe: int, running_end: str = "") -> str:
    """期次行 tooltip：覆盖 / 原始行数 / 多公告 / 同名重复 / 页数 / 最晚公告 / 状态。"""
    state = period_state(cov, universe, running_end)
    return (
        f"{cov.end_date} · {_kind_label(cov.end_date)}\n"
        f"覆盖 {cov.shsz_stocks} 只（北交所 {cov.bj_stocks} 只）· 原始 {cov.raw_rows} 行\n"
        f"多公告 {cov.multi_ann_codes} 只 · 同名重复 {cov.dup_name_codes} 只 · "
        f"页数 {cov.pages}\n"
        f"最晚公告 {cov.max_ann_date or '—'} · 最近回填 {cov.fetched_at or '—'}\n"
        f"状态 {state}"
    )


# ---------------------------------------------------------------- 表格模型
class Top10PeriodModel(QAbstractTableModel):
    """期次表模型：季末期次 + 全市场只数基准 + 回填中的期次。"""

    def __init__(self) -> None:
        super().__init__()
        self._rows: list[PeriodCoverage] = []
        self._universe = 0
        self._running_end = ""

    def set_rows(
        self,
        periods: list[PeriodCoverage],
        universe: int = 0,
        running_end: str = "",
    ) -> None:
        self.beginResetModel()
        self._rows = list(periods)
        self._universe = int(universe or 0)
        self._running_end = str(running_end or "")
        self.endResetModel()

    def row_at(self, row: int) -> PeriodCoverage | None:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(PERIOD_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            if 0 <= section < len(PERIOD_COLUMNS):
                return PERIOD_COLUMNS[section][1]
            return ""
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        cov = self._rows[index.row()]
        key = PERIOD_KEYS[index.column()]
        if role == Qt.DisplayRole:
            return period_cell(cov, key, self._universe, self._running_end)
        if role == Qt.TextAlignmentRole:
            if key in _CENTER_KEYS:
                return int(Qt.AlignCenter)
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            if key == "state":
                state = period_state(cov, self._universe, self._running_end)
                return STATE_COLORS.get(state, MUTED)
            if cov.boards <= 0 and key in _PLACEHOLDER_KEYS:
                return MUTED
            return None
        if role == Qt.ToolTipRole:
            return period_tooltip(cov, self._universe, self._running_end)
        return None


def _make_table(model: QAbstractTableModel) -> QTableView:
    """期次表：交替行色 / 整行单选 / 禁编辑禁排序 / 行高 26 / 最后一列吞余量。

    复制 ``ui/holder_period_dialog.py::_make_table`` 的策略（不 import 它，保持两套
    报告的对话框解耦）；差别：竖表头保留（行号）并给固定宽度 48。
    """
    view = QTableView()
    view.setModel(model)
    view.setAlternatingRowColors(True)
    view.setSelectionBehavior(QAbstractItemView.SelectRows)
    view.setSelectionMode(QAbstractItemView.SingleSelection)
    view.setEditTriggers(QAbstractItemView.NoEditTriggers)
    view.setSortingEnabled(False)
    view.setWordWrap(False)
    view.setTextElideMode(Qt.ElideRight)
    view.verticalHeader().setDefaultSectionSize(26)
    view.verticalHeader().setFixedWidth(48)
    header = view.horizontalHeader()
    header.setHighlightSections(False)
    header.setSectionResizeMode(QHeaderView.Interactive)
    header.setStretchLastSection(True)
    for i, (_key, _title, width) in enumerate(PERIOD_COLUMNS):
        view.setColumnWidth(i, width)
    return view


# ---------------------------------------------------------------- 对话框
class Top10PeriodDialog(QDialog):
    """十大股东报告期管理：看覆盖与回填状态、按期回填 / 刷新（只读写 ``top10_*`` 表）。"""

    periods_changed = Signal()

    def __init__(
        self,
        store: Top10Store,
        dataset: str = DATASET_FLOATHOLDERS,
        parent: QWidget | None = None,
        *,
        poster: Any = None,
        universe: int | None = None,
    ) -> None:
        super().__init__(parent)
        self._store = store
        self._dataset = dataset
        self._poster = poster
        self._universe = int(universe) if universe is not None else (store.universe_shsz() or 0)
        self._periods: list[PeriodCoverage] = []
        self._busy = False
        self._running_end = ""
        self._cancel_requested = False
        self._pending_end = ""
        self._threads: list[Any] = []
        self._workers: list[Any] = []
        self._worker: Any = None

        self.setWindowTitle(f"报告期管理 · {DATASET_LABELS.get(dataset, dataset)}")
        self.resize(1040, 560)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self.lb_info = QLabel("")
        self.lb_info.setObjectName("hint")
        layout.addWidget(self.lb_info)

        self.model = Top10PeriodModel()
        self.table = _make_table(self.model)
        layout.addWidget(self.table, 1)

        self.lb_hint = QLabel("")
        self.lb_hint.setObjectName("hint")
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        layout.addWidget(self.lb_hint)

        row = QHBoxLayout()
        row.setSpacing(8)
        note = QLabel(
            "按期回填走 Tushare（约 9–10 页 / 45–50 秒）· 只读写十大股东表 · 不触碰股东户数数据"
        )
        note.setObjectName("hint")
        row.addWidget(note)
        row.addStretch(1)
        self.btn_fetch = QPushButton("回填所选")
        self.btn_fetch.setObjectName("primary")
        self.btn_fetch.setToolTip(
            "按期回填所选报告期（全市场 · 约 9–10 页 / 45–50 秒；一次只跑一期）\n"
            "运行中可点本按钮取消（当前页返回后停止，本期不写入）"
        )
        self.btn_fetch.clicked.connect(lambda _c=False: self._on_fetch())
        self.btn_refresh = QPushButton("刷新列表")
        self.btn_refresh.setToolTip("重新读取本地期次与覆盖（零请求）")
        self.btn_refresh.clicked.connect(lambda _c=False: self._on_refresh())
        self.btn_close = QPushButton("关闭")
        self.btn_close.setToolTip("关闭本对话框（回填进行中不可关闭）")
        self.btn_close.clicked.connect(lambda _c=False: self._on_close())
        for btn in (self.btn_fetch, self.btn_refresh, self.btn_close):
            row.addWidget(btn)
        layout.addLayout(row)

        self.table.selectionModel().currentRowChanged.connect(
            lambda *_args: self._sync_buttons()
        )
        self.reload()

    # ---------------- 数据 ----------------
    def _selected(self) -> PeriodCoverage | None:
        idx = self.table.currentIndex()
        row = idx.row() if idx.isValid() else -1
        if 0 <= row < len(self._periods):
            return self._periods[row]
        return None

    def _select_row(self, row: int) -> None:
        if 0 <= row < len(self._periods):
            self.table.selectRow(row)
            self.table.setCurrentIndex(self.model.index(row, 0))

    def reload(self, keep_end: str | None = None) -> None:
        """重读期次目录并保留选择：keep_end → 之前选中 → 最近一个有榜的期次 → 第 0 行。"""
        cur = self._selected()
        selected = keep_end if keep_end is not None else (
            cur.end_date if cur is not None else ""
        )
        self._periods = self._store.period_catalog(self._dataset)
        self.model.set_rows(
            self._periods, self._universe, self._running_end if self._busy else ""
        )
        target = -1
        if selected:
            target = next(
                (i for i, p in enumerate(self._periods) if p.end_date == selected), -1
            )
        if target < 0:
            # 默认停在最近一个有榜期次；全未回填才落到最新季末（第 0 行）
            target = next((i for i, p in enumerate(self._periods) if p.boards > 0), 0)
        self._select_row(target)
        universe = self._universe
        full = sum(1 for p in self._periods if p.is_full_market(universe))
        sample = sum(
            1 for p in self._periods if p.boards > 0 and not p.is_full_market(universe)
        )
        none = sum(1 for p in self._periods if p.boards <= 0)
        self.lb_info.setText(
            f"共 {len(self._periods)} 个季末报告期 · 已全市场 {full} 期 · "
            f"样本 {sample} 期 · 未回填 {none} 期"
        )
        self._sync_buttons()

    def _set_hint(self, text: str) -> None:
        self.lb_hint.setText(clip(text, 140))
        self.lb_hint.setToolTip(str(text))

    def _sync_buttons(self) -> None:
        """运行中：主按钮变【取消】、刷新/关闭/表格禁用；空闲：按所选期次定文案与启用。"""
        if self._busy:
            self.btn_fetch.setText("取消中…" if self._cancel_requested else "取消")
            self.btn_fetch.setEnabled(not self._cancel_requested)
            self.btn_refresh.setEnabled(False)
            self.btn_close.setEnabled(False)
            self.table.setEnabled(False)
            return
        p = self._selected()
        full = p is not None and p.is_full_market(self._universe)
        self.btn_fetch.setText("刷新所选" if full else "回填所选")
        self.btn_fetch.setEnabled(p is not None)
        self.btn_refresh.setEnabled(True)
        self.btn_close.setEnabled(True)
        self.table.setEnabled(True)

    def _set_busy(self, busy: bool) -> None:
        self._busy = bool(busy)
        self._sync_buttons()

    # ---------------- 后台线程 ----------------
    def _run_worker(self, worker: Any, on_done: Any, on_failed: Any) -> None:
        """在后台线程跑 worker（与 ``holder_period_dialog`` 同构；必须保活引用）。"""
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.done.connect(on_done)
        worker.failed.connect(on_failed)
        worker.done.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(worker.deleteLater)
        self._threads.append(thread)
        self._workers.append(worker)

        def _cleanup() -> None:
            if thread in self._threads:
                self._threads.remove(thread)
            if worker in self._workers:
                self._workers.remove(worker)

        thread.finished.connect(_cleanup)
        thread.start()

    # ---------------- 动作 ----------------
    def _on_fetch(self) -> None:
        """主按钮：空闲 → 回填所选期次；运行中 → 请求取消（当前页返回后停止）。"""
        if self._busy:
            if self._cancel_requested:
                return
            self._cancel_requested = True
            worker = self._worker
            if worker is not None:
                try:
                    worker.cancel()
                except Exception as exc:  # noqa: BLE001 —— 取消失败不阻断界面恢复
                    log.warning("十大股东回填取消失败：%s", exc)
            self._set_hint("正在取消…（当前页返回后停止，本期不写入）")
            self._sync_buttons()
            return
        p = self._selected()
        if p is None:
            self._set_hint("请先选择一个报告期")
            return
        end = p.end_date
        self._pending_end = end
        self._running_end = end
        self._cancel_requested = False
        self._set_busy(True)
        self.model.set_rows(self._periods, self._universe, end)
        self._set_hint(f"正在回填 {end}（约 9–10 页 / 45–50 秒，可取消）…")
        worker = Top10PeriodBackfillWorker(
            str(self._store.path), self._dataset, end, poster=self._poster
        )
        self._worker = worker
        worker.progress.connect(lambda t: self._set_hint(f"回填 {t}"))
        self._run_worker(worker, self._on_fetch_done, self._on_fetch_failed)

    def _on_fetch_done(self, res: Any) -> None:
        end = self._pending_end
        self._worker = None
        self._cancel_requested = False
        self._running_end = ""
        self._set_busy(False)
        self._store.invalidate()
        self.reload(keep_end=end)
        self.periods_changed.emit()
        self._set_hint(
            f"{end} 回填完成 · {int(res.pages)} 页 · {int(res.rows_fetched)} 行 · "
            f"{float(res.elapsed_s):.0f} s"
        )

    def _on_fetch_failed(self, msg: str) -> None:
        end = self._pending_end
        cancelled = self._cancel_requested
        self._worker = None
        self._cancel_requested = False
        self._running_end = ""
        self._set_busy(False)
        self._store.invalidate()
        self.reload(keep_end=end)
        self._set_hint(
            f"已取消 · {end} 未写入" if cancelled else f"回填失败 · {friendly_error(msg)}"
        )

    def _on_refresh(self) -> None:
        if self._busy:
            return
        cur = self._selected()
        self.reload(keep_end=cur.end_date if cur is not None else None)
        self._set_hint("列表已刷新（零请求）")

    def _on_close(self) -> None:
        if self._busy:
            return
        self.accept()

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        if self._busy:
            event.ignore()
            return
        super().closeEvent(event)

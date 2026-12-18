"""报告期管理对话框（docs/32 S2）：股东户数期次一览 + 拉取/刷新/封存/重开/修订日志。

主页面只读展示期次状态；**改动期次状态（封存/重开）与查看修订日志只在这里**，
避免两处状态不一致。拉取在后台线程执行（`HolderFetchWorker`），完成后发
``periods_changed`` 让主页面重新读取本地库。
"""
from __future__ import annotations

from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from core import report_period as rp
from core.applog import get_logger
from core.holder_num import HolderNumStore, PeriodInfo, RevisionRow
from ui.holders_page import HolderFetchWorker
from ui.table_page import clip, friendly_error

log = get_logger("holder_dialog")

#: 期次列表列：(键, 标题, 宽度)。合计 818px，对话框 1040px 内无横向滚动。
PERIOD_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("end_date", "报告期", 92),
    ("kind", "类型", 78),
    ("deadline", "法定截止", 88),
    ("state", "状态", 116),
    ("coverage", "有效覆盖", 104),
    ("multi", "多公告", 62),
    ("revised", "修订", 58),
    ("max_ann", "最新公告", 88),
    ("fetched_at", "最近拉取", 132),
)
PERIOD_KEYS = [c[0] for c in PERIOD_COLUMNS]

REVISION_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("seq", "序号", 56),
    ("ts_code", "代码", 84),
    ("old_ann_date", "旧公告日", 88),
    ("old_num", "旧户数", 90),
    ("new_ann_date", "新公告日", 88),
    ("new_num", "新户数", 90),
    ("kind", "类型", 88),
    ("detected_at", "发现时间", 140),
)
REVISION_KEYS = [c[0] for c in REVISION_COLUMNS]

STATE_COLORS = {
    rp.STATE_NOT_FETCHED: QColor("#9aa0a6"),
    rp.STATE_COLLECTING: QColor("#b06000"),
    rp.STATE_STABLE: QColor("#188038"),
    rp.STATE_FROZEN: QColor("#1a73e8"),
}
WARN = QColor("#b06000")
MUTED = QColor("#9aa0a6")


def period_cell(p: PeriodInfo, key: str) -> str:
    if key == "end_date":
        return p.end_date
    if key == "kind":
        return "月度" if p.kind == rp.KIND_PARTIAL else p.kind_label
    if key == "deadline":
        return p.deadline or "—"
    if key == "state":
        return p.state_label
    if key == "coverage":
        return p.coverage_text if p.raw_rows > 0 else "—"
    if key == "multi":
        return str(p.multi_codes) if p.raw_rows > 0 else "—"
    if key == "revised":
        return str(p.revised_codes) if p.raw_rows > 0 else "—"
    if key == "max_ann":
        return p.max_ann_date or "—"
    if key == "fetched_at":
        return p.fetched_at or "—"
    return ""


class PeriodModel(QAbstractTableModel):
    def __init__(self) -> None:
        super().__init__()
        self._rows: list[PeriodInfo] = []

    def set_periods(self, periods: list[PeriodInfo]) -> None:
        self.beginResetModel()
        self._rows = list(periods)
        self.endResetModel()

    def row_at(self, row: int) -> PeriodInfo | None:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(PERIOD_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return PERIOD_COLUMNS[section][1]
        if role == Qt.TextAlignmentRole:
            return Qt.AlignCenter
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        p = self._rows[index.row()]
        key = PERIOD_KEYS[index.column()]
        if role == Qt.DisplayRole:
            return period_cell(p, key)
        if role == Qt.TextAlignmentRole:
            if key in {"end_date", "deadline", "max_ann", "fetched_at", "kind", "state"}:
                return int(Qt.AlignCenter)
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            if key == "state":
                return STATE_COLORS.get(p.state, MUTED)
            if p.raw_rows <= 0 and key in {"coverage", "multi", "revised", "max_ann", "fetched_at"}:
                return MUTED
            if p.state == rp.STATE_FROZEN and p.new_after_freeze and key in {"state", "revised"}:
                return WARN
        if role == Qt.ToolTipRole:
            tail = (
                f"原始 {p.raw_rows} 行 / {p.raw_codes} 只 · 有效 {p.valid_codes}（沪深 {p.valid_shsz}）\n"
                f"北交所 {p.bj_codes} · 空值 {p.null_codes} 只 · 多公告 {p.multi_codes} 只 · 修订 {p.revised_codes} 只\n"
                f"页数 {p.pages} · 无变化连续 {p.no_change_streak} 次 · 稳定起始 {p.stable_since or '—'}\n"
                f"封存 {p.frozen} · 封存后新修订 {p.new_after_freeze} · 批次 #{p.run_id}"
            )
            if p.raw_rows <= 0:
                return f"{p.end_date} · {p.kind_label} · 尚未拉取"
            return f"{p.display_label}\n{tail}"
        return None


class RevisionModel(QAbstractTableModel):
    def __init__(self, rows: list[RevisionRow] | None = None) -> None:
        super().__init__()
        self._rows: list[RevisionRow] = list(rows or [])

    def set_rows(self, rows: list[RevisionRow]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(REVISION_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return REVISION_COLUMNS[section][1]
        if role == Qt.TextAlignmentRole:
            return Qt.AlignCenter
        return None

    @staticmethod
    def _value(row: RevisionRow, key: str) -> Any:
        if key == "old_num":
            return None if row.old_num is None else int(row.old_num)
        if key == "new_num":
            return None if row.new_num is None else int(row.new_num)
        if key == "kind":
            return row.kind_label
        return getattr(row, key, "")

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        key = REVISION_KEYS[index.column()]
        value = self._value(row, key)
        if role == Qt.DisplayRole:
            if key in {"old_num", "new_num"}:
                return "—" if value is None else f"{value:,}"
            return value or "—"
        if role == Qt.TextAlignmentRole:
            if key in {"old_num", "new_num"}:
                return int(Qt.AlignRight | Qt.AlignVCenter)
            if key in {"seq", "ts_code", "old_ann_date", "new_ann_date", "kind"}:
                return int(Qt.AlignCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            if key == "ts_code":
                return QColor("#202124")
            if key == "kind":
                return QColor("#b06000") if row.kind == "conflict" else QColor("#1a73e8")
        if role == Qt.ToolTipRole:
            return (
                f"{row.ts_code} · {row.end_date} · {row.kind_label}\n"
                f"{row.old_ann_date or '—'}：{row.old_num if row.old_num is not None else '空'}"
                f" → {row.new_ann_date or '—'}：{row.new_num if row.new_num is not None else '空'}"
            )
        return None


def _make_table(model: QAbstractTableModel, columns: tuple[tuple[str, str, int], ...]) -> QTableView:
    view = QTableView()
    view.setModel(model)
    view.setAlternatingRowColors(True)
    view.setSelectionBehavior(QAbstractItemView.SelectRows)
    view.setSelectionMode(QAbstractItemView.SingleSelection)
    view.setEditTriggers(QAbstractItemView.NoEditTriggers)
    view.setSortingEnabled(False)
    view.setWordWrap(False)
    view.setTextElideMode(Qt.ElideRight)
    view.verticalHeader().setVisible(False)
    view.horizontalHeader().setHighlightSections(False)
    view.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
    view.horizontalHeader().setStretchLastSection(True)
    for i, (_k, _t, width) in enumerate(columns):
        view.setColumnWidth(i, width)
    return view


class RevisionDialog(QDialog):
    """修订日志列表（只读）。"""

    def __init__(self, end_date: str, rows: list[RevisionRow], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"修订日志 · {end_date}")
        self.resize(820, 460)
        self._rows = list(rows)
        self.model = RevisionModel(self._rows)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)
        info = QLabel(
            f"{end_date} · 共 {len(self._rows)} 条值变更记录"
            f"（fill_null 空值补数 / revise 数值修订 / conflict 同日冲突；同值重复公告不记）"
        )
        info.setObjectName("hint")
        layout.addWidget(info)
        self.table = _make_table(self.model, REVISION_COLUMNS)
        layout.addWidget(self.table, 1)
        row = QHBoxLayout()
        row.addStretch(1)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.accept)
        row.addWidget(btn_close)
        layout.addLayout(row)


class HolderPeriodDialog(QDialog):
    """报告期管理：唯一修改封存状态/查看修订日志的入口。"""

    periods_changed = Signal()

    def __init__(self, store: HolderNumStore, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._store = store
        self._periods: list[PeriodInfo] = []
        self._busy = False
        self._threads: list[Any] = []
        self._workers: list[Any] = []
        self._pending_end = ""
        self._last_result: Any = None
        self._last_revisions: list[RevisionRow] = []

        self.setWindowTitle("报告期管理 · 股东户数")
        self.resize(1040, 560)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self.lb_info = QLabel("")
        self.lb_info.setObjectName("hint")
        layout.addWidget(self.lb_info)

        self.model = PeriodModel()
        self.table = _make_table(self.model, PERIOD_COLUMNS)
        self.table.selectionModel().currentRowChanged.connect(self._on_row_changed)
        layout.addWidget(self.table, 1)

        self.lb_hint = QLabel("")
        self.lb_hint.setObjectName("hint")
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        layout.addWidget(self.lb_hint)

        row = QHBoxLayout()
        row.setSpacing(8)
        note = QLabel("拉取/刷新走 Tushare · 封存后不参与自动刷新 · 手动刷新发现新修订会标「已封存·有修订」")
        note.setObjectName("hint")
        row.addWidget(note)
        row.addStretch(1)
        self.btn_fetch = QPushButton("拉取该期")
        self.btn_fetch.setObjectName("primary")
        self.btn_fetch.setToolTip("拉取/刷新所选期次（每期约 1–2 个请求，分页防截断）\n幂等：原始公告只增不删，当前值自动重建")
        self.btn_fetch.clicked.connect(self._on_fetch)
        self.btn_freeze = QPushButton("封存")
        self.btn_freeze.setToolTip("封存后不参与自动刷新；重开回到「采集中」并清空无变化计数")
        self.btn_freeze.clicked.connect(self._on_toggle_freeze)
        self.btn_revisions = QPushButton("修订日志")
        self.btn_revisions.setToolTip("查看所选期次的值变更审计（空值补数 / 数值修订 / 同日冲突）")
        self.btn_revisions.clicked.connect(self._on_revisions)
        self.btn_refresh = QPushButton("刷新列表")
        self.btn_refresh.setToolTip("重新读取本地期次列表（零请求）")
        self.btn_refresh.clicked.connect(self._on_refresh)
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self._on_close)
        for btn in (
            self.btn_fetch, self.btn_freeze, self.btn_revisions, self.btn_refresh, self.btn_close
        ):
            row.addWidget(btn)
        layout.addLayout(row)

        self.reload()

    # ---------------- 数据 ----------------
    def _selected(self) -> PeriodInfo | None:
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
        cur = self._selected()
        selected = keep_end if keep_end is not None else (cur.end_date if cur is not None else "")
        self._periods = self._store.list_periods()
        self.model.set_periods(self._periods)
        target = -1
        if selected:
            target = next((i for i, p in enumerate(self._periods) if p.end_date == selected), -1)
        if target < 0:
            # 默认停在最近一个已拉取期次；全未拉取时才落到最新季末
            target = next((i for i, p in enumerate(self._periods) if p.raw_rows > 0), 0)
        self._select_row(target)
        fetched = sum(1 for p in self._periods if p.raw_rows > 0)
        self.lb_info.setText(
            f"共 {len(self._periods)} 个期次 · 已拉取 {fetched} 期 · "
            f"默认对比对只取「已稳定/已封存且沪深覆盖 ≥80%」的季末"
        )
        self._sync_buttons()

    def _set_hint(self, text: str) -> None:
        self.lb_hint.setText(clip(text, 140))
        self.lb_hint.setToolTip(str(text))

    def _on_row_changed(self, *_args) -> None:
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        p = self._selected()
        has = p is not None and not self._busy
        self.btn_fetch.setEnabled(has)
        self.btn_freeze.setEnabled(has and p is not None and p.raw_rows > 0)
        self.btn_revisions.setEnabled(has and p is not None and p.raw_rows > 0)
        self.btn_refresh.setEnabled(not self._busy)
        self.btn_close.setEnabled(not self._busy)
        if p is not None:
            self.btn_freeze.setText("重开" if p.state == rp.STATE_FROZEN else "封存")
            self.btn_fetch.setText("刷新该期" if p.raw_rows > 0 else "拉取该期")

    # ---------------- 后台线程 ----------------
    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._sync_buttons()

    def _run_worker(self, worker, on_done, on_failed) -> None:
        from PySide6.QtCore import QThread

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
        if self._busy:
            return
        p = self._selected()
        if p is None:
            self._set_hint("请先选择一个期次")
            return
        end = p.end_date
        self._pending_end = end
        self._set_busy(True)
        self._set_hint(f"正在拉取 {end} 的股东户数（约 1–2 个请求，自动翻页）…")
        worker = HolderFetchWorker(str(self._store.path), [end])
        worker.progress.connect(self._set_hint)
        self._run_worker(worker, self._on_fetch_done, self._on_fetch_failed)

    def _on_fetch_done(self, results: list[Any]) -> None:
        self._set_busy(False)
        end = self._pending_end
        self._last_result = results[0] if results else None
        self.reload(keep_end=end)
        self.periods_changed.emit()
        if self._last_result is not None:
            self._set_hint(self._last_result.summary)
        else:
            self._set_hint(f"{end} 拉取完成")

    def _on_fetch_failed(self, msg: str) -> None:
        self._set_busy(False)
        end = self._pending_end
        self.reload(keep_end=end)
        text = friendly_error(msg)
        self._set_hint(f"{end} 拉取失败 · {text}")
        log.warning("报告期 %s 拉取失败 · %s", end, msg)

    def _on_refresh(self) -> None:
        self.reload()
        self._set_hint("已刷新期次列表（本地读取，零请求）")

    def _on_toggle_freeze(self) -> None:
        if self._busy:
            return
        p = self._selected()
        if p is None:
            self._set_hint("请先选择一个期次")
            return
        if p.raw_rows <= 0:
            self._set_hint(f"{p.end_date} 尚未拉取，无法封存")
            return
        was_frozen = p.state == rp.STATE_FROZEN
        ok = self._store.set_frozen(p.end_date, not was_frozen)
        self.reload(keep_end=p.end_date)
        if not ok:
            self._set_hint(f"{p.end_date} 没有期次统计记录，无法修改封存状态")
            return
        self.periods_changed.emit()
        if was_frozen:
            self._set_hint(f"{p.end_date} 已重开 · 回到采集中，可重新刷新")
        else:
            self._set_hint(
                f"{p.end_date} 已封存 · 不参与自动刷新；手动刷新发现新修订会标「已封存·有修订」"
            )

    def _on_revisions(self) -> None:
        p = self._selected()
        if p is None:
            self._set_hint("请先选择一个期次")
            return
        if p.raw_rows <= 0:
            self._set_hint(f"{p.end_date} 尚未拉取，暂无修订记录")
            return
        rows = self._store.revisions(p.end_date, limit=200)
        self._last_revisions = rows
        if not rows:
            self._set_hint(f"{p.end_date} 暂无修订记录（同值重复公告不记修订）")
            QMessageBox.information(
                self, "修订日志",
                f"{p.end_date} 暂无修订记录。\n同值重复公告只计版本数，不记修订。",
            )
            return
        dlg = RevisionDialog(p.end_date, rows, self)
        dlg.exec()

    def _on_close(self) -> None:
        if self._busy:
            self._set_hint("拉取进行中，完成后再关闭")
            return
        self.accept()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._busy:
            self._set_hint("拉取进行中，完成后再关闭")
            event.ignore()
            return
        super().closeEvent(event)

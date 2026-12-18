"""跨股 → 股东持仓明细弹窗（docs/33 §10.5.5）。

只读展示某股东在「本期 / 对比期」各自进入十大股东（或十大流通股东）的股票明细；
名称与行业由 ``core.top10_holder.holder_detail`` 从 ``SwMap`` 现取，缺失显示 ``—``。
不 import ``ui.holder_period_dialog``：自带局部 ``_make_table`` 与格式化小函数。
"""
from __future__ import annotations

from typing import Sequence

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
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

from core.top10_holder import (
    STATE_ADD,
    STATE_CUT,
    STATE_EXIT,
    STATE_FLAT,
    STATE_NEW,
    STATE_NONE,
    HolderDetailRow,
)

#: 明细列：(键, 标题, 宽度)。合计 908px，对话框 1040px 内无横向滚动。
DETAIL_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("code", "代码", 68),
    ("name", "名称", 88),
    ("state", "变动状态", 84),
    ("cur_amount", "本期持股(股)", 104),
    ("prev_amount", "上期持股(股)", 104),
    ("hold_ratio", "持股比例%", 80),
    ("hold_float_ratio", "流通持股%", 88),
    ("change_amount", "较上期变动(股)", 104),
    ("l1_name", "一级行业", 88),
    ("l2_name", "二级行业", 100),
)
DETAIL_KEYS = [c[0] for c in DETAIL_COLUMNS]

# 颜色与单股视角同一套 hex（来源 ui/holders_page.py；不跨页 import）
RED_HEX = "#c62828"
GREEN_HEX = "#2e7d32"
FLAT_HEX = "#5f6368"
MUTED_HEX = "#9aa0a6"
WARN_HEX = "#b06000"

RED = QColor(RED_HEX)
GREEN = QColor(GREEN_HEX)
FLAT = QColor(FLAT_HEX)
MUTED = QColor(MUTED_HEX)
WARN = QColor(WARN_HEX)

_NUM_KEYS = {"cur_amount", "prev_amount", "change_amount"}
_PCT_KEYS = {"hold_ratio", "hold_float_ratio"}
_STATE_COLORS = {
    STATE_NEW: RED,
    STATE_ADD: RED,
    STATE_CUT: GREEN,
    STATE_EXIT: GREEN,
    STATE_FLAT: FLAT,
    STATE_NONE: MUTED,
}


def fmt_int(value: float | None) -> str:
    return "—" if value is None else f"{int(round(value)):,}"


def fmt_signed(value: float | None) -> str:
    if value is None:
        return "—"
    v = int(round(value))
    return f"+{v:,}" if v > 0 else f"{v:,}"


def fmt_pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f}"


def detail_display_text(row: HolderDetailRow, key: str) -> str:
    if key == "code":
        return row.code or "—"
    if key == "name":
        return row.name or "—"
    if key == "state":
        return row.state or "—"
    if key in _NUM_KEYS:
        v = getattr(row, key)
        return fmt_signed(v) if key == "change_amount" else fmt_int(v)
    if key in _PCT_KEYS:
        return fmt_pct(getattr(row, key))
    if key == "l1_name":
        return row.l1_name or "—"
    if key == "l2_name":
        return row.l2_name or "—"
    return str(getattr(row, key, "") or "")


def detail_export_cell(row: HolderDetailRow, key: str) -> str:
    """CSV/复制用：无千分位、无 %、无 + 号、缺失留空。"""
    v = getattr(row, key, None)
    if key in _NUM_KEYS:
        return "" if v is None else str(int(round(float(v))))
    if key in _PCT_KEYS:
        return "" if v is None else f"{float(v):.2f}"
    return str(v or "")


def detail_foreground(row: HolderDetailRow, key: str) -> QColor | None:
    if key == "state":
        return _STATE_COLORS.get(row.state, MUTED)
    if key == "note":
        return WARN if row.note else None
    if key in _NUM_KEYS:
        if key == "cur_amount" and (row.state == STATE_EXIT or row.cur_amount is None):
            return MUTED
        if key == "change_amount" and row.state in (STATE_NEW, STATE_ADD):
            return RED
        if key == "change_amount" and row.state in (STATE_CUT, STATE_EXIT):
            return GREEN
        if getattr(row, key) is None:
            return MUTED
        return None
    if key in _PCT_KEYS:
        return MUTED if getattr(row, key) is None else None
    if key in {"name", "l1_name", "l2_name"}:
        return MUTED if not getattr(row, key) else None
    return None


class HolderDetailModel(QAbstractTableModel):
    """明细表模型（静态排序：调用方已按本期持股降序、缺失垫底）。"""

    def __init__(self, rows: Sequence[HolderDetailRow] | None = None) -> None:
        super().__init__()
        self._rows: list[HolderDetailRow] = list(rows or [])

    def set_rows(self, rows: Sequence[HolderDetailRow]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def row_at(self, row: int) -> HolderDetailRow | None:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(DETAIL_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole:
            if orientation == Qt.Horizontal:
                return DETAIL_COLUMNS[section][1]
            return str(section + 1)
        if role == Qt.TextAlignmentRole:
            return Qt.AlignCenter
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        key = DETAIL_KEYS[index.column()]
        if role == Qt.DisplayRole:
            return detail_display_text(row, key)
        if role == Qt.TextAlignmentRole:
            if key in _NUM_KEYS or key in _PCT_KEYS:
                return int(Qt.AlignRight | Qt.AlignVCenter)
            if key == "code":
                return int(Qt.AlignCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            return detail_foreground(row, key)
        if role == Qt.ToolTipRole:
            if key == "code":
                return detail_code_tip(row)
            if key in {"name", "state"} and row.note:
                return row.note
            if key == "change_amount" and row.prev_amount is not None:
                return (
                    f"上期 {fmt_int(row.prev_amount)} → 本期 {fmt_int(row.cur_amount)}"
                    f" · 变动 {fmt_signed(row.change_amount)}"
                )
        return None


def detail_code_tip(row: HolderDetailRow) -> str:
    """代码列 tooltip：带后缀代码 + 变动状态 + 备注。"""
    return f"{row.ts_code} · {row.state}" + (f" · {row.note}" if row.note else "")


def _make_table(model: QAbstractTableModel) -> QTableView:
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
    for i, (_k, _t, width) in enumerate(DETAIL_COLUMNS):
        view.setColumnWidth(i, width)
    return view


def summary_text(
    rows: Sequence[HolderDetailRow],
    *,
    sample_text: str = "",
    cur_end: str = "",
    prev_end: str = "",
) -> str:
    """弹窗顶部提示：样本口径 + 持仓合计 + 变动分布 + 备注数。"""
    if not rows:
        return "该股东在所选期次没有明细数据"
    cur_vals = [r.cur_amount for r in rows if r.cur_amount is not None]
    total_cur = sum(cur_vals) if cur_vals else None
    chg_vals = [r.change_amount for r in rows if r.change_amount is not None]
    total_chg = sum(chg_vals) if chg_vals else None
    new_n = sum(1 for r in rows if r.state == STATE_NEW)
    add_n = sum(1 for r in rows if r.state == STATE_ADD)
    cut_n = sum(1 for r in rows if r.state == STATE_CUT)
    exit_n = sum(1 for r in rows if r.state == STATE_EXIT)
    note_n = sum(1 for r in rows if r.note)
    bits: list[str] = []
    if sample_text:
        bits.append(sample_text)
    span = f"{cur_end} vs {prev_end}" if prev_end else cur_end
    if span:
        bits.append(span)
    bits.append(f"共 {len(rows)} 只")
    bits.append(f"合计持股 {fmt_int(total_cur)} 股")
    if prev_end:
        bits.append(f"较上期 {fmt_signed(total_chg)}")
        bits.append(f"新进 {new_n} / 增持 {add_n} / 减持 {cut_n} / 退出 {exit_n}")
    if note_n:
        bits.append(f"含备注 {note_n} 只（悬停查看；同名重复可在单股视角手工合并）")
    return " · ".join(bits)


class HolderDetailDialog(QDialog):
    """股东持仓明细（只读）。"""

    def __init__(
        self,
        holder_name: str,
        rows: Sequence[HolderDetailRow],
        *,
        cur_end: str = "",
        prev_end: str = "",
        sample_text: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.holder_name = holder_name
        self.cur_end = cur_end
        self.prev_end = prev_end
        self.sample_text = sample_text
        self._rows = list(rows)
        span = f"{cur_end} vs {prev_end}" if prev_end else cur_end
        self.setWindowTitle(
            f"股东持仓明细 · {holder_name}" + (f" · {span}" if span else "")
        )
        self.resize(1040, 560)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        text = summary_text(
            self._rows, sample_text=sample_text, cur_end=cur_end, prev_end=prev_end
        )
        self.lb_hint = QLabel(text)
        self.lb_hint.setObjectName("hint")
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        self.lb_hint.setWordWrap(False)
        self.lb_hint.setToolTip(text)
        layout.addWidget(self.lb_hint)

        self.model = HolderDetailModel(self._rows)
        self.table = _make_table(self.model)
        layout.addWidget(self.table, 1)

        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.lb_note = QLabel("行业来自本地申万映射表 · 名次为在该股榜单内的名次 · 缺失显示 —")
        self.lb_note.setObjectName("hint")
        bottom.addWidget(self.lb_note)
        bottom.addStretch(1)
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.accept)
        bottom.addWidget(self.btn_close)
        layout.addLayout(bottom)

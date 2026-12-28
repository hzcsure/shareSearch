"""股东户数变化页：两期「股东户数」对比榜单（筹码集中 / 分散视角）。

数据来自 `core.holder_num` 的三层模型（docs/32）：原始公告只增不删 → 当前口径按
``ann_date`` 取最新非空值 → 修订写审计日志；本页只读物化后的两期当前值，**不联网**
除非点【拉取数据】。

页面分两行条件：
* 行 1：报告期 / 对比期（下拉，默认 `default_pair()` 或最近两期已拉取）+
  【拉取数据】【读取本地】【报告期管理】；
* 行 2：关键词 / 申万一级与二级联动 / 户数变化方向 / 变化率区间 / 排除异常值 / 重置。

筛选均为内存过滤、即时生效（覆盖式：结果 = 两期对比快照 × 当前全部条件）；改期次
才重新读本地库。颜色口径（docs/31 §3.2 推荐）：**户数减少 = 红（筹码集中）、
户数增加 = 绿（筹码分散）**，与个股涨跌红绿同色但方向语义不同，页面 tooltip 写明。
"""
from __future__ import annotations

import csv
import time
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from core import report_period as rp
from core.applog import get_logger
from core.holder_num import HolderChangeRow, HolderNumStore, PeriodInfo
from core.swmap import get_map
from ui.stock_quote import add_quote_action, open_stock_quote
from ui.table_page import PageSplitter, TablePage, clip, friendly_error

log = get_logger("holders")

PAGE_SIZES = ["50", "100", "200", "500", "全部"]
HINT_LIMIT = 126

EMPTY_TEXT = "本地暂无股东户数数据 · 选好期次后点【拉取数据】获取（最近两期约 4 个请求）"
NO_MATCH_TEXT = "无匹配个股 · 放宽条件或点【重置】"

#: 列定义：(键, 标题, 宽度)。合计 960px，落在 1006px 视口内（无横向滚动）。
COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("code", "代码", 68),
    ("name", "名称", 84),
    ("cur_num", "股东户数", 90),
    ("prev_num", "上期户数", 90),
    ("change_num", "增减户数", 88),
    ("pct", "变化率%", 82),
    ("end_date", "截止日", 86),
    ("ann_date", "公告日", 86),
    ("l1", "一级行业", 90),
    ("l2", "二级行业", 104),
    ("note", "备注", 92),
)
COL_KEYS = [c[0] for c in COLUMNS]
NUM_KEYS = {"cur_num", "prev_num", "change_num", "pct"}

#: 排序键 → 行属性（``pct``/``change_num`` 缺失时由基类恒置底）
SORT_ATTR = {
    "code": "code", "name": "name",
    "cur_num": "cur_num", "prev_num": "prev_num",
    "change_num": "change_num", "pct": "pct",
    "end_date": "end_date", "ann_date": "cur_ann_date",
    "l1": "l1_name", "l2": "l2_name", "note": "note",
}

#: 颜色：户数减少 = 红（筹码集中），增加 = 绿（分散）。与 docs/31 §3.2 推荐一致。
DOWN_RED_HEX = "#c62828"
UP_GREEN_HEX = "#2e7d32"
FLAT_HEX = "#5f6368"
MUTED_HEX = "#9aa0a6"
WARN_HEX = "#b06000"

DOWN = QColor(DOWN_RED_HEX)
UP = QColor(UP_GREEN_HEX)
FLAT = QColor(FLAT_HEX)
MUTED = QColor(MUTED_HEX)
WARN = QColor(WARN_HEX)

DIRECTION_LABELS = {"": "全部", "down": "减少", "up": "增加", "flat": "持平"}


# ---------------------------------------------------------------- 展示/导出纯函数
def fmt_int(value: int | None) -> str:
    return "—" if value is None else f"{int(value):,}"


def fmt_signed(value: int | None) -> str:
    if value is None:
        return "—"
    v = int(value)
    return f"+{v:,}" if v > 0 else f"{v:,}"


def fmt_pct(value: float | None) -> str:
    if value is None:
        return "—"
    if value > 0:
        return f"+{value:.2f}%"
    if value < 0:
        return f"{value:.2f}%"
    return "0.00%"


def holder_display_text(row: HolderChangeRow, key: str) -> str:
    if key == "code":
        return row.code
    if key == "name":
        return row.name or "—"
    if key == "cur_num":
        return fmt_int(row.cur_num)
    if key == "prev_num":
        return fmt_int(row.prev_num)
    if key == "change_num":
        return fmt_signed(row.change_num)
    if key == "pct":
        return fmt_pct(row.pct)
    if key == "end_date":
        return row.end_date or "—"
    if key == "ann_date":
        return row.cur_ann_date or "—"
    if key == "l1":
        return row.l1_name or "—"
    if key == "l2":
        return row.l2_name or "—"
    if key == "note":
        return row.note or ""
    return str(getattr(row, key, "") or "")


def holder_export_cell(row: HolderChangeRow, key: str) -> str:
    """CSV 导出单元格：数值列不带千分位/百分号，缺失留空（便于回读）。"""
    if key == "cur_num":
        return "" if row.cur_num is None else str(int(row.cur_num))
    if key == "prev_num":
        return "" if row.prev_num is None else str(int(row.prev_num))
    if key == "change_num":
        return "" if row.change_num is None else str(int(row.change_num))
    if key == "pct":
        return "" if row.pct is None else f"{row.pct:.2f}"
    if key == "name":
        return row.name or ""
    if key == "end_date":
        return row.end_date or ""
    if key == "ann_date":
        return row.cur_ann_date or ""
    if key == "l1":
        return row.l1_name or ""
    if key == "l2":
        return row.l2_name or ""
    if key == "note":
        return row.note or ""
    return row.code


def period_warning_text(cur: PeriodInfo | None, prev: PeriodInfo | None) -> str:
    """期次状态 → 警示文案（docs/32 §7）。只对已拉取且有数据的期次提示。"""
    bits: list[str] = []
    for p in (cur, prev):
        if p is None or p.raw_rows <= 0:
            continue
        if p.kind == rp.KIND_PARTIAL:
            msg = f"{p.end_date} 为部分披露，不建议横向对比"
            if msg not in bits:
                bits.append(msg)
            continue
        if p.state == rp.STATE_COLLECTING:
            msg = f"{p.end_date} 披露中，对比结果暂不稳定"
            if msg not in bits:
                bits.append(msg)
        if p.state == rp.STATE_FROZEN and p.new_after_freeze:
            msg = f"{p.end_date} 已封存 · 发现新修订，请查看修订日志"
            if msg not in bits:
                bits.append(msg)
    return "；".join(bits)


# ---------------------------------------------------------------- 筛选条件
@dataclass
class HolderCriteria:
    """本页筛选条件（纯内存，覆盖式）。默认「排除异常值」是视图默认口径，不写入 label。"""

    l1_code: str = ""
    l2_code: str = ""
    l1_name: str = ""
    l2_name: str = ""
    direction: str = ""             # "" 全部 / down 减少 / up 增加 / flat 持平
    pct_min: float | None = None    # %，闭区间
    pct_max: float | None = None
    exclude_abnormal: bool = True
    keyword: str = ""

    def is_noop(self) -> bool:
        return not (
            self.l1_code or self.l2_code or self.direction or self.keyword
            or self.pct_min is not None or self.pct_max is not None
            or not self.exclude_abnormal
        )

    def match(self, row: HolderChangeRow) -> bool:
        if self.l1_code and row.l1_code != self.l1_code:
            return False
        if self.l2_code and row.l2_code != self.l2_code:
            return False
        change = row.change_num
        if self.direction == "down" and not (change is not None and change < 0):
            return False
        if self.direction == "up" and not (change is not None and change > 0):
            return False
        if self.direction == "flat" and change != 0:
            return False
        if self.pct_min is not None and (row.pct is None or row.pct < self.pct_min):
            return False
        if self.pct_max is not None and (row.pct is None or row.pct > self.pct_max):
            return False
        if self.exclude_abnormal and row.abnormal:
            return False
        if self.keyword:
            kw = self.keyword.lower()
            if kw not in row.code.lower() and kw not in (row.name or "").lower():
                return False
        return True

    def label(self) -> str:
        parts: list[str] = []
        if self.l1_name:
            parts.append(self.l1_name)
        if self.l2_name:
            parts.append(self.l2_name)
        if self.direction:
            parts.append(DIRECTION_LABELS.get(self.direction, self.direction))
        if self.pct_min is not None or self.pct_max is not None:
            if self.pct_min is not None and self.pct_max is not None:
                parts.append(f"变化率 {self.pct_min:g}%~{self.pct_max:g}%")
            elif self.pct_min is not None:
                parts.append(f"变化率 ≥{self.pct_min:g}%")
            else:
                parts.append(f"变化率 ≤{self.pct_max:g}%")
        if self.keyword:
            parts.append(f"含「{self.keyword}」")
        if not self.exclude_abnormal:
            parts.append("含异常值")
        return " · ".join(parts)


# ---------------------------------------------------------------- 表格模型
class HolderModel(QAbstractTableModel):
    def __init__(self) -> None:
        super().__init__()
        self._rows: list[HolderChangeRow] = []
        self._offset = 0

    def set_rows(self, rows: list[HolderChangeRow], offset: int = 0) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self._offset = int(offset)
        self.endResetModel()

    def row_at(self, index: int) -> HolderChangeRow | None:
        if 0 <= index < len(self._rows):
            return self._rows[index]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole:
            if orientation == Qt.Horizontal:
                return COLUMNS[section][1]
            return str(self._offset + section + 1)
        if role == Qt.TextAlignmentRole:
            return Qt.AlignCenter
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        key = COL_KEYS[index.column()]
        if role == Qt.DisplayRole:
            return holder_display_text(row, key)
        if role == Qt.TextAlignmentRole:
            if key in NUM_KEYS:
                return int(Qt.AlignRight | Qt.AlignVCenter)
            if key in {"code", "end_date", "ann_date"}:
                return int(Qt.AlignCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            if key in {"change_num", "pct"}:
                if row.change_num is None:
                    return MUTED
                if row.change_num < 0:
                    return DOWN
                if row.change_num > 0:
                    return UP
                return FLAT
            if key in {"cur_num", "prev_num"} and getattr(row, key) is None:
                return MUTED
            if key in {"l1", "l2"} and not getattr(row, "l1_name" if key == "l1" else "l2_name"):
                return MUTED
            if key == "note" and row.abnormal:
                return WARN
        if role == Qt.ToolTipRole:
            if key == "code":
                return (
                    f"{row.ts_code} · 本期公告 {row.cur_ann_date or '—'} · "
                    f"上期公告 {row.prev_ann_date or '—'}"
                )
            if key == "note" and row.note:
                return row.note
            if key in {"change_num", "pct"} and row.change_num is not None:
                return (
                    f"{fmt_signed(row.change_num)} 户 · {fmt_pct(row.pct)}"
                    f"（上期 {fmt_int(row.prev_num)} → 本期 {fmt_int(row.cur_num)}）"
                )
            if key in {"cur_num", "prev_num"}:
                return f"{row.end_date}：{fmt_int(getattr(row, key))}"
        return None


# ---------------------------------------------------------------- 后台线程
class HolderFetchWorker(QObject):
    """拉取一个或多个报告期（逐期入库）。本页唯一联网入口。"""

    done = Signal(object)    # list[IngestResult]
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, path: str, ends: list[str], fetcher=None) -> None:
        super().__init__()
        self._path = str(path)
        self._ends = list(ends)
        self._fetcher = fetcher

    def run(self) -> None:
        total = len(self._ends)
        try:
            store = HolderNumStore(self._path)
            results = []
            for i, end in enumerate(self._ends, 1):
                self.progress.emit(f"拉取股东户数 {end} · 第 {i}/{total} 期")
                results.append(store.ingest_period(end, fetcher=self._fetcher))
            self.done.emit(results)
        except Exception as exc:  # noqa: BLE001 —— 槽函数异常不走 sys.excepthook
            log.exception("股东户数拉取失败")
            self.failed.emit(str(exc))


def default_store() -> HolderNumStore:
    """页面默认库（自检会替换为临时库，绝不碰真实 data/rating.db）。"""
    return HolderNumStore()


# ---------------------------------------------------------------- 页面
class HoldersPage(TablePage):
    #: 跨页刷新广播（docs/46 C1）：本页拉取成功后发自身 op_id
    data_changed = Signal(str)

    PAGE_SIZES = PAGE_SIZES
    HINT_LIMIT = HINT_LIMIT
    DEFAULT_SORT = "pct"
    DEFAULT_SORT_ATTR = "pct"
    SORT_ATTR = SORT_ATTR
    COL_KEYS = COL_KEYS
    ROW_UNIT = "只"
    EMPTY_STAT = "本地暂无数据 · 等待拉取或读库"

    def __init__(self, store: HolderNumStore | None = None) -> None:
        super().__init__()
        self._init_page_state()
        self._sort_key = "pct"
        self._sort_desc = False            # 默认变化率升序：户数减少幅度最大在前
        self._store = store or default_store()
        self._periods: list[PeriodInfo] = []
        self._period_map: dict[str, PeriodInfo] = {}
        self._cur_end = ""
        self._prev_end = ""
        self._criteria = HolderCriteria()
        self._pending_pair: tuple[str, str] = ("", "")
        self._suspend = False
        self._l1_options: list[tuple[str, str]] = []

        self.split = PageSplitter(self)
        self.split.setObjectName("vsplit")
        self.split.setHandleWidth(10)
        self.split.setChildrenCollapsible(False)
        self.panel = self._build_control_panel()
        self.output = self._build_output_panel()
        self.split.addWidget(self.panel)
        self.split.addWidget(self.output)
        self.split.setStretchFactor(0, 0)
        self.split.setStretchFactor(1, 1)
        self.split.setCollapsible(0, True)
        self.split.setCollapsible(1, False)
        self.split.handle_double_clicked.connect(self.toggle_panel_fold)
        self.split.splitterMoved.connect(self._on_split_moved)
        self._panel_h = self.panel.sizeHint().height()

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(0)
        root.addWidget(self.split)

        self._load_l1_options()
        self._reload_from_local()

    # ---------------- 状态信号 ----------------
    def status_payload(self) -> dict:
        crit = self._criteria.label() if self._criteria else ""
        pair = f"{self._cur_end} vs {self._prev_end}" if self._cur_end and self._prev_end else self._cur_end
        return {
            "label": "股东户数",
            "snap_at": pair,
            "rows": len(self._rows_all),
            "hits": len(self._rows_filtered),
            "criteria": crit,
        }

    # ---------------- 面板 ----------------
    def _build_control_panel(self) -> QWidget:
        box = QFrame()
        box.setObjectName("panel")
        outer = QVBoxLayout(box)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(self._label("报告期"))
        self.cb_cur = QComboBox()
        self.cb_cur.setFixedWidth(280)
        self.cb_cur.setToolTip(
            "本期报告期（来自本地库已入库期次）\n"
            "文案：期次 · 类型 · 状态 · 覆盖；未拉取的近期季末也可选，点【拉取数据】获取"
        )
        self.cb_cur.currentIndexChanged.connect(lambda _i: self._on_period_changed("cur"))
        row1.addWidget(self.cb_cur)

        row1.addWidget(self._label("对比期"))
        self.cb_prev = QComboBox()
        self.cb_prev.setFixedWidth(280)
        self.cb_prev.setToolTip("对比期（上期）· 与本期相同的期次会被自动让开")
        self.cb_prev.currentIndexChanged.connect(lambda _i: self._on_period_changed("prev"))
        row1.addWidget(self.cb_prev)
        row1.addStretch(1)

        self.btn_fetch = QPushButton("拉取数据")
        self.btn_fetch.setObjectName("primary")
        self.btn_fetch.setToolTip(
            "联网拉取所选「报告期 + 对比期」的股东户数（每期 1–2 次请求，约 4 请求）\n"
            "幂等入库：原始公告只增不删，当前口径自动重建；修订记入审计日志\n"
            "不自动联网，必须点本按钮"
        )
        self.btn_fetch.clicked.connect(self.run_fetch)
        self.btn_read = QPushButton("读取本地")
        self.btn_read.setToolTip("只用本地库重建两期对比视图（零请求）")
        self.btn_read.clicked.connect(self.read_local)
        self.btn_periods = QPushButton("报告期管理")
        self.btn_periods.setToolTip(
            "去【报告期管理】页：查看期次状态、拉取/刷新、封存/重开、修订日志（自动选中当前报告期）"
        )
        self.btn_periods.clicked.connect(self.open_period_dialog)
        row1.addWidget(self.btn_fetch)
        row1.addWidget(self.btn_read)
        row1.addWidget(self.btn_periods)
        outer.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        row2.addWidget(self._label("关键词"))
        self.ed_kw = QLineEdit()
        self.ed_kw.setPlaceholderText("代码 / 名称")
        self.ed_kw.setFixedWidth(96)
        self.ed_kw.setToolTip("按代码或名称模糊匹配（内存过滤）")
        self.ed_kw.textChanged.connect(self._apply_filters)
        row2.addWidget(self.ed_kw)

        row2.addSpacing(6)
        row2.addWidget(self._label("一级"))
        self.cb_l1 = QComboBox()
        self.cb_l1.setFixedWidth(104)
        self.cb_l1.setToolTip("申万一级行业（本地映射表，零请求）")
        self.cb_l1.currentIndexChanged.connect(self._on_l1_changed)
        row2.addWidget(self.cb_l1)

        row2.addWidget(self._label("二级"))
        self.cb_l2 = QComboBox()
        self.cb_l2.setFixedWidth(104)
        self.cb_l2.setToolTip("申万二级行业，随一级联动收敛")
        self.cb_l2.currentIndexChanged.connect(self._apply_filters)
        row2.addWidget(self.cb_l2)

        row2.addSpacing(6)
        row2.addWidget(self._label("户数变化"))
        self.cb_dir = QComboBox()
        for text, value in (("全部", ""), ("减少", "down"), ("增加", "up"), ("持平", "flat")):
            self.cb_dir.addItem(text, value)
        self.cb_dir.setFixedWidth(76)
        self.cb_dir.setToolTip("按 本期户数 − 上期户数 的符号过滤（缺失不算持平）")
        self.cb_dir.currentIndexChanged.connect(self._apply_filters)
        row2.addWidget(self.cb_dir)

        row2.addSpacing(6)
        row2.addWidget(self._label("变化率%"))
        self.ed_pct_min = self._num_edit("下限")
        self.ed_pct_max = self._num_edit("上限")
        row2.addWidget(self.ed_pct_min)
        row2.addWidget(self._dash())
        row2.addWidget(self.ed_pct_max)
        row2.addWidget(self._label("%"))

        row2.addSpacing(6)
        self.chk_excl = QCheckBox("排除异常值")
        self.chk_excl.setChecked(True)
        self.chk_excl.setToolTip(
            "默认勾选：剔除本期/上期缺失、上期 <100 户、|变化率| >100% 的新股/异常标的\n"
            "取消勾选则保留并标「异常」，仍参与排序"
        )
        self.chk_excl.toggled.connect(self._apply_filters)
        row2.addWidget(self.chk_excl)

        row2.addStretch(1)
        self.btn_reset = QPushButton("重置")
        self.btn_reset.setToolTip("恢复默认条件（全部行业 / 全部方向 / 不限变化率 / 排除异常值 / 清空关键词）")
        self.btn_reset.clicked.connect(self.reset_filters)
        row2.addWidget(self.btn_reset)
        outer.addLayout(row2)

        self.lb_hint = QLabel(EMPTY_TEXT)
        self.lb_hint.setObjectName("hint")
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        self.lb_hint.setWordWrap(False)
        self.lb_warn = QLabel("")
        self.lb_warn.setObjectName("warnHint")
        self.lb_warn.setVisible(False)
        hint_row = QHBoxLayout()
        hint_row.setContentsMargins(0, 0, 0, 0)
        hint_row.setSpacing(8)
        hint_row.addWidget(self.lb_hint, 1)
        hint_row.addWidget(self.lb_warn)
        outer.addLayout(hint_row)
        outer.addStretch(1)
        return box

    def _num_edit(self, placeholder: str) -> QLineEdit:
        edit = QLineEdit()
        edit.setFixedWidth(54)
        edit.setPlaceholderText(placeholder)
        edit.setToolTip("变化率区间（%，闭区间）；留空即不限该端")
        edit.textChanged.connect(self._apply_filters)
        return edit

    @staticmethod
    def _label(text: str) -> QLabel:
        lb = QLabel(text)
        lb.setObjectName("fieldLabel")
        return lb

    @staticmethod
    def _dash() -> QLabel:
        return QLabel("–")

    def _load_l1_options(self) -> None:
        self.cb_l1.blockSignals(True)
        self.cb_l1.clear()
        self.cb_l1.addItem("全部", "")
        try:
            mp = get_map()
            self._l1_options = mp.l1_options()
            for name, code in self._l1_options:
                self.cb_l1.addItem(name, code)
        except Exception as exc:  # noqa: BLE001 —— 映射表缺失不阻断页面
            log.warning("一级行业选项加载失败：%s", exc)
        self.cb_l1.blockSignals(False)
        self._rebuild_l2_combo()

    def _on_l1_changed(self) -> None:
        self._rebuild_l2_combo()
        self._apply_filters()

    def _rebuild_l2_combo(self, keep: str = "") -> None:
        want = keep or (self.cb_l2.currentData() or "")
        self.cb_l2.blockSignals(True)
        self.cb_l2.clear()
        self.cb_l2.addItem("全部", "")
        l1_code = self.cb_l1.currentData() or ""
        try:
            for name, code in get_map().l2_options(l1_code, with_count=False):
                self.cb_l2.addItem(name, code)
        except Exception as exc:  # noqa: BLE001
            log.warning("二级行业选项加载失败：%s", exc)
        idx = self.cb_l2.findData(want)
        self.cb_l2.setCurrentIndex(max(idx, 0))
        self.cb_l2.blockSignals(False)

    # ---------------- 输出面板 ----------------
    def _build_output_panel(self) -> QWidget:
        box = QFrame()
        box.setObjectName("panel")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        title = QLabel("股东户数变化榜单")
        title.setObjectName("panelTitle")
        self.lb_stat = QLabel("共 0 只")
        self.lb_stat.setObjectName("hint")
        self.btn_fold = QPushButton("收起筛选")
        self.btn_fold.setObjectName("foldBtn")
        self.btn_fold.setCursor(Qt.PointingHandCursor)
        self.btn_fold.setToolTip("收起上方筛选面板，把高度全给榜单（也可双击分隔条）")
        self.btn_fold.clicked.connect(lambda _checked=False: self.toggle_panel_fold())
        head.addWidget(title)
        head.addSpacing(8)
        head.addWidget(self.lb_stat)
        head.addSpacing(2)
        head.addWidget(self.btn_fold)
        head.addStretch(1)

        self.cb_sort = QComboBox()
        for key, label, _w in COLUMNS:
            self.cb_sort.addItem(label, key)
        self.cb_sort.setCurrentIndex(self.cb_sort.findData("pct"))
        self.cb_sort.currentIndexChanged.connect(self._on_sort_changed)
        self.cb_order = QComboBox()
        self.cb_order.addItems(["降序", "升序"])
        self.cb_order.setCurrentIndex(1)       # 默认升序：减少幅度最大在前
        self.cb_order.currentIndexChanged.connect(self._on_sort_changed)
        self.cb_page = QComboBox()
        self.cb_page.addItems(self.PAGE_SIZES)
        self.cb_page.setCurrentText("100")
        self.cb_page.currentIndexChanged.connect(lambda _i: self._render_page(reset=True))
        self.btn_export = QPushButton("导出 CSV")
        self.btn_export.clicked.connect(self.export_csv)
        self.btn_prev = QPushButton("上一页")
        self.btn_next = QPushButton("下一页")
        self.lb_page = QLabel("1 / 1")
        self.btn_prev.clicked.connect(lambda: self._flip_page(-1))
        self.btn_next.clicked.connect(lambda: self._flip_page(1))

        head.addWidget(self._label("排序"))
        head.addWidget(self.cb_sort)
        head.addWidget(self.cb_order)
        head.addWidget(self._label("每页"))
        head.addWidget(self.cb_page)
        head.addSpacing(4)
        head.addWidget(self.btn_export)
        head.addSpacing(2)
        head.addWidget(self.btn_prev)
        head.addWidget(self.lb_page)
        head.addWidget(self.btn_next)
        layout.addLayout(head)

        self.model = HolderModel()
        self.table = self._make_table(self.model)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideRight)
        for i, (_key, _label_, width) in enumerate(COLUMNS):
            self.table.setColumnWidth(i, width)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        self.page_combo = self.cb_page
        layout.addWidget(self.table, 1)
        return box

    def _on_context_menu(self, pos) -> None:
        """右键行 →「查看行情（百度股市通）」；空表 / 越界 / 非法代码安全返回。"""
        index = self.table.indexAt(pos)
        if not index.isValid():
            return
        row = self.model.row_at(index.row())
        if row is None:
            return
        menu = QMenu(self.table)
        act_quote = add_quote_action(menu, row.code, row.name)
        if act_quote is None:
            return
        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen is not act_quote:
            return
        ok, msg = open_stock_quote(row.code, row.name)
        if ok:
            self._say(msg)
        else:
            self._hint(msg)

    # ---------------- 期次下拉 / 本地读取 ----------------
    def _combo_options(self, fetched: list[PeriodInfo]) -> list[PeriodInfo]:
        have = {p.end_date for p in fetched}
        extra: list[PeriodInfo] = []
        for end in rp.completed_quarter_ends(limit=8):
            if end in have:
                continue
            p = self._period_map.get(end)
            if p is None:
                p = PeriodInfo(end_date=end, kind=rp.kind_of(end), deadline=rp.deadline_of(end))
            extra.append(p)
        by_end: dict[str, PeriodInfo] = {p.end_date: p for p in fetched + extra}
        return sorted(by_end.values(), key=lambda p: p.end_date, reverse=True)

    def _default_selection(
        self, fetched: list[PeriodInfo], options: list[PeriodInfo]
    ) -> tuple[str, str]:
        available = {p.end_date for p in options}
        dc, dp = self._store.default_pair(self._store.universe_shsz())
        if dc in available and dp in available and dc != dp:
            return dc, dp
        quarters = [p for p in fetched if p.kind in rp.QUARTER_KINDS]
        pool = quarters if len(quarters) >= 2 else fetched
        if len(pool) >= 2:
            return pool[0].end_date, pool[1].end_date
        if len(pool) == 1:
            cur = pool[0].end_date
            prev = next((p.end_date for p in options if p.end_date != cur), "")
            return cur, prev
        if options:
            return options[0].end_date, (options[1].end_date if len(options) > 1 else "")
        return "", ""

    def _sync_period_combos(self, options: list[PeriodInfo]) -> None:
        self._suspend = True
        try:
            for combo, want in ((self.cb_cur, self._cur_end), (self.cb_prev, self._prev_end)):
                combo.blockSignals(True)
                combo.clear()
                for p in options:
                    combo.addItem(p.display_label, p.end_date)
                    tip = (
                        f"{p.end_date} · {p.kind_label} · {p.state_label}\n"
                        f"法定截止 {p.deadline or '—'} · 有效覆盖 {p.coverage_text}\n"
                        f"原始 {p.raw_rows} 行 / {p.raw_codes} 只 · 多公告 {p.multi_codes} 只 · "
                        f"修订 {p.revised_codes} 只\n"
                        + (f"最近拉取 {p.fetched_at} · 批次 #{p.run_id}" if p.fetched_at else "尚未拉取")
                    )
                    combo.setItemData(combo.count() - 1, tip, Qt.ToolTipRole)
                idx = combo.findData(want)
                combo.setCurrentIndex(idx if idx >= 0 else (0 if combo.count() else -1))
                combo.blockSignals(False)
        finally:
            self._suspend = False

    def _reload_from_local(self, cur: str | None = None, prev: str | None = None) -> None:
        """零请求：重新读期次与两期当前值，重建下拉并重算榜单。"""
        self._periods = self._store.list_periods()
        self._period_map = {p.end_date: p for p in self._periods}
        fetched = [p for p in self._periods if p.raw_rows > 0]
        options = self._combo_options(fetched)
        available = {p.end_date for p in options}

        want_cur = self._cur_end if cur is None else cur
        want_prev = self._prev_end if prev is None else prev
        if not want_cur or want_cur not in available:
            want_cur, want_prev = self._default_selection(fetched, options)
        if not want_prev or want_prev not in available or want_prev == want_cur:
            alt = next((p.end_date for p in options if p.end_date != want_cur), "")
            if alt:
                want_prev = alt
        self._cur_end, self._prev_end = want_cur, want_prev
        self._sync_period_combos(options)

        cur_p = self._period_map.get(self._cur_end)
        prev_p = self._period_map.get(self._prev_end)
        if (
            cur_p is not None and prev_p is not None
            and cur_p.raw_rows > 0 and prev_p.raw_rows > 0
            and self._cur_end != self._prev_end
        ):
            try:
                self._rows_all = self._store.build_change_rows(self._cur_end, self._prev_end)
            except Exception as exc:  # noqa: BLE001 —— 读库异常转提示，不崩界面
                log.exception("读取股东户数对比失败")
                self._rows_all = []
                self._hint(f"读取失败 · {friendly_error(str(exc))}")
        else:
            self._rows_all = []
        self._update_warn(cur_p, prev_p)
        self._criteria = self._inputs()
        self._recompute()

    def _other_period(self, exclude: str) -> str:
        """自动让开同一期时选哪个：优先「已拉取的更早期次」，其次其它已拉取，最后才用占位期。"""
        fetched = [p.end_date for p in self._periods if p.raw_rows > 0 and p.end_date != exclude]
        pool = fetched or [
            self.cb_cur.itemData(i) or "" for i in range(self.cb_cur.count())
        ]
        pool = [d for d in pool if d and d != exclude]
        if not pool:
            return ""
        earlier = [d for d in pool if d < exclude]
        return max(earlier) if earlier else max(pool)

    def _on_period_changed(self, which: str) -> None:
        if self._suspend:
            return
        cur = self.cb_cur.currentData() or ""
        prev = self.cb_prev.currentData() or ""
        if cur and prev and cur == prev:
            prev = self._other_period(cur)
        self._reload_from_local(cur=cur, prev=prev)

    def read_local(self) -> None:
        if self._busy:
            return
        self._reload_from_local()
        cur_p = self._period_map.get(self._cur_end)
        if cur_p is not None and cur_p.raw_rows > 0 and self._rows_all:
            self._hint(
                f"已读取本地 · {self._cur_end} vs {self._prev_end} · 共 {len(self._rows_all)} 只"
            )
        elif self._rows_all:
            self._hint(f"已读取本地 · 共 {len(self._rows_all)} 只")
        self._say(f"已读取本地股东户数 · {self._cur_end} vs {self._prev_end}")

    def open_period_dialog(self) -> None:
        """【报告期管理】：切到【报告期管理】页并预选当前报告期（docs/46 C2/C3）。

        旧对话框 ``ui/holder_period_dialog.py`` 已在 C3 退场（能力由报告期管理页 100% 覆盖）；
        宿主（MainWindow）没有 `goto_operation` 时（单页离线构造）本按钮不做事。
        """
        if self._busy:
            return
        win = self.window()
        goto = getattr(win, "goto_operation", None)
        if callable(goto):
            goto("periods", end_date=self._cur_end or "")

    def refresh_from_peer(self, source: str) -> None:
        """跨页刷新广播的接收端（docs/46 C1）：只读重读本地，绝不反发 data_changed。"""
        if self._busy:
            return
        self._reload_from_local()

    # ---------------- 拉取数据 ----------------
    def run_fetch(self) -> None:
        if self._busy:
            return
        cur = self.cb_cur.currentData() or ""
        prev = self.cb_prev.currentData() or ""
        if not cur:
            self._hint("请先选择报告期")
            return
        ends = [cur] + ([prev] if prev and prev != cur else [])
        self._emit_busy(True)
        self.btn_fetch.setEnabled(False)
        self.btn_read.setEnabled(False)
        self.btn_periods.setEnabled(False)
        self._hint(f"正在拉取 {'、'.join(ends)} 的股东户数（约 {len(ends) * 2} 个请求）…")
        self._say(f"拉取股东户数 · {'、'.join(ends)}")
        worker = HolderFetchWorker(self._store.path, ends)
        worker.progress.connect(self._on_progress)
        self._run_worker(worker, self._on_fetch_done, self._on_fetch_failed)
        self._pending_pair = (cur, prev)

    def _set_fetch_buttons(self, enabled: bool) -> None:
        for btn in (self.btn_fetch, self.btn_read, self.btn_periods):
            btn.setEnabled(enabled)

    def _on_fetch_done(self, results: list[Any]) -> None:
        self._emit_busy(False)
        self._set_fetch_buttons(True)
        cur, prev = getattr(self, "_pending_pair", (self._cur_end, self._prev_end))
        self._reload_from_local(cur=cur, prev=prev)
        bits = []
        new_rows = 0
        revisions = 0
        for res in results:
            p = res.period
            bits.append(f"{p.end_date} 有效 {p.valid_shsz}")
            new_rows += int(res.rows_inserted or 0)
            revisions += int(res.revisions_added or 0)
        text = f"拉取完成 · {' / '.join(bits)} · 新增 {new_rows} 行"
        if revisions:
            text += f" · 修订 {revisions} 条"
        self._hint(text)
        self._say(f"股东户数已就绪 · {self._cur_end} vs {self._prev_end}")
        self.data_changed.emit("holders")

    def _on_fetch_failed(self, msg: str) -> None:
        self._emit_busy(False)
        self._set_fetch_buttons(True)
        text = friendly_error(msg)
        self._hint(f"拉取失败 · {text}")
        self._say(f"拉取失败 · {text}")
        log.warning("股东户数拉取失败 · %s", msg)

    # ---------------- 筛选 ----------------
    def _inputs(self) -> HolderCriteria:
        def num(edit: QLineEdit) -> float | None:
            text = edit.text().strip().replace("%", "")
            if not text:
                return None
            try:
                return float(text)
            except ValueError:
                return None

        return HolderCriteria(
            l1_code=self.cb_l1.currentData() or "",
            l2_code=self.cb_l2.currentData() or "",
            l1_name=self.cb_l1.currentText() if self.cb_l1.currentData() else "",
            l2_name=self.cb_l2.currentText() if self.cb_l2.currentData() else "",
            direction=self.cb_dir.currentData() or "",
            pct_min=num(self.ed_pct_min),
            pct_max=num(self.ed_pct_max),
            exclude_abnormal=self.chk_excl.isChecked(),
            keyword=self.ed_kw.text().strip(),
        )

    def _apply_filters(self) -> None:
        if self._suspend:
            return
        self._criteria = self._inputs()
        self._recompute()

    def reset_filters(self) -> None:
        self._suspend = True
        try:
            self.cb_l1.blockSignals(True)
            self.cb_l1.setCurrentIndex(0)
            self.cb_l1.blockSignals(False)
            self._rebuild_l2_combo()
            self.cb_dir.blockSignals(True)
            self.cb_dir.setCurrentIndex(0)
            self.cb_dir.blockSignals(False)
            self.chk_excl.blockSignals(True)
            self.chk_excl.setChecked(True)
            self.chk_excl.blockSignals(False)
            for edit in (self.ed_kw, self.ed_pct_min, self.ed_pct_max):
                edit.blockSignals(True)
                edit.clear()
                edit.blockSignals(False)
        finally:
            self._suspend = False
        self._criteria = self._inputs()
        self._recompute()
        if self._rows_all:
            self._hint(f"条件已重置 · 共 {len(self._rows_all)} 只")
        self._say("股东户数条件已重置")

    def _recompute(self) -> None:
        crit = self._criteria or HolderCriteria()
        self._rows_filtered = [r for r in self._rows_all if crit.match(r)]
        self._refresh_view(reset_page=True)
        self._update_hint()

    def _update_hint(self) -> None:
        if not self._rows_all:
            cur_p = self._period_map.get(self._cur_end)
            prev_p = self._period_map.get(self._prev_end)
            if not self._cur_end or not self._prev_end:
                self._hint("请选择报告期与对比期")
            elif cur_p is None or cur_p.raw_rows <= 0:
                self._hint(f"{self._cur_end} 尚未拉取 · 点【拉取数据】获取")
            elif prev_p is None or prev_p.raw_rows <= 0:
                self._hint(f"对比期 {self._prev_end} 尚未拉取 · 点【拉取数据】补齐")
            else:
                self._hint("所选期次没有可对比的数据 · 检查期次或点【拉取数据】")
            return
        rows = self._rows_filtered
        down = sum(1 for r in rows if r.change_num is not None and r.change_num < 0)
        up = sum(1 for r in rows if r.change_num is not None and r.change_num > 0)
        flat = sum(1 for r in rows if r.change_num == 0)
        text = (
            f"命中 {len(rows)} / {len(self._rows_all)} 只 · "
            f"{self._cur_end} vs {self._prev_end} · 减少 {down} / 增加 {up} / 持平 {flat}"
        )
        if not rows:
            text = NO_MATCH_TEXT + " · " + text
        self._hint(text)

    def _update_warn(self, cur_p: PeriodInfo | None, prev_p: PeriodInfo | None) -> None:
        text = period_warning_text(cur_p, prev_p)
        self.lb_warn.setText(text)
        self.lb_warn.setToolTip(text)
        self.lb_warn.setVisible(bool(text))

    # ---------------- 排序 / 导出 ----------------
    def _default_desc(self, key: str) -> bool:
        # 户数、上期户数默认大在前；变化率/增减户数默认升序（减少幅度最大在前）
        return key in {"cur_num", "prev_num"}

    def export_csv(self, path: str | None = None) -> str:
        """导出当前过滤 + 排序后的全量（UTF-8 BOM，首行即表头，无注释行）。"""
        if not self._rows_view:
            self._hint("当前没有可导出的数据 · 先【拉取数据】或【读取本地】")
            return ""
        if not path:
            default = (
                f"股东户数变化_{self._cur_end}_vs_{self._prev_end}_"
                f"{time.strftime('%Y%m%d')}.csv"
            )
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出股东户数变化", default, "CSV 文件 (*.csv)"
            )
            if not path:
                return ""
        headers = [label for _key, label, _w in COLUMNS]
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(headers)
                for row in self._rows_view:
                    writer.writerow([holder_export_cell(row, key) for key, _l, _w in COLUMNS])
        except OSError as exc:
            log.exception("导出股东户数 CSV 失败 · %s", path)
            self._hint(f"导出失败 · {clip(str(exc), 40)}")
            return ""
        self._hint(f"已导出 {len(self._rows_view)} 行 → {path}")
        log.info("已导出股东户数变化 CSV · %s 行 · %s", len(self._rows_view), path)
        return path

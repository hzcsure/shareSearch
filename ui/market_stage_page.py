"""市场阶段页：判定日市场位置与「量级 × 跌破参照日新低命中率」的关系。

页面只读 ``data/rating.db``（只读连接在 worker 线程内创建），不联网、不写库、
不建表；不依赖离线实验目录。核心计算在 ``core/market_stage.py``，本文件只做
展示、交互与后台线程。

交互要点（对应 docs/40 评估稿）：

* 首屏默认 **M=22 / N=83 / 方向=跌破参照日新低 / 阈值 3.0% / 主特征 REB20**，
  第一次显示时自动后台计算一次（日级特征 + 1 次 ``run_screen``）；
* 改 M/N 只置脏、不自动重算（橙字提示点【重新计算】）；
* 改阈值 / 主特征 / 判定日**只做内存重分档或高亮**，不重跑引擎、不读库；
* 扫描级 20 次基线只手动触发（后台、可取消、结果缓存于本页内存）；
* 「刷新市值分档」重读库内最新含 ``circ_mv`` 的交易日并重算，同时作废扫描级缓存；
* 双击日级表任意行 → 打开该日命中明细弹窗（来自当前结果 ``hit_detail``）。
"""
from __future__ import annotations

import csv
import time
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from core.applog import get_logger
from core.market_stage import (
    BASE_DATE,
    DAILY_FEATURE_NAMES,
    DAILY_FEATURE_SUMMARY,
    DAILY_FEATURES,
    DEFAULT_M,
    DEFAULT_N,
    DEFAULT_THRESHOLD,
    DIR_LOW,
    MISSING,
    NS_SENS_M,
    NS_SENS_NS,
    SCAN_FEATURE_NAMES,
    SCAN_FEATURE_SUMMARY,
    SCAN_FEATURES,
    SCANS,
    TIERS,
    TRAIL_WIN,
    BinRow,
    DailyRow,
    DayEventRow,
    HitDetail,
    HitDetailRow,
    NSensResult,
    NSensRow,
    ScanBaselineResult,
    ScanHitDetail,
    ScanHitRow,
    StageResult,
    daily_bin_csv_table,
    daily_csv_table,
    daily_bucket_label,
    nsens_csv_table,
    scan_bin_csv_table,
    scan_day_events_csv_table,
    scan_detail_csv_table,
    scan_hits_csv_table,
    stage_reuse_ok,
    stage_verdict,
    threshold_sens_csv_table,
)
from core.screen_query import MAX_M, MAX_N
from ui.market_stage_worker import (
    NSensWorker,
    ScanBaselineWorker,
    ScanHitsWorker,
    StageWorker,
)
from ui.table_page import TablePage, clip

log = get_logger("stage")

DB_PATH = "data/rating.db"
DIRECTION_TEXT = "跌破参照日新低"
EMPTY_HINT = "尚未计算 · 点【重新计算】开始（首次约 10–20 秒：日级特征 + 1 次筛选引擎）"
SCAN_EMPTY_HINT = (
    "尚未计算 · 点【计算 20 次扫描基线】开始"
    "（结果缓存在本页内存，切换标签不重算；约数十秒，可取消）"
)
NSENS_EMPTY_HINT = (
    "尚未计算 · 点【计算 N 敏感性】开始（固定 M=22，与顶栏 M/N 无关；"
    "N=22/41/59/83 × REB20 四档 16 行事件率；约 16–30 秒，可取消）"
)
#: k 下钻明细缓存上限（会话内 LRU；单份 k=20 约 3–5MB）
SCANHIT_CACHE_LIMIT = 3

# ---- 日级表列定义（27 列，对齐 01 但用更短的表头） --------------------------
DAILY_COLUMNS: tuple[tuple[str, str, int, str], ...] = (
    ("date", "日期", 86, "判定日（市场交易日）"),
    ("n", "有效样本数", 74, "当日池内有有效 pct_chg 的股票数（pct_chg 为空用 (close/pre_close-1)×100 补）"),
    ("ret_med", "R_t(%)", 66, "当日中位涨跌幅 R_t = median(pct_chg)，%"),
    ("ret_mean", "均值涨跌幅(%)", 82, "当日均值涨跌幅，%"),
    ("down_share", "B_down(%)", 76, "下跌广度：pct_chg < 0 的占比，%"),
    ("crash5_share", "B_crash5(%)", 84, "重挫≥5% 占比：pct_chg ≤ -5 的占比，%"),
    ("limit_share", "B_limit(%)", 74, "跌停/近跌停≥9.5% 占比：pct_chg ≤ -9.5 的占比，%"),
    ("disp", "DISP(pp)", 72, "横截面离散度：当日池内 pct_chg 的总体标准差（百分点）"),
    ("index", "等权指数", 76, "等权中位指数 I_t：2026-08-03 收盘=100，按 I_t=I_{t-1}×(1+R_t/100) 链接（自定义代理，非交易所指数）"),
    ("r5", "R5(%)", 66, "(I_t / I_{t-5} - 1) × 100，%"),
    ("dd20", "DD20(%)", 70, "(I_t / max(I_{t-19..t}) - 1) × 100，%（≤0）"),
    ("rebound20", "REB20(%)", 74, "(I_t / min(I_{t-19..t}) - 1) × 100，%（≥0）"),
    ("vol20", "VOL20(pp)", 72, "近 20 个交易日 R_t 的样本标准差，pp"),
    ("total_events", "事件数合计", 74, "当日命中事件数（股票×判定日，五档 + 缺市值）"),
    ("ev0", "微盘事件数", 76, "当日命中的微盘股事件数"),
    ("ev1", "小盘事件数", 76, "当日命中的小盘股事件数"),
    ("ev2", "中盘事件数", 76, "当日命中的中盘股事件数"),
    ("ev3", "大盘事件数", 76, "当日命中的大盘股事件数"),
    ("ev4", "超大盘事件数", 82, "当日命中的超大盘股事件数"),
    ("ev_missing", "缺市值事件数", 84, "当日命中的缺市值股事件数（保留但排除于率/比值/rho）"),
    ("rate0", "微盘事件率(%)", 86, "微盘事件数 / 微盘池 1,914 只 × 100%（每典型交易日的命中事件率）"),
    ("rate1", "小盘事件率(%)", 86, "小盘事件数 / 小盘池 2,264 只 × 100%"),
    ("rate2", "中盘事件率(%)", 86, "中盘事件数 / 中盘池 914 只 × 100%"),
    ("rate3", "大盘事件率(%)", 86, "大盘事件数 / 大盘池 363 只 × 100%"),
    ("rate4", "超大盘事件率(%)", 90, "超大盘事件数 / 超大盘池 123 只 × 100%"),
    ("ratio", "微盘/超大盘", 78, "微盘事件率 ÷ 超大盘事件率（>1 微盘占优）"),
    ("rho", "量级秩相关rho", 90, "五档事件率与量级序号（1=微盘…5=超大盘）的 Spearman 秩相关；<0 随量级递减、>0 递增"),
)
DAILY_NUM_KEYS = {key for key, _title, _w, _tip in DAILY_COLUMNS if key != "date"}

BIN_HEADERS = ["特征", "分档", "天数", "日期列表/起止", "五档事件率(%)", "微/超",
               "rho均值", "rho最小", "rho最大", "能否分离反转"]
BIN_WIDTHS = [150, 88, 42, 190, 190, 52, 62, 62, 62, 110]

SCAN_BIN_HEADERS = ["分档", "扫描数", "扫描序号列表", "微盘平均%", "小盘平均%",
                    "中盘平均%", "大盘平均%", "超大盘平均%", "微/超",
                    "rho均值", "rho最小", "rho最大", "能否分离反转"]
SCAN_BIN_WIDTHS = [86, 50, 180, 66, 66, 66, 66, 78, 50, 58, 58, 58, 120]

SENS_HEADERS = ["REB_start阈值(%)", "低位扫描序号", "低位扫描数", "低位微/超",
                "低位rho均值", "其余扫描数", "其余微/超", "其余rho均值"]
SENS_WIDTHS = [96, 180, 70, 68, 80, 68, 62, 74]

SCAN_DETAIL_HEADERS = [
    "序号", "M", "N", "判定期起", "判定期止", "REB_start(%)", "DD_start(%)",
    "CUM(%)", "MDD(%)", "MIN_R(%)", "AVG_DOWN(%)", "VOL(pp)", "MAX_CRASH5(%)",
    "微盘命中率(%)", "小盘命中率(%)", "中盘命中率(%)", "大盘命中率(%)",
    "超大盘命中率(%)", "微/超", "rho",
]
SCAN_DETAIL_WIDTHS = [42, 36, 36, 82, 82, 84, 78, 64, 64, 64, 78, 56, 88,
                      76, 76, 76, 76, 76, 54, 56]

HIT_DETAIL_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("code", "代码", 62), ("name", "名称", 86), ("tier", "量级", 56),
    ("circ_mv_yi", "流通市值(亿元)", 98), ("day", "判定日", 84),
    ("price", "判定价", 62), ("pct", "当日涨跌幅(%)", 84),
    ("amp", "跌破幅度(%)", 84), ("ref", "参照位", 62),
    ("samples", "样本数", 54), ("sample_pct", "样本占比(%)", 78),
    ("brk_date", "代表命中日", 84), ("on_day", "是否选定日命中", 110),
)
HIT_DETAIL_HEADERS = [title for _k, title, _w in HIT_DETAIL_COLUMNS]
HIT_DETAIL_KEYS = [key for key, _t, _w in HIT_DETAIL_COLUMNS]

# ---- N 敏感性表（16 行 × 12 列，对齐 05） -----------------------------------
NSENS_COLUMNS: tuple[tuple[str, str, int, str], ...] = (
    ("n", "参照日N", 62, "参照日 N（每个判定日往前看 N 个交易日）；固定 M=22，与顶栏 M/N 无关"),
    ("bucket", "REB20 分档", 92, "20 日低点反弹 REB20 分档（可与顶栏阈值联动：仅替换第一边界，6%/8% 固定）"),
    ("days", "天数", 46, "落入该档的判定日数（22 个判定日内）"),
    ("rate0", "微盘事件率(%)", 88, "微盘事件率 = 微盘事件数合计 ÷ (微盘只数 × 天数) × 100%（股票×判定日事件，非扫描级命中率）"),
    ("rate1", "小盘事件率(%)", 88, "小盘事件率 = 小盘事件数合计 ÷ (小盘只数 × 天数) × 100%"),
    ("rate2", "中盘事件率(%)", 88, "中盘事件率 = 中盘事件数合计 ÷ (中盘只数 × 天数) × 100%"),
    ("rate3", "大盘事件率(%)", 88, "大盘事件率 = 大盘事件数合计 ÷ (大盘只数 × 天数) × 100%"),
    ("rate4", "超大盘事件率(%)", 96, "超大盘事件率 = 超大盘事件数合计 ÷ (超大盘只数 × 天数) × 100%"),
    ("ratio", "微盘/超大盘", 84, "微盘事件率 ÷ 超大盘事件率（未舍入值相除；>1 微盘占优）"),
    ("rho_mean", "秩相关均值", 84, "档内逐判定日「五档事件率 vs 量级序号（1=微盘…5=超大盘）」Spearman rho 的均值（<0 随量级递减）"),
    ("rho_min", "秩相关最小", 84, "档内逐判定日 Spearman rho 的最小值"),
    ("rho_max", "秩相关最大", 84, "档内逐判定日 Spearman rho 的最大值"),
)
NSENS_HEADERS = [title for _k, title, _w, _tip in NSENS_COLUMNS]
NSENS_WIDTHS = [width for _k, _t, width, _tip in NSENS_COLUMNS]
NSENS_NOTE = (
    "低点附近（≤3%）微盘占优与高反弹（>8%）超大盘占优跨 N=22–83 稳定；"
    "中间档 (6%,8%] 随 N 漂移，不单凭中间档下结论；(3%,6%] 仅 2 日、样本不足"
)

# ---- 第 k 次扫描命中明细弹窗（一票一行 13 列 + 逐判定日事件 14 列） ----------
SCAN_HIT_COLUMNS: tuple[tuple[str, str, int, str], ...] = (
    ("code", "代码", 62, "股票代码"),
    ("name", "名称", 86, "股票名称"),
    ("tier", "量级", 54, "静态流通市值分档（基准日快照；缺市值单列、不进率/rho）"),
    ("circ_mv_yi", "流通市值(亿元)", 96, "基准日静态流通市值（亿元）；缺市值留空"),
    ("price", "判定价", 62, "代表命中日收盘价（前复权，同基准日）"),
    ("pct", "判定日涨跌幅(%)", 96, "代表命中日涨跌幅（%）"),
    ("amp", "跌破幅度(%)", 84, "代表命中日收盘价相对参照位（前 N 日最低收盘）的跌破幅度（%）"),
    ("ref", "参照位", 62, "参照位 = 代表命中日往前 N 个交易日内的最低收盘价"),
    ("samples", "样本数", 54, "参照窗口内该股有效交易日数"),
    ("sample_pct", "样本占比(%)", 80, "样本数 ÷ N × 100%"),
    ("brk_date", "代表命中日", 84, "该股在判定期内最近一次命中日（hits 一票一行取此行）"),
    ("first_date", "首次命中日", 84, "该股在判定期内最早一次命中日"),
    ("day_hits", "区间命中次数", 86, "该股在判定期内命中的判定日数（= 逐判定日事件口径下的天数）"),
)
SCAN_HIT_KEYS = [key for key, _t, _w, _tip in SCAN_HIT_COLUMNS]
SCAN_HIT_DIALOG_HEADERS = [title for _k, title, _w, _tip in SCAN_HIT_COLUMNS]
SCAN_HIT_DIALOG_WIDTHS = [width for _k, _t, width, _tip in SCAN_HIT_COLUMNS]
SCAN_HIT_NUMERIC_KEYS = set(SCAN_HIT_KEYS) - {"code", "name", "tier", "brk_date", "first_date"}

DAY_EVENT_HEADERS = [
    "判定日", "微盘事件数", "小盘事件数", "中盘事件数", "大盘事件数", "超大盘事件数",
    "缺市值事件数", "事件数合计", "微盘事件率(%)", "小盘事件率(%)", "中盘事件率(%)",
    "大盘事件率(%)", "超大盘事件率(%)", "量级秩相关rho",
]
DAY_EVENT_WIDTHS = [84, 74, 74, 74, 74, 84, 86, 76, 86, 86, 86, 86, 96, 92]


def _thr_tag(value: float) -> str:
    """阈值文件名标记：3.0 → '3'、3.5 → '3.5'。"""
    return f"{float(value):g}"


def _label(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("fieldLabel")
    return label


def _section_label(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("groupTitle")
    return label


def _fmt(value: float | None, digits: int = 2, sign: bool = False) -> str:
    if value is None:
        return "—"
    if sign:
        return f"{value:+.{digits}f}"
    return f"{value:.{digits}f}"


def _fmt_pct(value: float | None, digits: int = 2, sign: bool = True) -> str:
    if value is None:
        return "—"
    return f"{value:+.{digits}f}%" if sign else f"{value:.{digits}f}%"


def _make_table_widget(
    headers: list[str], widths: list[int], row_height: int = 24
) -> QTableWidget:
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setSelectionMode(QAbstractItemView.SingleSelection)
    table.setAlternatingRowColors(True)
    table.setWordWrap(False)
    table.setSortingEnabled(False)
    table.verticalHeader().setVisible(False)
    table.verticalHeader().setDefaultSectionSize(row_height)
    header = table.horizontalHeader()
    header.setHighlightSections(False)
    header.setSectionResizeMode(QHeaderView.Interactive)
    header.setStretchLastSection(True)
    for index, width in enumerate(widths):
        if index < table.columnCount():
            table.setColumnWidth(index, width)
    return table


def _fill_grid(
    table: QTableWidget,
    cells: list[list[str]],
    tips: list[list[str]] | None = None,
    right_cols: set[int] | None = None,
    bold_rows: set[int] | None = None,
) -> None:
    table.setRowCount(len(cells))
    for r, row in enumerate(cells):
        for c, text in enumerate(row):
            item = QTableWidgetItem(str(text))
            if right_cols and c in right_cols:
                item.setTextAlignment(int(Qt.AlignRight | Qt.AlignVCenter))
            if tips and r < len(tips) and c < len(tips[r]) and tips[r][c]:
                item.setToolTip(tips[r][c])
            if bold_rows and r in bold_rows:
                font = item.font()
                font.setBold(True)
                item.setFont(font)
            table.setItem(r, c, item)


def _fit_table_height(table: QTableWidget, rows: int, max_h: int = 560, extra_h: int = 0) -> None:
    height = min(max_h, 32 + rows * 24 + 4 + int(extra_h))
    table.setFixedHeight(height)


# ---- 日级表模型 ------------------------------------------------------------
def daily_cell(row: DailyRow, key: str) -> str:
    if key == "date":
        return row.date
    if key == "n":
        return str(row.n)
    if key == "ret_med":
        return _fmt(row.ret_med, 2)
    if key == "ret_mean":
        return _fmt(row.ret_mean, 2)
    if key == "down_share":
        return _fmt(row.down_share, 2)
    if key == "crash5_share":
        return _fmt(row.crash5_share, 2)
    if key == "limit_share":
        return _fmt(row.limit_share, 2)
    if key == "disp":
        return _fmt(row.disp, 2)
    if key == "index":
        return _fmt(row.index, 2)
    if key == "r5":
        return _fmt(row.r5, 2)
    if key == "dd20":
        return _fmt(row.dd20, 2)
    if key == "rebound20":
        return _fmt(row.rebound20, 2)
    if key == "vol20":
        return _fmt(row.vol20, 2)
    if key == "total_events":
        return str(row.total_events)
    if key == "ev_missing":
        return str(row.missing_events)
    if key.startswith("ev") and key[2:].isdigit():
        idx = int(key[2:])
        return str(row.events[idx]) if idx < len(row.events) else "0"
    if key.startswith("rate") and key[4:].isdigit():
        idx = int(key[4:])
        return _fmt(row.rates[idx], 2) if idx < len(row.rates) else "—"
    if key == "ratio":
        return _fmt(row.ratio, 2)
    if key == "rho":
        return _fmt(row.rho, 2, sign=True)
    return ""


class DailyTableModel(QAbstractTableModel):
    """日级市场特征表（22 行 × 27 列，选中判定日高亮）。"""

    def __init__(self) -> None:
        super().__init__()
        self._rows: list[DailyRow] = []
        self._selected = ""

    def set_rows(self, rows: list[DailyRow]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def set_selected(self, day: str) -> None:
        if day == self._selected:
            return
        self._selected = day
        if not self._rows:
            return
        top = self.index(0, 0)
        bottom = self.index(len(self._rows) - 1, len(DAILY_COLUMNS) - 1)
        self.dataChanged.emit(top, bottom, [Qt.BackgroundRole, Qt.FontRole])

    def row_at(self, row: int) -> DailyRow | None:
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def row_for_date(self, day: str) -> int:
        for i, row in enumerate(self._rows):
            if row.date == day:
                return i
        return -1

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(DAILY_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if orientation == Qt.Vertical:
            if role == Qt.DisplayRole:
                return str(section + 1)
            if role == Qt.TextAlignmentRole:
                return int(Qt.AlignCenter)
            return None
        if role == Qt.DisplayRole:
            return DAILY_COLUMNS[section][1] if 0 <= section < len(DAILY_COLUMNS) else None
        if role == Qt.ToolTipRole:
            return DAILY_COLUMNS[section][3] if 0 <= section < len(DAILY_COLUMNS) else None
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        key = DAILY_COLUMNS[index.column()][0]
        if role == Qt.DisplayRole:
            return daily_cell(row, key)
        if role == Qt.TextAlignmentRole:
            if key in DAILY_NUM_KEYS:
                return int(Qt.AlignRight | Qt.AlignVCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.BackgroundRole:
            if self._selected and row.date == self._selected:
                return QColor("#e8f0fe")
            return None
        if role == Qt.FontRole:
            if self._selected and row.date == self._selected:
                font = QFont()
                font.setBold(True)
                return font
            return None
        if role == Qt.ToolTipRole:
            title, tip = DAILY_COLUMNS[index.column()][1], DAILY_COLUMNS[index.column()][3]
            return f"{title}：{daily_cell(row, key)}\n{tip}"
        return None


# ---- 命中明细弹窗 -----------------------------------------------------------
def hit_detail_display(row: HitDetailRow, key: str) -> str:
    if key == "code":
        return row.code or "—"
    if key == "name":
        return row.name or "—"
    if key == "tier":
        return row.tier or "—"
    if key == "circ_mv_yi":
        return _fmt(row.circ_mv_yi, 2)
    if key == "day":
        return row.day or "—"
    if key == "price":
        return _fmt(row.price, 2)
    if key == "pct":
        return _fmt(row.pct, 2, sign=True)
    if key == "amp":
        return _fmt(row.amp, 2, sign=True)
    if key == "ref":
        return _fmt(row.ref, 2)
    if key == "samples":
        return str(row.samples)
    if key == "sample_pct":
        return _fmt(row.sample_pct, 1)
    if key == "brk_date":
        return row.brk_date or "—"
    if key == "on_day":
        return "是" if row.on_day else f"否（代表日 {row.brk_date or '—'}）"
    return ""


def hit_detail_export_cell(row: HitDetailRow, key: str) -> str:
    """CSV 用：数值保留 4 位，缺失留空，不带千分位。"""
    if key == "circ_mv_yi":
        return "" if row.circ_mv_yi is None else f"{row.circ_mv_yi:.4f}"
    if key == "price":
        return "" if row.price is None else f"{row.price:.4f}"
    if key == "pct":
        return "" if row.pct is None else f"{row.pct:.4f}"
    if key == "amp":
        return "" if row.amp is None else f"{row.amp:.4f}"
    if key == "ref":
        return "" if row.ref is None else f"{row.ref:.4f}"
    if key == "sample_pct":
        return f"{row.sample_pct:.2f}"
    if key == "on_day":
        return "是" if row.on_day else "否"
    if key == "samples":
        return str(row.samples)
    if key == "day":
        return row.day
    return str(getattr(row, key, "") or "")


def hit_detail_csv_table(detail: HitDetail) -> tuple[list[str], list[list[str]]]:
    headers = list(HIT_DETAIL_HEADERS)
    rows = [[hit_detail_export_cell(r, k) for k in HIT_DETAIL_KEYS] for r in detail.rows]
    return headers, rows


class HitDetailDialog(QDialog):
    """某判定日的命中事件股票明细（双击日级表一行打开）。"""

    def __init__(self, detail: HitDetail, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._detail = detail
        self.setWindowTitle(f"命中明细 · {detail.day} · {detail.total} 只")
        self.resize(1080, 640)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        counts = detail.tier_counts or {}
        summary = " · ".join(
            [f"{t} {counts.get(t, 0)}" for t in TIERS]
            + [f"{MISSING} {counts.get(MISSING, 0)}"]
            + [f"合计 {detail.total}"]
        )
        self.lb_summary = QLabel(f"{detail.day} 命中事件：{summary}")
        self.lb_summary.setObjectName("groupTitle")
        self.lb_summary.setWordWrap(True)
        layout.addWidget(self.lb_summary)

        mismatch = sum(1 for r in detail.rows if not r.on_day)
        note = (
            "每只票一行（代表命中日 = 该股在判定期内最近一次命中日）。"
            "若「代表命中日」≠ 所选判定日，判定价/涨跌幅/跌破幅度/参照位为该代表日的取值（行内已标注）。"
        )
        if mismatch:
            note = f"{note} 当前 {mismatch} 行代表日≠所选日。"
        self.lb_note = QLabel(note)
        self.lb_note.setObjectName("hint")
        self.lb_note.setWordWrap(True)
        self.lb_note.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_note.setMinimumWidth(1)
        self.lb_note.setToolTip(note)
        layout.addWidget(self.lb_note)

        self.table = QTableWidget(0, len(HIT_DETAIL_COLUMNS))
        self.table.setHorizontalHeaderLabels(HIT_DETAIL_HEADERS)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(24)
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(True)
        for i, (_k, _t, w) in enumerate(HIT_DETAIL_COLUMNS):
            self.table.setColumnWidth(i, w)
        self._fill_rows()
        layout.addWidget(self.table, 1)

        row = QHBoxLayout()
        self.lb_hint = QLabel("")
        self.lb_hint.setObjectName("hint")
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        self.btn_export = QPushButton("导出明细 CSV")
        self.btn_export.clicked.connect(lambda: self.export_csv())
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.close)
        row.addWidget(self.lb_hint, 1)
        row.addWidget(self.btn_export)
        row.addWidget(self.btn_close)
        layout.addLayout(row)

    def _fill_rows(self) -> None:
        rows = self._detail.rows
        self.table.setRowCount(len(rows))
        right = {3, 5, 6, 7, 8, 9, 10}
        warn = QColor("#b06000")
        for r, detail_row in enumerate(rows):
            for c, key in enumerate(HIT_DETAIL_KEYS):
                text = hit_detail_display(detail_row, key)
                item = QTableWidgetItem(text)
                if c in right:
                    item.setTextAlignment(int(Qt.AlignRight | Qt.AlignVCenter))
                if not detail_row.on_day and key in ("brk_date", "on_day"):
                    item.setForeground(warn)
                if key == "on_day" and not detail_row.on_day:
                    item.setToolTip(
                        f"该股代表命中日为 {detail_row.brk_date}，不是所选日 {self._detail.day}；\n"
                        "判定价/涨跌幅/跌破幅度/参照位取自代表日。"
                    )
                self.table.setItem(r, c, item)

    def export_csv(self, path: str | None = None) -> str:
        if not self._detail.rows:
            self.lb_hint.setText("没有可导出的命中明细")
            return ""
        if not path:
            default = f"市场阶段_命中明细_{self._detail.day}.csv"
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出命中明细", default, "CSV 文件 (*.csv)",
            )
            if not path:
                return ""
        headers, rows = hit_detail_csv_table(self._detail)
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(headers)
                writer.writerows(rows)
        except OSError as exc:
            log.exception("导出命中明细失败 · %s", path)
            self.lb_hint.setText(f"导出失败 · {clip(str(exc), 40)}")
            return ""
        self.lb_hint.setText(f"已导出 {len(rows)} 行 → {path}")
        log.info("已导出命中明细 · %s 行 · %s", len(rows), path)
        return path


# ---- 第 k 次扫描命中明细弹窗（P1-b） ---------------------------------------
def scan_hit_display(row: ScanHitRow, key: str) -> str:
    """命中股票（一票一行）在弹窗内的显示文本（2 位小数、缺失 '—'）。"""
    if key == "code":
        return row.code or "—"
    if key == "name":
        return row.name or "—"
    if key == "tier":
        return row.tier or "—"
    if key == "circ_mv_yi":
        return _fmt(row.circ_mv_yi, 2)
    if key == "price":
        return _fmt(row.price, 2)
    if key == "pct":
        return _fmt(row.pct, 2, sign=True)
    if key == "amp":
        return _fmt(row.amp, 2, sign=True)
    if key == "ref":
        return _fmt(row.ref, 2)
    if key == "samples":
        return str(row.samples)
    if key == "sample_pct":
        return _fmt(row.sample_pct, 1)
    if key == "brk_date":
        return row.brk_date or "—"
    if key == "first_date":
        return row.first_date or "—"
    if key == "day_hits":
        return str(row.day_hits)
    return ""


class ScanHitsModel(QAbstractTableModel):
    """第 k 次扫描命中股票表模型（一票一行，最多数千行；用 QTableView 避免逐格建项）。"""

    def __init__(self, rows: list[ScanHitRow] | None = None) -> None:
        super().__init__()
        self._rows: list[ScanHitRow] = list(rows or [])

    def set_rows(self, rows: list[ScanHitRow]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def row_at(self, row: int) -> ScanHitRow | None:
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(SCAN_HIT_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if orientation == Qt.Vertical:
            if role == Qt.DisplayRole:
                return str(section + 1)
            if role == Qt.TextAlignmentRole:
                return int(Qt.AlignCenter)
            return None
        if 0 <= section < len(SCAN_HIT_COLUMNS):
            if role == Qt.DisplayRole:
                return SCAN_HIT_COLUMNS[section][1]
            if role == Qt.ToolTipRole:
                return SCAN_HIT_COLUMNS[section][3]
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        key = SCAN_HIT_COLUMNS[index.column()][0]
        if role == Qt.DisplayRole:
            return scan_hit_display(row, key)
        if role == Qt.TextAlignmentRole:
            if key in SCAN_HIT_NUMERIC_KEYS:
                return int(Qt.AlignRight | Qt.AlignVCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            if row.tier == MISSING:
                return QColor("#b06000")
            return None
        if role == Qt.ToolTipRole:
            title, tip = SCAN_HIT_COLUMNS[index.column()][1], SCAN_HIT_COLUMNS[index.column()][3]
            return f"{title}：{scan_hit_display(row, key)}\n{tip}"
        return None


class ScanHitsDialog(QDialog):
    """第 k 次扫描命中明细（双击 Tab2「20 次扫描明细」第 k 行打开）。

    主表 = 命中股票（``hits``：一票一行，全判定期去重）；
    次页 = 逐判定日事件数（``day_hit_set``：股票×判定日事件，22 行）。
    两者口径不同（只数 vs 事件数），不可互比；参数固定为该行 M=k+2, N=4k+3，
    与顶栏 M/N/阈值无关。
    """

    def __init__(self, detail: ScanHitDetail, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._detail = detail
        self.setWindowTitle(
            f"第 {detail.k} 次扫描命中明细 · M={detail.m} N={detail.n} · "
            f"判定期 {detail.first}~{detail.last}"
        )
        self.resize(1180, 680)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        counts = detail.tier_counts or {}
        summary = " · ".join(
            [f"{t} {counts.get(t, 0)}" for t in TIERS]
            + [f"{MISSING} {counts.get(MISSING, 0)}"]
            + [f"命中只数合计 {detail.hit_total}", f"事件数 {detail.event_total}"]
        )
        reuse_text = " · 复用当前阶段结果（0 引擎）" if detail.reused else " · 按需重算 1 次"
        self.lb_summary = QLabel(
            f"第 {detail.k} 次扫描（M={detail.m} N={detail.n}）命中：{summary}{reuse_text}"
        )
        self.lb_summary.setObjectName("groupTitle")
        self.lb_summary.setWordWrap(True)
        layout.addWidget(self.lb_summary)

        note = (
            "主表 = 命中股票 hits（一票一行，全判定期去重；五档只数不含缺市值，缺市值单列）；"
            "次页 = 逐判定日事件数（day_hit_set，股票×判定日事件，22 行）。"
            "命中只数 ≠ 事件数；参数固定为该行 M=k+2 / N=4k+3，与顶栏 M/N/阈值无关；"
            "静态市值分档（基准日快照）· 同期状态描述，非预测。"
        )
        self.lb_note = QLabel(note)
        self.lb_note.setObjectName("hint")
        self.lb_note.setWordWrap(True)
        self.lb_note.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_note.setMinimumWidth(1)
        self.lb_note.setToolTip(note)
        layout.addWidget(self.lb_note)

        self.tabs = QTabWidget()
        self.hits_model = ScanHitsModel(detail.rows)
        self.hits_view = QTableView()
        self.hits_view.setModel(self.hits_model)
        self.hits_view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.hits_view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.hits_view.setSelectionMode(QAbstractItemView.SingleSelection)
        self.hits_view.setAlternatingRowColors(True)
        self.hits_view.setWordWrap(False)
        self.hits_view.setSortingEnabled(False)
        self.hits_view.verticalHeader().setDefaultSectionSize(24)
        header = self.hits_view.horizontalHeader()
        header.setHighlightSections(False)
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(True)
        for i, width in enumerate(SCAN_HIT_DIALOG_WIDTHS):
            self.hits_view.setColumnWidth(i, width)
        self.hits_view.setToolTip(
            "命中股票（hits：一票一行，全判定期去重）；跌破幅度降序。\n"
            "量为静态流通市值分档（基准日快照）；缺市值行单列（不计入五档只数、不进率/rho）。\n"
            "代表命中日 = 该股最近一次命中日；首次命中日 = 该股最早一次命中日。"
        )
        self.tabs.addTab(self.hits_view, f"命中股票（一票一行 · {detail.hit_total} 只）")

        self.day_table = _make_table_widget(DAY_EVENT_HEADERS, DAY_EVENT_WIDTHS)
        self.day_table.setToolTip(
            "逐判定日事件数（股票×判定日，来自 day_hit_set）；事件率 = 该档事件数 ÷ 档内只数 × 100%。\n"
            "缺市值事件单列、不进率与 rho。事件数 ≠ 命中只数。"
        )
        self._fill_day_events()
        self.tabs.addTab(self.day_table, f"逐判定日事件数（{len(detail.day_events)} 行）")
        layout.addWidget(self.tabs, 1)

        row = QHBoxLayout()
        self.lb_hint = QLabel("")
        self.lb_hint.setObjectName("hint")
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        self.btn_export = QPushButton("导出命中股票 CSV")
        self.btn_export.setToolTip("导出主表（一票一行，13 列，UTF-8 BOM，数值 4 位小数）")
        self.btn_export.clicked.connect(lambda: self.export_csv())
        self.btn_export_days = QPushButton("导出逐日事件 CSV")
        self.btn_export_days.setToolTip("导出次页（22 行 × 14 列，含缺市值事件数单列，UTF-8 BOM）")
        self.btn_export_days.clicked.connect(lambda: self.export_day_events_csv())
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.close)
        row.addWidget(self.lb_hint, 1)
        row.addWidget(self.btn_export)
        row.addWidget(self.btn_export_days)
        row.addWidget(self.btn_close)
        layout.addLayout(row)

    def _fill_day_events(self) -> None:
        rows = self._detail.day_events
        cells: list[list[str]] = []
        tips: list[list[str]] = []
        for r in rows:
            rates = r.rates if r.rates else [0.0] * 5
            cells.append([
                r.day,
                *[str(int(x)) for x in (list(r.events) + [0] * 5)[:5]],
                str(int(r.missing_events)), str(int(r.total_events)),
                *[_fmt(x, 2) for x in rates[:5]], _fmt(r.rho, 2, sign=True),
            ])
            tip = (
                f"{r.day} 命中事件 {r.total_events}（五档 {sum(r.events)} + 缺市值 {r.missing_events}）；"
                f"事件率按档内只数归一，缺市值不入率/rho"
            )
            tips.append([tip] * len(DAY_EVENT_HEADERS))
        _fill_grid(self.day_table, cells, tips, right_cols=set(range(1, len(DAY_EVENT_HEADERS))))

    def _stamp(self) -> str:
        end = self._detail.data_end or self._detail.last
        return end.replace("-", "") if end else time.strftime("%Y%m%d")

    def default_csv_name(self) -> str:
        """命中股票主表的默认导出文件名。"""
        return f"市场阶段_扫描k明细_k{self._detail.k}_{self._stamp()}.csv"

    def default_day_csv_name(self) -> str:
        """逐判定日事件表的默认导出文件名。"""
        return f"市场阶段_扫描k逐日事件_k{self._detail.k}_{self._stamp()}.csv"

    def export_csv(self, path: str | None = None) -> str:
        """导出命中股票主表（一票一行）。"""
        if not self._detail.rows:
            self.lb_hint.setText("没有可导出的命中明细")
            return ""
        if not path:
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出第 k 次扫描命中明细", self.default_csv_name(),
                "CSV 文件 (*.csv)",
            )
            if not path:
                return ""
        headers, rows = scan_hits_csv_table(self._detail)
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(headers)
                writer.writerows(rows)
        except OSError as exc:
            log.exception("导出扫描命中明细失败 · %s", path)
            self.lb_hint.setText(f"导出失败 · {clip(str(exc), 40)}")
            return ""
        self.lb_hint.setText(f"已导出 {len(rows)} 行 → {path}")
        log.info("已导出第 %s 次扫描命中明细 · %s 行 · %s", self._detail.k, len(rows), path)
        return path

    def export_day_events_csv(self, path: str | None = None) -> str:
        """导出逐判定日事件数（22 行）。"""
        if not self._detail.day_events:
            self.lb_hint.setText("没有可导出的逐日事件")
            return ""
        if not path:
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出第 k 次扫描逐日事件", self.default_day_csv_name(),
                "CSV 文件 (*.csv)",
            )
            if not path:
                return ""
        headers, rows = scan_day_events_csv_table(self._detail)
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(headers)
                writer.writerows(rows)
        except OSError as exc:
            log.exception("导出扫描逐日事件失败 · %s", path)
            self.lb_hint.setText(f"导出失败 · {clip(str(exc), 40)}")
            return ""
        self.lb_hint.setText(f"已导出 {len(rows)} 行 → {path}")
        log.info("已导出第 %s 次扫描逐日事件 · %s 行 · %s", self._detail.k, len(rows), path)
        return path


# ---- 页面 ------------------------------------------------------------------
class MarketStagePage(TablePage):
    """「市场阶段」操作页。"""

    def __init__(self, db_path: str = DB_PATH) -> None:
        super().__init__()
        self._init_page_state()
        self._db_path = db_path
        self._result: StageResult | None = None
        self._base = None
        self._tier = None
        self._daily_raw: dict[str, dict] | None = None
        self._baseline: ScanBaselineResult | None = None
        self._daily_bins_view: dict[str, list[BinRow]] = {}
        self._scan_bins_view: dict[str, list[BinRow]] = {}
        self._selected_day = ""
        self._dirty = False
        self._busy_kind = ""
        self._stage_worker: StageWorker | None = None
        self._baseline_worker: ScanBaselineWorker | None = None
        self._nsens: NSensResult | None = None
        self._nsens_worker: NSensWorker | None = None
        self._nsens_rows: list[NSensRow] = []
        self._scanhit_worker: ScanHitsWorker | None = None
        self._scanhit_cache: dict[int, ScanHitDetail] = {}
        self._pending_refresh = False
        self._auto_started = False
        self._shutting_down = False
        self._detail_dialog: HitDetailDialog | None = None
        self._scanhit_dialog: ScanHitsDialog | None = None

        self._auto_timer = QTimer(self)
        self._auto_timer.setSingleShot(True)
        self._auto_timer.timeout.connect(self._on_auto_load)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)
        self.panel = self._build_top()
        root.addWidget(self.panel)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_tab_daily(), "阶段与日级")
        self.tabs.addTab(self._build_tab_scan(), "扫描级基线（20 次）")
        self.tabs.addTab(self._build_tab_notes(), "口径与说明")
        root.addWidget(self.tabs, 1)

        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.lb_error = QLabel("")
        self.lb_error.setObjectName("errorHint")
        self.lb_error.setVisible(False)
        self.lb_error.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_error.setMinimumWidth(1)
        self.lb_hint = QLabel(EMPTY_HINT)
        self.lb_hint.setObjectName("hint")
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        bottom.addWidget(self.lb_error)
        bottom.addWidget(self.lb_hint, 1)
        root.addLayout(bottom)

        self._wire()
        self._refresh_scope_label()
        self._refresh_warn_label()
        self._refresh_stage_card()
        self._refresh_bin_table()
        self._apply_baseline_views()
        self._set_busy_ui("", False)
        self._hint(EMPTY_HINT)

        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

    # ---------------- 布局 ----------------
    def _build_top(self) -> QWidget:
        box = QFrame()
        box.setObjectName("panel")
        outer = QVBoxLayout(box)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(6)

        row1 = QHBoxLayout()
        row1.setSpacing(6)
        title = QLabel("市场阶段")
        title.setObjectName("panelTitle")
        row1.addWidget(title)
        row1.addSpacing(4)

        self.cb_date = QComboBox()
        # 宽度由 _populate_judge_dates 按最长日期文本补齐；初始给足 2026-12-18 + 下拉箭头
        self.cb_date.setMinimumWidth(124)
        self.cb_date.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.cb_date.setToolTip("判定日（当前判定期内 M 个交易日）· 只影响阶段卡与日级表高亮，不重跑引擎")
        self.btn_prev = QPushButton("◀")
        # 全局按钮左右 padding 各 14px，会吃掉固定宽度；这里收紧 padding 并让按钮用自身 sizeHint
        self.btn_prev.setStyleSheet("QPushButton { padding: 5px 8px; }")
        self.btn_prev.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.btn_prev.setToolTip("上一个判定日")
        self.btn_next = QPushButton("▶")
        self.btn_next.setStyleSheet("QPushButton { padding: 5px 8px; }")
        self.btn_next.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.btn_next.setToolTip("下一个判定日")
        row1.addWidget(_label("判定日"))
        row1.addWidget(self.cb_date)
        row1.addWidget(self.btn_prev)
        row1.addWidget(self.btn_next)

        self.sp_m = QSpinBox()
        self.sp_m.setRange(1, MAX_M)
        self.sp_m.setValue(DEFAULT_M)
        self.sp_m.setFixedWidth(64)
        self.sp_m.setToolTip("观察日 M：判定期 = 最近 M 个交易日（默认 22，与 20 次扫描第 20 次一致）")
        row1.addWidget(_label("观察日 M"))
        row1.addWidget(self.sp_m)

        self.sp_n = QSpinBox()
        self.sp_n.setRange(1, MAX_N)
        self.sp_n.setValue(DEFAULT_N)
        self.sp_n.setFixedWidth(64)
        self.sp_n.setToolTip("参照日 N：每判定日往前看 N 个交易日（默认 83）· 约束 M ≤ N")
        row1.addWidget(_label("参照日 N"))
        row1.addWidget(self.sp_n)

        self.sp_thr = QDoubleSpinBox()
        self.sp_thr.setDecimals(1)
        self.sp_thr.setRange(0.5, 10.0)
        self.sp_thr.setSingleStep(0.5)
        self.sp_thr.setValue(DEFAULT_THRESHOLD)
        self.sp_thr.setSuffix(" %")
        self.sp_thr.setFixedWidth(84)
        # 全局样式只覆盖了 QSpinBox，QDoubleSpinBox 会退回原生 19px 小框；这里补齐同样的外观
        self.sp_thr.setStyleSheet(
            "QDoubleSpinBox { background: #ffffff; border: 1px solid #dadce0; border-radius: 4px;"
            " padding: 1px 3px; min-height: 26px; }"
            "QDoubleSpinBox:focus { border-color: #1a73e8; }"
            "QDoubleSpinBox:disabled { background: #f1f3f4; color: #9aa0a6; border-color: #eceff1; }"
        )
        self.sp_thr.setToolTip(
            "REB 类特征分档第一边界（默认 3.0% = 样本内断点）\n"
            "改阈值只做内存重分档，不重跑引擎；2.5/3.0/3.5/4.0 四值分组一致（06）"
        )
        row1.addWidget(_label("阈值"))
        row1.addWidget(self.sp_thr)

        self.cb_feature = QComboBox()
        self.cb_feature.setMinimumWidth(96)
        self.cb_feature.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        for key in ("REB20", "DD20", "R_t", "B_down", "B_crash5", "DISP"):
            self.cb_feature.addItem(key, key)
        self.cb_feature.setToolTip("日级特征分档表显示哪个特征（切换只改显示，不重算）")
        row1.addWidget(_label("主特征"))
        row1.addWidget(self.cb_feature)

        # 操作按钮统一放第二行右侧（与范围说明/脏标记同行），第一行只留参数，避免相互挤压截断
        self.btn_recompute = QPushButton("重新计算")
        self.btn_recompute.setObjectName("primary")
        self.btn_recompute.setToolTip(
            "按当前 M/N/阈值 重读库并重新计算（日级特征 + 1 次筛选引擎；约数十秒内）\n"
            "改 M/N 不会自动重算，必须点本按钮"
        )

        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setVisible(False)
        self.btn_cancel.setToolTip("取消当前市场阶段计算（按交易日块边界退出）")

        self.btn_refresh_tier = QPushButton("刷新市值分档")
        self.btn_refresh_tier.setToolTip(
            "重读 fact_ts_daily 中 <= 数据截止日且含 circ_mv 的最新交易日，重算五档并重算当前视图\n"
            "只读库、不联网、不写库；会使扫描级基线缓存失效"
        )
        row1.addStretch(1)
        outer.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.lb_scope = QLabel("")
        self.lb_scope.setObjectName("hint")
        self.lb_scope.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_scope.setMinimumWidth(1)
        self.lb_dirty = QLabel("参数已变更，点【重新计算】生效")
        self.lb_dirty.setObjectName("dirtyHint")
        self.lb_dirty.setVisible(False)
        row2.addWidget(self.lb_scope, 1)
        row2.addWidget(self.lb_dirty)
        row2.addWidget(self.btn_recompute)
        row2.addWidget(self.btn_cancel)
        row2.addWidget(self.btn_refresh_tier)
        outer.addLayout(row2)

        row3 = QHBoxLayout()
        row3.setSpacing(8)
        self.lb_warn = QLabel("")
        self.lb_warn.setObjectName("warnHint")
        self.lb_warn.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_warn.setMinimumWidth(1)
        self.lb_progress = QLabel("")
        self.lb_progress.setObjectName("hint")
        self.lb_progress.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_progress.setMinimumWidth(1)
        row3.addWidget(self.lb_warn, 3)
        row3.addWidget(self.lb_progress, 2)
        outer.addLayout(row3)
        return box

    def _build_tab_daily(self) -> QWidget:
        tab = QWidget()
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        # 整个「阶段与日级」页放进竖向滚动区：内部输出表按内容撑满，
        # 窗口不够高时由右侧整体滚动条滚动，不再把表格压成 1~4 行。
        self.daily_scroll = QScrollArea()
        self.daily_scroll.setWidgetResizable(True)
        self.daily_scroll.setFrameShape(QFrame.NoFrame)
        self.daily_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.daily_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        card = QFrame()
        card.setObjectName("panelAlt")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(12, 8, 12, 8)
        cl.setSpacing(4)

        head = QHBoxLayout()
        head.setSpacing(8)
        self.lb_card_title = _section_label("阶段结论")
        self.lb_card_tag = QLabel("尚未计算")
        font = QFont()
        font.setBold(True)
        font.setPointSize(12)
        self.lb_card_tag.setFont(font)
        self.lb_card_rule = QLabel("")
        self.lb_card_rule.setObjectName("hint")
        head.addWidget(self.lb_card_title)
        head.addWidget(self.lb_card_tag)
        head.addWidget(self.lb_card_rule, 1)
        cl.addLayout(head)

        self.lb_card_detail = QLabel("REB20=— · DD20=— · R_t=— · B_down=—")
        cl.addWidget(self.lb_card_detail)
        self.lb_card_chips = QLabel("")
        self.lb_card_chips.setObjectName("hint")
        self.lb_card_chips.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_card_chips.setMinimumWidth(1)
        cl.addWidget(self.lb_card_chips)
        self.lb_card_scan = QLabel("")
        self.lb_card_scan.setObjectName("hint")
        self.lb_card_scan.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_card_scan.setMinimumWidth(1)
        cl.addWidget(self.lb_card_scan)
        self.lb_card_meta = QLabel("")
        self.lb_card_meta.setObjectName("hint")
        self.lb_card_meta.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_card_meta.setMinimumWidth(1)
        cl.addWidget(self.lb_card_meta)
        layout.addWidget(card)

        head2 = QHBoxLayout()
        head2.setSpacing(8)
        self.lb_daily_title = _section_label("日级市场特征表")
        self.lb_daily_note = QLabel("双击任意一行 → 打开该判定日命中明细（不重新计算）")
        self.lb_daily_note.setObjectName("hint")
        self.lb_daily_note.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_daily_note.setMinimumWidth(1)
        self.btn_export_daily = QPushButton("导出日级特征 CSV")
        self.btn_export_daily.setToolTip("导出判定期 22 行 × 27 列（UTF-8 BOM，首行表头，数值 4 位小数，对齐 05/01）")
        self.btn_export_bin = QPushButton("导出当前特征分档 CSV")
        self.btn_export_bin.setToolTip("导出当前主特征与当前阈值的分档统计（UTF-8 BOM）")
        head2.addWidget(self.lb_daily_title)
        head2.addWidget(self.lb_daily_note, 1)
        head2.addWidget(self.btn_export_daily)
        head2.addWidget(self.btn_export_bin)
        layout.addLayout(head2)

        self.daily_model = DailyTableModel()
        self.daily_table = QTableView()
        self.daily_table.setModel(self.daily_model)
        self.daily_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.daily_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.daily_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.daily_table.setAlternatingRowColors(True)
        self.daily_table.setWordWrap(False)
        self.daily_table.setSortingEnabled(False)
        self.daily_table.verticalHeader().setDefaultSectionSize(24)
        header = self.daily_table.horizontalHeader()
        header.setHighlightSections(False)
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(False)
        for index, (_k, _t, width, _tip) in enumerate(DAILY_COLUMNS):
            self.daily_table.setColumnWidth(index, width)
        self.daily_table.setToolTip(
            "判定期内每个交易日一行（升序）；所选判定日高亮。\n"
            "事件率 = 该档命中事件数 / 档内只数 × 100%（股票×判定日事件，与扫描级一票一行的命中率数量级不同）"
        )
        layout.addWidget(self.daily_table, 3)

        head3 = QHBoxLayout()
        head3.setSpacing(8)
        self.lb_bin_title = _section_label("特征分档统计 · 当前主特征：REB20")
        self.lb_bin_summary = QLabel("")
        self.lb_bin_summary.setObjectName("hint")
        self.lb_bin_summary.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_bin_summary.setMinimumWidth(1)
        head3.addWidget(self.lb_bin_title)
        head3.addWidget(self.lb_bin_summary, 1)
        layout.addLayout(head3)

        self.bin_table = _make_table_widget(BIN_HEADERS, BIN_WIDTHS)
        self.bin_table.setToolTip(
            "日级特征按当前主特征与当前阈值分档：天数、日期、五档事件率、微/超、rho 均值/范围。\n"
            "改阈值或主特征只做内存重分档，不重跑引擎。"
        )
        layout.addWidget(self.bin_table, 2)

        # ---- N 敏感性（P1-a）：Tab1 底部折叠区；默认空态，计算后显示 16×12 表 ----
        self.nsens_box = QFrame()
        self.nsens_box.setObjectName("panelAlt")
        nl = QVBoxLayout(self.nsens_box)
        nl.setContentsMargins(12, 8, 12, 8)
        nl.setSpacing(4)

        ns_head = QHBoxLayout()
        ns_head.setSpacing(8)
        self.lb_nsens_title = _section_label("N 敏感性（固定 M=22 · N=22/41/59/83 · 日级事件率）")
        self.lb_nsens_empty = QLabel(NSENS_EMPTY_HINT)
        self.lb_nsens_empty.setObjectName("hint")
        self.lb_nsens_empty.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_nsens_empty.setMinimumWidth(1)
        self.btn_nsens = QPushButton("计算 N 敏感性")
        self.btn_nsens.setToolTip(
            "固定观察日 M=22（与顶栏 M/N 无关），对 N=22/41/59/83 各算一次日级事件率\n"
            "（REB20 四档 × 五档事件率 + rho）· 约 16–30 秒，后台线程、可取消\n"
            "N=83 且顶栏为默认 M=22/N=83 计算时，复用当前阶段结果"
        )
        self.btn_nsens_cancel = QPushButton("取消")
        self.btn_nsens_cancel.setVisible(False)
        self.btn_nsens_cancel.setToolTip("取消 N 敏感性计算（保留上次结果）")
        self.btn_export_nsens = QPushButton("导出 N 敏感性 CSV")
        self.btn_export_nsens.setToolTip(
            "导出 16 行 × 12 列（对齐 05；UTF-8 BOM，4 位小数；阈值 ≠3.0% 时文件名附加 _thrXpct）"
        )
        ns_head.addWidget(self.lb_nsens_title)
        ns_head.addWidget(self.lb_nsens_empty, 1)
        ns_head.addWidget(self.btn_nsens)
        ns_head.addWidget(self.btn_nsens_cancel)
        ns_head.addWidget(self.btn_export_nsens)
        nl.addLayout(ns_head)

        self.lb_nsens_progress = QLabel("")
        self.lb_nsens_progress.setObjectName("hint")
        self.lb_nsens_progress.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_nsens_progress.setMinimumWidth(1)
        nl.addWidget(self.lb_nsens_progress)

        self.lb_nsens_warn = QLabel("")
        self.lb_nsens_warn.setObjectName("warnHint")
        self.lb_nsens_warn.setWordWrap(True)
        self.lb_nsens_warn.setVisible(False)
        nl.addWidget(self.lb_nsens_warn)

        self.lb_nsens_note = QLabel("")
        self.lb_nsens_note.setObjectName("hint")
        self.lb_nsens_note.setWordWrap(True)
        self.lb_nsens_note.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_nsens_note.setMinimumWidth(1)
        self.lb_nsens_note.setVisible(False)
        nl.addWidget(self.lb_nsens_note)

        self.nsens_table = _make_table_widget(NSENS_HEADERS, NSENS_WIDTHS)
        self.nsens_table.setToolTip(
            "固定 M=22、N∈{22,41,59,83}：REB20 四档下的日级事件率(%)（股票×判定日事件）。\n"
            "与顶栏 M/N 无关；阈值跟随顶栏（只替换第一边界 6%/8% 固定，纯内存重分档）。\n"
            "事件率 ≠ 扫描级命中率（后者一票一行），两者不可互比。"
        )
        self.nsens_table.setVisible(False)
        nl.addWidget(self.nsens_table)
        layout.addWidget(self.nsens_box)
        layout.addStretch(1)
        self.daily_scroll.setWidget(content)
        outer.addWidget(self.daily_scroll)
        _fit_table_height(self.daily_table, 6, max_h=640, extra_h=16)
        return tab

    def _build_tab_scan(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        desc = QLabel(
            "固定实验序列 (M,N)=(3,7),(4,11)…(22,83)（满足 N=4M−5）· 结果仅取决于数据与市值分档，"
            "不随顶部 M/N 变化 · 点击计算 ≈ 数十秒，可取消"
        )
        desc.setObjectName("hint")
        desc.setWordWrap(True)
        layout.addWidget(desc)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_baseline = QPushButton("计算 20 次扫描基线")
        self.btn_baseline.setObjectName("primary")
        self.btn_baseline.setToolTip(
            "对 20 次扫描逐次调用 run_screen（每次的 M=k+2, N=4k+3）并聚合扫描期特征分档\n"
            "仅在点击时执行，后台线程、可取消；结果缓存在本页内存"
        )
        self.btn_baseline_cancel = QPushButton("取消")
        self.btn_baseline_cancel.setVisible(False)
        self.lb_scan_progress = QLabel("")
        self.lb_scan_progress.setObjectName("hint")
        self.lb_scan_progress.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_scan_progress.setMinimumWidth(1)
        row.addWidget(self.btn_baseline)
        row.addWidget(self.btn_baseline_cancel)
        row.addWidget(self.lb_scan_progress, 1)
        layout.addLayout(row)

        self.lb_scan_empty = QLabel(SCAN_EMPTY_HINT)
        self.lb_scan_empty.setObjectName("hint")
        self.lb_scan_empty.setAlignment(Qt.AlignCenter)
        self.lb_scan_empty.setWordWrap(True)
        layout.addWidget(self.lb_scan_empty, 1)

        self.scan_scroll = QScrollArea()
        self.scan_scroll.setWidgetResizable(True)
        self.scan_scroll.setFrameShape(QFrame.NoFrame)
        self.scan_content = QWidget()
        cl = QVBoxLayout(self.scan_content)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(6)

        # 扫描期特征分档
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(_section_label("扫描期特征分档"))
        row1.addWidget(_label("特征"))
        self.cb_scan_feature = QComboBox()
        for key in SCAN_FEATURES:
            self.cb_scan_feature.addItem(key, key)
        self.cb_scan_feature.setToolTip(
            "切换扫描期特征（同一批 20 次结果内存重分档，不重跑引擎）\n"
            "REB_start 使用当前阈值（默认 3.0%）；其余特征分档固定"
        )
        row1.addWidget(self.cb_scan_feature)
        self.lb_scan_feature_note = QLabel("")
        self.lb_scan_feature_note.setObjectName("hint")
        self.lb_scan_feature_note.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_scan_feature_note.setMinimumWidth(1)
        row1.addWidget(self.lb_scan_feature_note, 1)
        self.btn_export_scan_bins = QPushButton("导出分档表 CSV")
        self.btn_export_scan_bins.setToolTip("导出当前扫描期特征分档表（对齐 05/04）")
        row1.addWidget(self.btn_export_scan_bins)
        cl.addLayout(row1)

        self.scan_bin_table = _make_table_widget(SCAN_BIN_HEADERS, SCAN_BIN_WIDTHS)
        cl.addWidget(self.scan_bin_table)

        # 阈值敏感性
        row2 = QHBoxLayout()
        row2.setSpacing(8)
        row2.addWidget(_section_label("主特征阈值敏感性（REB_start：2.5 / 3.0 / 3.5 / 4.0%）"))
        self.lb_sens_note = QLabel("")
        self.lb_sens_note.setObjectName("hint")
        self.lb_sens_note.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_sens_note.setMinimumWidth(1)
        row2.addWidget(self.lb_sens_note, 1)
        self.btn_export_sens = QPushButton("导出敏感性 CSV")
        self.btn_export_sens.setToolTip("导出阈值敏感性四值表（对齐 05/06）")
        row2.addWidget(self.btn_export_sens)
        cl.addLayout(row2)

        self.lb_sens_warn = QLabel("")
        self.lb_sens_warn.setObjectName("warnHint")
        self.lb_sens_warn.setWordWrap(True)
        self.lb_sens_warn.setVisible(False)
        cl.addWidget(self.lb_sens_warn)

        self.sens_table = _make_table_widget(SENS_HEADERS, SENS_WIDTHS)
        cl.addWidget(self.sens_table)

        # 20 次明细
        row3 = QHBoxLayout()
        row3.setSpacing(8)
        row3.addWidget(_section_label("20 次扫描明细"))
        self.lb_scanhit_progress = QLabel("")
        self.lb_scanhit_progress.setObjectName("hint")
        self.lb_scanhit_progress.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_scanhit_progress.setMinimumWidth(1)
        self.btn_scanhit_cancel = QPushButton("取消")
        self.btn_scanhit_cancel.setVisible(False)
        self.btn_scanhit_cancel.setToolTip("取消第 k 次扫描命中明细计算（保留原结果）")
        row3.addWidget(self.lb_scanhit_progress, 1)
        row3.addWidget(self.btn_scanhit_cancel)
        self.btn_export_scan_detail = QPushButton("导出 20 次明细 CSV")
        self.btn_export_scan_detail.setToolTip("导出 20 次扫描明细（对齐 05/03）")
        row3.addWidget(self.btn_export_scan_detail)
        cl.addLayout(row3)

        self.scan_detail_table = _make_table_widget(
            SCAN_DETAIL_HEADERS, SCAN_DETAIL_WIDTHS
        )
        self.scan_detail_table.setToolTip(
            "20 次固定扫描序列（M=k+2, N=4k+3）明细；命中率为一票一行口径。\n"
            "双击任意一行 → 打开第 k 次扫描的命中股票明细（按需重算 1 次；\n"
            "第 20 次且当前阶段结果为 M=22/N=83 时直接复用、0 引擎）。"
        )
        cl.addWidget(self.scan_detail_table)
        cl.addStretch(1)
        self.scan_scroll.setWidget(self.scan_content)
        self.scan_scroll.setVisible(False)
        layout.addWidget(self.scan_scroll, 1)
        return tab

    def _build_tab_notes(self) -> QWidget:
        browser = QTextBrowser()
        browser.setOpenExternalLinks(False)
        browser.setHtml(self._notes_html())
        return browser

    @staticmethod
    def _notes_html() -> str:
        return f"""
<h3>口径与说明（市场阶段页）</h3>
<p><b>数据范围</b>：只读 data/rating.db；股票池 = 全市场非退市 5,584 只（含 ST/B/北交所）；
日级特征区间自指数基期 {BASE_DATE} 起至数据截止日；判定期为数据截止日往前 M 个交易日。</p>
<h4>1. 公式</h4>
<ul>
<li><b>R_t</b>：当日池内个股 pct_chg 的中位数（pct_chg 为空时用 (close/pre_close−1)×100 补）。</li>
<li><b>B_down / B_crash5 / B_limit</b>：pct_chg&lt;0 / ≤−5% / ≤−9.5% 的占比（%）。</li>
<li><b>DISP</b>：当日池内 pct_chg 的总体标准差（pp）。</li>
<li><b>等权中位指数 I_t</b>：{BASE_DATE} 收盘=100，I_t = I_(t-1) × (1 + R_t/100)。
自定义市场代理，不是交易所指数，也非市值加权指数。</li>
<li><b>R5</b> = (I_t / I_(t-5) − 1) × 100；<b>DD20</b> = (I_t / max(I_(t-19..t)) − 1) × 100；
<b>REB20</b> = (I_t / min(I_(t-19..t)) − 1) × 100；<b>VOL20</b> = 近 20 个 R_t 的样本标准差（pp）。</li>
<li><b>日级事件率</b> = 该档命中事件数 / (档内只数 N_tier × 天数) × 100%；
事件 = 股票×判定日（来自 run_screen 的 day_hit_set；缺市值 6 只保留事件数但不进入率/比值/rho）。</li>
<li><b>扫描级命中率</b> = 该档命中只数 / N_tier × 100%（每票一行）；档内值 = 各次扫描命中率的等权平均。</li>
<li><b>Spearman rho</b>：五档事件率/命中率与量级序号（1=微盘 … 5=超大盘）的秩相关（并列取平均秩）。</li>
</ul>
<h4>2. 五档边界（流通市值，亿元，左闭右开；基准日静态快照）</h4>
<p>微盘 &lt;30 ｜ 小盘 30–100 ｜ 中盘 100–300 ｜ 大盘 300–1000 ｜ 超大盘 ≥1000；
缺市值单列（不参与命中率、比值与秩相关）。与 core.tsdaily.SIZE_BUCKETS 同源。</p>
<h4>3. 阶段判定规则（阶段卡）</h4>
<ul>
<li>REB20 ≤ 阈值（默认 3.0%）：低位 · 微盘占优（微盘命中率随量级递减）。</li>
<li>REB20 &gt; 8%：高位 · 超大盘占优（随量级递增）。</li>
<li>中间（阈值, 8%]：中位 · 方向不明确；再用 DD20 辅助：≤−15% 深回撤 · 微盘占优；
(−10%, −5%] 中浅回撤 · 超大盘占优；其余标方向不稳。</li>
<li>阈值 3% 是样本内断点（2.5/3.0/3.5/4.0% 四值分组一致），不是普适规律；标签固定带「样本内」字样。</li>
</ul>
<h4>4. 方向范围</h4>
<p>本次方向仅实现「跌破参照日新低」（low），即本页标题下的「跌破参照日新低」；
突破新高（high）没有统计基准，留后续版本。</p>
<h4>5. 关键对照（扫描 9 vs 扫描 15）</h4>
<p>两者同为大跌窗口：MDD 均 −5.87%、MIN_R 均 −4.33%，但 REB_start 分别为 5.73% vs 0.00%，
量级关系方向相反：rho +0.90 vs −1.00（微/超 0.78 vs 4.07）。仅用窗口内最大回撤/最差单日
不能分离反转，起决定作用的是判定期开始时的市场相对 20 日低点的位置（REB_start）。</p>
<h4>6. 哪些特征能/不能分离反转</h4>
<ul>
<li>扫描级：REB_start 能（分段）；MDD、MIN_R、CUM、AVG_DOWN 不能。</li>
<li>日级：REB20、DD20 能（两端）；R_t、B_down、B_crash5、DISP 不能稳定分离。</li>
</ul>
<h4>7. N 敏感性（固定 M=22 · Tab1 底部）与扫描次 k 下钻（Tab2 双击行）</h4>
<ul>
<li><b>N 敏感性</b>：固定观察日 M=22，对 N=22/41/59/83 各算一次日级事件率（样本内 22 个判定日，默认 2026-11-19~2026-12-18），
<b>与顶栏 M/N 无关</b>；16 行 = 4 个 N × REB20 四档（默认 ≤3% / (3%,6%] / (6%,8%] / >8%）。</li>
<li><b>N 敏感性口径</b>：事件率 = 档内五档事件数合计 ÷ (档内只数 × 档内天数) × 100%（股票×判定日事件，缺市值不入率/rho）；
微/超 = 未舍入的 微盘率 ÷ 超大盘率；rho = 档内逐日「五档事件率 vs 量级序号」Spearman 的均值/最小/最大。事件率 ≠ 扫描级命中率。</li>
<li><b>阈值联动</b>：N 敏感性表跟随顶栏阈值但只替换第一边界（6%/8% 固定），纯内存重分档（毫秒级，不重跑引擎）；
阈值 ≠ 3.0% 时黄标提示「与 05 基线不同」且导出名附加 <code>_thrXpct</code>；默认 3.0% 与 05 逐格一致。</li>
<li><b>结论</b>：低点附近（≤3%）微盘占优与高反弹（>8%）超大盘占优跨 N=22–83 稳定；中间档 (6%,8%] 随 N 漂移，不单凭中间档下结论；(3%,6%] 仅 2 日、样本不足。</li>
<li><b>扫描次 k 下钻</b>：双击 Tab2「20 次扫描明细」第 k 行（k=1..20），参数固定为该行 M=k+2、N=4k+3，与顶栏无关；
主表 = 命中股票 <code>hits</code>（一票一行，全判定期去重；替代按需重算 1 次，第 20 次且同参时 0 引擎复用当前阶段结果）；
次页 = 逐判定日事件数（<code>day_hit_set</code>，股票×判定日事件，22 行）。<b>命中只数 ≠ 事件数</b>，两者不可互比；缺市值单列、不进率/rho。</li>
<li><b>缓存/失效</b>：N 敏感性与 k 下钻明细只存本页内存；「刷新市值分档」成功或数据截止日/分档基准日变化后一并失效并需重算；
仅改阈值/主特征/判定日不失效（阈值只重分档）。</li>
</ul>
<h4>8. 局限与注意事项</h4>
<ul>
<li><b>静态市值分档的前视偏差</b>：用基准日流通市值回看判定期事件，并非当时市值（P2 才评估 as-of 滚动）。</li>
<li><b>样本内阈值与小样本</b>：20 次扫描 / 22 个交易日、窗口高度重叠；无显著性检验，rho 均值/范围只是描述统计。</li>
<li><b>M/N 共线</b>：20 次序列满足 N=4M−5，扫描级无法区分阶段效应与 M/N 效应；日级固定 N 分析与 N 敏感性用于旁证。</li>
<li><b>日级事件率 ≠ 扫描级命中率</b>：前者是股票×判定日事件（可重复），后者一票一行，数值不可直接互比。</li>
<li><b>等权中位指数是自定义代理</b>：换成市值加权指数档位可能变化。</li>
<li><b>同期描述非预测</b>：REB20/DD20 使用判定日收盘数据，只陈述条件统计，不构成涨跌预测或交易建议。</li>
<li><b>缺市值 6 只</b>不参与五档率、比值与秩相关（仅保留事件数）。</li>
<li><b>扫描级基线</b>固定实验序列 (M,N)=(3,7),(4,11)…(22,83)，仅手动计算并缓存于本页内存；
「刷新市值分档」成功后失效。</li>
</ul>
"""

    # ---------------- 信号 ----------------
    def _wire(self) -> None:
        self.btn_recompute.clicked.connect(self.recompute)
        self.btn_cancel.clicked.connect(self._on_cancel_stage)
        self.btn_refresh_tier.clicked.connect(self.refresh_tier)
        self.cb_date.currentIndexChanged.connect(self._on_judge_date_changed)
        self.btn_prev.clicked.connect(lambda: self._step_judge(-1))
        self.btn_next.clicked.connect(lambda: self._step_judge(1))
        self.sp_m.valueChanged.connect(self._on_mn_changed)
        self.sp_n.valueChanged.connect(self._on_mn_changed)
        self.sp_thr.valueChanged.connect(self._on_threshold_changed)
        self.cb_feature.currentIndexChanged.connect(self._on_feature_changed)
        self.daily_table.clicked.connect(self._on_daily_clicked)
        self.daily_table.doubleClicked.connect(self._on_daily_double_clicked)
        self.btn_export_daily.clicked.connect(lambda: self.export_daily_csv())
        self.btn_export_bin.clicked.connect(lambda: self.export_bin_csv())
        self.btn_baseline.clicked.connect(self.compute_baseline)
        self.btn_baseline_cancel.clicked.connect(self._on_cancel_baseline)
        self.cb_scan_feature.currentIndexChanged.connect(self._on_scan_feature_changed)
        self.btn_export_scan_bins.clicked.connect(lambda: self.export_scan_bins_csv())
        self.btn_export_sens.clicked.connect(lambda: self.export_threshold_sens_csv())
        self.btn_export_scan_detail.clicked.connect(lambda: self.export_scan_detail_csv())
        self.btn_nsens.clicked.connect(self.compute_nsens)
        self.btn_nsens_cancel.clicked.connect(self._on_cancel_nsens)
        self.btn_export_nsens.clicked.connect(lambda: self.export_nsens_csv())
        self.btn_scanhit_cancel.clicked.connect(self._on_cancel_scanhit)
        self.scan_detail_table.doubleClicked.connect(
            self._on_scan_detail_double_clicked
        )

    # ---------------- 生命周期 ----------------
    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._auto_started and not self._shutting_down:
            self._auto_started = True
            self._auto_timer.start(0)

    def _on_auto_load(self) -> None:
        if self._shutting_down:
            return
        if self._result is None and not self._busy:
            self.recompute()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    def shutdown(self) -> None:
        """关闭/退出时取消后台任务并等待线程退出。"""
        self._shutting_down = True
        self.cancel_pending()
        for dialog in (self._detail_dialog, self._scanhit_dialog):
            if dialog is not None:
                dialog.close()
                dialog.deleteLater()
        self._detail_dialog = None
        self._scanhit_dialog = None

    def cancel_pending(self, timeout_ms: int = 6000) -> None:
        """自检/关闭用：停止自动首屏、取消全部 worker 并等待线程结束。"""
        self._auto_timer.stop()
        for worker in (
            self._stage_worker, self._baseline_worker,
            self._nsens_worker, self._scanhit_worker,
        ):
            if worker is not None:
                try:
                    worker.cancel()
                except Exception:                      # noqa: BLE001
                    pass
        self._wait_threads(timeout_ms)

    def _wait_threads(self, timeout_ms: int = 6000) -> None:
        deadline = time.monotonic() + timeout_ms / 1000.0
        app = QApplication.instance()
        while self._threads and time.monotonic() < deadline:
            if app is not None:
                app.processEvents()
            time.sleep(0.02)

    # ---------------- 参数/状态 ----------------
    def _threshold_value(self) -> float:
        return float(self.sp_thr.value())

    def _feature_key(self) -> str:
        return self.cb_feature.currentData() or "REB20"

    def _scan_feature_key(self) -> str:
        return self.cb_scan_feature.currentData() or "REB_start"

    def _is_busy_kind(self) -> bool:
        return bool(self._busy_kind)

    def _emit_busy_state(self) -> None:
        self.busy_changed.emit(bool(self._busy_kind))

    def _set_busy_ui(self, kind: str, busy: bool) -> None:
        self._busy_kind = kind if busy else ""
        self._busy = bool(busy)
        busy = bool(self._busy_kind)
        # 顶部控件仅在「阶段计算」期间禁用；基线计算不改顶部 M/N 语义（只禁基线入口）
        stage_busy = self._busy_kind == "stage"
        for widget in (self.sp_m, self.sp_n, self.sp_thr, self.cb_feature,
                       self.cb_date, self.btn_prev, self.btn_next):
            widget.setEnabled(not stage_busy)
        self.btn_recompute.setEnabled(not busy)
        self.btn_refresh_tier.setEnabled(not busy)
        self.btn_baseline.setEnabled(not busy and self._base is not None
                                     and self._tier is not None)
        self.btn_cancel.setVisible(self._busy_kind == "stage")
        self.btn_baseline_cancel.setVisible(self._busy_kind == "baseline")
        self.btn_nsens_cancel.setVisible(self._busy_kind == "nsens")
        self.btn_scanhit_cancel.setVisible(self._busy_kind == "scan_k")
        self.btn_export_daily.setEnabled(self._result is not None)
        self.btn_export_bin.setEnabled(self._result is not None)
        scan_ready = self._baseline is not None
        self.btn_export_scan_bins.setEnabled(scan_ready)
        self.btn_export_sens.setEnabled(scan_ready)
        self.btn_export_scan_detail.setEnabled(scan_ready)
        # P1：N 敏感性（固定 M=22）入口 / 导出
        self.btn_nsens.setEnabled(not busy and self._result is not None)
        self.btn_export_nsens.setEnabled(self._nsens is not None)
        self._emit_busy_state()

    def _mark_dirty(self, *_args) -> None:
        self._dirty = True
        self.lb_dirty.setVisible(True)

    def _on_mn_changed(self, *_args) -> None:
        if self.sp_m.value() > self.sp_n.value():
            self.sp_m.blockSignals(True)
            self.sp_m.setValue(self.sp_n.value())
            self.sp_m.blockSignals(False)
            self._hint(f"M 不能大于 N，已自动调整为 {self.sp_n.value()}")
        self._mark_dirty()

    # ---------------- 阈值/特征/判定日（本地即时） ----------------
    def _on_threshold_changed(self, *_args) -> None:
        self._refresh_warn_label()
        if self._result is not None:
            self._daily_bins_view = self._compute_daily_bins_view()
            self._refresh_stage_card()
            self._refresh_bin_table()
        if self._baseline is not None:
            self._scan_bins_view = self._baseline.bins_for_threshold(
                self._threshold_value()
            )
            self._refresh_scan_bin_table()
            self._refresh_sens_table()
        # N 敏感性：阈值只做纯内存重分档（<1ms、不重跑引擎、不动 events_by_n）
        if self._nsens is not None:
            self._refresh_nsens_table()

    def _on_feature_changed(self, *_args) -> None:
        self._refresh_bin_table()

    def _on_daily_clicked(self, index: QModelIndex) -> None:
        if self._result is None or not index.isValid():
            return
        row = self.daily_model.row_at(index.row())
        if row is None:
            return
        self._select_judge_date(row.date)

    def _on_judge_date_changed(self, *_args) -> None:
        day = self.cb_date.currentData() or ""
        if not day:
            return
        self._selected_day = day
        self.daily_model.set_selected(day)
        self._refresh_stage_card()
        self._update_date_nav()
        self._emit_status()

    def _select_judge_date(self, day: str) -> None:
        idx = self.cb_date.findData(day)
        if idx >= 0 and idx != self.cb_date.currentIndex():
            self.cb_date.setCurrentIndex(idx)
        elif idx >= 0:
            self._on_judge_date_changed()

    def _step_judge(self, delta: int) -> None:
        if self.cb_date.count() == 0:
            return
        idx = self.cb_date.currentIndex() + int(delta)
        if 0 <= idx < self.cb_date.count():
            self.cb_date.setCurrentIndex(idx)

    def _update_date_nav(self) -> None:
        if self._busy_kind == "stage":
            self.btn_prev.setEnabled(False)
            self.btn_next.setEnabled(False)
            return
        count = self.cb_date.count()
        idx = self.cb_date.currentIndex()
        self.btn_prev.setEnabled(count > 0 and idx > 0)
        self.btn_next.setEnabled(count > 0 and 0 <= idx < count - 1)

    def _fit_date_combo(self, dates: list[str]) -> None:
        """按最长日期文本撑开判定日下拉框，保证 YYYY-MM-DD 与下拉箭头完整可见。"""
        fm = self.cb_date.fontMetrics()
        text_w = max((fm.horizontalAdvance(str(d)) for d in dates), default=0)
        # 下拉箭头 18px + padding/边框/文本边距约 26px
        self.cb_date.setMinimumWidth(max(124, text_w + 44))

    def _populate_judge_dates(self, dates: list[str], preferred: str = "") -> None:
        self.cb_date.blockSignals(True)
        self.cb_date.clear()
        for day in dates:
            self.cb_date.addItem(day, day)
        target = preferred if preferred in dates else (dates[-1] if dates else "")
        idx = self.cb_date.findData(target) if target else -1
        if idx >= 0:
            self.cb_date.setCurrentIndex(idx)
        self.cb_date.blockSignals(False)
        self.cb_date.setEnabled(bool(dates) and self._busy_kind != "stage")
        self._fit_date_combo(dates)
        self._selected_day = self.cb_date.currentData() or ""
        self.daily_model.set_selected(self._selected_day)
        self._update_date_nav()

    # ---------------- 计算（重新计算 / 刷新市值分档） ----------------
    def recompute(self) -> None:
        """点【重新计算】：后台计算当前 M/N/阈值 的市场阶段。"""
        if self._busy_kind:
            return
        if self.sp_m.value() > self.sp_n.value():
            self.sp_m.blockSignals(True)
            self.sp_m.setValue(self.sp_n.value())
            self.sp_m.blockSignals(False)
        params = {
            "m": int(self.sp_m.value()),
            "n": int(self.sp_n.value()),
            "threshold": self._threshold_value(),
            "direction": DIR_LOW,
            "min_samples_pct": 80,
            "exclude_small": False,
            "agg_mode": "recent",
            "first_break_k": 0,
            "include_live": False,
        }
        self._start_stage_worker(params, refresh_tier=False)

    def refresh_tier(self) -> None:
        """【刷新市值分档】：重读最新含 circ_mv 交易日并重算当前视图。"""
        if self._busy_kind:
            return
        params = {
            "m": int(self.sp_m.value()),
            "n": int(self.sp_n.value()),
            "threshold": self._threshold_value(),
            "direction": DIR_LOW,
            "min_samples_pct": 80,
            "exclude_small": False,
            "agg_mode": "recent",
            "first_break_k": 0,
            "include_live": False,
        }
        self._pending_refresh = True
        self._start_stage_worker(params, refresh_tier=True)

    def _start_stage_worker(self, params: dict, refresh_tier: bool) -> None:
        self._dirty = False
        self.lb_dirty.setVisible(False)
        self.lb_error.setVisible(False)
        self.lb_error.setText("")
        prefix = "正在刷新市值分档并重新计算…" if refresh_tier else "正在计算市场阶段…"
        self.lb_progress.setText(prefix)
        self.lb_scan_progress.setText("")
        self._set_busy_ui("stage", True)
        self._hint(prefix)
        self._say(prefix)

        worker = StageWorker(
            self._db_path, params,
            base=self._base, tier=self._tier, daily_raw=self._daily_raw,
            refresh_tier=refresh_tier,
        )
        worker.progress.connect(self._on_stage_progress)
        worker.base_ready.connect(self._on_base_ready)
        self._stage_worker = worker
        self._run_worker(worker, self._on_stage_done, self._on_stage_failed)

    def _on_cancel_stage(self) -> None:
        if self._stage_worker is not None:
            self._stage_worker.cancel()
            self.lb_progress.setText("正在取消…")
            self._say("正在取消市场阶段计算…")

    def _on_base_ready(self, base) -> None:
        self._base = base

    def _on_stage_progress(self, payload: object) -> None:
        text = self._format_progress(payload)
        if not text:
            return
        self.lb_progress.setText(clip(text, 80))
        self.lb_progress.setToolTip(text)
        self._say(text)

    @staticmethod
    def _format_progress(payload: object) -> str:
        if isinstance(payload, str):
            return payload
        phase = getattr(payload, "phase", "")
        if phase == "scan":
            return (
                f"正在取数 · 第 {getattr(payload, 'done', 0)}/{getattr(payload, 'total', 0)} 块"
                f"（{getattr(payload, 'elapsed', 0.0):.1f}s）"
            )
        if phase == "judge":
            return (
                f"正在判定 · 第 {getattr(payload, 'done', 0)}/{getattr(payload, 'total', 0)} 只"
                f"（{getattr(payload, 'elapsed', 0.0):.1f}s）"
            )
        if phase == "meta":
            return "正在读取日历与股票池…"
        return str(payload)

    def _on_stage_done(self, payload: object) -> None:
        self._stage_worker = None
        was_refresh = self._pending_refresh
        self._pending_refresh = False
        self.lb_error.setVisible(False)
        self.lb_error.setText("")
        self.lb_progress.setText("")
        data = payload if isinstance(payload, dict) else {}
        result = data.get("result")
        base = data.get("base") or self._base
        tier = data.get("tier") or self._tier
        raw = data.get("daily_raw")
        if not isinstance(result, StageResult):
            self._set_busy_ui("", False)
            self._on_stage_failed({"code": "E09", "message": "市场阶段返回结果格式异常"})
            return

        old_tier_date = self._tier.snapshot_date if self._tier is not None else ""
        old_end = self._result.data_end if self._result is not None else ""
        preferred = self._selected_day

        self._result = result
        self._base = base
        self._tier = tier
        self._daily_raw = raw
        self._daily_bins_view = self._compute_daily_bins_view()

        # 扫描级基线只在「数据/市值分档变化」时失效；刷新市值分档无条件复位
        invalidated = False
        if self._baseline is not None:
            new_tier_date = tier.snapshot_date if tier is not None else ""
            if was_refresh or new_tier_date != old_tier_date or result.data_end != old_end:
                self._reset_baseline(
                    "市值分档已刷新 · 扫描级基线已失效，请点【计算 20 次扫描基线】"
                    if was_refresh else
                    "数据/分档基准日已变化 · 扫描级基线已失效，请重新计算"
                )
                invalidated = True
        elif was_refresh:
            self._reset_baseline(SCAN_EMPTY_HINT)
            invalidated = True

        # P1：N 敏感性与 k 下钻明细缓存与基线同源失效
        # （刷新市值分档成功 / 分档基准日变化 / 数据截止日变化 → 复位；仅 M/N 变化不失效）
        new_tier_date = tier.snapshot_date if tier is not None else ""
        if was_refresh or new_tier_date != old_tier_date or result.data_end != old_end:
            self._reset_nsens()
            self._reset_scanhit_cache()

        self._populate_judge_dates(result.judge_dates, preferred=preferred)
        self.daily_model.set_rows(result.daily_rows)
        self.daily_model.set_selected(self._selected_day)
        self._fit_daily_height()
        self._refresh_scope_label()
        self._refresh_warn_label()
        self._refresh_stage_card()
        self._refresh_bin_table()
        self._apply_baseline_views()
        self._scroll_to_selected()
        self._set_busy_ui("", False)

        if was_refresh:
            tier_date = tier.snapshot_date if tier is not None else "—"
            pool = result.params.get("pool", 0)
            msg = f"市值分档已刷新（基准日 {tier_date}，池 {pool:,} 只）"
            if invalidated:
                msg += " · 扫描级基线已复位"
            self._hint(msg)
            self._say(msg)
        else:
            msg = (
                f"计算完成 · 判定期 {result.judge_dates[0]}~{result.judge_dates[-1]} · "
                f"事件 {len(result.day_hit_set)} · 用时 {result.elapsed:.1f}s"
            )
            self._hint(msg)
            self._say(msg)
        self._emit_status()

    def _on_stage_failed(self, err: dict) -> None:
        self._stage_worker = None
        was_refresh = self._pending_refresh
        self._pending_refresh = False
        self._set_busy_ui("", False)
        self.lb_progress.setText("")
        code = str(err.get("code", ""))
        msg = str(err.get("message", "未知错误"))
        if code == "E04":
            text = "已取消市场阶段计算（保留上次结果）" if self._result is not None else "已取消市场阶段计算"
            self._hint(text)
            self._say(text)
            if was_refresh:
                self._pending_refresh = False
            return
        self.lb_error.setText(f"计算失败 · {clip(msg, 60)}")
        self.lb_error.setToolTip(msg)
        self.lb_error.setVisible(True)
        self._hint(f"计算失败（已保留上次结果）· {msg}")
        self._say(f"市场阶段失败 · {msg}")
        log.warning("市场阶段失败 %s · %s", code, msg)

    def _fit_daily_height(self) -> None:
        """日级表按判定日行数撑满（22 行 → 580px，含横向滚动条，全部判定日一屏可见、页面滚动）。"""
        rows = self.daily_model.rowCount()
        _fit_table_height(self.daily_table, max(6, rows), max_h=640, extra_h=16)

    def _scroll_to_selected(self) -> None:
        if not self._selected_day:
            return
        row = self.daily_model.row_for_date(self._selected_day)
        if row >= 0:
            idx = self.daily_model.index(row, 0)
            self.daily_table.scrollTo(idx, QAbstractItemView.PositionAtCenter)

    # ---------------- 扫描级基线 ----------------
    def compute_baseline(self) -> None:
        if self._busy_kind:
            return
        if self._base is None or self._tier is None:
            self._hint("请先完成一次市场阶段计算（点【重新计算】）")
            return
        reuse_k20 = stage_reuse_ok(
            self._result, self._base, self._tier, m=DEFAULT_M, n=DEFAULT_N
        )
        start_text = (
            "正在计算 20 次扫描基线（约数十秒，可取消；第 20 次复用当前阶段结果）…"
            if reuse_k20 else "正在计算 20 次扫描基线（约数十秒，可取消）…"
        )
        self.lb_scan_progress.setText(start_text)
        self.lb_progress.setText("正在计算 20 次扫描基线…")
        self._set_busy_ui("baseline", True)
        self._say("开始计算 20 次扫描基线…")
        worker = ScanBaselineWorker(
            self._db_path, self._base, self._tier,
            params={"min_samples_pct": 80},
            daily_raw=self._daily_raw,
            stage_result=self._result,
        )
        worker.progress.connect(self._on_baseline_progress)
        self._baseline_worker = worker
        self._run_worker(worker, self._on_baseline_done, self._on_baseline_failed)

    def _on_cancel_baseline(self) -> None:
        if self._baseline_worker is not None:
            self._baseline_worker.cancel()
            self.lb_scan_progress.setText("正在取消扫描级基线（等当前扫描结束）…")
            self._say("正在取消扫描级基线…")

    def _on_baseline_progress(self, payload: object) -> None:
        text = self._format_progress(payload)
        if not text:
            return
        self.lb_scan_progress.setText(clip(text, 80))
        self.lb_scan_progress.setToolTip(text)
        self.lb_progress.setText(clip(text, 80))
        self._say(text)

    def _on_baseline_done(self, result: object) -> None:
        self._baseline_worker = None
        self.lb_scan_progress.setText("")
        self.lb_progress.setText("")
        if not isinstance(result, ScanBaselineResult):
            self._set_busy_ui("", False)
            self._on_baseline_failed({"code": "E09", "message": "扫描级基线返回结果格式异常"})
            return
        self._baseline = result
        self._scan_bins_view = result.bins_for_threshold(self._threshold_value())
        self._apply_baseline_views()
        self._set_busy_ui("", False)
        reused_scans = [int(x) for x in (result.params.get("reused_scans") or [])]
        msg = f"扫描级基线完成 · 20 次扫描 · 用时 {result.elapsed:.1f}s"
        if reused_scans:
            msg += f"（第 {'/'.join(str(x) for x in reused_scans)} 次复用当前阶段结果）"
        self._hint(msg)
        self._say(msg)
        self._emit_status()

    def _on_baseline_failed(self, err: dict) -> None:
        self._baseline_worker = None
        self.lb_scan_progress.setText("")
        self.lb_progress.setText("")
        self._set_busy_ui("", False)
        code = str(err.get("code", ""))
        msg = str(err.get("message", "未知错误"))
        if code == "E04":
            text = "已取消扫描级基线计算（保留上次结果）" if self._baseline is not None else "已取消扫描级基线计算"
            self._hint(text)
            self._say(text)
            return
        self.lb_error.setText(f"扫描级基线失败 · {clip(msg, 60)}")
        self.lb_error.setToolTip(msg)
        self.lb_error.setVisible(True)
        self._hint(f"扫描级基线失败 · {msg}")
        self._say(f"扫描级基线失败 · {msg}")
        log.warning("扫描级基线失败 %s · %s", code, msg)

    def _reset_baseline(self, message: str = SCAN_EMPTY_HINT) -> None:
        self._baseline = None
        self._scan_bins_view = {}
        self.lb_scan_empty.setText(message)
        self.lb_scan_empty.setVisible(True)
        self.scan_scroll.setVisible(False)
        self.lb_scan_progress.setText("")
        self.lb_sens_warn.setVisible(False)
        self.lb_sens_warn.setText("")
        self.sens_table.setRowCount(0)
        self.scan_bin_table.setRowCount(0)
        self.scan_detail_table.setRowCount(0)
        scan_ready = False
        self.btn_export_scan_bins.setEnabled(scan_ready)
        self.btn_export_sens.setEnabled(scan_ready)
        self.btn_export_scan_detail.setEnabled(scan_ready)
        self._reset_scanhit_cache()

    # ---------------- P1-a：N 敏感性（固定 M=22） ----------------
    def compute_nsens(self) -> None:
        """【计算 N 敏感性】：固定 M=22，N∈{22,41,59,83}（后台线程、可取消）。"""
        if self._busy_kind:
            return
        if self._result is None or self._base is None or self._tier is None:
            self._hint("请先完成一次市场阶段计算（点【重新计算】）")
            return
        self.lb_error.setVisible(False)
        self.lb_error.setText("")
        ns_text = "/".join(str(x) for x in NS_SENS_NS)
        text = (
            f"正在计算 N 敏感性（固定 M={NS_SENS_M}，N={ns_text}，约 16–30s，可取消）…"
        )
        self.lb_nsens_progress.setText(text)
        self.lb_nsens_progress.setToolTip(text)
        self.lb_progress.setText("正在计算 N 敏感性…")
        self._set_busy_ui("nsens", True)
        self._hint(text)
        self._say("开始计算 N 敏感性（固定 M=22，与顶栏 M/N 无关）…")
        worker = NSensWorker(
            self._db_path, self._base, self._tier,
            daily_raw=self._daily_raw,
            params={"threshold": self._threshold_value()},
            stage_result=self._result,
        )
        worker.progress.connect(self._on_nsens_progress)
        self._nsens_worker = worker
        self._run_worker(worker, self._on_nsens_done, self._on_nsens_failed)

    def _on_cancel_nsens(self) -> None:
        if self._nsens_worker is not None:
            self._nsens_worker.cancel()
            self.lb_nsens_progress.setText("正在取消 N 敏感性…")
            self._say("正在取消 N 敏感性计算…")

    def _on_nsens_progress(self, payload: object) -> None:
        text = self._format_progress(payload)
        if not text:
            return
        self.lb_nsens_progress.setText(clip(text, 96))
        self.lb_nsens_progress.setToolTip(text)
        self.lb_progress.setText(clip(text, 80))
        self._say(text)

    def _on_nsens_done(self, result: object) -> None:
        self._nsens_worker = None
        self.lb_nsens_progress.setText("")
        self.lb_progress.setText("")
        if not isinstance(result, NSensResult):
            self._set_busy_ui("", False)
            self._on_nsens_failed({"code": "E09", "message": "N 敏感性返回结果格式异常"})
            return
        self._nsens = result
        self._nsens_rows = []
        self._refresh_nsens_table()
        self._set_busy_ui("", False)
        reused = [int(x) for x in (result.params.get("reused_ns") or [])]
        msg = (
            f"N 敏感性完成 · 固定 M={result.m} · 4 个 N × 4 档 · 用时 {result.elapsed:.1f}s"
            + (f"（N={'/'.join(str(x) for x in reused)} 复用当前阶段结果）" if reused else "")
        )
        self._hint(msg)
        self._say(msg)
        self._emit_status()

    def _on_nsens_failed(self, err: dict) -> None:
        self._nsens_worker = None
        self.lb_nsens_progress.setText("")
        self.lb_progress.setText("")
        self._set_busy_ui("", False)
        code = str(err.get("code", ""))
        msg = str(err.get("message", "未知错误"))
        if code == "E04":
            text = (
                "已取消 N 敏感性计算（保留上次结果）"
                if self._nsens is not None else "已取消 N 敏感性计算"
            )
            self._hint(text)
            self._say(text)
            return
        self.lb_error.setText(f"N 敏感性失败 · {clip(msg, 60)}")
        self.lb_error.setToolTip(msg)
        self.lb_error.setVisible(True)
        self._hint(f"N 敏感性失败 · {msg}")
        self._say(f"N 敏感性失败 · {msg}")
        log.warning("N 敏感性失败 %s · %s", code, msg)

    @staticmethod
    def _nsens_warn_text(threshold: float) -> str:
        """阈值 ≠ 3.0% 时的黄标提示（纯文字，空串 = 不显示）。"""
        thr = float(threshold)
        if abs(thr - DEFAULT_THRESHOLD) < 1e-9:
            return ""
        return (
            f"当前阈值 {thr:.1f}% ≠ 3.0%（05 基线）：仅首边界变化（6%/8% 固定），"
            "与 05 基线表不同；导出文件名附加 _thr"
            f"{_thr_tag(thr)}pct"
        )

    def _refresh_nsens_table(self) -> None:
        """重画 N 敏感性表（阈值变化时只重分档，毫秒级、不重跑引擎）。"""
        res = self._nsens
        default_title = (
            f"N 敏感性（固定 M={NS_SENS_M} · N=22/41/59/83 · 日级事件率）"
        )
        if res is None:
            self._nsens_rows = []
            self.lb_nsens_title.setText(default_title)
            self.lb_nsens_empty.setText(NSENS_EMPTY_HINT)
            self.lb_nsens_empty.setVisible(True)
            self.lb_nsens_warn.setText("")
            self.lb_nsens_warn.setVisible(False)
            self.lb_nsens_note.setText("")
            self.lb_nsens_note.setVisible(False)
            self.nsens_table.setRowCount(0)
            self.nsens_table.setVisible(False)
            self.btn_export_nsens.setEnabled(False)
            return
        thr = self._threshold_value()
        rows = res.rows_for_threshold(thr)
        self._nsens_rows = rows
        first = res.judge_dates[0] if res.judge_dates else "—"
        last = res.judge_dates[-1] if res.judge_dates else "—"
        ns_text = "/".join(str(x) for x in res.n_values)
        self.lb_nsens_title.setText(
            f"N 敏感性（固定 M={res.m} · 与顶栏 M/N 无关 · N={ns_text} · "
            f"判定日 {first}~{last} · 日级事件率口径）"
        )
        reused = [int(x) for x in (res.params.get("reused_ns") or [])]
        info = (
            f"已计算 · 固定 M={res.m} · 判定日 {first}~{last} · 用时 {res.elapsed:.1f}s"
            + (f" · N={'/'.join(str(x) for x in reused)} 复用当前阶段结果" if reused else "")
            + " · 改阈值/主特征/判定日不重算；刷新市值分档或数据变化后失效"
        )
        self.lb_nsens_empty.setText(info)
        self.lb_nsens_empty.setVisible(True)

        cells: list[list[str]] = []
        tips: list[list[str]] = []
        for r in rows:
            if r.days == 0 or not r.rates:
                rates = ["—"] * 5
                ratio = rho_mean = rho_min = rho_max = "—"
            else:
                rates = [_fmt(x, 2) for x in r.rates[:5]]
                ratio = _fmt(r.ratio, 2)
                rho_mean = _fmt(r.rho_mean, 2, sign=True)
                rho_min = _fmt(r.rho_min, 2, sign=True)
                rho_max = _fmt(r.rho_max, 2, sign=True)
            cells.append([
                str(r.n), r.bucket, str(r.days), *rates,
                ratio, rho_mean, rho_min, rho_max,
            ])
            tips.append([
                f"N={r.n}（固定 M={res.m}）",
                f"REB20 {r.bucket}（阈值 {thr:.1f}% 只换第一边界）",
                f"该档判定日数 {r.days}" + (f"（{r.dates[0]}~{r.dates[-1]}）" if r.dates else ""),
                "微盘事件率(%)：微盘事件数 ÷ (微盘只数 × 天数) × 100",
                "小盘事件率(%)", "中盘事件率(%)", "大盘事件率(%)",
                "超大盘事件率(%)：超大盘事件数 ÷ (超大盘只数 × 天数) × 100",
                "微盘事件率 ÷ 超大盘事件率（未舍入值）",
                "档内逐判定日 rho 均值（五档事件率 vs 量级序号）",
                "档内逐判定日 rho 最小", "档内逐判定日 rho 最大",
            ])
        _fill_grid(
            self.nsens_table, cells, tips,
            right_cols={0, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11},
        )
        _fit_table_height(self.nsens_table, max(1, len(cells)), max_h=480)
        self.nsens_table.setVisible(True)

        self.lb_nsens_note.setText(NSENS_NOTE)
        self.lb_nsens_note.setToolTip(
            f"{NSENS_NOTE}\n当前阈值 {thr:.1f}% · 固定 M={res.m} · 判定日 {first}~{last} · "
            "事件率口径为「股票×判定日」，与扫描级一票一行命中率不可互比"
        )
        self.lb_nsens_note.setVisible(True)

        warn = self._nsens_warn_text(thr)
        self.lb_nsens_warn.setText(warn)
        self.lb_nsens_warn.setVisible(bool(warn))
        self.btn_export_nsens.setEnabled(True)

    def _reset_nsens(self, message: str = NSENS_EMPTY_HINT) -> None:
        """N 敏感性缓存失效（刷新市值分档 / 分档基准日或数据截止日变化）。"""
        self._nsens = None
        self._nsens_rows = []
        self.lb_nsens_title.setText(
            f"N 敏感性（固定 M={NS_SENS_M} · N=22/41/59/83 · 日级事件率）"
        )
        self.lb_nsens_empty.setText(message)
        self.lb_nsens_empty.setVisible(True)
        self.lb_nsens_progress.setText("")
        self.lb_nsens_progress.setToolTip("")
        self.lb_nsens_warn.setText("")
        self.lb_nsens_warn.setVisible(False)
        self.lb_nsens_note.setText("")
        self.lb_nsens_note.setVisible(False)
        self.nsens_table.setRowCount(0)
        self.nsens_table.setVisible(False)
        self.btn_export_nsens.setEnabled(False)

    # ---------------- P1-b：按扫描次 k 下钻命中明细 ----------------
    def _on_scan_detail_double_clicked(self, index: QModelIndex) -> None:
        if self._baseline is None:
            self._hint("尚未计算扫描级基线 · 先点【计算 20 次扫描基线】，再双击第 k 行")
            return
        if not index.isValid():
            return
        item = self.scan_detail_table.item(index.row(), 0)
        if item is None:
            return
        try:
            k = int(str(item.text()).strip())
        except ValueError:
            return
        self.open_scan_hits(k)

    def open_scan_hits(self, k: int) -> None:
        """打开第 k 次扫描命中明细：有缓存直接开弹窗，否则按需计算一次。"""
        if self._busy_kind:
            self._hint("正在计算中 · 请等待当前任务完成或取消后再双击")
            return
        if self._baseline is None:
            self._hint("尚未计算扫描级基线 · 先点【计算 20 次扫描基线】")
            return
        try:
            kk = int(k)
        except (TypeError, ValueError):
            self._hint(f"扫描次 k 非法：{k!r}")
            return
        if not (1 <= kk <= len(SCANS)):
            self._hint(f"扫描次 k 需在 1–{len(SCANS)} 之间（当前 {k}）")
            return
        cached = self._scanhit_cache.get(kk)
        if cached is not None:
            self._show_scan_hit_dialog(cached)
            return
        if self._base is None or self._tier is None:
            self._hint("请先完成一次市场阶段计算（点【重新计算】）")
            return
        m_days, n_days = SCANS[kk - 1]
        reuse = (
            kk == len(SCANS)
            and stage_reuse_ok(self._result, self._base, self._tier, m=m_days, n=n_days)
        )
        if reuse:
            text = (
                f"正在组装第 {kk} 次扫描命中明细（M={m_days}, N={n_days}，"
                "复用当前阶段结果）…"
            )
        else:
            text = f"正在计算第 {kk} 次扫描命中明细（M={m_days}, N={n_days}）…"
        self.lb_scanhit_progress.setText(text)
        self.lb_scanhit_progress.setToolTip(text)
        self.lb_progress.setText(clip(text, 80))
        self._set_busy_ui("scan_k", True)
        self._hint(text)
        self._say(text)
        worker = ScanHitsWorker(
            self._db_path, self._base, self._tier, kk,
            daily_raw=self._daily_raw,
            stage_result=self._result,
            params={"min_samples_pct": 80},
        )
        worker.progress.connect(self._on_scanhit_progress)
        self._scanhit_worker = worker
        self._run_worker(worker, self._on_scanhit_done, self._on_scanhit_failed)

    def _on_cancel_scanhit(self) -> None:
        if self._scanhit_worker is not None:
            self._scanhit_worker.cancel()
            self.lb_scanhit_progress.setText("正在取消扫描命中明细…")
            self._say("正在取消扫描命中明细计算…")

    def _on_scanhit_progress(self, payload: object) -> None:
        text = self._format_progress(payload)
        if not text:
            return
        self.lb_scanhit_progress.setText(clip(text, 96))
        self.lb_scanhit_progress.setToolTip(text)
        self.lb_progress.setText(clip(text, 80))
        self._say(text)

    def _on_scanhit_done(self, detail: object) -> None:
        self._scanhit_worker = None
        self.lb_scanhit_progress.setText("")
        self.lb_progress.setText("")
        if not isinstance(detail, ScanHitDetail):
            self._set_busy_ui("", False)
            self._on_scanhit_failed({"code": "E09", "message": "扫描命中明细返回结果格式异常"})
            return
        self._set_busy_ui("", False)
        self._cache_scanhit(detail)
        self._show_scan_hit_dialog(detail)
        msg = (
            f"第 {detail.k} 次扫描命中明细完成 · M={detail.m} N={detail.n} · "
            f"命中 {detail.hit_total} 只 · 事件 {detail.event_total} · 用时 {detail.elapsed:.1f}s"
            + ("（复用当前阶段结果）" if detail.reused else "")
        )
        self._hint(msg)
        self._say(msg)

    def _on_scanhit_failed(self, err: dict) -> None:
        self._scanhit_worker = None
        self.lb_scanhit_progress.setText("")
        self.lb_progress.setText("")
        self._set_busy_ui("", False)
        code = str(err.get("code", ""))
        msg = str(err.get("message", "未知错误"))
        if code == "E04":
            self._hint("已取消扫描命中明细计算（保留已缓存结果）")
            self._say("已取消扫描命中明细计算")
            return
        self.lb_error.setText(f"扫描命中明细失败 · {clip(msg, 60)}")
        self.lb_error.setToolTip(msg)
        self.lb_error.setVisible(True)
        self._hint(f"扫描命中明细失败 · {msg}")
        self._say(f"扫描命中明细失败 · {msg}")
        log.warning("扫描命中明细失败 %s · %s", code, msg)

    def _cache_scanhit(self, detail: ScanHitDetail) -> None:
        """k 明细缓存（会话内 LRU 上限 3 条：插入序超过 3 淘汰最早）。"""
        cache = self._scanhit_cache
        cache.pop(detail.k, None)
        cache[detail.k] = detail
        while len(cache) > SCANHIT_CACHE_LIMIT:
            oldest = next(iter(cache))
            cache.pop(oldest, None)

    def _show_scan_hit_dialog(self, detail: ScanHitDetail) -> None:
        if self._scanhit_dialog is not None:
            old = self._scanhit_dialog
            self._scanhit_dialog = None
            old.close()
            old.deleteLater()
        dialog = ScanHitsDialog(detail, parent=self)
        self._scanhit_dialog = dialog
        dialog.finished.connect(lambda _r, d=dialog: self._on_scanhit_dialog_closed(d))
        dialog.show()
        self._say(
            f"打开第 {detail.k} 次扫描命中明细 · 命中 {detail.hit_total} 只 · "
            f"事件 {detail.event_total}"
        )

    def _on_scanhit_dialog_closed(self, dialog: ScanHitsDialog) -> None:
        if self._scanhit_dialog is dialog:
            self._scanhit_dialog = None

    def _reset_scanhit_cache(self) -> None:
        """k 下钻缓存失效：清空缓存并关闭已打开的弹窗。"""
        self._scanhit_cache.clear()
        self.lb_scanhit_progress.setText("")
        self.lb_scanhit_progress.setToolTip("")
        if self._scanhit_dialog is not None:
            old = self._scanhit_dialog
            self._scanhit_dialog = None
            old.close()
            old.deleteLater()

    # ---------------- 视图刷新 ----------------
    def _compute_daily_bins_view(self) -> dict[str, list[BinRow]]:
        res = self._result
        if res is None:
            return {}
        thr = self._threshold_value()
        stored = float(res.params.get("threshold", DEFAULT_THRESHOLD))
        if abs(thr - stored) < 1e-9:
            return res.daily_bins
        return res.bins_for_threshold(thr)

    def _refresh_scope_label(self) -> None:
        res = self._result
        tier = self._tier
        if res is None or tier is None:
            text = (
                "全市场 — 只 · 流通市值分档基准日 —（静态）· 样本占比≥80% · "
                f"方向：{DIRECTION_TEXT} · 数据截止 —"
            )
        else:
            pool = res.params.get("pool", tier.pool_size)
            text = (
                f"全市场 {int(pool):,} 只 · 流通市值分档基准日 {tier.snapshot_date}（静态）· "
                f"样本占比≥80% · 方向：{DIRECTION_TEXT} · 数据截止 {res.data_end}"
            )
        self.lb_scope.setText(text)
        self.lb_scope.setToolTip(
            text + "\n池 = dim_stock 非退市 / active；五档边界 30/100/300/1000 亿元（左闭右开）；"
            "缺市值单列，不参与率/比值/rho"
        )

    def _refresh_warn_label(self) -> None:
        thr = self._threshold_value()
        text = (
            f"量级分档为基准日静态快照（存在前视偏差）· {thr:.1f}% 为样本内阈值 · "
            "特征为同期状态描述，非预测"
        )
        self.lb_warn.setText(text)
        self.lb_warn.setToolTip(
            text + "\n3% 位于样本自然断点 2.41% 与 4.04% 之间；2.5/3.0/3.5/4.0% 四值分组一致"
        )

    def _refresh_stage_card(self) -> None:
        res = self._result
        if res is None:
            self.lb_card_tag.setText("尚未计算")
            self.lb_card_rule.setText("")
            self.lb_card_detail.setText("REB20=— · DD20=— · R_t=— · B_down=—")
            self.lb_card_chips.setText("")
            self.lb_card_scan.setText("")
            self.lb_card_meta.setText("")
            return
        day = self._selected_day or res.judge_dates[-1]
        row = res.row_for(day)
        if row is None:
            self.lb_card_tag.setText("无该判定日")
            return
        thr = self._threshold_value()
        verdict = stage_verdict(row, thr)
        self.lb_card_tag.setText(verdict.label)
        self.lb_card_rule.setText(f"依据：{verdict.rule}" if verdict.rule else "")
        self.lb_card_detail.setText(
            f"REB20={_fmt_pct(row.rebound20)} · DD20={_fmt_pct(row.dd20)} · "
            f"R_t={_fmt_pct(row.ret_med)} · B_down={_fmt_pct(row.down_share, sign=False)}"
        )
        label = daily_bucket_label("REB20", row.rebound20, thr)
        bin_row = next(
            (r for r in self._daily_bins_view.get("REB20", []) if r.bucket == label), None
        )
        if bin_row is not None and bin_row.count and bin_row.rho_mean is not None:
            ratio = "—" if bin_row.ratio is None else f"{bin_row.ratio:.2f}"
            chip = (
                f"当前 REB20 档（{label}）：{bin_row.count} 日 · 微/超 {ratio} · "
                f"rho 均值 {bin_row.rho_mean:+.2f}（最小 {bin_row.rho_min:+.2f} / 最大 {bin_row.rho_max:+.2f}）"
            )
        elif row.rebound20 is None:
            chip = "当前判定日 REB20 为空（预热不足），不参与分档"
        else:
            chip = f"当前 REB20 档（{label or '—'}）：—"
        self.lb_card_chips.setText(chip)
        self.lb_card_chips.setToolTip(chip + "\n取当前阈值下的 REB20 分档统计（来自已加载结果，不硬编码）")

        sf = res.scan_features
        scan_text = (
            f"当前判定期 REB_start={_fmt_pct(sf.REB_start)} · "
            f"阈值 {thr:.1f}%（样本内阈值）· 同期状态描述 · 非预测"
        )
        self.lb_card_scan.setText(scan_text)
        self.lb_card_scan.setToolTip(
            f"判定期 {sf.first}~{sf.last}（M={sf.m}）\n"
            f"REB_start={_fmt_pct(sf.REB_start)} · DD_start={_fmt_pct(sf.DD_start)}\n"
            f"CUM={_fmt_pct(sf.CUM)} · MDD={_fmt_pct(sf.MDD)} · MIN_R={_fmt_pct(sf.MIN_R)}\n"
            f"AVG_DOWN={_fmt_pct(sf.AVG_DOWN, sign=False)} · VOL={_fmt(sf.VOL, 2)} · "
            f"MAX_CRASH5={_fmt_pct(sf.MAX_CRASH5, sign=False)}\n"
            "样本内阈值 · 同期描述 · 非预测"
        )
        tier = self._tier
        base_snap = tier.snapshot_date if tier is not None else "—"
        meta_text = (
            f"数据截止 {res.data_end} · 判定日 {day} · "
            f"M={res.params.get('m', '—')} · N={res.params.get('n', '—')} · "
            f"阈值 {thr:.1f}% · 分档基准日 {base_snap}"
        )
        self.lb_card_meta.setText(meta_text)

    def _refresh_bin_table(self) -> None:
        key = self._feature_key()
        self.lb_bin_title.setText(
            f"特征分档统计 · 当前主特征：{key}（{DAILY_FEATURE_NAMES.get(key, '')}）"
        )
        res = self._result
        if res is None:
            self.lb_bin_summary.setText("尚未计算")
            self.lb_bin_summary.setToolTip("")
            _fill_grid(self.bin_table, [])
            _fit_table_height(self.bin_table, 1, max_h=120)
            return
        summary = DAILY_FEATURE_SUMMARY.get(key, "")
        if key == "REB20":
            summary = f"阈值 {self._threshold_value():.1f}% · {summary}"
        self.lb_bin_summary.setText(summary)
        self.lb_bin_summary.setToolTip(f"{key}：{summary}")
        rows = self._daily_bins_view.get(key, [])
        cells: list[list[str]] = []
        tips: list[list[str]] = []
        for r in rows:
            count = r.count
            if count == 0 or not r.rates:
                rates = "—"
                items_text = "—"
                ratio = rho_mean = rho_min = rho_max = "—"
            else:
                rates = "/".join(f"{x:.2f}" for x in r.rates)
                if len(r.items) <= 6:
                    items_text = ", ".join(r.items)
                else:
                    items_text = f"{r.span}（共 {len(r.items)} 日）"
                ratio = _fmt(r.ratio, 2)
                rho_mean = _fmt(r.rho_mean, 2, sign=True)
                rho_min = _fmt(r.rho_min, 2, sign=True)
                rho_max = _fmt(r.rho_max, 2, sign=True)
            cells.append([
                r.feature, r.bucket, str(count), items_text, rates,
                ratio, rho_mean, rho_min, rho_max, r.can_separate,
            ])
            tips.append([
                DAILY_FEATURE_NAMES.get(key, r.feature),
                f"{r.bucket}（{DAILY_FEATURE_NAMES.get(key, '')}）",
                "满足该档的天数",
                ", ".join(r.items) if r.items else "—",
                f"五档事件率(%)：微盘/{TIERS[1]}/{TIERS[2]}/{TIERS[3]}/超大盘 = {rates}",
                "微盘事件率 ÷ 超大盘事件率",
                "档内逐日秩相关均值（五档事件率 vs 量级序号）",
                "档内逐日秩相关最小",
                "档内逐日秩相关最大",
                r.can_separate,
            ])
        _fill_grid(self.bin_table, cells, tips, right_cols={2, 4, 5, 6, 7, 8})
        _fit_table_height(self.bin_table, len(cells), max_h=420)

    # ---------------- 扫描级视图 ----------------
    def _apply_baseline_views(self) -> None:
        base = self._baseline
        if base is None:
            self.lb_scan_empty.setVisible(True)
            self.scan_scroll.setVisible(False)
            scan_ready = False
            self.btn_export_scan_bins.setEnabled(scan_ready)
            self.btn_export_sens.setEnabled(scan_ready)
            self.btn_export_scan_detail.setEnabled(scan_ready)
            return
        self.lb_scan_empty.setVisible(False)
        self.scan_scroll.setVisible(True)
        if not self._scan_bins_view:
            self._scan_bins_view = base.bins_for_threshold(self._threshold_value())
        self._refresh_scan_bin_table()
        self._refresh_sens_table()
        self._fill_scan_detail()
        scan_ready = True
        self.btn_export_scan_bins.setEnabled(scan_ready)
        self.btn_export_sens.setEnabled(scan_ready)
        self.btn_export_scan_detail.setEnabled(scan_ready)

    def _on_scan_feature_changed(self, *_args) -> None:
        if self._baseline is not None:
            self._refresh_scan_bin_table()

    def _refresh_scan_bin_table(self) -> None:
        key = self._scan_feature_key()
        base = self._baseline
        if base is None:
            return
        note = SCAN_FEATURE_SUMMARY.get(key, "")
        if key == "REB_start":
            note = f"当前阈值 {self._threshold_value():.1f}% · {note}"
        self.lb_scan_feature_note.setText(note)
        self.lb_scan_feature_note.setToolTip(
            f"{key}（{SCAN_FEATURE_NAMES.get(key, '')}）：{note}"
        )
        rows = self._scan_bins_view.get(key, [])
        cells: list[list[str]] = []
        tips: list[list[str]] = []
        for r in rows:
            if r.count == 0 or not r.rates:
                rates = ["—"] * 5
                ratio = rho_mean = rho_min = rho_max = "—"
            else:
                rates = [f"{x:.2f}" for x in r.rates]
                ratio = _fmt(r.ratio, 2)
                rho_mean = _fmt(r.rho_mean, 2, sign=True)
                rho_min = _fmt(r.rho_min, 2, sign=True)
                rho_max = _fmt(r.rho_max, 2, sign=True)
            items_text = ", ".join(r.items) if r.items else "—"
            cells.append([
                r.bucket, str(r.count), items_text, *rates,
                ratio, rho_mean, rho_min, rho_max, r.can_separate,
            ])
            tips.append([
                f"{r.bucket}（{SCAN_FEATURE_NAMES.get(key, '')}）",
                "落入该档的扫描次数",
                ", ".join(r.items) if r.items else "—",
                "微盘平均命中率(%)", "小盘平均命中率(%)", "中盘平均命中率(%)",
                "大盘平均命中率(%)", "超大盘平均命中率(%)",
                "微盘 ÷ 超大盘（档内均值）",
                "档内 rho 均值", "档内 rho 最小", "档内 rho 最大",
                r.can_separate,
            ])
        _fill_grid(self.scan_bin_table, cells, tips, right_cols={1, 3, 4, 5, 6, 7, 8, 9, 10, 11})
        _fit_table_height(self.scan_bin_table, max(1, len(cells)), max_h=420)

    def _refresh_sens_table(self) -> None:
        base = self._baseline
        if base is None:
            return
        thr = self._threshold_value()
        cells: list[list[str]] = []
        highlight_row = -1
        for i, r in enumerate(base.threshold_sens):
            if abs(r.threshold - thr) < 1e-9:
                highlight_row = i
            cells.append([
                f"{r.threshold:.1f}", ", ".join(r.low_items) or "—", str(r.low_count),
                _fmt(r.low_ratio, 2), _fmt(r.low_rho_mean, 2, sign=True),
                str(r.rest_count), _fmt(r.rest_ratio, 2),
                _fmt(r.rest_rho_mean, 2, sign=True),
            ])
        _fill_grid(
            self.sens_table, cells,
            right_cols={0, 2, 3, 4, 5, 6, 7},
            bold_rows={highlight_row} if highlight_row >= 0 else None,
        )
        if 0 <= highlight_row < self.sens_table.rowCount():
            tint = QColor("#fff7e0")
            for c in range(self.sens_table.columnCount()):
                item = self.sens_table.item(highlight_row, c)
                if item is not None:
                    item.setBackground(tint)
        _fit_table_height(self.sens_table, max(1, len(cells)), max_h=260)

        # 当前阈值（可能是四值之外）的即时分组说明与稳健性提示
        low = [s for s in base.scans if s.reb_start is not None and s.reb_start <= thr]
        rest = [s for s in base.scans if s.reb_start is not None and s.reb_start > thr]

        def _group_text(sel: list) -> str:
            if not sel:
                return "0 次"
            rates = [
                sum(s.rates[i] for s in sel) / len(sel) for i in range(5)
            ]
            ratio = rates[0] / rates[4] if rates[4] else None
            rho_mean = sum(s.rho for s in sel) / len(sel)
            items = ",".join(f"{s.k:02d}" for s in sel)
            ratio_txt = "—" if ratio is None else f"{ratio:.2f}"
            return f"{len(sel)} 次（{items}）· 微/超 {ratio_txt} · rho 均值 {rho_mean:+.2f}"

        note = (
            f"当前阈值 {thr:.1f}%：低位 {_group_text(low)} ｜ 其余 {_group_text(rest)}"
        )
        self.lb_sens_note.setText(note)
        self.lb_sens_note.setToolTip(
            note + "\n阈值四值 2.5/3.0/3.5/4.0% 在 05/06 中分组一致（低位=扫描 15–20）"
        )
        default_low = [f"{k:02d}" for k in range(15, 21)]
        low_items = [f"{s.k:02d}" for s in low]
        if low_items != default_low:
            warn = (
                f"当前阈值 {thr:.1f}% 下低位组 ≠ 15–20（默认分组），结论稳健性需复核；"
                "默认 2.5/3.0/3.5/4.0 四值分组一致。"
            )
            self.lb_sens_warn.setText(warn)
            self.lb_sens_warn.setVisible(True)
        else:
            self.lb_sens_warn.setText("")
            self.lb_sens_warn.setVisible(False)

    def _fill_scan_detail(self) -> None:
        base = self._baseline
        if base is None:
            _fill_grid(self.scan_detail_table, [])
            return
        cells: list[list[str]] = []
        tips: list[list[str]] = []
        for s in base.scans:
            cells.append([
                str(s.k), str(s.m), str(s.n), s.first, s.last,
                _fmt(s.reb_start, 2), _fmt(s.dd_start, 2), _fmt(s.cum, 2),
                _fmt(s.mdd, 2), _fmt(s.min_r, 2), _fmt(s.avg_down, 2),
                _fmt(s.vol, 2), _fmt(s.max_crash5, 2),
                *[_fmt(x, 2) for x in s.rates],
                _fmt(s.ratio, 2), _fmt(s.rho, 2, sign=True),
            ])
            tip = (
                f"第 {s.k:02d} 次扫描：M={s.m}, N={s.n}，判定期 {s.first}~{s.last}\n"
                f"REB_start={_fmt(s.reb_start, 2)}% · DD_start={_fmt(s.dd_start, 2)}% · "
                f"CUM={_fmt(s.cum, 2)}% · MDD={_fmt(s.mdd, 2)}% · MIN_R={_fmt(s.min_r, 2)}%"
            )
            if s.k in (9, 15):
                tip += (
                    "\n关键对照：扫描 9 与 15 的 MDD/MIN_R 完全相同，但 REB_start 与 rho 方向相反"
                )
            tips.append([tip] * len(SCAN_DETAIL_HEADERS))
        _fill_grid(
            self.scan_detail_table, cells, tips,
            right_cols=set(range(0, len(SCAN_DETAIL_HEADERS))) - {3, 4},
        )
        _fit_table_height(self.scan_detail_table, len(cells), max_h=700)

    # ---------------- 导出 ----------------
    def _save_csv(self, path: str, headers: list[str], rows: list[list[str]]) -> bool:
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(headers)
                writer.writerows(rows)
        except OSError as exc:
            log.exception("导出失败 · %s", path)
            self._hint(f"导出失败 · {clip(str(exc), 40)}")
            return False
        return True

    def _default_stamp(self) -> str:
        end = self._result.data_end if self._result is not None else time.strftime("%Y-%m-%d")
        return end.replace("-", "")

    def export_daily_csv(self, path: str | None = None) -> str:
        """导出日级市场特征表（27 列，UTF-8 BOM，首行表头）。"""
        res = self._result
        if res is None:
            self._hint("尚未计算 · 先点【重新计算】")
            return ""
        if not path:
            default = (
                f"市场阶段_日级特征_M{res.params.get('m', DEFAULT_M)}_"
                f"N{res.params.get('n', DEFAULT_N)}_{self._default_stamp()}.csv"
            )
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出日级市场特征", default, "CSV 文件 (*.csv)",
            )
            if not path:
                return ""
        headers, rows = daily_csv_table(res.daily_rows)
        if not self._save_csv(path, headers, rows):
            return ""
        self._hint(f"已导出日级特征 {len(rows)} 行 → {path}")
        log.info("已导出台阶段日级特征 · %s 行 · %s", len(rows), path)
        return path

    def export_bin_csv(self, path: str | None = None) -> str:
        """导出当前主特征、当前阈值的分档统计表。"""
        res = self._result
        if res is None:
            self._hint("尚未计算 · 先点【重新计算】")
            return ""
        key = self._feature_key()
        rows_data = self._daily_bins_view.get(key, [])
        if not rows_data:
            self._hint("当前特征没有可分档的数据")
            return ""
        if not path:
            default = (
                f"市场阶段_分档_{key}_M{res.params.get('m', DEFAULT_M)}_"
                f"N{res.params.get('n', DEFAULT_N)}_{self._default_stamp()}.csv"
            )
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出特征分档", default, "CSV 文件 (*.csv)",
            )
            if not path:
                return ""
        headers, rows = daily_bin_csv_table(rows_data)
        if not self._save_csv(path, headers, rows):
            return ""
        self._hint(f"已导出特征分档 {len(rows)} 行 → {path}")
        log.info("已导出特征分档 · %s 行 · %s", len(rows), path)
        return path

    def export_scan_bins_csv(self, path: str | None = None) -> str:
        base = self._baseline
        if base is None:
            self._hint("尚未计算扫描级基线 · 先点【计算 20 次扫描基线】")
            return ""
        key = self._scan_feature_key()
        rows_data = self._scan_bins_view.get(key, [])
        if not rows_data:
            self._hint("当前扫描期特征没有可分档的数据")
            return ""
        if not path:
            default = (
                f"市场阶段_扫描分档_{key}_{self._threshold_value():.1f}pct_"
                f"{self._default_stamp()}.csv"
            )
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出扫描期特征分档", default, "CSV 文件 (*.csv)",
            )
            if not path:
                return ""
        headers, rows = scan_bin_csv_table(rows_data)
        if not self._save_csv(path, headers, rows):
            return ""
        self._hint(f"已导出扫描期分档 {len(rows)} 行 → {path}")
        return path

    def export_scan_detail_csv(self, path: str | None = None) -> str:
        base = self._baseline
        if base is None:
            self._hint("尚未计算扫描级基线 · 先点【计算 20 次扫描基线】")
            return ""
        if not path:
            default = f"市场阶段_扫描明细_20次_{self._default_stamp()}.csv"
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出 20 次扫描明细", default, "CSV 文件 (*.csv)",
            )
            if not path:
                return ""
        headers, rows = scan_detail_csv_table(base.scans)
        if not self._save_csv(path, headers, rows):
            return ""
        self._hint(f"已导出扫描明细 {len(rows)} 行 → {path}")
        return path

    def export_threshold_sens_csv(self, path: str | None = None) -> str:
        base = self._baseline
        if base is None:
            self._hint("尚未计算扫描级基线 · 先点【计算 20 次扫描基线】")
            return ""
        if not path:
            default = f"市场阶段_阈值敏感性_{self._default_stamp()}.csv"
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出阈值敏感性", default, "CSV 文件 (*.csv)",
            )
            if not path:
                return ""
        headers, rows = threshold_sens_csv_table(base.threshold_sens)
        if not self._save_csv(path, headers, rows):
            return ""
        self._hint(f"已导出阈值敏感性 {len(rows)} 行 → {path}")
        return path

    def nsens_default_name(self) -> str:
        """N 敏感性导出的默认文件名（阈值 ≠3.0% 时附加 _thrXpct）。"""
        res = self._nsens
        if res is None:
            return ""
        thr = self._threshold_value()
        end = res.data_end or (res.judge_dates[-1] if res.judge_dates else "")
        stamp = end.replace("-", "") if end else time.strftime("%Y%m%d")
        tag = "" if abs(thr - DEFAULT_THRESHOLD) < 1e-9 else f"_thr{_thr_tag(thr)}pct"
        return f"市场阶段_N敏感性_M{res.m}{tag}_{stamp}.csv"

    def export_nsens_csv(self, path: str | None = None) -> str:
        """导出 N 敏感性表（16 行 × 12 列，对齐 05）；阈值 ≠3.0% 时文件名带 _thrXpct。"""
        res = self._nsens
        if res is None:
            self._hint("尚未计算 N 敏感性 · 先点【计算 N 敏感性】")
            return ""
        thr = self._threshold_value()
        rows_data = res.rows_for_threshold(thr)
        if not path:
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出 N 敏感性", self.nsens_default_name(), "CSV 文件 (*.csv)",
            )
            if not path:
                return ""
        headers, rows = nsens_csv_table(rows_data)
        if not self._save_csv(path, headers, rows):
            return ""
        self._hint(f"已导出 N 敏感性 {len(rows)} 行 → {path}")
        log.info("已导出 N 敏感性 · %s 行 · 阈值 %.1f%% · %s", len(rows), thr, path)
        return path

    # ---------------- 下钻 ----------------
    def _on_daily_double_clicked(self, index: QModelIndex) -> None:
        if self._result is None or not index.isValid():
            return
        row = self.daily_model.row_at(index.row())
        if row is None:
            return
        self._open_hit_detail(row.date)

    def _open_hit_detail(self, day: str) -> None:
        if self._result is None:
            return
        detail = self._result.hit_detail(day)
        if detail.total == 0:
            self._hint(f"{day} 无命中事件（当前条件）")
            self._say(f"{day} 无命中事件")
            return
        if self._detail_dialog is not None:
            old = self._detail_dialog
            self._detail_dialog = None
            old.close()
            old.deleteLater()
        dialog = HitDetailDialog(detail, parent=self)
        self._detail_dialog = dialog
        dialog.finished.connect(lambda _r, d=dialog: self._on_detail_closed(d))
        dialog.show()
        self._say(f"打开命中明细 · {day} · {detail.total} 只")

    def _on_detail_closed(self, dialog: HitDetailDialog) -> None:
        if self._detail_dialog is dialog:
            self._detail_dialog = None

    # ---------------- 状态栏 ----------------
    def status_payload(self) -> dict:
        res = self._result
        rows = len(res.daily_rows) if res is not None else 0
        hits = len(res.day_hit_set) if res is not None else 0
        if res is not None:
            criteria = (
                f"M={res.params.get('m')} N={res.params.get('n')} "
                f"阈值 {self._threshold_value():.1f}% · 判定日 {self._selected_day or '—'}"
            )
            snap_at = res.data_end
        else:
            criteria = ""
            snap_at = self._base.data_end if self._base is not None else ""
        return {
            "label": "市场阶段",
            "unit": "日",
            "snap_at": snap_at,
            "rows": rows,
            "hits": hits,
            "criteria": criteria,
        }

"""每日指标操作页：`daily_basic` 全市场快照 + 申万归属 + 市值规模分档。

与「诊股评分」页的分工：
* 评分页回答「哪些股票被多家机构看好」，数据源是百度榜单，6 个评分维度。
* 本页回答「这些股票的估值与体量是什么水平」，数据源是 Tushare `daily_basic`，
  补上评分页**完全没有**的价格、市值、估值、流动性。

三个加工动作都在取数后一次完成，界面只读结果、不再计算：

1. **申万映射**：`daily_basic` 只给 `ts_code`，名称/一级/二级全部来自本地
   `data/sw_l2_map.csv`（`SwMap`），零额外请求。实测命中 5572/5572。
2. **市值规模分档**：按总市值切五档（微/小/中/大/超大盘），口径写在
   `core.tsdaily.SIZE_BUCKETS`，是派生列、不入库。
3. **单位换算**：Tushare 市值单位是**万元**，界面统一显示亿元（`/10000`）。

筛选为覆盖式、零请求，与评分页同一套交互：改条件可放宽也可改回，
不存在回不去的中间态。日期是唯一的取数参数 —— 改日期必须点【拉取数据】。
策略筛选（CSV 名单交集/排除）与评分页共用 ``StrategyPageMixin``：
结果 = 快照 × 面板条件 × 本页策略链，保存后自动生效；【重置】同时把链置为未生效（步骤保留）。
"""
from __future__ import annotations

import csv
import time
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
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

from core.applog import get_logger
from core.store import get_store
from core.strategy_filter import AdapterField, TargetAdapter
from core.swmap import get_map
from core.tsdaily import (
    BACKFILL_CHOICES,
    SIZE_COLOR_HEX,
    SIZE_OPTIONS,
    TsDailyClient,
    TsDailyNotReady,
    TsRow,
    annotate,
    bucket_range,
    missing_open_days,
    normalize_date,
    rows_from_records,
    today_iso,
)
from ui.stock_quote import add_quote_action, open_stock_quote
from ui.strategy_mixin import StrategyPageMixin
from ui.table_page import PageSplitter, TablePage, clip, friendly_error

log = get_logger("tsdaily")

PAGE_SIZES = ["50", "100", "200", "500", "全部"]

NO_DATA_HINT = "暂无数据 · 点【拉取数据】联网取数，或点【读取本地】恢复已入库的交易日"

HINT_LIMIT = 110

# 列定义：(键, 标题, 宽度)。全部列都是 Interactive，余量交给最后一列（`setStretchLastSection`），
# 不再拿某一列做 Stretch——Stretch 的列不接受拖拽，会连带让整表看起来"调不动"。
# 宽度按「表头 + 实测内容」取需求值，合计 1005px，正好落在 1320 宽窗口的 1006px 视口内（无横向滚动）：
# 低于需求就会被截断（如 `1,040.56` 需 73、`流通市值(亿)` 表头需 97），高于需求则挤掉别人的宽度。
COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("trade_date", "交易日", 92),
    ("code", "代码", 68),
    ("name", "名称", 84),
    ("l1", "申万一级", 78),
    ("l2", "申万二级", 112),
    ("size", "规模", 52),
    ("total_mv", "总市值(亿)", 84),
    ("circ_mv", "流通市值(亿)", 97),
    ("close", "收盘", 73),
    ("turnover", "换手%", 62),
    ("turnover_f", "自由换手%", 88),
    ("pe_ttm", "PE_TTM", 73),
    ("pb", "PB", 48),
    ("dv_ttm", "股息%", 62),
)
COL_KEYS = [c[0] for c in COLUMNS]

# 排序键 → 行属性。`size` 按市值排而不是按中文字面，否则「微盘/小盘」会按拼音乱序。
SORT_ATTR = {
    "trade_date": "trade_date",
    "code": "code", "name": "name", "l1": "l1_name", "l2": "l2_name",
    "size": "total_mv", "total_mv": "total_mv", "circ_mv": "circ_mv",
    "close": "close", "turnover": "turnover_rate", "turnover_f": "turnover_rate_f",
    "pe_ttm": "pe_ttm", "pb": "pb", "dv_ttm": "dv_ttm",
}

# 需要格式化成两位小数的数值列
NUM2 = {"total_mv", "circ_mv", "close", "turnover", "turnover_f", "pe_ttm", "pb", "dv_ttm"}

MUTED = QColor("#9aa0a6")
# 五档配色的色值定义在 core.tsdaily.SIZE_COLOR_HEX（core 层不依赖 Qt），
# 这里转成 QColor。对外名字 SIZE_COLORS 与「值是 QColor」的语义都保持不变。
SIZE_COLORS = {name: QColor(hex_text) for name, hex_text in SIZE_COLOR_HEX.items()}


# ---------------------------------------------------------------- 筛选条件
@dataclass
class TsCriteria:
    """本页的筛选条件。全部为零请求的内存条件。

    行业按**申万分类码**匹配，名称只用于文案（`label()`）：
    码是稳定的，名称会随申万版本改字（如「银行」→「银行Ⅱ」推导出的一级名、
    二级重名要加一级前缀），按名称相等判断一旦对不上就整表筛空——
    这正是 2026-11-16 那次「选了一级行业什么都没了」的成因：
    下拉里填的是代码，行上是中文名，`!=` 恒成立。
    """

    l1_code: str = ""
    l2_code: str = ""
    l1_name: str = ""   # 仅展示用
    l2_name: str = ""   # 仅展示用
    size: str = ""
    keyword: str = ""
    mv_min: float | None = None   # 亿元
    mv_max: float | None = None   # 亿元
    pe_min: float | None = None
    pe_max: float | None = None
    turnover_min: float | None = None   # %
    turnover_max: float | None = None   # %

    @staticmethod
    def _span(lo: float | None, hi: float | None, unit: str) -> str:
        """把一对上下限写成一句人话。两值相等也走区间写法，避免读成"≥5 且 ≤5"。"""
        if lo is not None and hi is not None:
            return f"{lo:g}–{hi:g}{unit}"
        if lo is not None:
            return f"≥{lo:g}{unit}"
        if hi is not None:
            return f"≤{hi:g}{unit}"
        return ""

    def is_noop(self) -> bool:
        return not (self.l1_code or self.l2_code or self.size or self.keyword
                    or self.mv_min is not None or self.mv_max is not None
                    or self.pe_min is not None or self.pe_max is not None
                    or self.turnover_min is not None or self.turnover_max is not None)

    def match(self, row: TsRow) -> bool:
        if self.l1_code and row.l1_code != self.l1_code:
            return False
        if self.l2_code and row.l2_code != self.l2_code:
            return False
        if self.size and row.size != self.size:
            return False
        if self.keyword:
            kw = self.keyword.lower()
            if kw not in row.code.lower() and kw not in row.name.lower():
                return False
        yi = row.total_mv_yi
        if self.mv_min is not None and (yi is None or yi < self.mv_min):
            return False
        if self.mv_max is not None and (yi is None or yi > self.mv_max):
            return False
        # PE 对亏损股（PE 为空）不成立：空值不入选，与「PE=0」区分。
        # 上下限两侧同一套规则，否则「PE ≥ 0」会把亏损股当 0 放进来。
        if self.pe_min is not None:
            if row.pe_ttm is None or row.pe_ttm < self.pe_min:
                return False
        if self.pe_max is not None:
            if row.pe_ttm is None or row.pe_ttm > self.pe_max:
                return False
        if self.turnover_min is not None:
            if row.turnover_rate is None or row.turnover_rate < self.turnover_min:
                return False
        if self.turnover_max is not None:
            if row.turnover_rate is None or row.turnover_rate > self.turnover_max:
                return False
        return True

    def label(self) -> str:
        parts: list[str] = []
        if self.l1_name:
            parts.append(self.l1_name)
        if self.l2_name:
            parts.append(self.l2_name)
        if self.size:
            parts.append(self.size)
        mv = self._span(self.mv_min, self.mv_max, " 亿")
        if mv:
            parts.append(f"市值 {mv}")
        pe = self._span(self.pe_min, self.pe_max, "")
        if pe:
            parts.append(f"PE_TTM {pe}")
        to = self._span(self.turnover_min, self.turnover_max, "%")
        if to:
            parts.append(f"换手 {to}")
        if self.keyword:
            parts.append(f"含「{self.keyword}」")
        return " · ".join(parts)


# ---------------------------------------------------------------- 表格模型
class TsModel(QAbstractTableModel):
    def __init__(self) -> None:
        super().__init__()
        self._rows: list[TsRow] = []
        self._offset = 0

    def set_rows(self, rows: list[TsRow], offset: int = 0) -> None:
        self.beginResetModel()
        self._rows = rows
        self._offset = offset
        self.endResetModel()

    def row_at(self, index: int) -> TsRow | None:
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

    @staticmethod
    def _value(row: TsRow, key: str) -> Any:
        if key == "trade_date":
            return row.trade_date
        if key == "l1":
            return row.l1_name
        if key == "l2":
            return row.l2_name
        if key == "size":
            return row.size
        if key in {"total_mv", "circ_mv"}:
            return row.total_mv_yi if key == "total_mv" else row.circ_mv_yi
        if key == "turnover":
            return row.turnover_rate
        if key == "turnover_f":
            return row.turnover_rate_f
        if key == "pe_ttm":
            return row.pe_ttm
        if key == "dv_ttm":
            return row.dv_ttm
        return getattr(row, key, None)

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        key = COL_KEYS[index.column()]
        value = self._value(row, key)

        if role == Qt.DisplayRole:
            if key in {"l1", "l2", "size", "trade_date"}:
                return value or "—"
            if key in NUM2:
                return "—" if value is None else f"{value:,.2f}"
            return value
        if role == Qt.TextAlignmentRole:
            if key in NUM2 or key in {"code", "size", "trade_date"}:
                return int(Qt.AlignRight | Qt.AlignVCenter) if key in NUM2 else int(Qt.AlignCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            if key in {"l1", "l2"} and not value:
                return MUTED
            if key == "size":
                return SIZE_COLORS.get(str(value), MUTED)
            if key in NUM2 and value is None:
                return MUTED
        if role == Qt.ToolTipRole:
            if key == "size" and value:
                rng = bucket_range(str(value))
                if rng:
                    lo, hi = rng
                    hi_text = "以上" if hi == float("inf") else f"–{hi:g} 亿"
                    return f"{value}：总市值 {lo:g}{hi_text}" if hi == float("inf") \
                        else f"{value}：总市值 {lo:g}–{hi:g} 亿"
            if key == "pe_ttm" and value is None:
                return "PE 为空：亏损或指标不适用（不是缺数据）"
            if key == "dv_ttm" and value is None:
                return "股息率为空：报告期内未分红"
        return None



# ---------------------------------------------------------------- 导出单元格 / 策略筛选适配器
def ts_export_cell(row: TsRow, key: str, trade_date: str = "") -> str:
    """按列键取导出字符串（表格导出与策略筛选字段值共用：导出什么字符串就按什么匹配）。"""
    value = TsModel._value(row, key)
    if key in NUM2:
        return "" if value is None else f"{value:.2f}"
    if key == "trade_date":
        return str(value or trade_date or "")
    return "--" if value in (None, "") else str(value)


#: 字段 = 输出列表的全部列（标签与导出表头一致），全部按字符串匹配。
TSDAILY_ADAPTER = TargetAdapter(
    key="tsdaily",
    label="每日指标",
    fields=tuple(
        AdapterField(
            key=col_key,
            label=col_label,
            kind="code" if col_key == "code" else "text",
            getter=(lambda row, _k=col_key: ts_export_cell(row, _k)),
        )
        for col_key, col_label, _w in COLUMNS
    ),
)


# ---------------------------------------------------------------- 线程
class FetchWorker(QObject):
    """拉取某个交易日的全市场指标。唯一联网入口。"""

    done = Signal(object)   # core.tsdaily.FetchResult
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, want_date: str) -> None:
        super().__init__()
        self._want = want_date

    def run(self) -> None:
        try:
            res = TsDailyClient().fetch(self._want, on_progress=self.progress.emit)
            self.done.emit(res)
        except Exception as exc:  # noqa: BLE001 —— 槽函数里的异常不走 sys.excepthook
            log.exception("每日指标拉取失败")
            self.failed.emit(str(exc))


class WriteWorker(QObject):
    """把本次结果落库。失败不影响界面展示（入库失败 ≠ 取数失败）。"""

    done = Signal(dict)
    failed = Signal(str)

    def __init__(self, trade_date: str, rows: list[TsRow]) -> None:
        super().__init__()
        self._day = trade_date
        self._rows = rows

    def run(self) -> None:
        try:
            self.done.emit(get_store().save_ts_daily(self._day, self._rows))
        except Exception as exc:  # noqa: BLE001
            log.exception("每日指标入库失败")
            self.failed.emit(str(exc))


class ReadWorker(QObject):
    """从本地库读回某交易日（空则最新）。零请求。"""

    done = Signal(dict)
    failed = Signal(str)

    def __init__(self, day: str) -> None:
        super().__init__()
        self._day = day

    def run(self) -> None:
        try:
            self.done.emit(get_store().read_ts_daily(self._day))
        except Exception as exc:  # noqa: BLE001
            log.exception("读取本地每日指标失败")
            self.failed.emit(str(exc))


class BackfillWorker(QObject):
    """补最近 N 个交易日：按交易日历算出该有哪些天，**只补库里缺的**，逐日取数并入库。

    为什么逐日而不是一次区间请求：`daily_basic` 单次最多 6000 行（全市场约 5572 行），
    两天的区间会**静默截断**并丢掉较早整天。逐日虽然多几次请求（每天 1 次），
    但每天都能核对行数与日期，不会得到一份「看起来正常」的残缺数据。
    """

    done = Signal(dict)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, count: int, end: str = "") -> None:
        super().__init__()
        self._count = count
        self._end = end

    def run(self) -> None:
        t0 = time.perf_counter()
        client = TsDailyClient()
        try:
            want = client.recent_open_days(self._count, self._end)
            have = get_store().ts_dates(400)
            todo = missing_open_days(want, have)
            log.info(
                "补数开始 · 目标 %s 天 %s · 库里已有 %s 天 · 待补 %s 天",
                len(want), want, len(have), todo,
            )
            filled: list[str] = []
            not_ready: list[str] = []
            failed: list[dict] = []
            rows = 0
            for i, day in enumerate(todo, 1):
                self.progress.emit(f"补数 第 {i}/{len(todo)} 天 · 正在取 {day}")
                try:
                    # 逐日任务不接受回退：当日未生成时若用前一交易日顶替，
                    # 会把旧日期重复入库并谎报「今天已补」，缺口永远留在库里。
                    res = client.fetch(day, allow_fallback=False)
                    info = get_store().save_ts_daily(res.trade_date, res.rows)
                    rows += int(info.get("rows") or 0)
                    filled.append(res.trade_date)
                except TsDailyNotReady:
                    log.info("补数 %s 无数据（当日可能未就绪），跳过", day)
                    not_ready.append(day)
                except Exception as exc:  # noqa: BLE001 —— 单日失败不该中断整批
                    log.warning("补数失败 %s · %s", day, exc)
                    failed.append({"day": day, "error": str(exc)})
            self.done.emit({
                "wanted": len(want),
                "todo": len(todo),
                "filled": filled,
                "not_ready": not_ready,
                "skipped": len(want) - len(todo),
                "failed": failed,
                "rows": rows,
                "calls": client.calls,
                "cost_s": time.perf_counter() - t0,
            })
        except Exception as exc:  # noqa: BLE001
            log.exception("补数线程失败")
            self.failed.emit(str(exc))


# ---------------------------------------------------------------- 页面
class TsDailyPage(StrategyPageMixin, TablePage):
    PAGE_SIZES = PAGE_SIZES
    HINT_LIMIT = HINT_LIMIT
    DEFAULT_SORT = "total_mv"
    DEFAULT_SORT_ATTR = "total_mv"
    SORT_ATTR = SORT_ATTR
    COL_KEYS = COL_KEYS
    EMPTY_STAT = "暂无数据 · 等待取数或读库"

    def __init__(self) -> None:
        super().__init__()
        self._init_page_state()
        self._init_strategy("tsdaily", TSDAILY_ADAPTER)
        self._trade_date = ""
        self._l1_options: list[tuple[str, str]] = []   # (l1_name, l1_code)，与 swmap 返回顺序一致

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
        self._reload_dates()
        self._recompute()

    # ---------------- 状态信号 ----------------
    def status_payload(self) -> dict:
        return {
            "label": "交易日",
            "snap_at": self._trade_date[5:] if self._trade_date else "",
            "rows": len(self._rows_all),
            "hits": len(self._rows_filtered),
            "criteria": self._criteria.label() if self._criteria else "",
        }

    # ---------------- 筛选面板 ----------------
    def _build_control_panel(self) -> QWidget:
        box = QFrame()
        box.setObjectName("panel")
        outer = QVBoxLayout(box)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        head = QHBoxLayout()
        title = QLabel("指标筛选")
        title.setObjectName("panelTitle")
        head.addWidget(title)
        head.addSpacing(10)
        note = QLabel("申万行业与规模分档均为本地加工 · 零请求")
        note.setObjectName("hint")
        head.addWidget(note)
        head.addStretch(1)
        outer.addLayout(head)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(self._label("交易日"))
        # 可编辑下拉：既能手打日期，也能从库里已有的交易日里挑（选项来自 fact_ts_daily）。
        # 早先是裸 QLineEdit，用户打 2026/11/16 会直接把 ValueError 抛到界面。
        self.cb_date = QComboBox()
        self.cb_date.setEditable(True)
        self.cb_date.setFixedWidth(122)
        self.cb_date.setToolTip(
            "输入或选择交易日（2026-11-16）· 留空取今天\n"
            "下拉里是本地库已入库的交易日；非交易日或当日数据尚未生成时，自动回退到最近交易日"
        )
        self.cb_date.lineEdit().setPlaceholderText("YYYY-MM-DD")
        self.cb_date.lineEdit().setMaxLength(10)
        self.cb_date.lineEdit().returnPressed.connect(self.run_fetch)
        self.cb_date.setEditText(today_iso())
        row1.addWidget(self.cb_date)

        row1.addSpacing(6)
        row1.addWidget(self._label("申万一级"))
        self.cb_l1 = QComboBox()
        self.cb_l1.setMinimumWidth(104)
        self.cb_l1.setToolTip("申万一级行业（本地映射表，零请求）")
        self.cb_l1.currentIndexChanged.connect(self._on_l1_changed)
        row1.addWidget(self.cb_l1)

        row1.addWidget(self._label("二级"))
        self.cb_l2 = QComboBox()
        self.cb_l2.setMinimumWidth(128)
        self.cb_l2.setToolTip(
            "申万二级行业，随一级联动收敛（选了一级就只列该一级下的二级）\n"
            "与一级一样是内存筛选，不触发任何请求"
        )
        self.cb_l2.currentIndexChanged.connect(self._on_filter_input_changed)
        row1.addWidget(self.cb_l2)

        row1.addWidget(self._label("关键词"))
        self.ed_kw = QLineEdit()
        self.ed_kw.setPlaceholderText("代码或名称")
        self.ed_kw.setMinimumWidth(110)
        self.ed_kw.textChanged.connect(self._on_filter_input_changed)
        row1.addWidget(self.ed_kw, 1)

        self.btn_fetch = QPushButton("拉取数据")
        self.btn_fetch.setObjectName("primary")
        self.btn_fetch.clicked.connect(self.run_fetch)
        self.btn_read = QPushButton("读取本地")
        self.btn_read.setToolTip("从本地库恢复已入库的交易日，不联网")
        self.btn_read.clicked.connect(self.read_local)
        row1.addWidget(self.btn_fetch)
        row1.addWidget(self.btn_read)

        row1.addSpacing(6)
        self.cb_fill = QComboBox()
        for _n in BACKFILL_CHOICES:
            self.cb_fill.addItem(f"最近 {_n} 天", _n)
        self.cb_fill.setCurrentIndex(self.cb_fill.findData(5))
        self.cb_fill.setFixedWidth(94)
        self.cb_fill.setToolTip("补数档位：按交易日历取最近 N 个开市日，只补库里还没有的日子")
        row1.addWidget(self.cb_fill)
        self.btn_fill = QPushButton("补数")
        self.btn_fill.setToolTip(
            "补齐最近 N 个交易日的每日指标（联网 · 逐日入库）\n"
            "只补缺的日期：库里已有的不重取，进度栏会显示「第 k/N 天」\n"
            "当日数据尚未生成会记为「未就绪跳过」，不算失败，也不会用前一天顶替"
        )
        self.btn_fill.clicked.connect(self.run_backfill)
        row1.addWidget(self.btn_fill)
        outer.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        # 规模是「按总市值分五档」，与下面的市值区间同属条件，放一行更好理解；
        # 也把取数行让出来给新增的申万二级下拉（否则窗口最小宽要多 100px）。
        row2.addWidget(self._label("规模"))
        self.cb_size_scope = QComboBox()
        self.cb_size_scope.addItem("全部", "")
        for name in SIZE_OPTIONS:
            self.cb_size_scope.addItem(name, name)
        self.cb_size_scope.currentIndexChanged.connect(self._on_filter_input_changed)
        row2.addWidget(self.cb_size_scope)

        row2.addSpacing(10)
        row2.addWidget(self._label("总市值"))
        self.ed_mv_min = self._num_edit("下限")
        self.ed_mv_max = self._num_edit("上限")
        row2.addWidget(self.ed_mv_min)
        row2.addWidget(self._dash())
        row2.addWidget(self.ed_mv_max)
        row2.addWidget(self._label("亿"))

        # PE / 换手 与「总市值」同构：上下限成对，留空即不限，两端都可单独用。
        # 早先只给了「PE ≤」和「换手 ≥」一端的入口，想找 PE 高于 20、换手低于 1%
        # 的票没法表达，只能倒着排序人工看。
        row2.addSpacing(10)
        row2.addWidget(self._label("PE_TTM"))
        self.ed_pe_min = self._num_edit("下限")
        self.ed_pe_max = self._num_edit("上限")
        row2.addWidget(self.ed_pe_min)
        row2.addWidget(self._dash())
        row2.addWidget(self.ed_pe_max)

        row2.addSpacing(10)
        row2.addWidget(self._label("换手率"))
        self.ed_to_min = self._num_edit("下限")
        self.ed_to_max = self._num_edit("上限")
        row2.addWidget(self.ed_to_min)
        row2.addWidget(self._dash())
        row2.addWidget(self.ed_to_max)
        row2.addWidget(self._label("%"))

        row2.addStretch(1)
        self.btn_apply = QPushButton("条件筛选")
        self.btn_apply.setToolTip(
            "按面板上的全部条件重算榜单（覆盖式：结果 = 快照 × 当前全部条件）\n"
            "改条件不会自动生效，点这里才应用"
        )
        self.btn_apply.clicked.connect(self.apply_filter)
        self.btn_reset = QPushButton("重置")
        self.btn_reset.clicked.connect(self.reset_filter)
        row2.addWidget(self.btn_apply)
        row2.addWidget(self.btn_reset)
        outer.addLayout(row2)

        self.lb_hint = QLabel(NO_DATA_HINT)
        self.lb_hint.setObjectName("hint")
        # 失败时的异常串可达数百字符，必须隔离 sizeHint，否则会顶宽整个面板
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        self.lb_hint.setWordWrap(False)
        # 策略状态与按钮放提示行右侧：不占条件行，独立于 lb_hint，取数提示覆盖不到它
        self.lb_strategy_state = self._make_strategy_state_label()
        self.btn_strategy = self._make_strategy_button()
        hint_row = QHBoxLayout()
        hint_row.setContentsMargins(0, 0, 0, 0)
        hint_row.setSpacing(8)
        hint_row.addWidget(self.lb_hint, 1)
        hint_row.addWidget(self.lb_strategy_state)
        hint_row.addWidget(self.btn_strategy)
        outer.addLayout(hint_row)
        outer.addStretch(1)
        return box

    def _num_edit(self, placeholder: str) -> QLineEdit:
        edit = QLineEdit()
        edit.setFixedWidth(70)
        edit.setPlaceholderText(placeholder)
        edit.textChanged.connect(self._on_filter_input_changed)
        return edit

    @staticmethod
    def _label(text: str) -> QLabel:
        lb = QLabel(text)
        lb.setObjectName("fieldLabel")
        return lb

    @staticmethod
    def _dash() -> QLabel:
        """上下限之间的连接符，三组条件共用一个写法。"""
        return QLabel("–")

    def _load_l1_options(self) -> None:
        """行业选项来自本地申万映射表，零请求。

        `l1_options()` 返回的是 **[(一级名, 一级码)]**（名在前），
        下拉要「显示名 / 数据码」分开填：`addItem(文本, userData)`。
        早期这里写成 `for _code, name in ...`，把代码当成名字显示，
        下拉里全是 `110000` 这种数字，选中后拿代码去比中文名，永远筛空。
        """
        self.cb_l1.blockSignals(True)
        self.cb_l1.clear()
        self.cb_l1.addItem("全部", "")
        try:
            mp = get_map()
            self._l1_options = mp.l1_options()
            for name, code in self._l1_options:
                self.cb_l1.addItem(name, code)
        except Exception as exc:  # noqa: BLE001 —— 映射表缺失不该阻断页面
            log.warning("一级行业选项加载失败：%s", exc)
        self.cb_l1.blockSignals(False)
        self._rebuild_l2_combo()

    def _on_l1_changed(self) -> None:
        """一级变了：二级选项随之收敛，避免选到跨一级的组合（如「银行 + 种植业」）。"""
        self._rebuild_l2_combo()
        self._on_filter_input_changed()

    def _rebuild_l2_combo(self, keep: str = "") -> None:
        """按当前一级重建二级下拉。`keep` 传空表示尽量保留当前选中项。"""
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
        self.cb_l2.setCurrentIndex(max(idx, 0))   # 换了一级后旧二级不在列表里，自动回到「全部」
        self.cb_l2.blockSignals(False)

    # ---------------- 交易日输入 ----------------
    def _reload_dates(self, keep: str = "") -> None:
        """把库里已入库的交易日填进下拉，保留当前输入。纯本地读，零请求。"""
        text = (keep or self.cb_date.currentText()).strip() or today_iso()
        days: list[str] = []
        try:
            days = get_store().ts_dates(60)
        except Exception as exc:  # noqa: BLE001 —— 库读不出来不该阻断取数
            log.warning("交易日选项加载失败：%s", exc)
        self.cb_date.blockSignals(True)
        self.cb_date.clear()
        for day in days:
            self.cb_date.addItem(day, day)
        if text not in days:
            self.cb_date.insertItem(0, text, text)   # 手打的新日期也留在选项里
        self.cb_date.setEditText(text)
        self.cb_date.blockSignals(False)

    def _want_date(self) -> str:
        """日期框 → ISO 日期。非法时把原因写进提示行并返回空串（调用方直接 return）。"""
        iso, err = normalize_date(self.cb_date.currentText())
        if err:
            self._hint(err)
            self._say(err)
            log.warning("日期输入非法 · 原值=%r", self.cb_date.currentText())
            return ""
        return iso

    # ---------------- 输出面板 ----------------
    def _build_output_panel(self) -> QWidget:
        box = QFrame()
        box.setObjectName("panel")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        head = QHBoxLayout()
        title = QLabel("指标榜单")
        title.setObjectName("panelTitle")
        self.lb_stat = QLabel("共 0 只")
        self.lb_stat.setObjectName("hint")
        self.btn_fold = QPushButton("收起筛选")
        self.btn_fold.setObjectName("foldBtn")
        self.btn_fold.setCursor(Qt.PointingHandCursor)
        self.btn_fold.setToolTip("收起上方筛选面板，把高度全给榜单（也可双击分隔条）")
        self.btn_fold.clicked.connect(lambda _checked=False: self.toggle_panel_fold())
        head.addWidget(title)
        head.addSpacing(10)
        head.addWidget(self.lb_stat)
        head.addSpacing(6)
        head.addWidget(self.btn_fold)
        head.addStretch(1)

        self.cb_sort = QComboBox()
        for key, label, _w in COLUMNS:
            self.cb_sort.addItem(label, key)
        self.cb_sort.setCurrentIndex(self.cb_sort.findData("total_mv"))
        self.cb_sort.currentIndexChanged.connect(self._on_sort_changed)
        self.cb_order = QComboBox()
        self.cb_order.addItems(["降序", "升序"])
        self.cb_order.currentIndexChanged.connect(self._on_sort_changed)
        self.cb_page = QComboBox()
        self.cb_page.addItems(self.PAGE_SIZES)
        self.cb_page.setCurrentText("100")
        self.cb_page.currentIndexChanged.connect(lambda _: self._render_page(reset=True))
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
        head.addSpacing(8)
        head.addWidget(self.btn_export)
        head.addSpacing(4)
        head.addWidget(self.btn_prev)
        head.addWidget(self.lb_page)
        head.addWidget(self.btn_next)
        layout.addLayout(head)

        self.model = TsModel()
        self.table = self._make_table(self.model)
        for i, (_key, _label_, width) in enumerate(COLUMNS):
            self.table.setColumnWidth(i, width)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        self.page_combo = self.cb_page       # 基类按它算每页条数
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

    # ---------------- 取数 ----------------
    def run_fetch(self) -> None:
        if self._busy:
            return
        want = self._want_date()
        if not want:
            return
        self._emit_busy(True)
        self.btn_fetch.setEnabled(False)
        self._hint(f"正在拉取 {want} 的全市场指标…")
        worker = FetchWorker(want)
        worker.progress.connect(self._on_progress)
        self._run_worker(worker, self._on_fetched, self._on_failed)

    def _on_fetched(self, res) -> None:
        self._emit_busy(False)
        self.btn_fetch.setEnabled(True)
        self._rows_all = list(res.rows)
        self._trade_date = res.trade_date
        if res.trade_date:
            self._reload_dates(res.trade_date)
        self._criteria = None
        self._reset_filter_inputs()
        self._recompute()
        tail = f"{res.calls} 次请求 · {res.cost_s:.1f}s"
        if res.note:
            self._hint(f"{res.note}（{tail}）")
        else:
            self._hint(f"已取 {res.trade_date} · {len(self._rows_all)} 只 · {tail}")
        self._say(f"每日指标已就绪 · {res.trade_date}")
        # 入库异步执行：失败只提示，不影响已显示的榜单
        self._run_worker(
            WriteWorker(res.trade_date, self._rows_all),
            self._on_written,
            self._on_write_failed,
        )

    def _on_written(self, info: dict) -> None:
        log.info("每日指标入库完成 · %s", info)
        self._reload_dates()   # 新日期进下拉，可被【读取本地】挑回来
        self._emit_status()

    def _on_write_failed(self, msg: str) -> None:
        self._say(f"入库失败（榜单可用）· {friendly_error(msg)}")

    def _on_failed(self, msg: str) -> None:
        self._emit_busy(False)
        self.btn_fetch.setEnabled(True)
        text = friendly_error(msg)
        self._hint(f"拉取失败 · {text}")
        self._say(f"拉取失败 · {text}")
        log.warning("每日指标拉取失败 · %s", msg)

    # ---------------- 读本地 ----------------
    def read_local(self) -> None:
        if self._busy:
            return
        day = self._want_date()
        if not day:
            return
        self._emit_busy(True)
        self.btn_read.setEnabled(False)
        self._hint("正在读取本地库…")
        self._run_worker(ReadWorker(day), self._on_read_done, self._on_read_failed)

    def _on_read_done(self, res: dict) -> None:
        self._emit_busy(False)
        self.btn_read.setEnabled(True)
        records = res.get("rows") or []
        if not records:
            self._rows_all = []
            self._trade_date = ""
            self._recompute()
            self._hint("本地库没有该交易日的指标 · 先点【拉取数据】")
            return
        rows = rows_from_records(records)
        annotate(rows)   # 申万与规模是派生列：库里不存，读回后重算
        self._rows_all = rows
        self._trade_date = res.get("trade_date") or ""
        self._reload_dates(self._trade_date)
        self._criteria = None
        self._reset_filter_inputs()
        self._recompute()
        self._hint(f"已从本地库恢复 {self._trade_date} · {len(rows)} 只（含申万与规模分档）")
        self._say(f"已读取本地每日指标 · {self._trade_date}")

    def _on_read_failed(self, msg: str) -> None:
        self._emit_busy(False)
        self.btn_read.setEnabled(True)
        self._hint(f"读取失败 · {friendly_error(msg)}")

    # ---------------- 补最近 N 个交易日 ----------------
    def run_backfill(self) -> None:
        if self._busy:
            return
        count = int(self.cb_fill.currentData() or 5)
        end = self._want_date()
        if not end:
            return
        self._emit_busy(True)
        for btn in (self.btn_fill, self.btn_fetch, self.btn_read):
            btn.setEnabled(False)
        self._hint(f"正在补最近 {count} 个交易日 · 只补库里缺的日期…")
        self._say("补数准备中 · 先查交易日历")
        worker = BackfillWorker(count, end)
        worker.progress.connect(self._on_progress)
        self._run_worker(worker, self._on_backfill_done, self._on_backfill_failed)

    def _on_backfill_done(self, info: dict) -> None:
        self._emit_busy(False)
        for btn in (self.btn_fill, self.btn_fetch, self.btn_read):
            btn.setEnabled(True)
        self._reload_dates()   # 新补的日期进下拉
        filled = info.get("filled") or []
        failed = info.get("failed") or []
        not_ready = info.get("not_ready") or []
        cost = info.get("cost_s") or 0.0
        ready_txt = ""
        if not_ready:
            ready_txt = (
                f" · 未就绪跳过 {len(not_ready)} 天"
                f"（{max(not_ready)} 当日数据尚未生成）"
            )
        if not info.get("todo"):
            self._hint(
                f"最近 {info.get('wanted', 0)} 个交易日库里都有 · 无需补数"
            )
        elif not failed:
            if filled:
                self._hint(
                    f"补数完成 · 新补 {len(filled)} 天（{filled[0]} ~ {filled[-1]}）"
                    f"{ready_txt} · 跳过已有 {info.get('skipped', 0)} 天 · "
                    f"{info.get('rows', 0)} 行 · {cost:.1f}s"
                )
            else:
                self._hint(
                    f"补数完成 · 新补 0 天{ready_txt} · "
                    f"跳过已有 {info.get('skipped', 0)} 天 · {cost:.1f}s"
                )
        else:
            first = failed[0]
            self._hint(
                f"补数部分失败 · 成功 {len(filled)} 天 / 失败 {len(failed)} 天{ready_txt} · "
                f"{first['day']}：{friendly_error(first['error'])}"
            )
        self._say(
            f"补数结束 · 新补 {len(filled)} 天 · 未就绪 {len(not_ready)} 天 · "
            f"失败 {len(failed)} 天 · {cost:.1f}s"
        )
        log.info("补数结束 · %s", info)
        self._emit_status()

    def _on_backfill_failed(self, msg: str) -> None:
        self._emit_busy(False)
        for btn in (self.btn_fill, self.btn_fetch, self.btn_read):
            btn.setEnabled(True)
        text = friendly_error(msg)
        self._hint(f"补数失败 · {text}")
        self._say(f"补数失败 · {text}")
        log.warning("补数失败 · %s", msg)

    # ---------------- 筛选 ----------------
    def _inputs(self) -> TsCriteria:
        def num(edit: QLineEdit) -> float | None:
            text = edit.text().strip()
            if not text:
                return None
            try:
                return float(text)
            except ValueError:
                return None

        return TsCriteria(
            l1_code=self.cb_l1.currentData() or "",
            l2_code=self.cb_l2.currentData() or "",
            # 名称只进文案：显示成「银行 · 股份制银行Ⅱ」而不是两个代码
            l1_name=self.cb_l1.currentText() if self.cb_l1.currentData() else "",
            l2_name=self.cb_l2.currentText() if self.cb_l2.currentData() else "",
            size=self.cb_size_scope.currentData() or "",
            keyword=self.ed_kw.text().strip(),
            mv_min=num(self.ed_mv_min),
            mv_max=num(self.ed_mv_max),
            pe_min=num(self.ed_pe_min),
            pe_max=num(self.ed_pe_max),
            turnover_min=num(self.ed_to_min),
            turnover_max=num(self.ed_to_max),
        )

    def apply_filter(self) -> None:
        if not self._rows_all:
            self._hint("没有可筛选的数据 · 先点【拉取数据】或【读取本地】")
            return
        self._criteria = self._inputs()
        self._recompute()
        res = self._chain_result
        chain_active = bool(res is not None and res.active)
        if self._criteria.is_noop():
            if chain_active and res is not None:
                self._hint(
                    f"未设置条件 · {res.chain_text()} · 命中 {len(self._rows_filtered)} 只"
                )
            else:
                self._hint(f"未设置条件 · 共 {len(self._rows_all)} 只")
            return
        if self._rows_filtered:
            extra = f" · {res.chain_text()}" if chain_active and res is not None else ""
            self._hint(
                f"命中 {len(self._rows_filtered)} / {len(self._rows_all)} 只 · "
                f"{self._criteria.label()}{extra}"
            )
            return
        if self._rows_base:
            # 面板条件有命中，但被策略筛选筛空（含失效全部跳过/链本身命中 0）
            if res is not None and res.invalid:
                self._hint("当前条件下命中 0 只 · 策略筛选有失效步骤（已跳过），请打开【策略筛选】检查")
            else:
                self._hint("当前条件下命中 0 只 · 策略筛选后为 0，打开【策略筛选】调整步骤")
        else:
            self._hint("当前条件下命中 0 只 · 放宽规模/市值/PE/换手区间或清空关键词后重新筛选")

    def reset_filter(self) -> None:
        """重置条件框；同时把本页策略筛选置为「未生效」（步骤保留）。"""
        self._reset_filter_inputs()
        self._criteria = None
        steps_n, was_enabled = self._disable_strategy_on_reset()
        self._recompute()
        if self._rows_all:
            tail = " · 策略筛选已置为未生效（步骤保留）" if (steps_n and was_enabled) else ""
            self._hint(f"条件已重置 · 共 {len(self._rows_all)} 只{tail}")
        else:
            self._hint(NO_DATA_HINT)
        log.debug(
            "指标页条件已重置 · 共 %s 只 · 策略筛选未生效（%s 步保留）",
            len(self._rows_all), steps_n,
        )

    def _reset_filter_inputs(self) -> None:
        self.cb_l1.blockSignals(True)
        self.cb_l1.setCurrentIndex(0)          # 一级回到「全部」
        self.cb_l1.blockSignals(False)
        self._rebuild_l2_combo()               # 二级列表随之恢复全量 131 项
        for widget in (self.cb_l2, self.cb_size_scope):
            widget.blockSignals(True)
            widget.setCurrentIndex(0)
            widget.blockSignals(False)
        for edit in (self.ed_kw, self.ed_mv_min, self.ed_mv_max,
                     self.ed_pe_min, self.ed_pe_max,
                     self.ed_to_min, self.ed_to_max):
            edit.blockSignals(True)
            edit.clear()
            edit.blockSignals(False)

    def _on_filter_input_changed(self) -> None:
        # 条件框变化只标记「待应用」，不自动重算：与评分页同一套语义（覆盖式 + 显式应用）
        if self._criteria is None:
            return
        if self._inputs().label() != self._criteria.label():
            self.lb_hint.setText("条件已修改，尚未应用 · 点【条件筛选】生效")

    def _recompute(self) -> None:
        """以快照为唯一基准：先面板条件，再已保存的策略链（自动生效）。"""
        base = (
            list(self._rows_all) if self._criteria is None
            else [r for r in self._rows_all if self._criteria.match(r)]
        )
        self._rows_base = base
        result = self._apply_strategy(base)
        self._rows_filtered = list(result.rows)
        self._update_strategy_ui()
        self._refresh_view(reset_page=True)
        self._emit_status()

    # ---------------- 排序与分页（基类实现，这里只给"哪些列默认降序"） ----------------
    def _default_desc(self, key: str) -> bool:
        # 市值/PE/PB 等数值列默认「大的在前」，代码/名称/行业默认升序
        return key in NUM2 or key == "size"

    # ---------------- 导出 ----------------
    def _export_cell(self, row: TsRow, key: str) -> str:
        """按列键取导出值。与表格/策略筛选同一套取值口径（`ts_export_cell`）。"""
        return ts_export_cell(row, key, self._trade_date)

    def export_csv(self) -> None:
        if not self._rows_view:
            QMessageBox.information(
                self, "导出", "当前没有可导出的数据，请先【拉取数据】或【读取本地】。"
            )
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出 CSV",
            f"每日指标_{self._trade_date or time.strftime('%Y%m%d')}.csv",
            "CSV 文件 (*.csv)",
        )
        if not path:
            return
        headers = [label for _key, label, _w in COLUMNS]
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(headers)
                for row in self._rows_view:
                    writer.writerow([
                        self._export_cell(row, key) for key, _label_, _w in COLUMNS
                    ])
        except OSError as exc:
            log.exception("导出 CSV 失败 · %s", path)
            QMessageBox.critical(self, "导出失败", str(exc))
            return
        self._hint(f"已导出 {len(self._rows_view)} 行 → {path}")
        log.info("已导出每日指标 CSV · %s 行 · %s", len(self._rows_view), path)

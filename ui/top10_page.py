"""十大股东页（docs/33 + docs/35）：一页三视角。

* **单股视角**：这只股票谁在持——两期十大股东 / 十大流通股东对比、同名重复、
  手工合并；可点【拉取数据】按「近 4 期 / 全部历史」幂等入库（仅此一个联网入口）。
* **跨股视角**：这个股东还持哪些股——把本地缓存按股东名称跨股票归集，给出
  持股只数 / 合计持股 / 四类变动只数；双击行打开「股东持仓明细」弹窗。
* **多股视角**（docs/35 方案 B）：这几只票里都有谁——行 = 股东（各票并集）、
  列 = 股东名 + 每票一列（比例% + 状态符号）+ 只数；只读本地、0 请求；
  双击票列单元格看该票明细、双击其它列看跨股明细。

同一类 `Top10Page(TablePage)` 承载三个视角：切视角时把「列定义 + 排序映射 +
默认排序 + 量词」写到实例属性上（遮蔽类属性），不改 `ui/table_page.py`。
打开页面只读本地库（0 请求）；跨股视角的【回填本期】/【回填对比期】/【报告期管理】
是唯一的按期全市场回填入口（S4 回填包）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core import report_period as rp
from core.applog import get_logger
from core.swmap import get_map
from core.top10_holder import (
    CHANGE_STATES,
    DATASET_FLOATHOLDERS,
    DATASET_LABELS,
    DATASETS,
    STATE_ADD,
    STATE_CUT,
    STATE_EXIT,
    STATE_FLAT,
    STATE_NEW,
    STATE_NONE,
    STOCK_QUARTERS_DEFAULT,
    STOCK_WINDOW_ALL,
    STOCK_WINDOW_CHOICES,
    STOCK_WINDOW_RECENT,
    AggResult,
    HolderAggRow,
    PeriodCoverage,
    StockBoard,
    StockCompareRow,
    Top10Cancelled,
    Top10Error,
    Top10Store,
    compare_boards,
    normalize_ts_code,
)
from ui.table_page import PageSplitter, TablePage, clip, friendly_error

log = get_logger("top10")

PAGE_SIZES = ["50", "100", "200", "500", "全部"]
HINT_LIMIT = 126

NO_STOCK_TEXT = "请选择股票 · 输入代码（如 600519）或从下拉选择 · 再点【拉取数据】"
NO_MATCH_STOCK_TEXT = "无匹配股东 · 放宽条件或点【重置】"
NO_LOCAL_AGG_TEXT = "本地暂无十大股东数据 · 先到【单股】视角拉取（1 请求/股，入库后可跨股归集）"
NO_MATCH_AGG_TEXT = "无匹配股东 · 放宽条件或点【重置】"

#: 单股视角列：(键, 标题, 宽度)。合计 994px
STOCK_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("rank", "排名", 44),
    ("holder_name", "股东名称", 210),
    ("holder_type", "股东类型", 88),
    ("cur_amount", "本期持股(股)", 104),
    ("prev_amount", "上期持股(股)", 104),
    ("hold_ratio", "持股比例%", 80),
    ("hold_float_ratio", "流通持股%", 88),
    ("change_amount", "较上期变动(股)", 104),
    ("change_state", "变动状态", 88),
    ("note", "备注", 84),
)
#: 跨股视角列：(键, 标题, 宽度)。合计 960px
HOLDER_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("holder_name", "股东名称", 280),
    ("holder_type", "股东类型", 88),
    ("stock_count", "持股只数", 70),
    ("total_amount", "合计持股(股)", 108),
    ("total_change", "合计变动(股)", 104),
    ("new_count", "新进只数", 60),
    ("add_count", "增持只数", 60),
    ("cut_count", "减持只数", 60),
    ("exit_count", "退出只数", 60),
    ("note", "备注", 70),
)
STOCK_COL_KEYS = [c[0] for c in STOCK_COLUMNS]
HOLDER_COL_KEYS = [c[0] for c in HOLDER_COLUMNS]

#: 多股视角（docs/35 方案 B）：一次最少 2 只（少于此只是「1 只票的矩阵」），
#: 默认建议 2–6 只，上限 8 只（N=8 列宽合计 1100 > 面板内宽 1006 → 允许横向滚动）。
MULTI_MIN = 2
MULTI_MAX = 8

#: 单元格状态符号（与单股「变动状态」同一套口径）：▲ 增持 / ▼ 减持 / ● 不变 /
#: ＋ 新进前十 / － 退出前十（退出格显示「－」而非比例）/ 未对比无符号。
STATE_SYMBOLS: dict[str, str] = {
    STATE_ADD: "▲",
    STATE_CUT: "▼",
    STATE_FLAT: "●",
    STATE_NEW: "＋",
    STATE_EXIT: "－",
    STATE_NONE: "",
}


def multi_columns(codes: list[str]) -> tuple[tuple[str, str, int], ...]:
    """多股视角列：(键, 标题, 宽度) —— 股东名 + 类型 + 每票一列 + 只数。

    列 key 用 ``s_{6位码}``（合法标识符后缀，对应行对象上 ``ratio_{码}`` /
    ``amt_{码}`` / ``state_{码}`` 三个真实属性）；表头只显示 6 位代码，
    名称与期次进表头 tooltip。空清单时退化为 3 列（股东名称 / 股东类型 / 只数）。
    """
    cols: list[tuple[str, str, int]] = [
        ("holder_name", "股东名称", 220),
        ("holder_type", "股东类型", 88),
    ]
    for code in codes:
        cols.append((f"s_{code}", str(code), 92))
    cols.append(("stock_count", "只数", 56))
    return tuple(cols)

SORT_ATTR_STOCK = {
    "rank": "rank", "holder_name": "holder_name", "holder_type": "holder_type",
    "cur_amount": "cur_amount", "prev_amount": "prev_amount",
    "hold_ratio": "hold_ratio", "hold_float_ratio": "hold_float_ratio",
    "change_amount": "change_amount", "change_state": "change_state", "note": "note",
}
SORT_ATTR_HOLDER = {
    "holder_name": "holder_name", "holder_type": "holder_type",
    "stock_count": "stock_count", "total_amount": "total_amount",
    "total_change": "total_change", "new_count": "new_count",
    "add_count": "add_count", "cut_count": "cut_count",
    "exit_count": "exit_count", "note": "note",
}

# 颜色：与 ui/holders_page.py 同一套 hex（不跨页 import）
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

_NUM_STOCK_KEYS = {"rank", "cur_amount", "prev_amount", "hold_ratio", "hold_float_ratio", "change_amount"}
_NUM_HOLDER_KEYS = {
    "stock_count", "total_amount", "total_change",
    "new_count", "add_count", "cut_count", "exit_count",
}


# ---------------------------------------------------------------- 多股行（docs/35 方案 B）
@dataclass
class MultiStockRow:
    """多股视角一行：一名股东 × N 只票（每票一格 ``StockCompareRow``）。

    * ``cells``：key = 6 位码，value = 该票 ``compare_boards`` 的行（含退出 / 仅上期行）；
    * ``states``：所有非空变动状态的集合（供「任一票 X」筛选）；
    * ``missing_codes``：本期本地无榜的票（整列 ``—`` + tooltip 指向单股 / 跨股回填）；
    * ``prev_only``：本期 0 只、仅上期在榜（勾「含上期仅在榜」才会出现）；
    * ``code_count``：当前清单里的票数（= 列数里的票列数；``cells`` 只含「这名股东
      有格子」的票，两者不是一回事，tooltip 要说清「在 N 只票中在榜 M 只」）。

    **不能有名为 ``change_state`` 的属性**：``foreground()`` 用
    ``hasattr(row, "change_state")`` 区分单股行（``StockCompareRow``）。
    每票的排序 / 导出靠构建后挂上的真实属性 ``ratio_{码}`` / ``amt_{码}``
    / ``state_{码}``（``TablePage._sorted_rows`` 走 ``getattr(row, attr)``）。
    """

    holder_name: str
    holder_type: str = ""
    stock_count: int = 0
    total_amount: float | None = None
    note: str = ""
    cells: dict[str, StockCompareRow] = field(default_factory=dict)
    states: set[str] = field(default_factory=set)
    missing_codes: set[str] = field(default_factory=set)
    prev_only: bool = False
    cur_end: str = ""
    code_count: int = 0

    def cell_tip(self, code: str) -> str:
        """某票格子的 tooltip（docs/35 §5.3）：持股数 / 名次 / 两期数都放这里。"""
        if code in self.missing_codes:
            when = self.cur_end or "本期"
            return f"本地无 {code} 的 {when} 榜 · 去单股拉取或跨股回填"
        cell = self.cells.get(code)
        if cell is None:
            return "未在榜"
        state = cell.change_state or ""
        if cell.cur_amount is None:
            cur_part = "本期持股数缺失"
        else:
            cur_part = f"本期 {fmt_int(cell.cur_amount)} 股"
        if cell.rank is not None:
            cur_part = f"{cur_part}（第 {cell.rank} 名）"
        if state == STATE_EXIT:
            prev_part = "上期持股数缺失" if cell.prev_amount is None else f"上期 {fmt_int(cell.prev_amount)} 股"
            return f"退出前十 · {prev_part}"
        if state in (STATE_ADD, STATE_CUT, STATE_FLAT):
            prev_part = "上期持股数缺失" if cell.prev_amount is None else f"上期 {fmt_int(cell.prev_amount)} 股"
            change = fmt_signed(cell.change_amount)
            return f"{cur_part}· {prev_part} · {state} {change}"
        if state == STATE_NEW:
            return f"新进前十 · {cur_part}"
        return f"未对比 · {cur_part}"


# ---------------------------------------------------------------- 展示/导出纯函数
def fmt_int(value: float | None) -> str:
    return "—" if value is None else f"{int(round(value)):,}"


def fmt_signed(value: float | None) -> str:
    if value is None:
        return "—"
    v = int(round(value))
    return f"+{v:,}" if v > 0 else f"{v:,}"


def fmt_pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f}"


def display_text(row: Any, key: str) -> str:
    """表格显示：缺失统一 ``—``；持股数千分位；变动带 +/−；比例两位小数。

    多股票列（``s_{6位码}``）：本期在榜 → 「比例% + 状态符号」（如 ``1.00 ▲``）；
    仅上期在榜 → ``－``；本地无该票该期榜 / 未在榜 → ``—``。
    """
    if key.startswith("s_"):
        code = key[2:]
        if isinstance(row, MultiStockRow) and code in row.missing_codes:
            return "—"
        state = getattr(row, f"state_{code}", "") or ""
        if state == STATE_EXIT:
            return STATE_SYMBOLS.get(STATE_EXIT, "－")
        ratio = getattr(row, f"ratio_{code}", None)
        if ratio is None:
            return "—"
        sym = STATE_SYMBOLS.get(state, "")
        return f"{ratio:.2f} {sym}" if sym else f"{ratio:.2f}"
    if key == "holder_name":
        return row.holder_name or "—"
    if key == "holder_type":
        return row.holder_type or "—"
    if key == "rank":
        return "—" if row.rank is None else str(row.rank)
    if key == "change_state":
        return getattr(row, "change_state", "") or "—"
    if key == "note":
        return getattr(row, "note", "") or ""
    if key == "cur_amount":
        return fmt_int(row.cur_amount)
    if key == "prev_amount":
        return fmt_int(row.prev_amount)
    if key == "change_amount":
        return fmt_signed(row.change_amount)
    if key == "hold_ratio":
        return fmt_pct(row.hold_ratio)
    if key == "hold_float_ratio":
        return fmt_pct(row.hold_float_ratio)
    if key == "stock_count":
        return str(int(getattr(row, "stock_count", 0) or 0))
    if key == "total_amount":
        return fmt_int(row.total_amount)
    if key == "total_change":
        return fmt_signed(row.total_change)
    if key in {"new_count", "add_count", "cut_count", "exit_count"}:
        return str(int(getattr(row, key, 0) or 0))
    return str(getattr(row, key, "") or "")


def export_cell(row: Any, key: str) -> str:
    """CSV 导出单元格：无千分位、无 %、无 + 号、缺失留空（便于回读）。

    多股票列（``s_{6位码}``）只导出纯比例数值（两位小数、无状态符号、缺失留空），
    这样 CSV 降级成数值列、可回读；状态符号留在界面单元格里。
    """
    if key.startswith("s_"):
        ratio = getattr(row, f"ratio_{key[2:]}", None)
        return "" if ratio is None else f"{float(ratio):.2f}"
    val = getattr(row, key, None)
    if key in {"holder_name", "holder_type", "change_state", "note"}:
        return str(val or "")
    if val is None:
        return ""
    if key in {"hold_ratio", "hold_float_ratio"}:
        return f"{float(val):.2f}"
    if key in _NUM_STOCK_KEYS or key in _NUM_HOLDER_KEYS:
        return str(int(round(float(val))))
    return str(val)


def foreground(row: Any, key: str) -> QColor | None:
    """三视角的着色（新进/增持红、减持/退出绿、不变灰、未对比浅灰、备注琥珀）。"""
    if key.startswith("s_"):
        code = key[2:]
        if isinstance(row, MultiStockRow) and code in row.missing_codes:
            return MUTED
        state = getattr(row, f"state_{code}", "") or ""
        if state in (STATE_NEW, STATE_ADD):
            return RED
        if state in (STATE_CUT, STATE_EXIT):
            return GREEN
        if state == STATE_FLAT:
            return FLAT
        return MUTED
    is_stock_row = hasattr(row, "change_state")
    if key == "note":
        return WARN if getattr(row, "note", "") else None
    if is_stock_row:
        if key in {"change_state", "change_amount"}:
            state = row.change_state
            if state in (STATE_NEW, STATE_ADD):
                return RED
            if state in (STATE_CUT, STATE_EXIT):
                return GREEN
            if state == STATE_FLAT:
                return FLAT
            return MUTED
        if key in {"cur_amount", "prev_amount", "hold_ratio", "hold_float_ratio", "change_amount"}:
            if getattr(row, key, None) is None:
                return MUTED
        if key == "rank" and row.rank is None:
            return MUTED
        return None
    # B 视角（HolderAggRow）
    if key == "total_change":
        v = row.total_change
        if v is None:
            return MUTED
        if v > 0:
            return RED
        if v < 0:
            return GREEN
        return FLAT
    if key in {"new_count", "add_count"}:
        return RED if int(getattr(row, key, 0) or 0) > 0 else None
    if key in {"cut_count", "exit_count"}:
        return GREEN if int(getattr(row, key, 0) or 0) > 0 else None
    if key in {"total_amount"} and getattr(row, "total_amount", None) is None:
        return MUTED
    if key == "holder_type" and not getattr(row, "holder_type", ""):
        return MUTED
    return None


# ---------------------------------------------------------------- 表格模型
class Top10Model(QAbstractTableModel):
    """列可换的表格模型（单股 / 跨股 / 多股三套列共用）。"""

    def __init__(self, columns: tuple[tuple[str, str, int], ...] = STOCK_COLUMNS) -> None:
        super().__init__()
        self._columns: tuple[tuple[str, str, int], ...] = tuple(columns)
        self._rows: list[Any] = []
        self._offset = 0
        self._col_tips: dict[str, str] = {}

    def set_columns(self, columns: tuple[tuple[str, str, int], ...]) -> None:
        self.beginResetModel()
        self._columns = tuple(columns)
        self.endResetModel()

    def set_column_tips(self, tips: dict[str, str] | None = None) -> None:
        """表头 tooltip（列键 → 文本）；默认空 dict，不影响旧的显示行为。"""
        self._col_tips = dict(tips or {})

    def column_keys(self) -> list[str]:
        return [c[0] for c in self._columns]

    def set_rows(self, rows: list[Any], offset: int = 0) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self._offset = int(offset)
        self.endResetModel()

    def row_at(self, index: int) -> Any:
        if 0 <= index < len(self._rows):
            return self._rows[index]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._columns)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole:
            if orientation == Qt.Horizontal:
                if 0 <= section < len(self._columns):
                    return self._columns[section][1]
                return ""
            return str(self._offset + section + 1)
        if role == Qt.TextAlignmentRole:
            return Qt.AlignCenter
        if role == Qt.ToolTipRole and orientation == Qt.Horizontal:
            if 0 <= section < len(self._columns):
                return self._col_tips.get(self._columns[section][0])
            return None
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        key = self._columns[index.column()][0]
        if role == Qt.DisplayRole:
            return display_text(row, key)
        if role == Qt.TextAlignmentRole:
            if key in _NUM_STOCK_KEYS or key in _NUM_HOLDER_KEYS:
                return int(Qt.AlignRight | Qt.AlignVCenter)
            if key.startswith("s_"):
                return int(Qt.AlignRight | Qt.AlignVCenter)
            if key == "change_state":
                return int(Qt.AlignCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            return foreground(row, key)
        if role == Qt.ToolTipRole:
            if key.startswith("s_") and hasattr(row, "cell_tip"):
                return row.cell_tip(key[2:])
            if key == "holder_name":
                return row.holder_name
            if key == "rank":
                return "按本期持股数降序派生（接口无名次列）"
            if key == "change_amount" and hasattr(row, "change_state"):
                return (
                    f"上期 {fmt_int(row.prev_amount)} → 本期 {fmt_int(row.cur_amount)}"
                    f" · {row.change_state}"
                )
            if key == "note" and getattr(row, "note", ""):
                return row.note
            if key == "change_state" and hasattr(row, "change_state"):
                return "与对比期同名合计持股数比较；无对比期或持股数缺失时显示「未对比」"
            if key == "stock_count" and isinstance(row, MultiStockRow):
                total_part = (
                    f"合计持股 {fmt_int(row.total_amount)} 股"
                    if row.total_amount is not None
                    else "本期各票均无持股数（合计 —）"
                )
                return (
                    f"本期在 {row.code_count or len(row.cells)} 只票中在榜 {row.stock_count} 只"
                    f" · {total_part}"
                    + (f" · 备注：{row.note}" if row.note else "")
                )
            if key == "stock_count" and isinstance(row, HolderAggRow):
                return (
                    f"本期在榜股票数 {row.stock_count} 只 · 可比 {row.stock_count - row.new_count} 只"
                    f" · 备注：{row.note or '无'}"
                )
            if key == "total_amount" and isinstance(row, HolderAggRow):
                return "本期各股同名合计持股数之和（缺失股跳过；全缺失显示 —）"
            if key == "total_change" and isinstance(row, HolderAggRow):
                return "仅累计可比且两期均在榜的股票（本期 − 上期）"
            if key in {"new_count", "add_count", "cut_count", "exit_count"}:
                return "仅在「可比股票」（两期都有榜）内计数；不可比股票记在备注"
        return None


# ---------------------------------------------------------------- 筛选条件
@dataclass
class StockCriteria:
    """单股视角筛选（纯内存）。"""

    keyword: str = ""
    holder_type: str = ""
    state: str = ""

    def is_noop(self) -> bool:
        return not (self.keyword or self.holder_type or self.state)

    def match(self, row: StockCompareRow) -> bool:
        if self.holder_type and row.holder_type != self.holder_type:
            return False
        if self.state and row.change_state != self.state:
            return False
        if self.keyword and self.keyword.lower() not in row.holder_name.lower():
            return False
        return True

    def label(self) -> str:
        parts: list[str] = []
        if self.keyword:
            parts.append(f"含「{self.keyword}」")
        if self.holder_type:
            parts.append(self.holder_type)
        if self.state:
            parts.append(self.state)
        return " · ".join(parts)


@dataclass
class AggCriteria:
    """跨股视角筛选（纯内存；include_exited 由聚合层处理，仅用于 label）。"""

    keyword: str = ""
    holder_type: str = ""
    min2: bool = True
    include_exited: bool = False

    def is_noop(self) -> bool:
        return not (self.keyword or self.holder_type or self.min2 or self.include_exited)

    def match(self, row: HolderAggRow) -> bool:
        if self.min2 and row.stock_count < 2:
            return False
        if self.holder_type and row.holder_type != self.holder_type:
            return False
        if self.keyword and self.keyword.lower() not in row.holder_name.lower():
            return False
        return True

    def label(self) -> str:
        parts: list[str] = []
        if self.keyword:
            parts.append(f"含「{self.keyword}」")
        if self.holder_type:
            parts.append(self.holder_type)
        if self.min2:
            parts.append("持股 ≥2 只")
        if self.include_exited:
            parts.append("含本期已退出")
        return " · ".join(parts) or "全部"


@dataclass
class MultiCriteria:
    """多股视角筛选（纯内存；``include_exited`` 影响行集合的构建，这里只用于 label）。"""

    keyword: str = ""
    holder_type: str = ""
    min_count: int = 0          # 0=全部 / 2 / 3 / 4（持股只数下限）
    state: str = ""             # 空=全部；否则「任一票该状态」
    include_exited: bool = False

    def is_noop(self) -> bool:
        return not (
            self.keyword or self.holder_type or self.min_count or self.state or self.include_exited
        )

    def match(self, row: MultiStockRow) -> bool:
        if self.min_count and int(getattr(row, "stock_count", 0) or 0) < int(self.min_count):
            return False
        if self.holder_type and row.holder_type != self.holder_type:
            return False
        if self.state and self.state not in getattr(row, "states", set()):
            return False
        if self.keyword and self.keyword.lower() not in row.holder_name.lower():
            return False
        return True

    def label(self) -> str:
        parts: list[str] = []
        if self.keyword:
            parts.append(f"含「{self.keyword}」")
        if self.holder_type:
            parts.append(self.holder_type)
        if self.min_count:
            parts.append(f"持股 ≥{int(self.min_count)} 只")
        if self.state:
            parts.append(f"任一票{self.state}")
        if self.include_exited:
            parts.append("含上期仅在榜")
        return " · ".join(parts) or "全部"


# ---------------------------------------------------------------- 后台线程
class Top10StockFetchWorker(QObject):
    """单股区间拉取并入库（本页 P0 唯一联网入口）。"""

    done = Signal(object)      # IngestResult
    failed = Signal(str)
    progress = Signal(str)

    def __init__(
        self,
        path: str,
        dataset: str,
        ts_code: str,
        *,
        quarters: int | None = STOCK_QUARTERS_DEFAULT,
        poster=None,
    ) -> None:
        super().__init__()
        self._path = str(path)
        self._dataset = dataset
        self._ts_code = ts_code
        self._quarters = quarters
        self._poster = poster

    def run(self) -> None:
        try:
            store = Top10Store(self._path)
            res = store.ingest_stock(
                self._dataset,
                self._ts_code,
                quarters=self._quarters,
                poster=self._poster,
                on_progress=self.progress.emit,
            )
            self.done.emit(res)
        except Exception as exc:  # noqa: BLE001 —— 槽函数异常不走 sys.excepthook
            log.exception("十大股东拉取失败")
            self.failed.emit(str(exc))


class Top10PeriodBackfillWorker(QObject):
    """按期全市场回填 worker（S4 回填包：进度 / 取消 / 单期互斥由页面管）。

    ``cancel()`` 只置一个 bool（GIL 下安全）：数据层只在**页间**检查，当前页返回后
    停止、本期不写入（整期回滚）。
    """

    done = Signal(object)      # IngestResult
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, path: str, dataset: str, end_date: str, poster=None) -> None:
        super().__init__()
        self._path = str(path)
        self._dataset = dataset
        self._end_date = end_date
        self._poster = poster
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def _should_cancel(self) -> bool:
        return self._cancelled

    def run(self) -> None:
        try:
            store = Top10Store(self._path)
            res = store.ingest_period(
                self._dataset,
                self._end_date,
                poster=self._poster,
                on_progress=self.progress.emit,
                should_cancel=self._should_cancel,
            )
            self.done.emit(res)
        except Top10Cancelled as exc:
            # 用户主动取消 ≠ 故障：只回传一句话，不记 exception 日志
            self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001
            log.exception("十大股东回填失败")
            self.failed.emit(str(exc))


def default_store() -> Top10Store:
    """页面默认库（自检会替换为临时库，绝不碰真实 data/rating.db）。"""
    return Top10Store()


# ---------------------------------------------------------------- 页面
class Top10Page(TablePage):
    PAGE_SIZES = PAGE_SIZES
    HINT_LIMIT = HINT_LIMIT
    # 类属性兜底（实际排序/列在 _apply_view_columns 写到实例上）
    DEFAULT_SORT = "cur_amount"
    DEFAULT_SORT_ATTR = "cur_amount"
    SORT_ATTR = SORT_ATTR_STOCK
    COL_KEYS = STOCK_COL_KEYS
    ROW_UNIT = "名"
    EMPTY_STAT = "本地暂无数据 · 等待拉取或读库"

    def __init__(self, store: Top10Store | None = None) -> None:
        super().__init__()
        self._init_page_state()
        self._sort_key = "cur_amount"
        self._sort_desc = True
        self._store = store or default_store()
        self._view = "stock"
        self._dataset = DATASET_FLOATHOLDERS
        self._poster = None                      # 自检可注入 fake poster
        self._ts_code = ""                       # 形如 600519.SH
        self._cur_end = ""
        self._prev_end = ""
        self._stock_periods: list[StockBoard] = []
        self._periods: list[PeriodCoverage] = []
        self._period_map: dict[str, PeriodCoverage] = {}
        self._cur_board: StockBoard | None = None
        self._prev_board: StockBoard | None = None
        self._agg: AggResult | None = None
        self._universe = 0
        self._merged_names: set[str] = set()
        self._suspend = False
        self._jump_note = ""
        self._warn_tooltip = ""
        self._last_activate = 0.0
        self._pending_fetch: tuple | None = None
        self._backfill: tuple[str, str, str] | None = None   # (which, dataset, end_date)
        self._backfill_cancel_requested = False
        self._backfill_worker: Any = None
        # 多股视角（docs/35 方案 B）：清单（6 位码，保序）/ 期次并集 / 缺票 / 多公告票
        self._multi_codes: list[str] = []
        self._multi_ends: list[str] = []
        self._multi_missing_cur: list[str] = []
        self._multi_missing_prev: list[str] = []
        self._multi_multi_ann: list[str] = []
        self._stock_names_cache: dict[str, str] | None = None
        self._criteria: Any = StockCriteria()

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

        self._load_stock_options()
        self._apply_view_layout()
        self._apply_view_columns()
        self._reload_from_local()

    # ---------------- 状态信号 ----------------
    def status_payload(self) -> dict:
        crit = self._criteria.label() if self._criteria is not None else ""
        snap = f"{self._cur_end} vs {self._prev_end}" if self._cur_end and self._prev_end else self._cur_end
        return {
            "label": "十大股东",
            "unit": "位" if self._view == "cross" else "名",
            "snap_at": snap,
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

        # 视角切换（三枚 50 = 150）
        self.btn_view_stock = QPushButton("单股")
        self.btn_view_cross = QPushButton("跨股")
        self.btn_view_multi = QPushButton("多股")
        for btn, tip in (
            (
                self.btn_view_stock,
                "单股：这只股票谁在持（两期对比 · 同名重复可手工合并）\n"
                "双击股东行 → 跳到跨股看该股东还持哪些股",
            ),
            (
                self.btn_view_cross,
                "跨股：这个股东还持哪些股（基于本地缓存按股东名归集）\n"
                "双击股东行 → 查看该股东的持仓明细",
            ),
            (
                self.btn_view_multi,
                "多股：多股并排对比 · 选 2–6 只（最多 8 只）\n"
                "行=股东、列=股票 · 只读本地（0 请求）\n"
                "双击股票列单元格 → 看该票明细；双击其它列 → 看跨股明细",
            ),
        ):
            btn.setObjectName("chip")
            btn.setCheckable(True)
            btn.setFixedWidth(50)
            btn.setToolTip(tip)
        self.btn_view_stock.setChecked(True)
        self.view_group = QButtonGroup(self)
        self.view_group.setExclusive(True)
        self.view_group.addButton(self.btn_view_stock)
        self.view_group.addButton(self.btn_view_cross)
        self.view_group.addButton(self.btn_view_multi)
        self.btn_view_stock.clicked.connect(lambda _c=False: self._on_view_clicked("stock"))
        self.btn_view_cross.clicked.connect(lambda _c=False: self._on_view_clicked("cross"))
        self.btn_view_multi.clicked.connect(lambda _c=False: self._on_view_clicked("multi"))
        view_box = QHBoxLayout()
        view_box.setContentsMargins(0, 0, 0, 0)
        view_box.setSpacing(0)
        view_box.addWidget(self.btn_view_stock)
        view_box.addWidget(self.btn_view_cross)
        view_box.addWidget(self.btn_view_multi)
        row1.addLayout(view_box)

        # 股票（可编辑下拉，仅单股）
        self.cb_stock = QComboBox()
        self.cb_stock.setEditable(True)
        self.cb_stock.setFixedWidth(150)
        self.cb_stock.setInsertPolicy(QComboBox.NoInsert)
        self.cb_stock.setToolTip(
            "输入或选择股票：代码（600519）或「代码 名称」均可\n"
            "下拉池来自本地申万映射表（沪深，零请求）；回车或选中即切换"
        )
        self.cb_stock.lineEdit().setPlaceholderText("代码 / 名称")
        self.cb_stock.currentIndexChanged.connect(lambda _i: self._on_stock_changed())
        self.cb_stock.lineEdit().returnPressed.connect(self._on_stock_changed)
        row1.addWidget(self.cb_stock)

        # 口径（共用）
        self.cb_dataset = QComboBox()
        self.cb_dataset.setFixedWidth(120)
        self.cb_dataset.setToolTip(
            "口径：十大流通股东（默认）/ 十大股东\n两口径独立入库、独立对比，切换不互相覆盖"
        )
        for ds in DATASETS:
            self.cb_dataset.addItem(DATASET_LABELS[ds], ds)
        self.cb_dataset.currentIndexChanged.connect(lambda _i: self._on_dataset_changed())
        row1.addWidget(self.cb_dataset)

        # 报告期（共用）
        self.cb_cur = QComboBox()
        self.cb_cur.setFixedWidth(120)
        self.cb_cur.setToolTip("报告期（本期）· 选项来自本地已入库榜单；无缓存时显示占位")
        self.cb_cur.currentIndexChanged.connect(lambda _i: self._on_period_changed("cur"))
        row1.addWidget(self.cb_cur)

        # 回填本期（S4 回填包：跨股视角可见；三态由 _sync_backfill_controls 管）
        self.btn_backfill_cur = QPushButton("回填本期")
        self.btn_backfill_cur.setObjectName("primary")
        self.btn_backfill_cur.setFixedWidth(88)
        self.btn_backfill_cur.setToolTip(
            "按期全市场回填本期（约 9–10 页 / 45–50 秒；一次只跑一期）\n"
            "运行中可点击取消（当前页返回后停止，本期不写入）"
        )
        self.btn_backfill_cur.clicked.connect(lambda _c=False: self._on_backfill_clicked("cur"))
        row1.addWidget(self.btn_backfill_cur)

        # 对比期（共用；首项「不对比」）
        self.cb_prev = QComboBox()
        self.cb_prev.setFixedWidth(120)
        self.cb_prev.setToolTip("对比期（首项「不对比」）· 与报告期自动让开")
        self.cb_prev.currentIndexChanged.connect(lambda _i: self._on_period_changed("prev"))
        row1.addWidget(self.cb_prev)

        self.btn_backfill_prev = QPushButton("回填对比期")
        self.btn_backfill_prev.setObjectName("primary")
        self.btn_backfill_prev.setFixedWidth(88)
        self.btn_backfill_prev.setToolTip(
            "按期全市场回填对比期（约 9–10 页 / 45–50 秒；各点各的期次，"
            "回填本期不会顺手回填对比期）\n"
            "运行中可点击取消（当前页返回后停止，本期不写入）"
        )
        self.btn_backfill_prev.clicked.connect(lambda _c=False: self._on_backfill_clicked("prev"))
        row1.addWidget(self.btn_backfill_prev)

        self.btn_periods = QPushButton("报告期管理")
        self.btn_periods.setFixedWidth(88)
        self.btn_periods.setToolTip(
            "查看各报告期覆盖与回填状态、按期回填/刷新（只读写 top10_* 表）"
        )
        self.btn_periods.clicked.connect(self.open_period_dialog)
        row1.addWidget(self.btn_periods)

        # 范围（仅单股）
        self.cb_scope = QComboBox()
        self.cb_scope.addItems(list(STOCK_WINDOW_CHOICES))
        self.cb_scope.setFixedWidth(96)
        self.cb_scope.setToolTip(
            "【拉取数据】的取数范围：近 4 期（默认，1 请求）/ 全部历史（1990 起，1 请求）\n"
            "两者都会滤掉非季末报告期"
        )
        row1.addWidget(self.cb_scope)

        self.btn_fetch = QPushButton("拉取数据")
        self.btn_fetch.setObjectName("primary")
        self.btn_fetch.setFixedWidth(82)
        self.btn_fetch.setToolTip(
            "1 请求 · 拉取所选股票在所选范围的十大股东/十大流通股东 · 幂等入库\n"
            "不自动联网，必须点本按钮"
        )
        self.btn_fetch.clicked.connect(lambda _c=False: self.run_fetch())
        row1.addWidget(self.btn_fetch)

        self.btn_read = QPushButton("读取本地")
        self.btn_read.setFixedWidth(82)
        self.btn_read.setToolTip("只用本地库重建当前视角（零请求）")
        self.btn_read.clicked.connect(self.read_local)
        row1.addWidget(self.btn_read)
        row1.addStretch(1)
        outer.addLayout(row1)

        # row2：三视角各一栈
        self.stack_filters = QStackedWidget()
        self.page_stock = self._build_stock_filters()
        self.page_cross = self._build_cross_filters()
        self.page_multi = self._build_multi_filters()
        self.stack_filters.addWidget(self.page_stock)
        self.stack_filters.addWidget(self.page_cross)
        self.stack_filters.addWidget(self.page_multi)
        outer.addWidget(self.stack_filters)

        self.lb_hint = QLabel(NO_STOCK_TEXT)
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

    def _build_stock_filters(self) -> QWidget:
        page = QWidget()
        row = QHBoxLayout(page)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(self._label("关键词"))
        self.ed_kw = QLineEdit()
        self.ed_kw.setPlaceholderText("股东名称")
        self.ed_kw.setFixedWidth(96)
        self.ed_kw.setToolTip("按股东名称模糊匹配（内存过滤）")
        self.ed_kw.textChanged.connect(self._apply_filters)
        row.addWidget(self.ed_kw)

        row.addSpacing(6)
        row.addWidget(self._label("股东类型"))
        self.cb_type_stock = QComboBox()
        self.cb_type_stock.addItem("全部", "")
        self.cb_type_stock.setFixedWidth(110)
        self.cb_type_stock.setToolTip("股东类型（从当前榜单现取，不硬编码）")
        self.cb_type_stock.currentIndexChanged.connect(self._apply_filters)
        row.addWidget(self.cb_type_stock)

        row.addWidget(self._label("变动状态"))
        self.cb_state = QComboBox()
        self.cb_state.addItem("全部", "")
        for st in CHANGE_STATES:
            self.cb_state.addItem(st, st)
        self.cb_state.setFixedWidth(100)
        self.cb_state.setToolTip("与对比期同名合计持股数比较得出的变动状态")
        self.cb_state.currentIndexChanged.connect(self._apply_filters)
        row.addWidget(self.cb_state)

        self.btn_merge = QPushButton("合并同名")
        self.btn_merge.setFixedWidth(88)
        self.btn_merge.setEnabled(False)
        self.btn_merge.setToolTip(
            "选中「同名重复」行时可用：把当前公告内该股东的多行折叠为一行展示\n"
            "不删原始数据、可撤销；选中已合并行时变为【取消合并】"
        )
        self.btn_merge.clicked.connect(self._on_merge_clicked)
        row.addWidget(self.btn_merge)

        self.btn_add_multi = QPushButton("加入多股")
        self.btn_add_multi.setFixedWidth(80)
        self.btn_add_multi.setToolTip("把当前单股加入【多股】清单并切到多股视角（最多 8 只）")
        self.btn_add_multi.clicked.connect(self._on_add_current_to_multi)
        row.addWidget(self.btn_add_multi)

        row.addStretch(1)
        self.btn_reset_stock = QPushButton("重置")
        self.btn_reset_stock.setFixedWidth(60)
        self.btn_reset_stock.setToolTip("清空关键词/类型/变动状态")
        self.btn_reset_stock.clicked.connect(self.reset_filters)
        row.addWidget(self.btn_reset_stock)
        return page

    def _build_cross_filters(self) -> QWidget:
        page = QWidget()
        row = QHBoxLayout(page)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(self._label("关键词"))
        self.ed_kw_agg = QLineEdit()
        self.ed_kw_agg.setPlaceholderText("股东名称")
        self.ed_kw_agg.setFixedWidth(96)
        self.ed_kw_agg.setToolTip("按股东名称模糊匹配（内存过滤）")
        self.ed_kw_agg.textChanged.connect(self._apply_filters)
        row.addWidget(self.ed_kw_agg)

        row.addSpacing(6)
        row.addWidget(self._label("股东类型"))
        self.cb_type_agg = QComboBox()
        self.cb_type_agg.addItem("全部", "")
        self.cb_type_agg.setFixedWidth(110)
        self.cb_type_agg.setToolTip("股东类型（从当前聚合结果现取，不硬编码）")
        self.cb_type_agg.currentIndexChanged.connect(self._apply_filters)
        row.addWidget(self.cb_type_agg)

        self.chk_min2 = QCheckBox("持股只数 ≥2")
        self.chk_min2.setChecked(True)
        self.chk_min2.setToolTip("默认只看持有 2 只及以上股票的股东；取消勾选则含只持 1 只的")
        self.chk_min2.toggled.connect(self._apply_filters)
        row.addWidget(self.chk_min2)

        self.chk_exited = QCheckBox("含本期已退出")
        self.chk_exited.setToolTip(
            "勾选后加入「本期 0 只、仅上期在榜」的股东（会重新聚合一次，有缓存后 0）"
        )
        self.chk_exited.toggled.connect(self._on_include_exited_toggled)
        row.addWidget(self.chk_exited)

        row.addStretch(1)
        self.btn_reset_agg = QPushButton("重置")
        self.btn_reset_agg.setFixedWidth(60)
        self.btn_reset_agg.setToolTip("清空关键词/类型，恢复「持股 ≥2 只」且不含已退出")
        self.btn_reset_agg.clicked.connect(self.reset_filters)
        row.addWidget(self.btn_reset_agg)
        return page

    def _build_multi_filters(self) -> QWidget:
        """多股视角第三栈：第一行 = 清单（添加 / 移除 / 计数 / 清空 / 当前清单），
        第二行 = 筛选（关键词 / 类型 / 只数 / 任一票状态 / 含上期仅在榜 / 重置）。"""
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)

        # ---- 清单行 ----
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(self._label("多股清单"))
        self.cb_multi_add = QComboBox()
        self.cb_multi_add.setEditable(True)
        self.cb_multi_add.setFixedWidth(200)
        self.cb_multi_add.setInsertPolicy(QComboBox.NoInsert)
        self.cb_multi_add.setToolTip(
            "输入或选择要加入【多股】清单的股票：6 位代码（如 600519）或「代码 名称」\n"
            "下拉池来自本地申万映射表（沪深，零请求）；回车或选中即加入"
        )
        self.cb_multi_add.lineEdit().setPlaceholderText("代码 / 名称 · 回车加入")
        self.cb_multi_add.lineEdit().returnPressed.connect(self._on_multi_add)
        self.cb_multi_add.activated.connect(lambda _i: self._on_multi_add())
        row.addWidget(self.cb_multi_add)

        self.btn_multi_add = QPushButton("加入")
        self.btn_multi_add.setFixedWidth(56)
        self.btn_multi_add.setToolTip("把输入框里的股票加入清单（最多 8 只）")
        self.btn_multi_add.clicked.connect(lambda _c=False: self._on_multi_add())
        row.addWidget(self.btn_multi_add)

        self.cb_multi_remove = QComboBox()
        self.cb_multi_remove.setFixedWidth(150)
        self.cb_multi_remove.addItem("移除…", "")
        self.cb_multi_remove.setToolTip("从清单里选一只股票移除（列与行集合随之重建）")
        row.addWidget(self.cb_multi_remove)

        self.btn_multi_remove = QPushButton("移除")
        self.btn_multi_remove.setFixedWidth(56)
        self.btn_multi_remove.setToolTip("移除选中的那只股票")
        self.btn_multi_remove.clicked.connect(lambda _c=False: self._on_multi_remove())
        row.addWidget(self.btn_multi_remove)

        self.lb_multi_count = QLabel("0 / 8 只")
        self.lb_multi_count.setObjectName("hint")
        self.lb_multi_count.setFixedWidth(64)
        self.lb_multi_count.setToolTip(f"清单只数（最多 {MULTI_MAX} 只；建议 {MULTI_MIN}–6 只）")
        row.addWidget(self.lb_multi_count)

        self.btn_multi_clear = QPushButton("清空")
        self.btn_multi_clear.setFixedWidth(60)
        self.btn_multi_clear.setToolTip("清空多股清单（回到空态；列退化为 3 列）")
        self.btn_multi_clear.clicked.connect(lambda _c=False: self._clear_multi_codes())
        row.addWidget(self.btn_multi_clear)

        self.lb_multi_list = QLabel("未添加")
        self.lb_multi_list.setObjectName("hint")
        self.lb_multi_list.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_multi_list.setMinimumWidth(1)
        self.lb_multi_list.setWordWrap(False)
        self.lb_multi_list.setToolTip("多股清单为空 · 手输代码或从单股视角点【加入多股】")
        row.addWidget(self.lb_multi_list, 1)
        outer.addLayout(row)

        # ---- 筛选行 ----
        frow = QHBoxLayout()
        frow.setContentsMargins(0, 0, 0, 0)
        frow.setSpacing(8)
        frow.addWidget(self._label("关键词"))
        self.ed_kw_multi = QLineEdit()
        self.ed_kw_multi.setPlaceholderText("股东名称")
        self.ed_kw_multi.setFixedWidth(96)
        self.ed_kw_multi.setToolTip("按股东名称模糊匹配（内存过滤）")
        self.ed_kw_multi.textChanged.connect(self._apply_filters)
        frow.addWidget(self.ed_kw_multi)

        frow.addSpacing(6)
        frow.addWidget(self._label("股东类型"))
        self.cb_type_multi = QComboBox()
        self.cb_type_multi.addItem("全部", "")
        self.cb_type_multi.setFixedWidth(110)
        self.cb_type_multi.setToolTip("股东类型（从当前多股行集现取，不硬编码）")
        self.cb_type_multi.currentIndexChanged.connect(self._apply_filters)
        frow.addWidget(self.cb_type_multi)

        frow.addWidget(self._label("只数"))
        self.cb_count_multi = QComboBox()
        for _label, _n in (("全部", 0), ("≥2 只", 2), ("≥3 只", 3), ("≥4 只", 4)):
            self.cb_count_multi.addItem(_label, _n)
        self.cb_count_multi.setFixedWidth(88)
        self.cb_count_multi.setToolTip("只看在这 N 只票中至少上榜 N 只的股东（只数 = 本期在榜票数）")
        self.cb_count_multi.currentIndexChanged.connect(self._apply_filters)
        frow.addWidget(self.cb_count_multi)

        frow.addWidget(self._label("任一票状态"))
        self.cb_state_multi = QComboBox()
        self.cb_state_multi.addItem("全部", "")
        for st in CHANGE_STATES:
            self.cb_state_multi.addItem(st, st)
        self.cb_state_multi.setFixedWidth(110)
        self.cb_state_multi.setToolTip(
            "至少有一只票的该格状态 = 所选（无对比期时除「未对比」外命中 0）"
        )
        self.cb_state_multi.currentIndexChanged.connect(self._apply_filters)
        frow.addWidget(self.cb_state_multi)

        self.chk_multi_exit = QCheckBox("含上期仅在榜")
        self.chk_multi_exit.setToolTip(
            "勾选后并入「本期 0 只、仅上期在榜」的股东（其受影响格显示 －；需重读本地）"
        )
        self.chk_multi_exit.toggled.connect(self._on_multi_exited_toggled)
        frow.addWidget(self.chk_multi_exit)

        frow.addStretch(1)
        self.btn_reset_multi = QPushButton("重置")
        self.btn_reset_multi.setFixedWidth(60)
        self.btn_reset_multi.setToolTip("清空关键词/类型/只数/任一票状态，取消「含上期仅在榜」（不清清单）")
        self.btn_reset_multi.clicked.connect(self.reset_filters)
        frow.addWidget(self.btn_reset_multi)
        outer.addLayout(frow)
        return page

    @staticmethod
    def _label(text: str) -> QLabel:
        lb = QLabel(text)
        lb.setObjectName("fieldLabel")
        return lb

    # ---------------- 输出面板 ----------------
    def _build_output_panel(self) -> QWidget:
        box = QFrame()
        box.setObjectName("panel")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        title = QLabel("十大股东榜单")
        title.setObjectName("panelTitle")
        self.lb_stat = QLabel("共 0 名")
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
        for key, label, _w in STOCK_COLUMNS:
            self.cb_sort.addItem(label, key)
        self.cb_sort.currentIndexChanged.connect(self._on_sort_changed)
        self.cb_order = QComboBox()
        self.cb_order.addItems(["降序", "升序"])
        self.cb_order.currentIndexChanged.connect(self._on_sort_changed)
        self.cb_page = QComboBox()
        self.cb_page.addItems(self.PAGE_SIZES)
        self.cb_page.setCurrentText("100")
        self.cb_page.currentIndexChanged.connect(lambda _i: self._render_page(reset=True))
        self.btn_export = QPushButton("导出 CSV")
        self.btn_export.clicked.connect(lambda _c=False: self.export_csv())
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

        self.model = Top10Model(STOCK_COLUMNS)
        self.table = self._make_table(self.model)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideRight)
        self.table.setToolTip(
            "单股视角：双击股东行 → 跳到跨股看该股东还持哪些股\n"
            "跨股视角：双击股东行 → 打开该股东的持仓明细"
        )
        for i, (_key, _label_, width) in enumerate(STOCK_COLUMNS):
            self.table.setColumnWidth(i, width)
        self.table.activated.connect(self._on_table_activated)
        self.table.doubleClicked.connect(self._on_table_double_clicked)
        self.table.selectionModel().currentRowChanged.connect(
            lambda *_a: self._update_merge_btn()
        )
        self.page_combo = self.cb_page
        layout.addWidget(self.table, 1)
        return box

    # ---------------- 视角切换 / 列 ----------------
    def _on_view_clicked(self, view: str) -> None:
        if view == self._view:
            self._apply_view_layout()
            return
        self._jump_note = ""
        self._set_view(view)

    def _set_view(self, view: str) -> None:
        if view not in {"stock", "cross", "multi"}:
            return
        if view == self._view:
            self._apply_view_layout()
            return
        self._view = view
        self._apply_view_layout()
        self._apply_view_columns()
        if self._cur_end:
            self._reload_from_local(cur=self._cur_end, prev=self._prev_end)
        else:
            self._reload_from_local()

    def _apply_view_layout(self) -> None:
        is_stock = self._view == "stock"
        is_cross = self._view == "cross"
        is_multi = self._view == "multi"
        self.btn_view_stock.setChecked(is_stock)
        self.btn_view_cross.setChecked(is_cross)
        self.btn_view_multi.setChecked(is_multi)
        for w in (self.cb_stock, self.cb_scope, self.btn_fetch):
            w.setVisible(is_stock)
        # 回填/期次管理按钮只在跨股视角出现（文案与启用见 _sync_backfill_controls）
        self.btn_backfill_cur.setVisible(is_cross)
        self.btn_backfill_prev.setVisible(is_cross and bool(self._prev_end))
        self.btn_periods.setVisible(is_cross)
        self.stack_filters.setCurrentIndex(0 if is_stock else (1 if is_cross else 2))
        self._sync_backfill_controls()

    def _sync_backfill_controls(self) -> None:
        """统一两枚回填按钮 + 【报告期管理】的文案 / 显隐 / 启用（唯一入口）。

        * 运行中：当前那枚变【取消】（请求取消后「取消中…」并禁用），另一枚禁用；
          期次 / 口径 / 视角 / 读取本地 / 报告期管理一并禁用（单期互斥、防串状态）。
        * 空闲：本期已全市场 → 【刷新本期】，否则【回填本期】（对比期同理）；
          启用看「跨股 + 有该期 + 非忙碌」。
        * 空闲分支**不碰** ``cb_cur`` / ``cb_prev`` 的启用（由 combos 同步逻辑管）。
        """
        running = self._backfill is not None
        is_cross = self._view == "cross"
        busy = self._busy
        if running:
            which = self._backfill[0] if self._backfill is not None else "cur"
            cancelling = self._backfill_cancel_requested
            for key, btn, idle_label in (
                ("cur", self.btn_backfill_cur, "回填本期"),
                ("prev", self.btn_backfill_prev, "回填对比期"),
            ):
                if key == which:
                    btn.setText("取消中…" if cancelling else "取消")
                    btn.setEnabled(not cancelling)
                else:
                    btn.setText(idle_label)
                    btn.setEnabled(False)
            for w in (
                self.cb_cur, self.cb_prev, self.cb_dataset,
                self.btn_view_stock, self.btn_view_cross, self.btn_view_multi, self.btn_read,
                self.btn_periods,
                # 回填运行中同样禁止改多股清单（防串状态）
                self.cb_multi_add, self.btn_multi_add, self.cb_multi_remove,
                self.btn_multi_remove, self.btn_multi_clear,
            ):
                w.setEnabled(False)
            self.btn_backfill_cur.setVisible(is_cross)
            self.btn_backfill_prev.setVisible(is_cross and bool(self._prev_end))
            self.btn_periods.setVisible(is_cross)
            return
        cov_cur = self._period_map.get(self._cur_end)
        cur_full = cov_cur is not None and cov_cur.is_full_market(self._universe)
        cov_prev = self._period_map.get(self._prev_end)
        prev_full = cov_prev is not None and cov_prev.is_full_market(self._universe)
        self.btn_backfill_cur.setText("刷新本期" if cur_full else "回填本期")
        self.btn_backfill_prev.setText("刷新对比期" if prev_full else "回填对比期")
        self.btn_backfill_cur.setVisible(is_cross)
        self.btn_backfill_prev.setVisible(is_cross and bool(self._prev_end))
        self.btn_periods.setVisible(is_cross)
        self.btn_backfill_cur.setEnabled(is_cross and bool(self._cur_end) and not busy)
        self.btn_backfill_prev.setEnabled(is_cross and bool(self._prev_end) and not busy)
        self.btn_periods.setEnabled(is_cross and not busy)
        if not busy:
            for w in (
                self.btn_view_stock, self.btn_view_cross, self.btn_view_multi,
                self.cb_dataset, self.btn_read,
                self.cb_multi_add, self.btn_multi_add, self.cb_multi_remove,
                self.btn_multi_remove, self.btn_multi_clear,
            ):
                w.setEnabled(True)

    def _apply_view_columns(self) -> None:
        """切视角的唯一列/排序入口：列定义、排序下拉、列宽、排序状态一起换。"""
        if self._view == "stock":
            cols = STOCK_COLUMNS
            sort_attr: dict[str, str] = SORT_ATTR_STOCK
            default = "cur_amount"
            unit = "名"
            col_tips: dict[str, str] = {}
        elif self._view == "cross":
            cols = HOLDER_COLUMNS
            sort_attr = SORT_ATTR_HOLDER
            default = "total_amount"
            unit = "位"
            col_tips = {}
        else:
            codes = list(self._multi_codes)
            cols = multi_columns(codes)
            sort_attr = {
                "holder_name": "holder_name",
                "holder_type": "holder_type",
                "stock_count": "stock_count",
                **{f"s_{c}": f"ratio_{c}" for c in codes},
            }
            default = "stock_count"
            unit = "名"
            col_tips = self._multi_column_tips(codes)
        self.COL_KEYS = [k for k, _l, _w in cols]
        self.SORT_ATTR = sort_attr
        self.DEFAULT_SORT = default
        self.DEFAULT_SORT_ATTR = default
        self.ROW_UNIT = unit
        self.model.set_columns(cols)
        self.model.set_column_tips(col_tips)
        for i, (_key, _l, width) in enumerate(cols):
            self.table.setColumnWidth(i, width)
        self.cb_sort.blockSignals(True)
        self.cb_sort.clear()
        for key, label, _w in cols:
            self.cb_sort.addItem(label, key)
        self.cb_sort.setCurrentIndex(max(self.cb_sort.findData(default), 0))
        self.cb_sort.blockSignals(False)
        self.cb_order.blockSignals(True)
        self.cb_order.setCurrentIndex(0)       # 降序
        self.cb_order.blockSignals(False)
        self._sort_key = default
        self._sort_desc = True

    def _multi_column_tips(self, codes: list[str]) -> dict[str, str]:
        """多股票列的表头 tooltip：``600519 贵州茅台 · 2026-09-30``（+ 缺数据标注）。"""
        tips: dict[str, str] = {}
        if not codes:
            return tips
        names = self._stock_names()
        for code in codes:
            label = f"{code} {names.get(code, '')}".strip()
            tip = f"{label} · {self._cur_end or '无期次'}"
            if code in self._multi_missing_cur:
                tip += " · 本期本地无榜"
            elif self._prev_end and code in self._multi_missing_prev:
                tip += f" · {self._prev_end} 本地无榜"
            tips[f"s_{code}"] = tip + "\n比例仅在同一列（同一只票）内可比；跨列不可比、不可相加"
        return tips

    def _sync_multi_column_tips(self) -> None:
        """缺票 / 期次变化后只刷新表头 tooltip（不重置列）。"""
        if self._view != "multi":
            return
        self.model.set_column_tips(self._multi_column_tips(list(self._multi_codes)))

    # ---------------- 股票下拉 ----------------
    def _load_stock_options(self) -> None:
        self.cb_stock.blockSignals(True)
        self.cb_multi_add.blockSignals(True)
        try:
            self.cb_stock.clear()
            self.cb_multi_add.clear()
            for code, name in get_map().stock_options():
                self.cb_stock.addItem(f"{code} {name}".strip(), code)
                self.cb_multi_add.addItem(f"{code} {name}".strip(), code)
        except Exception as exc:  # noqa: BLE001 —— 映射表缺失不阻断页面
            log.warning("股票下拉加载失败：%s", exc)
        self.cb_stock.setCurrentIndex(-1)
        self.cb_stock.setEditText("")
        self.cb_stock.blockSignals(False)
        self.cb_multi_add.setCurrentIndex(-1)
        self.cb_multi_add.setEditText("")
        self.cb_multi_add.blockSignals(False)

    def _stock_names(self) -> dict[str, str]:
        """6 位码 → 名称（本地申万映射表，零请求；拿不到返回空 dict）。"""
        if self._stock_names_cache is None:
            try:
                self._stock_names_cache = {c: n for c, n in get_map().stock_options()}
            except Exception as exc:  # noqa: BLE001 —— 映射表缺失不阻断页面
                log.warning("股票名称缓存失败：%s", exc)
                self._stock_names_cache = {}
        return self._stock_names_cache

    def _current_stock_code(self) -> str:
        """当前输入 → 6 位码（无效返回空串）。"""
        text = self.cb_stock.currentText().strip()
        if not text:
            return ""
        if (
            self.cb_stock.currentIndex() >= 0
            and text == self.cb_stock.itemText(self.cb_stock.currentIndex())
            and self.cb_stock.currentData()
        ):
            return str(self.cb_stock.currentData())
        token = text.split()[0]
        try:
            return normalize_ts_code(token).split(".")[0]
        except Top10Error:
            return ""

    def _on_stock_changed(self) -> None:
        if self._suspend or self._view != "stock":
            return
        code = self._current_stock_code()
        self._jump_note = ""
        if not code:
            self._hint("请输入正确代码（如 600519 或 600519.SH）· 或从下拉选择")
            self._say("股票代码无效")
            return
        self._suspend = True
        try:
            idx = self.cb_stock.findData(code)
            if idx >= 0 and (self.cb_stock.currentIndex() != idx
                             or self.cb_stock.currentText() != self.cb_stock.itemText(idx)):
                self.cb_stock.setCurrentIndex(idx)
        finally:
            self._suspend = False
        self._ts_code = normalize_ts_code(code)
        self._cur_end = ""
        self._prev_end = ""
        self._reload_from_local()

    def preset_code(self, code: str) -> None:
        """外部跳转：``600519`` / ``600519.SH`` / ``600519 贵州茅台`` → 写入股票框并重载。"""
        try:
            ts = normalize_ts_code(code)
        except Top10Error as exc:
            self._hint(f"代码无效 · {exc}")
            return
        c6 = ts.split(".")[0]
        self._suspend = True
        try:
            idx = self.cb_stock.findData(c6)
            if idx >= 0:
                self.cb_stock.setCurrentIndex(idx)
            else:
                self.cb_stock.setCurrentIndex(-1)
                self.cb_stock.setEditText(c6)
        finally:
            self._suspend = False
        self._ts_code = ts
        self._cur_end = ""
        self._prev_end = ""
        self._jump_note = ""
        if self._view != "stock":
            self._set_view("stock")
        else:
            self._reload_from_local()
        self._say(f"已带入 {c6} · 单股十大股东")

    def _on_dataset_changed(self) -> None:
        if self._suspend:
            return
        self._dataset = self.cb_dataset.currentData() or DATASET_FLOATHOLDERS
        self._cur_end = ""
        self._prev_end = ""
        self._jump_note = ""
        self._reload_from_local()

    # ---------------- 期次下拉 ----------------
    def _sync_stock_period_combos(self) -> None:
        boards = self._stock_periods
        self.cb_cur.blockSignals(True)
        self.cb_cur.clear()
        if not boards:
            self.cb_cur.addItem("暂无数据", "")
            self.cb_cur.setCurrentIndex(0)
            self.cb_cur.setEnabled(False)
        else:
            for b in boards:
                self.cb_cur.addItem(b.end_date, b.end_date)
                tip = (
                    f"{b.end_date} · {rp.KIND_LABELS[rp.kind_of(b.end_date)]}\n"
                    f"公告 {b.ann_date or '—'} · 共 {b.versions} 份公告（最新 {b.ann_date or '—'}）\n"
                    f"榜单 {b.board_size} 行 · 同名重复 {b.dup_names} 行 · 并列 {b.tie_groups} 组"
                )
                self.cb_cur.setItemData(self.cb_cur.count() - 1, tip, Qt.ToolTipRole)
            idx = self.cb_cur.findData(self._cur_end)
            self.cb_cur.setCurrentIndex(idx if idx >= 0 else 0)
            self.cb_cur.setEnabled(True)
        self.cb_cur.blockSignals(False)

        self.cb_prev.blockSignals(True)
        self.cb_prev.clear()
        self.cb_prev.addItem("不对比", "")
        if boards:
            for b in boards:
                if b.end_date == self._cur_end:
                    continue
                self.cb_prev.addItem(b.end_date, b.end_date)
                tip = (
                    f"对比期 {b.end_date} · 公告 {b.ann_date or '—'}\n"
                    f"榜单 {b.board_size} 行 · 共 {b.versions} 份公告"
                )
                self.cb_prev.setItemData(self.cb_prev.count() - 1, tip, Qt.ToolTipRole)
            idx = self.cb_prev.findData(self._prev_end)
            self.cb_prev.setCurrentIndex(idx if idx >= 0 else 0)
            self.cb_prev.setEnabled(True)
        else:
            self.cb_prev.setCurrentIndex(0)
            self.cb_prev.setEnabled(False)
        self.cb_prev.blockSignals(False)

    def _sync_cross_period_combos(self) -> None:
        periods = self._periods
        universe = self._universe
        self.cb_cur.blockSignals(True)
        self.cb_cur.clear()
        if not periods:
            self.cb_cur.addItem("暂无数据", "")
            self.cb_cur.setCurrentIndex(0)
            self.cb_cur.setEnabled(False)
        else:
            for p in periods:
                self.cb_cur.addItem(p.display_label(universe), p.end_date)
                tip = (
                    f"{p.end_date} · {p.kind_label}\n"
                    f"覆盖 {p.shsz_stocks} 只（北交所 {p.bj_stocks} 只）· 原始 {p.raw_rows} 行\n"
                    f"多公告 {p.multi_ann_codes} 只 · 同名重复 {p.dup_name_codes} 只\n"
                    f"最晚公告 {p.max_ann_date or '—'} · 最近回填 {p.fetched_at or '—'}\n"
                    f"状态 {'全市场（已读到末页）' if p.complete else '样本视图（未回填）'}"
                )
                self.cb_cur.setItemData(self.cb_cur.count() - 1, tip, Qt.ToolTipRole)
            idx = self.cb_cur.findData(self._cur_end)
            self.cb_cur.setCurrentIndex(idx if idx >= 0 else 0)
            self.cb_cur.setEnabled(True)
        self.cb_cur.blockSignals(False)

        self.cb_prev.blockSignals(True)
        self.cb_prev.clear()
        self.cb_prev.addItem("不对比", "")
        if periods:
            for p in periods:
                if p.end_date == self._cur_end:
                    continue
                self.cb_prev.addItem(p.display_label(universe), p.end_date)
                tip = (
                    f"{p.end_date} · {p.kind_label} · 覆盖 {p.shsz_stocks} 只"
                    f" · 原始 {p.raw_rows} 行 · 最晚公告 {p.max_ann_date or '—'}"
                )
                self.cb_prev.setItemData(self.cb_prev.count() - 1, tip, Qt.ToolTipRole)
            idx = self.cb_prev.findData(self._prev_end)
            self.cb_prev.setCurrentIndex(idx if idx >= 0 else 0)
            self.cb_prev.setEnabled(True)
        else:
            self.cb_prev.setCurrentIndex(0)
            self.cb_prev.setEnabled(False)
        self.cb_prev.blockSignals(False)

    def _sync_multi_period_combos(self) -> None:
        """多股视角期次下拉：池 = 各票 ``stock_periods`` 的**并集**（降序）。"""
        ends = self._multi_ends
        self.cb_cur.blockSignals(True)
        self.cb_cur.clear()
        if not ends:
            self.cb_cur.addItem("暂无数据", "")
            self.cb_cur.setCurrentIndex(0)
            self.cb_cur.setEnabled(False)
        else:
            for d in ends:
                self.cb_cur.addItem(d, d)
                tip = (
                    f"{d} · {rp.KIND_LABELS[rp.kind_of(d)]}\n"
                    f"多股期次并集（各票有榜期次合并）· 缺票的列显示 —"
                )
                self.cb_cur.setItemData(self.cb_cur.count() - 1, tip, Qt.ToolTipRole)
            idx = self.cb_cur.findData(self._cur_end)
            self.cb_cur.setCurrentIndex(idx if idx >= 0 else 0)
            self.cb_cur.setEnabled(True)
        self.cb_cur.blockSignals(False)

        self.cb_prev.blockSignals(True)
        self.cb_prev.clear()
        self.cb_prev.addItem("不对比", "")
        if ends:
            for d in ends:
                if d == self._cur_end:
                    continue
                self.cb_prev.addItem(d, d)
                tip = f"对比期 {d} · {rp.KIND_LABELS[rp.kind_of(d)]} · 多股期次并集"
                self.cb_prev.setItemData(self.cb_prev.count() - 1, tip, Qt.ToolTipRole)
            idx = self.cb_prev.findData(self._prev_end)
            self.cb_prev.setCurrentIndex(idx if idx >= 0 else 0)
            self.cb_prev.setEnabled(True)
        else:
            self.cb_prev.setCurrentIndex(0)
            self.cb_prev.setEnabled(False)
        self.cb_prev.blockSignals(False)

    def _on_period_changed(self, which: str) -> None:
        if self._suspend:
            return
        cur = self.cb_cur.currentData() or ""
        prev = self.cb_prev.currentData() or ""
        if not cur:
            return
        if prev and prev == cur:
            prev = self._other_period(cur)
        self._jump_note = ""
        self._reload_from_local(cur=cur, prev=prev)

    def _other_period(self, exclude: str) -> str:
        if self._view == "stock":
            pool = [b.end_date for b in self._stock_periods]
        elif self._view == "cross":
            pool = [p.end_date for p in self._periods]
        else:
            pool = list(self._multi_ends)
        pool = [d for d in pool if d and d != exclude]
        if not pool:
            return ""
        earlier = [d for d in pool if d < exclude]
        return max(earlier) if earlier else max(pool)

    # ---------------- 本地读取 ----------------
    def _reload_from_local(self, cur: str | None = None, prev: str | None = None) -> None:
        """零请求：按当前视角重新读期次与数据，重建下拉并重算。"""
        self._suspend = True
        try:
            if self._view == "stock":
                self._reload_stock(cur, prev)
                self._criteria = self._stock_inputs()
            elif self._view == "cross":
                self._reload_cross(cur, prev)
                self._criteria = self._agg_inputs()
            else:
                self._reload_multi(cur, prev)
                self._criteria = self._multi_inputs()
        finally:
            self._suspend = False
        self._recompute()

    def _reload_stock(self, cur: str | None, prev: str | None) -> None:
        ds = self._dataset
        ts = self._ts_code
        periods = self._store.stock_periods(ds, ts) if ts else []
        self._stock_periods = periods
        ends = [b.end_date for b in periods]
        want_cur = self._cur_end if cur is None else cur
        want_prev = self._prev_end if prev is None else prev
        if not ends:
            want_cur, want_prev = "", ""
        else:
            if cur is None and prev is None:
                want_cur, want_prev = ends[0], (ends[1] if len(ends) > 1 else "")
            if want_cur not in ends:
                want_cur = ends[0]
            if want_cur == want_prev or (want_prev and want_prev not in ends):
                want_prev = ""
        self._cur_end, self._prev_end = want_cur, want_prev
        self._sync_stock_period_combos()
        self._cur_board = (
            self._store.board(ds, ts, want_cur) if ts and want_cur else None
        )
        self._prev_board = (
            self._store.board(ds, ts, want_prev) if ts and want_prev else None
        )
        self._merged_names = set(
            self._store.merged_names(ds, ts, want_cur) if ts and want_cur else []
        )
        if self._cur_board is None and self._prev_board is None:
            self._rows_all = []
        else:
            self._rows_all = compare_boards(self._cur_board, self._prev_board)

    def _reload_cross(self, cur: str | None, prev: str | None) -> None:
        ds = self._dataset
        if self._universe <= 0:
            self._universe = self._store.universe_shsz()
        periods = self._store.list_periods(ds)
        self._periods = periods
        self._period_map = {p.end_date: p for p in periods}
        ends = [p.end_date for p in periods]
        want_cur = self._cur_end if cur is None else cur
        want_prev = self._prev_end if prev is None else prev
        if not ends:
            want_cur, want_prev = "", ""
        else:
            if cur is None and prev is None:
                dc, dp = self._store.latest_pair(ds)
                want_cur = dc if dc in ends else ends[0]
                want_prev = dp if dp in ends and dp != want_cur else ""
            if want_cur not in ends:
                want_cur = ends[0]
            if want_prev == want_cur or (want_prev and want_prev not in ends):
                want_prev = ""
        self._cur_end, self._prev_end = want_cur, want_prev
        self._sync_cross_period_combos()
        include_exited = bool(self.chk_exited.isChecked())
        if want_cur:
            self._agg = self._store.aggregate(
                ds, want_cur, want_prev or None, include_exited=include_exited
            )
            self._rows_all = list(self._agg.rows)
        else:
            self._agg = None
            self._rows_all = []
        # 换期 / 对比期清空 / 覆盖变化后，回填按钮的显隐与三态文案跟着刷新
        self._sync_backfill_controls()

    def _reload_multi(self, cur: str | None, prev: str | None) -> None:
        """多股视角读本地（0 请求）：N 只票 × 2 期 ``board()`` → ``compare_boards``。

        * 期次池 = 各票 ``stock_periods`` 的并集（降序）；某票某期本地无榜 → 该列整列 ``—``；
        * 行集合 = 各票本期的并集（默认）；勾「含上期仅在榜」并入仅上期在榜的行；
        * 同名重复只取第一条（``compare_boards`` 对同名多行会逐行输出，且数值是同名合计）。
        """
        ds = self._dataset
        if self._universe <= 0:
            self._universe = self._store.universe_shsz()
        periods = self._store.list_periods(ds)
        self._periods = periods
        self._period_map = {p.end_date: p for p in periods}
        codes = list(self._multi_codes)
        if not codes:
            self._multi_ends = []
            self._cur_end = ""
            self._prev_end = ""
            self._multi_missing_cur = []
            self._multi_missing_prev = []
            self._multi_multi_ann = []
            self._sync_multi_period_combos()
            self._rows_all = []
            self._sync_backfill_controls()
            self._sync_multi_column_tips()
            return
        ends_by_code: dict[str, list[str]] = {}
        for c in codes:
            ends_by_code[c] = [
                b.end_date for b in self._store.stock_periods(ds, normalize_ts_code(c))
            ]
        ends = sorted({e for lst in ends_by_code.values() for e in lst if e}, reverse=True)
        self._multi_ends = ends
        want_cur = self._cur_end if cur is None else cur
        want_prev = self._prev_end if prev is None else prev
        if not ends:
            want_cur, want_prev = "", ""
        else:
            if cur is None and prev is None:
                want_cur = ends[0]
                want_prev = ends[1] if len(ends) > 1 else ""
            if want_cur not in ends:
                want_cur = ends[0]
            if want_cur == want_prev or (want_prev and want_prev not in ends):
                want_prev = ""
        self._cur_end, self._prev_end = want_cur, want_prev
        self._sync_multi_period_combos()

        cells: dict[str, dict[str, StockCompareRow]] = {}
        missing_cur: list[str] = []
        missing_prev: list[str] = []
        multi_ann: list[str] = []
        for c in codes:
            ts = normalize_ts_code(c)
            cur_b = self._store.board(ds, ts, want_cur) if want_cur else None
            prev_b = self._store.board(ds, ts, want_prev) if want_prev else None
            if cur_b is None:
                missing_cur.append(c)
            if want_prev and prev_b is None:
                missing_prev.append(c)
            if (cur_b is not None and cur_b.versions > 1) or (
                prev_b is not None and prev_b.versions > 1
            ):
                multi_ann.append(c)
            bucket: dict[str, StockCompareRow] = {}
            for r in compare_boards(cur_b, prev_b):
                if r.holder_name not in bucket:      # 同名重复只取第一条
                    bucket[r.holder_name] = r
            cells[c] = bucket
        self._multi_missing_cur = missing_cur
        self._multi_missing_prev = missing_prev
        self._multi_multi_ann = multi_ann

        include_exited = bool(self.chk_multi_exit.isChecked())
        names: list[str] = []
        for c in codes:
            for name in cells[c]:
                if name not in names:
                    names.append(name)

        rows_out: list[MultiStockRow] = []
        missing_set = set(missing_cur)
        for name in names:
            row_cells: dict[str, StockCompareRow] = {}
            for c in codes:
                cell = cells[c].get(name)
                if cell is not None:
                    row_cells[c] = cell
            on_board = [
                c for c in codes
                if c in row_cells and row_cells[c].change_state != STATE_EXIT
            ]
            stock_count = len(on_board)
            if stock_count == 0 and not include_exited:
                continue
            total: float | None = None
            for c in on_board:
                amt = row_cells[c].cur_amount
                if amt is None:
                    continue
                total = amt if total is None else total + amt
            types: list[str] = []
            for c in codes:
                cell = row_cells.get(c)
                if cell is None or not cell.holder_type:
                    continue
                if cell.holder_type not in types:
                    types.append(cell.holder_type)
            states = {cell.change_state for cell in row_cells.values() if cell.change_state}
            row = MultiStockRow(
                holder_name=name,
                holder_type=types[0] if types else "",
                stock_count=stock_count,
                total_amount=total,
                note="同名多类型" if len(types) > 1 else "",
                cells=row_cells,
                states=states,
                missing_codes=set(missing_set),
                prev_only=stock_count == 0,
                cur_end=want_cur,
                code_count=len(codes),
            )
            for c in codes:
                cell = row_cells.get(c)
                ratio = cell.hold_ratio if cell is not None and c not in missing_set else None
                setattr(row, f"ratio_{c}", ratio)
                setattr(row, f"amt_{c}", cell.cur_amount if cell is not None else None)
                setattr(row, f"state_{c}", cell.change_state if cell is not None else "")
            rows_out.append(row)
        # 预排序：合计持股降序（默认按 stock_count 稳定排序时，同只数内按合计持股降序）
        rows_out.sort(key=lambda r: (r.total_amount is None, -(r.total_amount or 0.0), r.holder_name))
        self._rows_all = rows_out
        self._sync_backfill_controls()
        self._sync_multi_column_tips()

    def read_local(self) -> None:
        if self._busy:
            return
        self._jump_note = ""
        if self._cur_end and self._view == "stock" and self._ts_code:
            self._reload_from_local(cur=self._cur_end, prev=self._prev_end)
        elif self._cur_end and self._view == "cross":
            self._reload_from_local(cur=self._cur_end, prev=self._prev_end)
        elif self._view == "multi":
            if self._cur_end:
                self._reload_from_local(cur=self._cur_end, prev=self._prev_end)
            else:
                self._reload_from_local()
        else:
            self._reload_from_local()
        if self._view == "stock":
            if self._rows_all:
                self._hint(
                    f"已读取本地 · {self._ts_code.split('.')[0]} · "
                    f"{self._cur_end} vs {self._prev_end or '不对比'} · 共 {len(self._rows_all)} 名"
                )
            self._say(f"已读取本地十大股东 · {self._cur_end or '无数据'}")
        elif self._view == "cross":
            if self._rows_all:
                self._hint(
                    f"已读取本地 · 跨股聚合 {self._cur_end} vs {self._prev_end or '不对比'}"
                    f" · {len(self._rows_all)} 位股东"
                )
            self._say(f"已读取本地跨股聚合 · {self._cur_end or '无数据'}")
        else:
            if self._multi_codes:
                self._hint(
                    f"已读取本地 · 多股 {len(self._multi_codes)} 只 · "
                    f"{self._cur_end or '无数据'} vs {self._prev_end or '不对比'}"
                    f" · 并集 {len(self._rows_all)} 名"
                )
            self._say(f"已读取本地多股对比 · {self._cur_end or '无数据'}")

    # ---------------- 拉取数据 ----------------
    def _set_fetch_enabled(self, enabled: bool) -> None:
        for w in (
            self.btn_fetch, self.btn_read, self.btn_view_stock, self.btn_view_cross,
            self.btn_view_multi, self.btn_add_multi,
            self.cb_dataset, self.cb_stock, self.cb_scope,
            # 多股清单 / 筛选控件（拉取运行中一并禁用，防串状态）
            self.cb_multi_add, self.btn_multi_add, self.cb_multi_remove,
            self.btn_multi_remove, self.btn_multi_clear,
            self.ed_kw_multi, self.cb_type_multi, self.cb_count_multi,
            self.cb_state_multi, self.chk_multi_exit, self.btn_reset_multi,
        ):
            w.setEnabled(enabled)

    def run_fetch(self, poster=None) -> None:
        """单股拉取入口（唯一联网动作；自检可传 fake poster）。"""
        if self._busy or self._view != "stock":
            return
        code = self._current_stock_code()
        if not code:
            self._hint(NO_STOCK_TEXT)
            return
        ts = normalize_ts_code(code)
        self._ts_code = ts
        use_all = self.cb_scope.currentText() == STOCK_WINDOW_ALL
        quarters = None if use_all else STOCK_QUARTERS_DEFAULT
        scope_label = STOCK_WINDOW_ALL if use_all else STOCK_WINDOW_RECENT
        use_poster = poster if poster is not None else self._poster
        self._pending_fetch = (code, self._dataset, scope_label)
        self._emit_busy(True)
        self._set_fetch_enabled(False)
        ds_label = DATASET_LABELS.get(self._dataset, self._dataset)
        self._hint(f"正在拉取 {code} · {ds_label} · {scope_label}…")
        self._say(f"拉取十大股东 · {code} · {scope_label}")
        worker = Top10StockFetchWorker(
            str(self._store.path), self._dataset, ts, quarters=quarters, poster=use_poster
        )
        worker.progress.connect(self._on_progress)
        self._run_worker(worker, self._on_fetch_done, self._on_fetch_failed)

    def _on_fetch_done(self, res: Any) -> None:
        self._emit_busy(False)
        self._set_fetch_enabled(True)
        self._store.invalidate()      # worker 用独立连接写库，页面持有实例的聚合缓存要清
        self._cur_end = ""
        self._prev_end = ""
        self._jump_note = ""
        self._reload_from_local()
        code = getattr(res, "scope", "").split(".")[0]
        scope_label = getattr(res, "window", "") or STOCK_WINDOW_RECENT
        text = (
            f"拉取完成 · {code} {scope_label} · 新增 {int(res.rows_new)} 行 / "
            f"覆盖 {len(res.periods)} 期"
        )
        if int(res.rows_refreshed or 0):
            text += f" / 刷新 {int(res.rows_refreshed)} 行"
        if int(res.boards_changed or 0):
            text += f" / 变更 {int(res.boards_changed)} 期"
        if int(getattr(res, "ignored_non_quarter", 0) or 0):
            text += f" / 忽略非季末 {int(res.ignored_non_quarter)} 期"
        self._hint(text)
        self._say(f"十大股东已就绪 · {code} · 覆盖 {len(res.periods)} 期")
        self._sync_backfill_controls()

    def _on_fetch_failed(self, msg: str) -> None:
        self._emit_busy(False)
        self._set_fetch_enabled(True)
        text = friendly_error(msg)
        self._hint(f"拉取失败 · {text}")
        self._say(f"拉取失败 · {text}")
        log.warning("十大股东拉取失败 · %s", msg)
        self._sync_backfill_controls()

    # ---------------- 按期回填（S4 回填包） ----------------
    def _on_backfill_clicked(self, which: str) -> None:
        """两枚回填按钮的统一入口：空闲 → 开跑；运行中 → 取消当前这期。"""
        if self._backfill is not None:
            if which != self._backfill[0] or self._backfill_cancel_requested:
                return
            self._backfill_cancel_requested = True
            worker = self._backfill_worker
            if worker is not None:
                try:
                    worker.cancel()
                except Exception as exc:  # noqa: BLE001 —— 取消失败不阻断界面恢复
                    log.warning("十大股东回填取消失败：%s", exc)
            self._sync_backfill_controls()
            self._hint("正在取消…（当前页返回后停止，本期不写入）")
            self._say("正在取消…（当前页返回后停止，本期不写入）")
            return
        self._start_backfill(which)

    def _start_backfill(self, which: str, poster=None) -> None:
        """开跑一期回填（自检可传 fake poster；跨股视角 + 有该期 + 非忙碌才放行）。"""
        if self._busy or self._view != "cross":
            return
        end = self._cur_end if which == "cur" else self._prev_end
        if not end:
            self._hint("暂无报告期 · 请先到【报告期管理】选择并回填")
            return
        self._backfill = (which, self._dataset, end)
        self._backfill_cancel_requested = False
        self._emit_busy(True)
        self._sync_backfill_controls()
        ds_label = DATASET_LABELS.get(self._dataset, self._dataset)
        self._hint(f"正在回填 {end} · {ds_label}（约 9–10 页 / 45–50 秒）…")
        self._say(f"回填十大股东 · {ds_label} · {end}")
        use_poster = poster if poster is not None else self._poster
        worker = Top10PeriodBackfillWorker(
            str(self._store.path), self._dataset, end, poster=use_poster
        )
        self._backfill_worker = worker
        worker.progress.connect(self._on_backfill_progress)
        self._run_worker(worker, self._on_backfill_done, self._on_backfill_failed)

    def _on_backfill_progress(self, text: str) -> None:
        """细粒度进度只进状态栏，不改面板提示行（与单股拉取一致）。"""
        self._on_progress(f"回填 {text}")

    def _on_backfill_done(self, res: Any) -> None:
        which, _ds, end = self._backfill or ("cur", self._dataset, getattr(res, "scope", ""))
        self._backfill = None
        self._backfill_cancel_requested = False
        self._backfill_worker = None
        self._emit_busy(False)
        self._store.invalidate()      # worker 用独立连接写库，页面实例的聚合缓存要清
        if self._cur_end:
            self._reload_from_local(cur=self._cur_end, prev=self._prev_end)
        else:
            self._reload_from_local()
        cov = self._period_map.get(end)
        shsz = cov.shsz_stocks if cov is not None else 0
        text = (
            f"{end} 回填完成 · {int(res.pages)} 页 · {int(res.rows_fetched)} 行 · "
            f"沪深 {shsz} 只 · {float(res.elapsed_s):.0f} s"
        )
        if int(res.rows_new or 0):
            text += f" · 新增 {int(res.rows_new)} 行"
        elif int(res.rows_refreshed or 0):
            text += f" · 刷新 {int(res.rows_refreshed)} 行"
        if int(res.boards_changed or 0):
            text += f" · 变更 {int(res.boards_changed)} 期"
        self._hint(text)
        self._say(f"十大股东回填完成 · {end}")
        self._sync_backfill_controls()
        log.info("十大股东回填 · %s · %s", which, end)

    def _on_backfill_failed(self, msg: str) -> None:
        end = self._backfill[2] if self._backfill else ""
        cancelled = self._backfill_cancel_requested
        self._backfill = None
        self._backfill_cancel_requested = False
        self._backfill_worker = None
        self._emit_busy(False)
        self._store.invalidate()
        if self._cur_end:
            self._reload_from_local(cur=self._cur_end, prev=self._prev_end)
        else:
            self._reload_from_local()
        self._sync_backfill_controls()
        if cancelled:
            text = f"已取消 · {end} 未写入"
            self._hint(text)
            self._say(text)
            return
        text = friendly_error(msg)
        self._hint(f"回填失败 · {text}")
        self._say(f"回填失败 · {text}")
        log.warning("十大股东回填失败 · %s", msg)

    def _on_periods_changed(self) -> None:
        """对话框回填/刷新完成后的回传：零请求重读本地（保留当前期次选择）。"""
        self._store.invalidate()
        if self._view in {"cross", "multi"}:
            if self._cur_end:
                self._reload_from_local(cur=self._cur_end, prev=self._prev_end)
            else:
                self._reload_from_local()
            self._sync_backfill_controls()

    def open_period_dialog(self) -> None:
        """打开报告期管理对话框（懒 import，避免页面模块与对话框互相拖入）。"""
        if self._busy:
            return
        from ui.top10_period_dialog import Top10PeriodDialog

        dlg = Top10PeriodDialog(
            self._store,
            self._dataset,
            parent=self,
            poster=self._poster,
            universe=self._universe or None,
        )
        dlg.periods_changed.connect(self._on_periods_changed)
        dlg.exec()

    # ---------------- 筛选 ----------------
    def _stock_inputs(self) -> StockCriteria:
        return StockCriteria(
            keyword=self.ed_kw.text().strip(),
            holder_type=self.cb_type_stock.currentData() or "",
            state=self.cb_state.currentData() or "",
        )

    def _agg_inputs(self) -> AggCriteria:
        return AggCriteria(
            keyword=self.ed_kw_agg.text().strip(),
            holder_type=self.cb_type_agg.currentData() or "",
            min2=self.chk_min2.isChecked(),
            include_exited=self.chk_exited.isChecked(),
        )

    def _multi_inputs(self) -> MultiCriteria:
        return MultiCriteria(
            keyword=self.ed_kw_multi.text().strip(),
            holder_type=self.cb_type_multi.currentData() or "",
            min_count=int(self.cb_count_multi.currentData() or 0),
            state=self.cb_state_multi.currentData() or "",
            include_exited=self.chk_multi_exit.isChecked(),
        )

    def _apply_filters(self) -> None:
        if self._suspend:
            return
        self._jump_note = ""
        if self._view == "stock":
            self._criteria = self._stock_inputs()
        elif self._view == "cross":
            self._criteria = self._agg_inputs()
        else:
            self._criteria = self._multi_inputs()
        self._recompute()

    def _on_include_exited_toggled(self, _checked: bool = False) -> None:
        if self._suspend or self._view != "cross":
            return
        self._jump_note = ""
        self._reload_from_local(
            cur=self._cur_end or None,
            prev=(self._prev_end if self._cur_end else None),
        )

    def _on_multi_exited_toggled(self, _checked: bool = False) -> None:
        """「含上期仅在榜」改的是行集合（不是纯过滤）→ 重读本地。"""
        if self._suspend or self._view != "multi":
            return
        self._jump_note = ""
        self._reload_from_local(
            cur=self._cur_end or None,
            prev=(self._prev_end if self._cur_end else None),
        )

    def reset_filters(self) -> None:
        if self._view == "stock":
            self._reset_stock_filters()
        elif self._view == "cross":
            self._reset_agg_filters()
        else:
            self._reset_multi_filters()

    def _reset_stock_filters(self) -> None:
        self._suspend = True
        try:
            self.ed_kw.blockSignals(True)
            self.ed_kw.clear()
            self.ed_kw.blockSignals(False)
            self.cb_type_stock.blockSignals(True)
            self.cb_type_stock.setCurrentIndex(0)
            self.cb_type_stock.blockSignals(False)
            self.cb_state.blockSignals(True)
            self.cb_state.setCurrentIndex(0)
            self.cb_state.blockSignals(False)
        finally:
            self._suspend = False
        self._jump_note = ""
        self._criteria = self._stock_inputs()
        self._recompute()
        if self._rows_all:
            self._hint(f"条件已重置 · 共 {len(self._rows_all)} 名")
        self._say("十大股东条件已重置")

    def _reset_agg_filters(self) -> None:
        need_reload = not self.chk_min2.isChecked() or self.chk_exited.isChecked()
        self._suspend = True
        try:
            self.ed_kw_agg.blockSignals(True)
            self.ed_kw_agg.clear()
            self.ed_kw_agg.blockSignals(False)
            self.cb_type_agg.blockSignals(True)
            self.cb_type_agg.setCurrentIndex(0)
            self.cb_type_agg.blockSignals(False)
            self.chk_min2.blockSignals(True)
            self.chk_min2.setChecked(True)
            self.chk_min2.blockSignals(False)
            self.chk_exited.blockSignals(True)
            self.chk_exited.setChecked(False)
            self.chk_exited.blockSignals(False)
        finally:
            self._suspend = False
        self._jump_note = ""
        if need_reload:
            self._reload_from_local(
                cur=self._cur_end or None,
                prev=(self._prev_end if self._cur_end else None),
            )
        else:
            self._criteria = self._agg_inputs()
            self._recompute()
        if self._rows_all:
            self._hint(f"条件已重置 · 共 {len(self._rows_all)} 位股东")
        self._say("跨股大股东条件已重置")

    def _reset_multi_filters(self) -> None:
        """清关键词 / 类型 / 只数 / 任一票状态 + 取消「含上期仅在榜」（**不清清单**）。"""
        need_reload = self.chk_multi_exit.isChecked()
        self._suspend = True
        try:
            self.ed_kw_multi.blockSignals(True)
            self.ed_kw_multi.clear()
            self.ed_kw_multi.blockSignals(False)
            self.cb_type_multi.blockSignals(True)
            self.cb_type_multi.setCurrentIndex(0)
            self.cb_type_multi.blockSignals(False)
            self.cb_count_multi.blockSignals(True)
            self.cb_count_multi.setCurrentIndex(0)
            self.cb_count_multi.blockSignals(False)
            self.cb_state_multi.blockSignals(True)
            self.cb_state_multi.setCurrentIndex(0)
            self.cb_state_multi.blockSignals(False)
            self.chk_multi_exit.blockSignals(True)
            self.chk_multi_exit.setChecked(False)
            self.chk_multi_exit.blockSignals(False)
        finally:
            self._suspend = False
        self._jump_note = ""
        if need_reload:
            self._reload_from_local(
                cur=self._cur_end or None,
                prev=(self._prev_end if self._cur_end else None),
            )
        else:
            self._criteria = self._multi_inputs()
            self._recompute()
        if self._rows_all:
            self._hint(f"条件已重置 · 共 {len(self._rows_all)} 名")
        self._say("多股对比条件已重置")

    def _sync_type_options(self) -> None:
        if self._view == "stock":
            combo = self.cb_type_stock
        elif self._view == "cross":
            combo = self.cb_type_agg
        else:
            combo = self.cb_type_multi
        types = sorted({r.holder_type for r in self._rows_all if getattr(r, "holder_type", "")})
        want = combo.currentData() or ""
        if combo.count() == len(types) + 1:
            have = [combo.itemData(i) for i in range(combo.count())]
            if have == [""] + types:
                return
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("全部", "")
        for t in types:
            combo.addItem(t, t)
        idx = combo.findData(want)
        combo.setCurrentIndex(idx if idx >= 0 else 0)
        combo.blockSignals(False)
        if combo is self.cb_type_stock and combo.currentData() != (want if want in types else ""):
            self._criteria = self._stock_inputs()
        if combo is self.cb_type_agg and combo.currentData() != (want if want in types else ""):
            self._criteria = self._agg_inputs()
        if combo is self.cb_type_multi and combo.currentData() != (want if want in types else ""):
            self._criteria = self._multi_inputs()

    def _recompute(self) -> None:
        crit = self._criteria
        if crit is None:
            if self._view == "stock":
                crit = self._stock_inputs()
            elif self._view == "cross":
                crit = self._agg_inputs()
            else:
                crit = self._multi_inputs()
        # 无条件时置 None：表格上方统计显示「共 N 名」而不是「命中 N / N 名」
        self._criteria = None if crit.is_noop() else crit
        self._rows_filtered = [r for r in self._rows_all if crit.match(r)]
        self._sync_type_options()
        self._refresh_view(reset_page=True)
        self._update_hint()
        self._update_warn()
        self._update_merge_btn()

    # ---------------- 提示 / 警示 ----------------
    def _update_hint(self) -> None:
        if self._view == "stock":
            self._update_stock_hint()
        elif self._view == "cross":
            self._update_cross_hint()
        else:
            self._update_multi_hint()

    def _update_stock_hint(self) -> None:
        rows_all = self._rows_all
        rows = self._rows_filtered
        if not rows_all:
            if not self._ts_code:
                self._hint(NO_STOCK_TEXT)
            elif not self._stock_periods:
                code = self._ts_code.split(".")[0]
                self._hint(
                    f"{code} 本地暂无{DATASET_LABELS.get(self._dataset, self._dataset)}数据"
                    f" · 点【拉取数据】获取（1 请求）"
                )
            elif self._cur_end and self._cur_board is None:
                self._hint(f"{self._cur_end} 无数据 · 换一期或点【拉取数据】")
            else:
                self._hint(NO_MATCH_STOCK_TEXT)
            return
        if not rows:
            self._hint(f"{NO_MATCH_STOCK_TEXT} · {len(rows_all)} 名中命中 0")
            return
        ds_label = DATASET_LABELS.get(self._dataset, self._dataset)
        cur_b, prev_b = self._cur_board, self._prev_board
        cur_part = (
            f"{self._cur_end}（公告 {cur_b.ann_date}）"
            if cur_b is not None and cur_b.ann_date else self._cur_end
        )
        if self._prev_end and prev_b is not None:
            pair = f"{cur_part} vs {self._prev_end}（公告 {prev_b.ann_date}）"
        elif self._prev_end:
            pair = f"{cur_part} vs {self._prev_end}（无数据）"
        else:
            pair = cur_part
        new_n = sum(1 for r in rows if r.change_state == STATE_NEW)
        add_n = sum(1 for r in rows if r.change_state == STATE_ADD)
        cut_n = sum(1 for r in rows if r.change_state == STATE_CUT)
        flat_n = sum(1 for r in rows if r.change_state == STATE_FLAT)
        exit_n = sum(1 for r in rows if r.change_state == STATE_EXIT)
        none_n = sum(1 for r in rows if r.change_state == STATE_NONE)
        head = (
            f"{len(rows)} 名" if len(rows) == len(rows_all)
            else f"命中 {len(rows)} / {len(rows_all)} 名"
        )
        counts = f"新进 {new_n} / 增持 {add_n} / 减持 {cut_n} / 不变 {flat_n} / 退出 {exit_n}"
        if none_n:
            counts += f" / 未对比 {none_n}"
        self._hint(f"{head} · {ds_label} · {pair} · {counts}")

    def _update_cross_hint(self) -> None:
        rows_all = self._rows_all
        rows = self._rows_filtered
        agg = self._agg
        if not rows_all:
            if not self._cur_end:
                self._hint(NO_LOCAL_AGG_TEXT)
            elif self._prev_end and agg is not None and agg.rows_prev <= 0:
                self._hint(f"对比期 {self._prev_end} 本地无数据 · 仅本期 · 取消对比期或先拉取")
            else:
                self._hint(NO_MATCH_AGG_TEXT)
            return
        if not rows:
            self._hint(f"{NO_MATCH_AGG_TEXT} · {len(rows_all)} 位股东中命中 0")
            return
        crit = self._criteria if isinstance(self._criteria, AggCriteria) else self._agg_inputs()
        cond = crit.label()
        n = len(rows)
        head = f"共 {n} 位股东" if n == len(rows_all) else f"命中 {n} / {len(rows_all)} 位股东"
        if not self._prev_end:
            text = f"{head}（{cond}）· {self._cur_end} · 未选对比期（不含变动）"
        else:
            new_n = sum(int(r.new_count) for r in rows)
            add_n = sum(int(r.add_count) for r in rows)
            cut_n = sum(int(r.cut_count) for r in rows)
            exit_n = sum(int(r.exit_count) for r in rows)
            comp = agg.comparable_stocks if agg is not None else 0
            only_cur = agg.only_cur_stocks if agg is not None else 0
            text = (
                f"{head}（{cond}）· {self._cur_end} vs {self._prev_end} · "
                f"新进 {new_n} / 增持 {add_n} / 减持 {cut_n} / 退出 {exit_n} · "
                f"可比 {comp} 只（缺上期 {only_cur} 只未参与对比）"
            )
        if self._jump_note:
            text = f"{self._jump_note} · {text}"
        self._hint(text)

    def _update_multi_hint(self) -> None:
        """多股视角提示行（≤126 字符，超长由 ``_hint`` 截断）。"""
        rows_all = self._rows_all
        rows = self._rows_filtered
        codes = self._multi_codes
        if not codes:
            self._hint(
                "请添加股票：手输代码（如 600519）或从【单股】视角点【加入多股】 · 最多 8 只"
            )
            return
        if not self._cur_end:
            self._hint("所选股票本地暂无榜单 · 去【单股】拉取（1 请求/股）或【跨股】回填本期")
            return
        if not rows_all:
            self._hint(f"{self._cur_end} 本地无所选股票的榜单 · 去单股拉取或跨股回填")
            return
        if not rows:
            self._hint(f"{NO_MATCH_STOCK_TEXT} · {len(rows_all)} 名中命中 0")
            return
        crit = self._criteria if isinstance(self._criteria, MultiCriteria) else self._multi_inputs()
        pair = f"{self._cur_end} vs {self._prev_end}" if self._prev_end else self._cur_end
        text = f"{len(codes)} 只票 · {pair} · 并集 {len(rows_all)} 名"
        if not crit.is_noop():
            text += f" · 命中 {len(rows)} 名"
        if len(codes) == 1:
            text = f"只有 1 只 · 再加 1 只可并排对比 · 单股详情请切【单股】 · {text}"
        self._hint(text)

    def _sample_text(self) -> str:
        cov = self._period_map.get(self._cur_end)
        if cov is not None and cov.is_full_market(self._universe):
            return f"全市场 · 沪深 {self._universe} 只"
        n = cov.shsz_stocks if cov is not None else (self._agg.stocks_cur if self._agg else 0)
        if self._universe:
            return f"样本 {n} 只（沪深全市场 {self._universe} 只，未回填）"
        return f"样本 {n} 只"

    def _stock_warn_text(self) -> tuple[str, str]:
        bits: list[str] = []
        tips: list[str] = []
        for label, b in (("本期", self._cur_board), ("对比期", self._prev_board)):
            if b is not None and b.versions > 1:
                bits.append(f"{label}共 {b.versions} 份公告 · 取最新 {b.ann_date}")
                first = b.ann_first or "—"
                tips.append(
                    f"{label} {b.end_date}：共 {b.versions} 份公告（最早 {first}，最新 {b.ann_date}），"
                    f"取最新整榜；旧公告仍留在 raw 未参与当前口径"
                )
        return "；".join(bits), "\n".join(tips)

    def _cross_warn_text(self) -> tuple[str, str]:
        universe = self._universe
        tips: list[str] = []
        if not self._cur_end:
            text = (
                f"样本视图 · 暂无本地缓存（沪深全市场 {universe} 只，未回填）"
                if universe else "样本视图 · 暂无本地缓存（未回填）"
            )
            return text, text
        cur_cov = self._period_map.get(self._cur_end)
        prev_cov = self._period_map.get(self._prev_end) if self._prev_end else None
        for label, cov in (("本期", cur_cov), ("对比期", prev_cov)):
            if cov is None:
                continue
            tips.append(
                f"{label} {cov.end_date}：样本 {cov.shsz_stocks} 只 · 原始 {cov.raw_rows} 行"
                f" · 回填 {cov.pages} 页 · 最晚公告 {cov.max_ann_date or '—'}"
                f" · 最近回填 {cov.fetched_at or '—'} · {'全市场' if cov.complete else '未回填'}"
            )
        cur_full = cur_cov.is_full_market(universe) if cur_cov is not None else False
        prev_full = prev_cov.is_full_market(universe) if prev_cov is not None else False
        cur_n = cur_cov.shsz_stocks if cur_cov is not None else 0
        prev_n = prev_cov.shsz_stocks if prev_cov is not None else 0
        if cur_full and (not self._prev_end or prev_full):
            return "", "\n".join(tips)
        if not self._prev_end:
            text = f"样本视图 · 基于本地 {cur_n} 只（沪深全市场 {universe} 只，未回填）"
        elif not cur_full and not prev_full:
            text = (
                f"样本视图 · 本期 {cur_n} 只 / 对比期 {prev_n} 只"
                f"（沪深全市场 {universe} 只，未回填）"
            )
        elif cur_full and not prev_full:
            text = f"对比期 {self._prev_end} 为样本视图 · 基于本地 {prev_n} 只（未回填）"
        else:
            text = f"本期 {self._cur_end} 为样本视图 · 基于本地 {cur_n} 只（未回填）"
        return text, "\n".join(tips)

    def _multi_warn_text(self) -> tuple[str, str]:
        """多股警示：样本视图（复用跨股句式）+ 本期 / 对比期缺票 + 多公告票。"""
        if not self._multi_codes or not self._multi_ends:
            return "", ""
        base_text, base_tip = self._cross_warn_text()
        bits: list[str] = [base_text] if base_text else []
        tips: list[str] = [base_tip] if base_tip else []
        if self._multi_missing_cur:
            names = "、".join(self._multi_missing_cur)
            bits.append(f"{len(self._multi_missing_cur)} 只票本期本地无榜（{names}）")
            tips.append(f"本地无本期 {self._cur_end} 榜的票：{names}（去单股拉取或跨股回填）")
        if self._prev_end and self._multi_missing_prev:
            names = "、".join(self._multi_missing_prev)
            bits.append(f"对比期缺 {names}")
            tips.append(f"本地无对比期 {self._prev_end} 榜的票：{names}")
        if self._multi_multi_ann:
            names = "、".join(self._multi_multi_ann)
            bits.append(f"{len(self._multi_multi_ann)} 只票多公告 · 取最新")
            tips.append(f"多公告（取最新版本）的票：{names}")
        return "；".join(bits), "\n".join(tips)

    def _update_warn(self) -> None:
        if self._view == "stock":
            text, tip = self._stock_warn_text()
        elif self._view == "cross":
            text, tip = self._cross_warn_text()
        else:
            text, tip = self._multi_warn_text()
        self._warn_tooltip = tip
        self.lb_warn.setText(text)
        self.lb_warn.setToolTip(tip or text)
        self.lb_warn.setVisible(bool(text))

    # ---------------- 排序 / 导出 ----------------
    def _default_desc(self, key: str) -> bool:
        if self._view == "stock":
            return key in {
                "cur_amount", "prev_amount", "hold_ratio", "hold_float_ratio",
                "change_amount", "rank",
            }
        if self._view == "cross":
            return key in {
                "stock_count", "total_amount", "total_change",
                "new_count", "add_count", "cut_count", "exit_count",
            }
        return key in {"stock_count", "total_amount"} or key.startswith("s_")

    def _active_columns(self) -> tuple[tuple[str, str, int], ...]:
        if self._view == "stock":
            return STOCK_COLUMNS
        if self._view == "cross":
            return HOLDER_COLUMNS
        return multi_columns(self._multi_codes)

    def export_csv(self, path: str | None = None) -> str:
        """导出当前视角 + 当前筛选 + 当前排序后的全量（UTF-8 BOM，首行即表头）。"""
        if not self._rows_view:
            self._hint("当前没有可导出的数据 · 先拉取数据或读取本地")
            return ""
        cols = self._active_columns()
        today = time.strftime("%Y%m%d")
        if self._view == "stock":
            code = self._ts_code.split(".")[0] if self._ts_code else "股票"
            label = DATASET_LABELS.get(self._dataset, self._dataset)
            span = f"{self._cur_end}_vs_{self._prev_end}" if self._prev_end else self._cur_end
            default = f"十大股东_{code}_{label}_{span}_{today}.csv"
        elif self._view == "cross":
            cov = self._period_map.get(self._cur_end)
            is_full = cov is not None and cov.is_full_market(self._universe)
            if is_full:
                sample = "全市场"
            else:
                sample = f"样本{cov.shsz_stocks if cov is not None else 0}只"
            span = f"{self._cur_end}_vs_{self._prev_end}" if self._prev_end else self._cur_end
            default = f"跨股大股东_{sample}_{span}_{today}.csv"
        else:
            first = self._multi_codes[0] if self._multi_codes else "多股"
            span = f"{self._cur_end}_vs_{self._prev_end}" if self._prev_end else self._cur_end
            default = f"多股对比_{first}等{len(self._multi_codes)}只_{span}_{today}.csv"
        if not path:
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出十大股东", default, "CSV 文件 (*.csv)"
            )
            if not path:
                return ""
        if self._view == "stock":
            headers = ["ts_code"] + [label for _k, label, _w in cols]
            rows = [
                [self._ts_code] + [export_cell(r, k) for k, _l, _w in cols]
                for r in self._rows_view
            ]
        else:
            headers = [label for _k, label, _w in cols]
            rows = [
                [export_cell(r, k) for k, _l, _w in cols]
                for r in self._rows_view
            ]
        try:
            self._write_csv(path, headers, rows)
        except OSError as exc:
            log.exception("导出十大股东 CSV 失败 · %s", path)
            self._hint(f"导出失败 · {clip(str(exc), 40)}")
            return ""
        self._hint(f"已导出 {len(self._rows_view)} 行 → {path}")
        log.info("已导出十大股东 CSV · %s 行 · %s", len(self._rows_view), path)
        return path

    # ---------------- 同名合并 ----------------
    def _selected_row(self) -> Any:
        idx = self.table.currentIndex()
        if idx is None or not idx.isValid():
            return None
        return self.model.row_at(idx.row())

    def _update_merge_btn(self) -> None:
        if not hasattr(self, "btn_merge"):
            return
        row = self._selected_row() if self._view == "stock" else None
        if row is None or not hasattr(row, "holder_name"):
            self.btn_merge.setText("合并同名")
            self.btn_merge.setEnabled(False)
            return
        if row.holder_name in self._merged_names:
            self.btn_merge.setText("取消合并")
            self.btn_merge.setEnabled(True)
        elif "同名重复" in (row.note or ""):
            self.btn_merge.setText("合并同名")
            self.btn_merge.setEnabled(True)
        else:
            self.btn_merge.setText("合并同名")
            self.btn_merge.setEnabled(False)

    def _confirm_merge(self, name: str, rows: list[StockCompareRow]) -> bool:
        detail = " + ".join(f"第{r.rank}名 {fmt_int(r.cur_amount)}" for r in rows)
        total = sum(r.cur_amount for r in rows if r.cur_amount is not None)
        box = QMessageBox(self)
        box.setWindowTitle("合并同名股东")
        box.setIcon(QMessageBox.Question)
        box.setText(
            f"在当前公告内把「{name}」的 {len(rows)} 行合并为 1 行展示？\n"
            f"{detail} = {fmt_int(total)} 股"
        )
        box.setInformativeText(
            "仅改变读取层展示（行数 / 名次 / 备注），不删除原始数据；\n"
            "变动状态与跨股聚合数字不变；可在同一行再次点击【取消合并】恢复。"
        )
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        return box.exec() == QMessageBox.Yes

    def _on_merge_clicked(self) -> None:
        if self._view != "stock":
            return
        row = self._selected_row()
        if row is None:
            return
        ds, ts, cur, prev = self._dataset, self._ts_code, self._cur_end, self._prev_end
        if not (ts and cur):
            return
        name = row.holder_name
        if name in self._merged_names:
            ok = self._store.clear_merge(ds, ts, cur, name)
            self._reload_from_local(cur=cur, prev=prev if cur else None)
            if ok:
                self._hint(f"已取消合并 · {name} 恢复逐行展示")
                self._say(f"已取消合并 · {name}")
            else:
                self._hint("取消合并失败 · 规则不存在")
            return
        group = [
            r for r in self._rows_all
            if r.holder_name == name and r.rank is not None
        ]
        if len(group) < 2:
            self._hint("该股东在当前榜不足 2 行 · 无需合并")
            return
        if not self._confirm_merge(name, group):
            return
        ok = self._store.set_merge(ds, ts, cur, name)
        self._reload_from_local(cur=cur, prev=prev if cur else None)
        if ok:
            self._hint(f"已合并同名 · {name}（{len(group)} 行 → 1 行）")
            self._say(f"已合并同名 · {name}")
        else:
            self._hint("合并失败 · 当前公告中同名行不足 2 行")

    # ---------------- 多股清单 ----------------
    def _parse_code(self, text: str) -> tuple[str, str]:
        """输入文本 → ``(6 位码, 拒绝原因)``；成功时原因是空串。

        北交所（``8xxxxx`` / ``4xxxxx`` / ``920xxx`` / ``.BJ``）与其它非法输入分开报：
        前者是「不展示」（docs/35 §5.1），后者才是「代码无效」。
        """
        raw = (text or "").strip()
        if not raw:
            return "", ""
        token = raw.split()[0]
        try:
            return normalize_ts_code(token).split(".")[0], ""
        except (Top10Error, ValueError) as exc:
            if "北交所" in str(exc):
                return "", "北交所股票不展示 · 只支持沪深 A 股"
            return "", "代码无效 · 输入 6 位代码或「代码 名称」"

    def _code_from_text(self, text: str) -> str:
        """输入文本 → 6 位码（取第一个 token；非法 / 北交所返回空串）。"""
        return self._parse_code(text)[0]

    def _add_multi_code(self, code: str) -> bool:
        """把一只票加入多股清单（去重 / 上限 8 只 / 非法拒绝），成功后重建列并重读。"""
        c6, err = self._parse_code(code)
        if not c6:
            self._hint(err or "代码无效 · 输入 6 位代码或「代码 名称」")
            return False
        if c6 in self._multi_codes:
            self._hint(f"{c6} 已在清单")
            return False
        if len(self._multi_codes) >= MULTI_MAX:
            self._hint(f"最多 {MULTI_MAX} 只 · 先移除一只")
            return False
        self._multi_codes.append(c6)
        self._refresh_multi_list()
        if self._view != "multi":
            self._set_view("multi")
        else:
            self._apply_view_columns()
            self._reload_from_local()
        n = len(self._multi_codes)
        msg = f"已加入多股 · {c6} · 当前 {n} / {MULTI_MAX} 只"
        if n == 1:
            msg += " · 只有 1 只 · 再加 1 只可并排对比"
        self._hint(msg)
        return True

    def _remove_multi_code(self, code: str) -> None:
        c6 = (code or "").strip().split(".")[0]
        if c6 not in self._multi_codes:
            return
        self._multi_codes.remove(c6)
        self._refresh_multi_list()
        self._apply_view_columns()
        self._reload_from_local(
            cur=self._cur_end or None,
            prev=(self._prev_end if self._cur_end else None),
        )
        self._hint(f"已移除 {c6} · 当前 {len(self._multi_codes)} / {MULTI_MAX} 只")

    def _clear_multi_codes(self) -> None:
        self._multi_codes = []
        self._refresh_multi_list()
        self._apply_view_columns()
        self._reload_from_local()
        self._hint("多股清单已清空")

    def _on_multi_add(self) -> None:
        text = self.cb_multi_add.currentText().strip()
        if self._add_multi_code(text):
            self.cb_multi_add.blockSignals(True)
            self.cb_multi_add.setCurrentIndex(-1)
            self.cb_multi_add.setEditText("")
            self.cb_multi_add.blockSignals(False)

    def _on_multi_remove(self) -> None:
        code = self.cb_multi_remove.currentData() or ""
        if not code:
            self._hint("先选择要移除的股票")
            return
        self._remove_multi_code(str(code))

    def _on_add_current_to_multi(self) -> None:
        code = self._current_stock_code()
        if not code:
            self._hint(NO_STOCK_TEXT)
            return
        self._add_multi_code(code)

    def _refresh_multi_list(self) -> None:
        """刷新清单显示：计数 / 当前清单（单行 + tooltip）/ 移除下拉项。"""
        codes = list(self._multi_codes)
        self.lb_multi_count.setText(f"{len(codes)} / {MULTI_MAX} 只")
        names = self._stock_names()
        items = [f"{c} {names.get(c, '')}".strip() for c in codes]
        text = " · ".join(items) if items else "未添加"
        self.lb_multi_list.setText(text)
        self.lb_multi_list.setToolTip(
            f"当前多股清单（{len(codes)} / {MULTI_MAX} 只）：{text}"
            if items else "多股清单为空 · 手输代码或从单股视角点【加入多股】"
        )
        self.cb_multi_remove.blockSignals(True)
        self.cb_multi_remove.clear()
        self.cb_multi_remove.addItem("移除…", "")
        for c in codes:
            self.cb_multi_remove.addItem(f"{c} {names.get(c, '')}".strip(), c)
        self.cb_multi_remove.setCurrentIndex(0)
        self.cb_multi_remove.blockSignals(False)

    # ---------------- 激活 / 跳转 / 明细 ----------------
    def _on_table_activated(self, index: QModelIndex) -> None:
        self._activate_row(index)

    def _on_table_double_clicked(self, index: QModelIndex) -> None:
        self._activate_row(index)

    def _activate_row(self, index: QModelIndex) -> None:
        if index is None or not index.isValid():
            return
        now = time.monotonic()
        if now - self._last_activate < 0.25:
            return
        self._last_activate = now
        row = self.model.row_at(index.row())
        if row is None:
            return
        if self._view == "stock":
            if isinstance(row, StockCompareRow):
                self._jump_to_holder(row.holder_name)
        elif self._view == "cross":
            if isinstance(row, HolderAggRow):
                self._open_detail(row)
        else:
            if isinstance(row, MultiStockRow):
                col = index.column()
                key = self.COL_KEYS[col] if 0 <= col < len(self.COL_KEYS) else ""
                code = key[2:] if key.startswith("s_") else None
                self._open_detail_for(row.holder_name, code)

    def _jump_to_holder(self, name: str) -> None:
        """单股双击股东 → 切跨股视角，关键词预填、放开 ≥2、期次/口径保留。"""
        if not name:
            return
        source = self._ts_code.split(".")[0] if self._ts_code else ""
        self._suspend = True
        try:
            self.ed_kw_agg.blockSignals(True)
            self.ed_kw_agg.setText(name)
            self.ed_kw_agg.blockSignals(False)
            self.chk_min2.blockSignals(True)
            self.chk_min2.setChecked(False)
            self.chk_min2.blockSignals(False)
        finally:
            self._suspend = False
        keep_cur = self._cur_end or None
        keep_prev = self._prev_end if self._cur_end else None
        self._view = "cross"
        self._apply_view_layout()
        self._apply_view_columns()
        self._criteria = self._agg_inputs()
        self._jump_note = ""
        self._reload_from_local(cur=keep_cur, prev=keep_prev)
        n = self._agg.stocks_cur if self._agg is not None else 0
        self._jump_note = f"来自单股 {source} 的跳转 · 当前样本 {n} 只"
        self._update_cross_hint()

    def build_detail_dialog(self, holder_name: str, ts_code: str | None = None) -> Any:
        """构造明细弹窗（不 exec；自检直接调用它检查内容）。

        ``ts_code`` 非空时在**页面层**按票过滤（``holder_detail`` 返回该股东两期在榜的
        全部股票，不按票筛选）：多股视角双击某只票的单元格只看这一只，0 数据层改动。
        """
        from ui.top10_detail_dialog import HolderDetailDialog
        rows = self._store.holder_detail(
            self._dataset, holder_name, self._cur_end, self._prev_end or None
        )
        if ts_code:
            c6 = str(ts_code).strip().split(".")[0]
            full = str(ts_code)
            try:
                full = normalize_ts_code(str(ts_code))
            except (Top10Error, ValueError):
                pass
            rows = [r for r in rows if r.code == c6 or r.ts_code == full]
        return HolderDetailDialog(
            holder_name,
            rows,
            cur_end=self._cur_end,
            prev_end=self._prev_end,
            sample_text=self._sample_text(),
            parent=self,
        )

    def _open_detail(self, row: HolderAggRow) -> None:
        if not self._cur_end:
            return
        dlg = self.build_detail_dialog(row.holder_name)
        dlg.exec()

    def _open_detail_for(self, holder_name: str, code: str | None = None) -> None:
        """多股视角双击：``code`` 非空 → 该票明细；为空 → 跨股全量明细。"""
        if not holder_name or not self._cur_end:
            return
        dlg = self.build_detail_dialog(holder_name, ts_code=code)
        dlg.exec()

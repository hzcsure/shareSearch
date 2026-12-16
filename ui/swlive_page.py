"""申万行业实时行情页：一级 31 → 二级 131 → 三级 336 逐层下钻 → 行业内个股 → 单股详情。

**这个页面是项目里唯一一条不经过本地库的取数链路**（docs/17）。因此有三件事
必须和另外三页做得不一样，写错不会报错、只会给出错数据：

1. **涨跌幅用源端昨收现算**，不读 `fact_daily`。本地库最新只到 2026-12-04，
   而实时快照是 12-07 的 —— 拿库里的昨收去除，得到的是一堆"看起来正常"的错数。
   本页只认 `StockQuote.pct`，那个属性内部只碰同一返回体里的 idx2。
2. **停牌不能算涨跌幅**。停牌股现价 0，套公式是 −100%；而 `sh688496`
   （现价 0.580、昨收 0.580、量 0）套公式是 0% —— 两个都是错的。
   `StockQuote.pct` 对非 VALID 一律返 None，界面显示「—」。
3. **行业涨跌幅取中位数**（Q2 已拍板）。加权会被单只大成交额股绑架，
   等权会被小盘噪声放大；中位数抗极端值，二级行业只有 2 只成分时也稳。
   三级有 87 个行业成分 ≤5 只（中位数几乎等于个股涨跌幅），这类行在涨跌幅后
   加 `*` 并给 tooltip —— 不加标记时「人力资源服务 +7.74% 领涨」会被当真。

**这里的「行情」是成分股聚合，不是申万指数点位**（docs/20 §1.3）。实测腾讯
行情接口对 `sh801780` 返回 `v_pv_none_match`，Tushare 的 `sw_daily` 是日频，
所以三层都只能由成分股现算。三层聚合一次遍历完成（涨跌停只判一次，283ms）。

四层共用一套 QStackedWidget 与基类的排序/分页：

* 视图 A/B/C：一级 / 二级 / 三级行业聚合表（`IndustryModel`，各一套列定义）；
* 视图 D：某行业节点下的全部个股（`StockModel`）；
* 视图 E：单股详情对话框（`StockDialog`）。

**不做定时器、不做自动轮询**：刷新只有一个入口 —— 工具条上的【刷新全市场】。
一次 12 批、约 4 秒，用户想看新数据就点一下；自动轮询会把这个免费接口打成爬虫。

刷新跑在 `QThread` 里（复用 `TablePage._run_worker`），主线程不阻塞；
刷新期间旧数据保留但整体降透明度 0.6，用户能看出"这是上一版数据"。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core.applog import get_logger
from core.quote import (
    BATCH_SIZE,
    INVALID,
    LEVEL_LABELS,
    SUSPENDED,
    IndustryStat,
    MarketSummary,
    QuoteClient,
    Snapshot,
    StockQuote,
    attach_sw,
    board_name,
    build_all_level_stats,
    build_summary,
    fmt_pct,
    fmt_total_amount,
    fmt_yi,
)
from core.swmap import get_map
from ui.table_page import PageSplitter, TablePage, clip, friendly_error

log = get_logger("swlive")

#: 视图标识。三层行业各是一个视图，个股是第四个。
VIEW_L1 = "l1"
VIEW_L2 = "l2"
VIEW_L3 = "l3"
VIEW_STOCK = "stock"
INDUSTRY_VIEWS: tuple[str, ...] = (VIEW_L1, VIEW_L2, VIEW_L3)

#: 涨红跌绿（docs/17 P0-8 指定的色值；与另三页的深红/深绿不同，这里以规格为准）
UP_HEX = "#d93025"
DOWN_HEX = "#1e8e3e"
FLAT_HEX = "#5f6368"
MUTED_HEX = "#9aa0a6"

UP = QColor(UP_HEX)
DOWN = QColor(DOWN_HEX)
FLAT = QColor(FLAT_HEX)
MUTED = QColor(MUTED_HEX)

HINT_LIMIT = 118
SEARCH_DEBOUNCE_MS = 300
TICK_MS = 200          # 「已用 3.1s」的刷新间隔

EMPTY_L1 = "暂无行情 · 点【刷新全市场】加载 31 个一级行业"
EMPTY_L2 = "暂无行情 · 点【刷新全市场】加载 131 个二级行业"
EMPTY_L3 = "暂无行情 · 点【刷新全市场】加载 336 个三级行业"
EMPTY_STOCK = "该行业暂无行情 · 点【刷新全市场】重新拉取"

NO_DATA_HINT = (
    "点【刷新全市场】拉取全市场实时快照：12 批串行、约 4 秒、"
    "只进内存不写数据库；刷新后双击行业行逐层下钻（一级→二级→三级→个股）"
)

#: 一级视图列（12 列，1048px）。全列 `Interactive` + 末列 `Stretch`，
#: **不对单列设 Stretch**（docs/09 已定：Stretch 列不接受拖拽，整表看起来"调不动"）。
INDUSTRY_COLUMNS_L1: tuple[tuple[str, str, int], ...] = (
    ("name", "一级行业", 104),
    ("pct_med", "涨跌幅(中位)", 104),
    ("up", "上涨", 62),
    ("down", "下跌", 62),
    ("flat", "平盘", 62),
    ("suspended", "停牌", 62),
    ("limit_up", "涨停", 62),
    ("limit_down", "跌停", 62),
    ("amount", "成交额(亿)", 98),
    ("leader", "领涨股", 138),
    ("laggard", "领跌股", 138),
    ("coverage", "有效/映射", 94),
)


def _sub_columns(level_label: str) -> tuple[tuple[str, str, int], ...]:
    """二级/三级视图列（12 列，944px）。

    **「上级行业」必须有**：三级里有大量「其他××」，不显示它挂在哪个二级下
    根本无法定位。列宽预算加不下 13 列（1056px，距可用 1068px 只剩 12px），
    所以砍「领跌股」换「上级行业」—— 领跌信息在上一级视图仍然看得到。
    """
    return (
        ("name", f"{level_label}行业", 112),
        ("parent", "上级行业", 100),
        ("pct_med", "涨跌幅(中位)", 104),
        ("up", "上涨", 56),
        ("down", "下跌", 56),
        ("flat", "平盘", 56),
        ("suspended", "停牌", 56),
        ("limit_up", "涨停", 56),
        ("limit_down", "跌停", 56),
        ("amount", "成交额(亿)", 92),
        ("leader", "领涨股", 112),
        ("coverage", "有效/映射", 88),
    )


INDUSTRY_COLUMNS_L2 = _sub_columns("二级")
INDUSTRY_COLUMNS_L3 = _sub_columns("三级")

#: 三层共用一套排序键 → 行属性。`leader` 按个股涨跌幅排（按名字排没有意义）；
#: `coverage` 按有效只数排（「243/244」按字符串排会得到 9/10 > 100/101）。
INDUSTRY_SORT: dict[str, str] = {
    "name": "name",
    "parent": "parent_name",
    "pct_med": "pct_med",
    "up": "up",
    "down": "down",
    "flat": "flat",
    "suspended": "suspended",
    "limit_up": "limit_up",
    "limit_down": "limit_down",
    "amount": "amount",
    "leader": "leader_pct",
    "laggard": "laggard_pct",
    "coverage": "valid",
}

STOCK_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("code", "代码", 78),
    ("name", "名称", 100),
    ("price", "现价", 78),
    ("pct", "涨跌幅", 88),
    ("change", "涨跌额", 82),
    ("amount", "成交额(亿)", 98),
    ("status", "状态", 64),
    ("sw", "所属一·二·三级", 260),
)
STOCK_KEYS = [column[0] for column in STOCK_COLUMNS]

STOCK_SORT: dict[str, str] = {
    "code": "code",
    "name": "name",
    "price": "price",
    "pct": "pct",
    "change": "change",
    "amount": "amount_yi",
    "status": "status_rank",
    "sw": "l1_name",
}

#: 视图 D 的状态下拉：(文案, 值)。空值 = 全部。
STATUS_FILTERS: tuple[tuple[str, str], ...] = (
    ("全部", ""),
    ("正常", "valid"),
    ("停牌", "suspended"),
    ("涨停", "limit_up"),
    ("跌停", "limit_down"),
    ("无效", "invalid"),
)
STATUS_FILTER_LABELS = {value: text for text, value in STATUS_FILTERS if value}

#: 二三级视图的「最小成分数」过滤（docs/20 P1-1）。空值 = 全部。
MIN_VALID_FILTERS: tuple[tuple[str, int], ...] = (
    ("成分不限", 0),
    ("成分≥5", 5),
    ("成分≥10", 10),
)


# ---------------------------------------------------------------- 格式化
def format_industry_cell(key: str, row: IndustryStat) -> str:
    """行业表单元格。表格与导出一致，避免"表里 +2.35%、CSV 里 2.35"。

    `*` 是**小样本标记**（有效成分 ≤5）：三级有 87 个这种行业，中位数几乎等于
    个股涨跌幅。只加在涨跌幅后，不加在领涨股上 —— 领涨股本来就是个股数值。
    导出 CSV 也带 `*`，否则导出的表看着像「那个行业真的涨 7.74%」。
    """
    if key == "pct_med":
        text = fmt_pct(row.pct_med)
        return f"{text}*" if row.small_sample and row.pct_med is not None else text
    if key == "amount":
        return f"{row.amount_yi:,.2f}"      # 列头已写「(亿)」，格内不再带单位
    if key == "leader":
        return row.leader_text
    if key == "laggard":
        return row.laggard_text
    if key == "coverage":
        return row.coverage
    if key == "parent":
        return row.parent_name or "—"
    if key in {"up", "down", "flat", "suspended", "limit_up", "limit_down"}:
        return str(getattr(row, key))
    return row.name or "—"


def format_stock_cell(key: str, quote: StockQuote) -> str:
    """视图 B 单元格。停牌/无效的涨跌幅恒为「—」，这里不再二次判断。"""
    if key == "price":
        if quote.price is None or quote.price == 0:
            return "—"
        return f"{quote.price:.2f}"
    if key == "pct":
        return fmt_pct(quote.pct)
    if key == "change":
        return "—" if quote.change is None else f"{quote.change:+.2f}"
    if key == "amount":
        return f"{quote.amount_yi:,.2f}"
    if key == "status":
        return quote.status_label
    if key == "sw":
        return quote.sw_label or "—"
    return getattr(quote, key, "") or "—"


def _align_for_industry(key: str) -> int:
    if key in {"name", "parent", "leader", "laggard"}:
        return int(Qt.AlignLeft | Qt.AlignVCenter)
    if key in {"coverage"}:
        return int(Qt.AlignCenter)
    return int(Qt.AlignRight | Qt.AlignVCenter)


def _align_for_stock(key: str) -> int:
    if key in {"name", "sw"}:
        return int(Qt.AlignLeft | Qt.AlignVCenter)
    if key in {"code", "status"}:
        return int(Qt.AlignCenter)
    return int(Qt.AlignRight | Qt.AlignVCenter)


def _pct_color(pct: float | None) -> QColor:
    """涨红跌绿平灰。None（停牌/无效）走灰色，**绝不按 0 处理**。"""
    if pct is None:
        return MUTED
    if pct > 0:
        return UP
    if pct < 0:
        return DOWN
    return FLAT


# ---------------------------------------------------------------- 筛选
@dataclass
class QuoteCriteria:
    """本页的内存筛选条件：搜索词 + 状态 + 最小成分数。零请求。

    三层的匹配字段不同（行业只有名字，个股有代码/名称/三级行业），
    所以 `match_industry` / `match_stock` 分开写，而不是塞一个 `match` 加分支。

    `min_valid` 只作用于二三级行业行（一级不会小到需要它），它改变的是**行集合**
    而不是统计口径：过滤之后「上涨家数」仍是该行业全体的家数，不会被筛成命中数。
    """

    text: str = ""
    status: str = ""
    min_valid: int = 0

    def is_noop(self) -> bool:
        return not self.text and not self.status and not self.min_valid

    def label(self) -> str:
        parts: list[str] = []
        if self.text:
            parts.append(f"搜索「{self.text}」")
        if self.status:
            parts.append(f"状态 {STATUS_FILTER_LABELS.get(self.status, self.status)}")
        if self.min_valid:
            parts.append(f"成分≥{self.min_valid}")
        return " · ".join(parts)

    def match_industry(self, row: IndustryStat) -> bool:
        if self.min_valid and row.valid < self.min_valid:
            return False
        if not self.text:
            return True
        needle = self.text.lower()
        # **只匹配本层名称与分类码**，不含上级名：把上级拼进来时，
        # 三级视图搜「白酒」会把「啤酒」「其他酒类」一起带出来（它们的上级是白酒Ⅱ），
        # 那是"搜上级"而不是"搜这个行业"，会让人以为搜索命中了不相关的行。
        return needle in f"{row.name}{row.code}".lower()

    def match_stock(self, quote: StockQuote) -> bool:
        if self.text:
            needle = self.text.lower()
            haystack = (
                f"{quote.code}{quote.name}{quote.l1_name}{quote.l2_name}{quote.l3_name}"
            ).lower()
            if needle not in haystack:
                return False
        if not self.status:
            return True
        if self.status == "valid":
            # 「正常」= 有效且没触板：涨停/跌停单独有筛选项，混进来会让两边计数对不上
            return quote.is_valid and not quote.is_limit_up and not quote.is_limit_down
        if self.status == "suspended":
            return quote.status == SUSPENDED
        if self.status == "invalid":
            return quote.status == INVALID
        if self.status == "limit_up":
            return quote.is_limit_up
        if self.status == "limit_down":
            return quote.is_limit_down
        return True


# ---------------------------------------------------------------- 模型
class IndustryModel(QAbstractTableModel):
    """三层行业表共用的模型。只负责把 `IndustryStat` 渲染成列，不含统计逻辑。

    三层各持一个实例、各带一套列定义（`columns`），而不是一个实例切换列：
    换列必须 `beginResetModel`，而 reset 会丢掉列宽与选择，切档时视觉上会"跳"。
    三个实例各自固定列数，切档只是换 `stack` 的当前页。
    """

    def __init__(self, columns: tuple[tuple[str, str, int], ...] = INDUSTRY_COLUMNS_L1) -> None:
        super().__init__()
        self._rows: list[IndustryStat] = []
        self._offset = 0
        self._columns = columns
        self._keys = [column[0] for column in columns]

    def set_rows(self, rows: list[IndustryStat], offset: int = 0) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self._offset = offset
        self.endResetModel()

    def row_at(self, row: int) -> IndustryStat | None:
        """双击下钻用：索引 → 行对象。越界返 None（分页切换瞬间会短暂错位）。"""
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._columns)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole:
            if orientation == Qt.Horizontal:
                return self._columns[section][1]
            return str(self._offset + section + 1)
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        key = self._keys[index.column()]

        if role == Qt.DisplayRole:
            return format_industry_cell(key, row)
        if role == Qt.TextAlignmentRole:
            return _align_for_industry(key)
        if role == Qt.ForegroundRole:
            if key == "pct_med":
                return _pct_color(row.pct_med)
            if key == "leader":
                return _pct_color(row.leader_pct)
            if key == "laggard":
                return _pct_color(row.laggard_pct)
            if key == "up" and row.up:
                return UP
            if key == "down" and row.down:
                return DOWN
            if key == "limit_up" and row.limit_up:
                return UP
            if key == "limit_down" and row.limit_down:
                return DOWN
            if key in {"suspended", "coverage"}:
                return MUTED if not row.valid else None
            return None
        if role == Qt.ToolTipRole:
            if key == "pct_med":
                if row.small_sample:
                    return (f"仅 {row.valid} 只有效成分，中位数几乎等于个股涨跌幅\n"
                            f"（映射 {row.mapped} 只）；小样本行在涨跌幅后标 `*`\n"
                            "行业涨跌幅 = 该行业有效个股涨跌幅的中位数，停牌与无效不计入")
                return ("行业涨跌幅 = 该行业**有效个股涨跌幅的中位数**\n"
                        "停牌与无效个股都不计入；昨收取源端字段，不读本地库")
            if key == "coverage":
                return (f"有效 {row.valid} / 映射 {row.mapped}\n"
                        f"有效 = 正常 + 停牌只数；映射 = sw_l2_map.csv 该{row.level_label}行业的行数\n"
                        "两者不等说明有股票本次没拿到行情（无效不占成分数）")
            if key == "amount":
                return "行业成交额合计（仅正常 + 停牌，单位亿元）"
            if key == "suspended":
                return "停牌只数（源端状态码 02/03、现价 0、或现价==昨收且成交量 0）"
            if key in {"leader", "laggard"}:
                return "行业内有效个股涨跌幅的最大/最小者（停牌与无效不参与）"
            if key == "parent":
                return f"该{row.level_label}行业所属的上一级行业"
            if key == "name" and row.level == "l1":
                return "双击下钻：该一级行业下的全部二级行业"
            if key == "name" and row.level == "l2":
                return "双击下钻：该二级行业下的全部三级行业"
            if key == "name" and row.level == "l3":
                return "双击下钻：该三级行业下的全部个股"
            return None
        return None


class StockModel(QAbstractTableModel):
    """视图 B 的模型。停牌行整行灰字，涨跌幅恒「—」。"""

    def __init__(self) -> None:
        super().__init__()
        self._rows: list[StockQuote] = []
        self._offset = 0

    def set_rows(self, rows: list[StockQuote], offset: int = 0) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self._offset = offset
        self.endResetModel()

    def row_at(self, row: int) -> StockQuote | None:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(STOCK_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole:
            if orientation == Qt.Horizontal:
                return STOCK_COLUMNS[section][1]
            return str(self._offset + section + 1)
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        quote = self._rows[index.row()]
        key = STOCK_KEYS[index.column()]

        if role == Qt.DisplayRole:
            return format_stock_cell(key, quote)
        if role == Qt.TextAlignmentRole:
            return _align_for_stock(key)
        if role == Qt.ForegroundRole:
            if quote.status == INVALID:
                return MUTED
            if key in {"pct", "change"}:
                return _pct_color(quote.pct if key == "pct" else quote.change)
            if key == "status":
                label = quote.status_label
                if label == "涨停":
                    return UP
                if label == "跌停":
                    return DOWN
                return MUTED if label in {"停牌", "无效"} else FLAT
            if quote.status == SUSPENDED:
                return MUTED
            return None
        if role == Qt.ToolTipRole:
            if key == "pct" and quote.pct is None:
                if quote.status == SUSPENDED:
                    return "停牌：涨跌幅不可算，显示「—」（现价 0 会算出 −100%，那是错的）"
                return "无效：源端返回为空或字段不全，不参与任何统计"
            if key == "status":
                return (f"源端状态码 {quote.status_code or '—'} · 数据源 {quote.source}\n"
                        f"涨停价 {quote.up_limit if quote.up_limit is not None else '—'} / "
                        f"跌停价 {quote.down_limit if quote.down_limit is not None else '—'}"
                        f"（幅度 {quote.ratio * 100:.0f}%）")
            if key == "sw":
                return "申万一级 / 二级 / 三级（来自本地映射表，零请求）"
            if key == "amount":
                return "成交额（元 → 亿元）"
            return None
        return None


# ---------------------------------------------------------------- 线程
class QuoteWorker(QObject):
    """全市场快照抓取 + 三层申万聚合。跑在 QThread 里（复用 `TablePage._run_worker`）。

    为什么聚合也放线程里：抓取 4.1s 是主线程绝对不能碰的；三层聚合（5581 只 ×
    三个维度 + 中位数）实测 283ms，同样不该压在界面线程上 —— 放在这里，界面拿到的
    就是一份"能直接渲染"的结果，切档只换 model 不重算（<20ms）。
    """

    done = Signal(dict)
    failed = Signal(str)
    progress = Signal(int, int, float)      # 已完成批数 / 总批数 / 已用秒数

    def __init__(self, codes: list[str]) -> None:
        super().__init__()
        self._codes = list(codes)

    def run(self) -> None:
        try:
            snapshot = QuoteClient().fetch_all(self._codes, on_progress=self._on_batch)
            attach_sw(snapshot.quotes)
            stats = build_all_level_stats(snapshot.quotes)
            summary = build_summary(snapshot.quotes)
            self.done.emit({
                "snapshot": snapshot,
                "quotes": snapshot.quotes,
                "stats": stats,          # {"l1": [...], "l2": [...], "l3": [...]}
                "summary": summary,
            })
        except Exception as exc:  # noqa: BLE001 —— 线程里抛异常没人接，必须自己兜住
            log.exception("实时快照抓取失败")
            self.failed.emit(str(exc))

    def _on_batch(self, done: int, total: int, elapsed: float) -> None:
        self.progress.emit(done, total, elapsed)


# ---------------------------------------------------------------- 视图 C
class StockDialog(QDialog):
    """单股快照详情（视图 C）。字段有限（无 K 线、无资金流），所以是表单而不是图表。"""

    def __init__(self, quote: StockQuote, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._quote = quote
        self.setWindowTitle(f"{quote.code} {quote.name or '—'} · 实时快照")
        self.resize(520, 420)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        head = QLabel(f"{quote.name or '—'}（{quote.code}）")
        head.setObjectName("panelTitle")
        outer.addWidget(head)

        note = QLabel(f"状态 {quote.status_label} · 数据源 {quote.source} · "
                      f"时间 {quote.stamp or '—'}")
        note.setObjectName("hint")
        outer.addWidget(note)

        form = QFormLayout()
        form.setContentsMargins(0, 6, 0, 6)
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(7)
        for label, value, tip in self._rows(quote):
            name = QLabel(label)
            name.setObjectName("fieldLabel")
            text = QLabel(value)
            text.setWordWrap(True)   # 长值（涨跌停规则）换行而不是把对话框撑宽
            text.setTextInteractionFlags(Qt.TextSelectableByMouse)
            if tip:
                text.setToolTip(tip)
                name.setToolTip(tip)
            form.addRow(name, text)
        outer.addLayout(form)

        foot = QHBoxLayout()
        foot.addStretch(1)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.accept)
        foot.addWidget(btn_close)
        outer.addLayout(foot)

    @staticmethod
    def _rows(quote: StockQuote) -> list[tuple[str, str, str]]:
        """`(标签, 值, 悬停说明)`。顺序按"最常看的在上"排：
        价格 → 涨跌 → 量额 → 归属 → 元信息。"""

        def num(value: float | None, digits: int = 2) -> str:
            return "—" if value is None else f"{value:.{digits}f}"

        pct = quote.pct
        change = quote.change
        amp = quote.amp
        return [
            ("所属行业", quote.sw_label or "—", "申万一级 / 二级 / 三级，来自本地映射表（零请求）"),
            ("现价", num(quote.price), ""),
            ("昨收", num(quote.pre_close), "源端字段（idx2）；涨跌幅用它现算，不读本地库"),
            ("今开", num(quote.open), ""),
            ("最高", num(quote.high), ""),
            ("最低", num(quote.low), ""),
            ("涨跌幅", "—" if pct is None else f"{pct:+.2f}%",
             "停牌与无效个股不给涨跌幅（现价 0 会算出 −100%，那是错的）"),
            ("涨跌额", "—" if change is None else f"{change:+.2f}", ""),
            ("振幅", "—" if amp is None else f"{amp:.2f}%", "（最高 − 最低）/ 昨收 × 100"),
            ("成交额", fmt_yi(quote.amount), ""),
            ("成交量", "—" if quote.volume is None else f"{quote.volume / 100:,.0f} 手",
             "源端单位是股，这里换算成手（1 手 = 100 股）"),
            ("涨停价", num(quote.up_limit), "round(昨收 × (1 + 幅度), 2)，精确价比较"),
            ("跌停价", num(quote.down_limit), "round(昨收 × (1 − 幅度), 2)，精确价比较"),
            ("涨跌停幅度", f"{quote.ratio * 100:.0f}%（{board_name(quote.code)}）",
             "主板 10% · 创业板/科创板 20% · 北交所 30%，**按板块，不按 ST 特判**\n"
             "依据 2026-12-07 全市场实测：主板 ST 最大 |涨跌幅| 10.09%，139 只中\n"
             "价格落在 10% 限价 2 只、落在 5% 限价仅 1 只 —— 这批数据没有 5% 档"),
            ("状态", quote.status_label, "正常 / 停牌 / 涨停 / 跌停 / 无效"),
            ("源端状态码", quote.status_code or "—", "00 正常 · 02/03 停牌"),
            ("数据时间", quote.stamp or "—", "源端返回体的日期 + 时间，不是本机时钟"),
            ("数据源", quote.source, "sina = 新浪主源 · tencent = 备用源 · none = 该批失败"),
        ]


# ---------------------------------------------------------------- 页面
class SwLivePage(TablePage):
    """申万行业实时行情。复用 `TablePage` 的排序 / 分页 / 后台线程 / 折叠面板。

    与另三页的关键差别：本页有**两张表**（行业 / 个股）。做法是让 `self.model`
    与 `self.table` 指向当前视图那一套，基类的 `_render_page` / `_on_header_clicked`
    就完全不用改 —— 它们只认 `self.model` 和 `self.COL_KEYS`，而这两个在
    `_use_view()` 里随视图切换。
    """

    PAGE_SIZES = ["50", "100", "200", "500", "全部"]
    HINT_LIMIT = HINT_LIMIT
    DEFAULT_SORT = "pct_med"
    DEFAULT_SORT_ATTR = "pct_med"
    SORT_ATTR = INDUSTRY_SORT
    COL_KEYS = [column[0] for column in INDUSTRY_COLUMNS_L1]
    EMPTY_STAT = EMPTY_L1
    ROW_UNIT = "个"

    def __init__(self) -> None:
        super().__init__()
        self._init_page_state()
        self._view = VIEW_L1
        self._snapshot: Snapshot | None = None
        #: 三层统计一次算好，切档只是换 model（不重算）
        self._stats: dict[str, list[IndustryStat]] = {level: [] for level in INDUSTRY_VIEWS}
        self._quotes: list[StockQuote] = []
        self._summary: MarketSummary | None = None
        #: 下钻路径，由浅到深：[(level, code, name)]。空 = 顶层总览。
        #: 它同时是**过滤链**（个股按最后一层的码过滤）与**面包屑**（逐级可点），
        #: 取代了只存一个 `_industry` 的做法 —— 只存一层时三级下钻无法回退到二级。
        self._path: list[tuple[str, str, str]] = []
        self._t0 = 0.0
        self._batch_done = 0
        self._batch_total = 0
        self._fx: QGraphicsOpacityEffect | None = None

        self.split = PageSplitter(self)
        self.split.setObjectName("vsplit")
        self.split.setHandleWidth(10)
        self.split.setChildrenCollapsible(False)
        self.panel = self._build_top()
        self.output = self._build_output()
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

        # 300ms 防抖：搜索框每敲一个字都重算 5581 行会让输入发涩（docs/17 §3.7）
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._apply_search)

        # 「已用 3.1s」的节拍器：12 批之间约 0.35s，光靠批次回调数字会一顿一顿地跳
        self._tick = QTimer(self)
        self._tick.setInterval(TICK_MS)
        self._tick.timeout.connect(self._on_tick)

        # Esc 逐级返回。用 QShortcut 而不是 keyPressEvent：焦点在表格上时
        # 按键事件不会冒泡到页面，窗口级快捷键才收得到。**必须持有引用** ——
        # 只留局部变量时 Python 侧会在 __init__ 返回后回收包装对象，Esc 就静默失效。
        self._esc = QShortcut(QKeySequence(Qt.Key_Escape), self)
        self._esc.setContext(Qt.WindowShortcut)
        self._esc.activated.connect(self.go_back)

        # F5 = 刷新（docs/17 §3.5 P1）。仍然只是**手动触发**，不是定时器。
        self._f5 = QShortcut(QKeySequence(Qt.Key_F5), self)
        self._f5.setContext(Qt.WindowShortcut)
        self._f5.activated.connect(self.refresh)

        self._wire_signals()
        self._reset_overview()
        self._use_view(VIEW_L1)

    # ---------------- 界面构建 ----------------
    def _build_top(self) -> QWidget:
        """工具条 + 概览条 + 档位/面包屑，三行同属一个可折叠的面板。

        档位按钮与面包屑都放在第 3 行（导航行）：它们回答同一个问题"我在哪"，
        分到两行会让工具条在 1320 宽下挤成两折（实测标题+刷新+时间+badge+
        进度+搜索已占 940px，再加三个档位就超了）。
        """
        box = QFrame()
        box.setObjectName("panel")
        outer = QVBoxLayout(box)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        title = QLabel("申万行业实时行情")
        title.setObjectName("panelTitle")
        row1.addWidget(title)
        row1.addSpacing(10)

        self.btn_refresh = QPushButton("刷新全市场")
        self.btn_refresh.setObjectName("primary")
        self.btn_refresh.setToolTip(
            "拉取全市场实时快照：5581 只 A 股 / 12 批串行 / 约 4 秒 / 零 token\n"
            "只进内存，**不写数据库**；不做定时器、不做自动轮询（手动刷新是唯一入口）\n"
            "涨跌幅用源端昨收现算，停牌与无效个股不计入任何统计\n"
            "刷新时一次算好一级/二级/三级三层聚合，切档不重算"
        )
        row1.addWidget(self.btn_refresh)

        self.lb_time = QLabel("数据时间 —")
        self.lb_time.setObjectName("hint")
        self.lb_time.setToolTip("数据时间取自源端返回体的日期 + 时间字段，不是本机时钟")
        row1.addWidget(self.lb_time)

        self.lb_badge = QLabel("● 有效 0 / 无效 0")
        self.lb_badge.setObjectName("hint")
        row1.addWidget(self.lb_badge)

        self.lb_progress = QLabel("")
        self.lb_progress.setObjectName("hint")
        row1.addWidget(self.lb_progress)
        row1.addStretch(1)

        row1.addWidget(self._label("搜索"))
        self.ed_search = QLineEdit()
        self.ed_search.setFixedWidth(180)
        self.ed_search.setPlaceholderText("代码/名称/行业")
        self.ed_search.setToolTip(
            "过滤当前视图（300ms 防抖）：\n"
            "· 行业视图匹配本层行业名 / 分类码（不含上级名，想按上级看请用面包屑下钻）\n"
            "· 个股视图匹配代码 / 名称 / 一·二·三级行业"
        )
        row1.addWidget(self.ed_search)
        outer.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(16)
        self.lb_up = self._stat_label()
        self.lb_down = self._stat_label()
        self.lb_flat = self._stat_label()
        self.lb_susp = self._stat_label()
        self.lb_limit_up = self._stat_label()
        self.lb_limit_down = self._stat_label()
        self.lb_amount = self._stat_label()
        for label in (self.lb_up, self.lb_down, self.lb_flat, self.lb_susp,
                      self.lb_limit_up, self.lb_limit_down, self.lb_amount):
            row2.addWidget(label)
        row2.addStretch(1)
        outer.addLayout(row2)

        row3 = QHBoxLayout()
        row3.setSpacing(8)
        self.level_group = QButtonGroup(self)
        self.level_group.setExclusive(True)
        self.level_buttons: dict[str, QPushButton] = {}
        for level in INDUSTRY_VIEWS:
            btn = QPushButton(f"{LEVEL_LABELS[level]} —")
            btn.setObjectName("chip")
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip(
                f"看全部{LEVEL_LABELS[level]}行业（不限定上级）：\n"
                "一级 31 · 二级 131 · 三级 336，刷新时一次算好，切档不重新取数"
            )
            btn.clicked.connect(lambda _checked=False, lv=level: self._switch_level(lv))
            self.level_group.addButton(btn)
            self.level_buttons[level] = btn
            row3.addWidget(btn)
        row3.addSpacing(12)

        self.lb_crumb = QLabel("全部行业")
        self.lb_crumb.setObjectName("panelTitle")
        self.lb_crumb.setTextFormat(Qt.RichText)
        self.lb_crumb.setOpenExternalLinks(False)
        self.lb_crumb.linkActivated.connect(self._on_crumb_clicked)
        row3.addWidget(self.lb_crumb)

        self.btn_back = QPushButton("← 返回上级")
        self.btn_back.setToolTip("退一层：个股→三级→二级→一级（也可按 Esc）")
        row3.addWidget(self.btn_back)
        row3.addStretch(1)
        self.lb_sort = QLabel("排序: 涨跌幅↓")
        self.lb_sort.setObjectName("hint")
        row3.addWidget(self.lb_sort)
        outer.addLayout(row3)

        outer.addStretch(1)
        return box

    def _build_output(self) -> QWidget:
        """表格区：表头工具行 + 两个视图 + 提示行。"""
        box = QFrame()
        box.setObjectName("panel")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        self.lb_stat = QLabel("共 0 个")
        self.lb_stat.setObjectName("hint")
        self.btn_fold = QPushButton("收起面板")
        self.btn_fold.setObjectName("foldBtn")
        self.btn_fold.setCursor(Qt.PointingHandCursor)
        self.btn_fold.setToolTip("收起上方面板，把高度全给表格（也可双击分隔条）")
        head.addWidget(self.lb_stat)
        head.addWidget(self.btn_fold)
        head.addStretch(1)

        self.lb_status = self._label("状态")
        self.cb_status = QComboBox()
        for text, value in STATUS_FILTERS:
            self.cb_status.addItem(text, value)
        self.cb_status.setToolTip(
            "个股视图的状态筛选（行业视图没有这一项：行业行本身不是一只股票）\n"
            "「正常」= 有效且未触板；涨停/跌停/停牌/无效各自单列"
        )
        head.addWidget(self.lb_status)
        head.addWidget(self.cb_status)

        self.lb_min_valid = self._label("成分")
        self.cb_min_valid = QComboBox()
        for text, value in MIN_VALID_FILTERS:
            self.cb_min_valid.addItem(text, value)
        self.cb_min_valid.setToolTip(
            "只筛二三级行业行：隐藏成分太少的行业（三级有 87 个 ≤5 只）\n"
            "它改变的是**显示哪些行**，不改变统计口径 —— 命中行的上涨家数\n"
            "仍是该行业全体的家数，不会变成「筛出来的只数」"
        )
        head.addWidget(self.lb_min_valid)
        head.addWidget(self.cb_min_valid)

        self.cb_sort = QComboBox()
        self.cb_order = QComboBox()
        self.cb_order.addItems(["降序", "升序"])
        self.cb_page = QComboBox()
        self.cb_page.addItems(self.PAGE_SIZES)
        self.cb_page.setCurrentText("全部")
        self.page_combo = self.cb_page      # 基类按它算每页条数

        self.btn_export = QPushButton("导出 CSV")
        self.btn_export.setToolTip("导出当前视图（按当前筛选与排序）")
        self.btn_prev = QPushButton("上一页")
        self.btn_next = QPushButton("下一页")
        self.lb_page = QLabel("1 / 1")

        head.addWidget(self._label("排序"))
        head.addWidget(self.cb_sort)
        head.addWidget(self.cb_order)
        head.addWidget(self._label("每页"))
        head.addWidget(self.cb_page)
        head.addSpacing(6)
        head.addWidget(self.btn_export)
        head.addSpacing(4)
        head.addWidget(self.btn_prev)
        head.addWidget(self.lb_page)
        head.addWidget(self.btn_next)
        layout.addLayout(head)

        # 三层各一张表：各自固定列定义，切档只换 stack 当前页，不 reset model
        self.model_l1 = IndustryModel(INDUSTRY_COLUMNS_L1)
        self.table_l1 = self._make_table(self.model_l1)
        self._fit_columns(self.table_l1, INDUSTRY_COLUMNS_L1)
        self.table_l1.setToolTip("双击某行：看该一级行业下的全部二级行业")

        self.model_l2 = IndustryModel(INDUSTRY_COLUMNS_L2)
        self.table_l2 = self._make_table(self.model_l2)
        self._fit_columns(self.table_l2, INDUSTRY_COLUMNS_L2)
        self.table_l2.setToolTip("双击某行：看该二级行业下的全部三级行业")

        self.model_l3 = IndustryModel(INDUSTRY_COLUMNS_L3)
        self.table_l3 = self._make_table(self.model_l3)
        self._fit_columns(self.table_l3, INDUSTRY_COLUMNS_L3)
        self.table_l3.setToolTip("双击某行：看该三级行业下的全部个股")

        self.model_b = StockModel()
        self.table_b = self._make_table(self.model_b)
        self._fit_columns(self.table_b, STOCK_COLUMNS)
        self.table_b.setToolTip("双击某行查看单股快照详情")

        self.empty = QLabel(NO_DATA_HINT)
        self.empty.setObjectName("hint")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)

        self.stack = QStackedWidget()
        self.stack.addWidget(self.table_l1)     # 0
        self.stack.addWidget(self.table_l2)     # 1
        self.stack.addWidget(self.table_l3)     # 2
        self.stack.addWidget(self.table_b)      # 3
        self.stack.addWidget(self.empty)        # 4
        self.model = self.model_l1
        self.table = self.table_l1
        layout.addWidget(self.stack, 1)

        self.lb_hint = QLabel(NO_DATA_HINT)
        self.lb_hint.setObjectName("hint")
        # 异常串可达数百字符，必须隔离 sizeHint，否则会顶宽整个面板
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        self.lb_hint.setWordWrap(False)
        layout.addWidget(self.lb_hint)
        return box

    @staticmethod
    def _fit_columns(table, columns: tuple[tuple[str, str, int], ...]) -> None:
        """按列定义设置初始列宽。末列 `Stretch` 由基类负责（`_make_table`）。"""
        for index, (_key, _title, width) in enumerate(columns):
            table.setColumnWidth(index, width)

    @staticmethod
    def _label(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("fieldLabel")
        return label

    @staticmethod
    def _stat_label() -> QLabel:
        label = QLabel()
        label.setTextFormat(Qt.RichText)
        return label

    def _wire_signals(self) -> None:
        """统一连信号。

        **不能在 `_build_*` 里边建边连**：`cb_order.addItems()` 会把当前索引
        从 −1 推到 0 并发出 `currentIndexChanged`，那一刻 `self.model` 与
        `self.lb_page` 还不存在，槽里会直接 AttributeError。
        """
        self.btn_refresh.clicked.connect(lambda _checked=False: self.refresh())
        self.btn_back.clicked.connect(lambda _checked=False: self.go_back())
        self.btn_fold.clicked.connect(lambda _checked=False: self.toggle_panel_fold())
        self.btn_export.clicked.connect(lambda _checked=False: self.export_csv())
        self.btn_prev.clicked.connect(lambda: self._flip_page(-1))
        self.btn_next.clicked.connect(lambda: self._flip_page(1))
        self.ed_search.textChanged.connect(self._on_search_changed)
        self.cb_status.currentIndexChanged.connect(self._on_status_filter_changed)
        self.cb_min_valid.currentIndexChanged.connect(self._on_min_valid_changed)
        self.cb_sort.currentIndexChanged.connect(self._on_sort_changed)
        self.cb_order.currentIndexChanged.connect(self._on_sort_changed)
        self.cb_page.currentIndexChanged.connect(lambda _index: self._render_page(reset=True))
        self.table_l1.doubleClicked.connect(lambda index: self._on_drill(index, VIEW_L1))
        self.table_l2.doubleClicked.connect(lambda index: self._on_drill(index, VIEW_L2))
        self.table_l3.doubleClicked.connect(lambda index: self._on_drill(index, VIEW_L3))
        self.table_b.doubleClicked.connect(self._on_stock_double)

    # ---------------- 视图切换 ----------------
    @staticmethod
    def _columns_of(kind: str) -> tuple[tuple[str, str, int], ...]:
        return {
            VIEW_L1: INDUSTRY_COLUMNS_L1,
            VIEW_L2: INDUSTRY_COLUMNS_L2,
            VIEW_L3: INDUSTRY_COLUMNS_L3,
        }[kind]

    def _use_view(self, kind: str, reset_sort: bool = True) -> None:
        """切换视图 = 换一套列定义 + 换 model/table + 换默认排序与每页条数。

        `_path` 不在这里改：视图是"看哪一层"，路径是"看这个层级的哪一支"，
        两者由调用方分别决定（`_switch_level` 清路径，`_on_drill` 加路径）。
        """
        self._view = kind
        if kind == VIEW_STOCK:
            self.COL_KEYS = STOCK_KEYS
            self.SORT_ATTR = STOCK_SORT
            self.ROW_UNIT = "只"
            self.EMPTY_STAT = EMPTY_STOCK
            self.model = self.model_b
            self.table = self.table_b
            columns = STOCK_COLUMNS
            page_text = "100"
            sort_key, desc = "pct", True
        else:
            self.COL_KEYS = [column[0] for column in self._columns_of(kind)]
            self.SORT_ATTR = INDUSTRY_SORT
            self.ROW_UNIT = "个"
            self.EMPTY_STAT = {VIEW_L1: EMPTY_L1, VIEW_L2: EMPTY_L2, VIEW_L3: EMPTY_L3}[kind]
            self.model = {VIEW_L1: self.model_l1,
                          VIEW_L2: self.model_l2,
                          VIEW_L3: self.model_l3}[kind]
            self.table = {VIEW_L1: self.table_l1,
                          VIEW_L2: self.table_l2,
                          VIEW_L3: self.table_l3}[kind]
            columns = self._columns_of(kind)
            page_text = "全部"
            # 三级默认按**成交额**：336 行里 87 个成分 ≤5 只，按中位数排会让
            # 「只有 1 只的行业」霸榜（实测第一名是 3 只成分的 +7.74%）。
            sort_key, desc = ("amount", True) if kind == VIEW_L3 else ("pct_med", True)

        self.DEFAULT_SORT = sort_key
        self.DEFAULT_SORT_ATTR = self.SORT_ATTR.get(sort_key, sort_key)
        if reset_sort:
            self._sort_key = sort_key
            self._sort_desc = desc

        self._sync_level_buttons()
        self.cb_page.blockSignals(True)
        self.cb_page.setCurrentText(page_text)
        self.cb_page.blockSignals(False)

        self._rebuild_sort_combo(columns)
        self._sync_status_filter()
        self._update_crumb()
        self._rebuild_rows()
        self._say_context()

    def _sync_level_buttons(self) -> None:
        """档位按钮的选中态与数量。数量取自已算好的三层统计，不额外遍历。"""
        for level, button in self.level_buttons.items():
            count = len(self._stats.get(level) or [])
            button.setText(f"{LEVEL_LABELS[level]} {count}" if count
                           else f"{LEVEL_LABELS[level]} —")
            button.blockSignals(True)
            button.setChecked(level == self._view)
            button.blockSignals(False)

    def _rebuild_sort_combo(self, columns: tuple[tuple[str, str, int], ...]) -> None:
        """排序下拉跟着视图重建。列键在不同视图里不通用，留着旧的会选到不存在的列。"""
        self.cb_sort.blockSignals(True)
        self.cb_sort.clear()
        for key, title, _width in columns:
            self.cb_sort.addItem(title, key)
        index = self.cb_sort.findData(self._sort_key)
        self.cb_sort.setCurrentIndex(index if index >= 0 else 0)
        self.cb_sort.blockSignals(False)

        self.cb_order.blockSignals(True)
        self.cb_order.setCurrentIndex(0 if self._sort_desc else 1)
        self.cb_order.blockSignals(False)
        self._sync_sort_hint()

    def _sync_status_filter(self) -> None:
        """状态下拉只在个股视图出现；最小成分下拉只在二三级出现。

        切走时各自复位成「全部」—— 否则用户从「停牌」切回行业视图，再切回来时
        会看到一个"忘了自己筛过"的范围，而表标题不会提醒。
        """
        stock = self._view == VIEW_STOCK
        self.lb_status.setVisible(stock)
        self.cb_status.setVisible(stock)
        if not stock:
            self.cb_status.blockSignals(True)
            self.cb_status.setCurrentIndex(0)
            self.cb_status.blockSignals(False)

        sub = self._view in (VIEW_L2, VIEW_L3)
        self.lb_min_valid.setVisible(sub)
        self.cb_min_valid.setVisible(sub)
        if not sub:
            self.cb_min_valid.blockSignals(True)
            self.cb_min_valid.setCurrentIndex(0)
            self.cb_min_valid.blockSignals(False)

    def _sync_sort_hint(self) -> None:
        arrow = "↓" if self._sort_desc else "↑"
        title = self.cb_sort.currentText() or "—"
        self.lb_sort.setText(f"排序: {title}{arrow}")

    # ---------------- 面包屑 ----------------
    @staticmethod
    def _view_of_depth(depth: int) -> str:
        return {0: VIEW_L1, 1: VIEW_L2, 2: VIEW_L3, 3: VIEW_STOCK}.get(depth, VIEW_STOCK)

    @staticmethod
    def _crumb_link(depth: int, text: str, current: bool = False) -> str:
        if current:
            return f'<span style="color:#202124; font-weight:600">{text}</span>'
        return (f'<a href="{depth}" style="color:#1a56b0; text-decoration:none">{text}</a>')

    def _update_crumb(self) -> None:
        """`全部行业 › 食品饮料 › 白酒Ⅱ › 白酒Ⅲ`，每一段都能点回该层。"""
        parts = [self._crumb_link(0, "全部行业", current=not self._path)]
        names = ["全部行业"]
        for index, (_level, _code, name) in enumerate(self._path):
            last = index == len(self._path) - 1
            parts.append(self._crumb_link(index + 1, name, current=last))
            names.append(name)
        self.lb_crumb.setText(" › ".join(parts))
        # 四级名称都很长时会撑宽整个面板（QLabel 的 sizeHint 会顶进 splitter 的最小宽）。
        # 限宽 560 + tooltip 给全路径：宁可截断，也不让表格区被挤窄。
        self.lb_crumb.setMaximumWidth(560)
        self.lb_crumb.setToolTip(" › ".join(names))
        self.btn_back.setVisible(bool(self._path) or self._view != VIEW_L1)

    def _on_crumb_clicked(self, href: str) -> None:
        try:
            depth = int(href)
        except (TypeError, ValueError):
            return
        depth = max(0, min(depth, len(self._path)))
        self._path = self._path[:depth]
        self._clear_search()
        self._use_view(self._view_of_depth(depth))

    def _clear_search(self) -> None:
        self._search_timer.stop()
        self.ed_search.blockSignals(True)
        self.ed_search.clear()
        self.ed_search.blockSignals(False)

    def _say_context(self) -> None:
        """状态栏中段的「当前视图能做什么」提示（docs/17 §3.1 ⑤）。"""
        arrow = "↓" if self._sort_desc else "↑"
        title = self.cb_sort.currentText() or "—"
        if self._view == VIEW_STOCK:
            node = self._path[-1][2] if self._path else "全部个股"
            self._say(
                f"{node} · {len(self._rows_all)} 只 · 排序:{title}{arrow} · 双击个股看详情"
            )
            return
        label = LEVEL_LABELS[self._view]
        scope = f"{self._path[-1][2]} 下" if self._path else "全部"
        hint = {"l1": "双击行业看二级", "l2": "双击行业看三级",
                "l3": "双击行业看成分股"}[self._view]
        self._say(
            f"{scope}{label}行业 {len(self._rows_all)} 个 · 排序:{title}{arrow} · {hint}"
        )

    # ---------------- 行集合 ----------------
    @staticmethod
    def _match_path(row: IndustryStat, path: list[tuple[str, str, str]]) -> bool:
        """行业行是否落在当前下钻路径里。路径里的每一级都必须对得上。"""
        for level, code, _name in path:
            if level == "l1" and row.l1_code != code:
                return False
            if level == "l2" and row.parent_code != code:
                return False
            if level == "l3" and row.code != code:
                return False
        return True

    def _rebuild_rows(self) -> None:
        """按当前视图与路径从快照里取行集合，再走一遍筛选/排序/分页。"""
        if self._view == VIEW_STOCK:
            if self._path:
                level, code, _name = self._path[-1]
                attr = {"l1": "l1_code", "l2": "l2_code", "l3": "l3_code"}.get(level, "")
                self._rows_all = [
                    quote for quote in self._quotes
                    if not attr or getattr(quote, attr, "") == code
                ]
            else:
                self._rows_all = list(self._quotes)
        else:
            rows = list(self._stats.get(self._view) or [])
            if self._path:
                rows = [row for row in rows if self._match_path(row, self._path)]
            self._rows_all = rows
        self._apply_search()

    # ---------------- 筛选 / 排序 ----------------
    def _on_search_changed(self, _text: str) -> None:
        self._search_timer.start()

    def _on_status_filter_changed(self, _index: int) -> None:
        # 下拉是离散选择，不需要防抖：用户点一次就该立刻看到结果
        self._apply_search()

    def _on_min_valid_changed(self, _index: int) -> None:
        self._apply_search()

    def _apply_search(self) -> None:
        text = self.ed_search.text().strip()
        status = ""
        if self._view == VIEW_STOCK:
            status = str(self.cb_status.currentData() or "")
        min_valid = 0
        if self._view in (VIEW_L2, VIEW_L3):
            min_valid = int(self.cb_min_valid.currentData() or 0)
        criteria = QuoteCriteria(text=text, status=status, min_valid=min_valid)

        if criteria.is_noop():
            self._criteria = None
            self._rows_filtered = list(self._rows_all)
        else:
            self._criteria = criteria
            if self._view == VIEW_STOCK:
                self._rows_filtered = [quote for quote in self._rows_all
                                       if criteria.match_stock(quote)]
            else:
                self._rows_filtered = [row for row in self._rows_all
                                       if criteria.match_industry(row)]
        self._refresh_view(reset_page=True)

    def _on_sort_changed(self) -> None:
        super()._on_sort_changed()
        self._sync_sort_hint()

    def _on_header_clicked(self, section: int) -> None:
        super()._on_header_clicked(section)
        self._sync_sort_hint()

    def _default_desc(self, key: str) -> bool:
        """数值列「大的在前」；行业名/上级/代码/名称/归属按升序更好找。"""
        return key not in {"name", "parent", "code", "sw"}

    def _render_page(self, reset: bool = False) -> None:
        """基类渲染完再决定显示哪一页：有数据就显示表，没数据就显示空态提示。"""
        super()._render_page(reset=reset)
        if not hasattr(self, "stack"):
            return
        self.stack.setCurrentWidget(self.empty if not self._rows_all else self.table)

    # ---------------- 刷新 ----------------
    def refresh(self) -> None:
        """唯一的刷新入口（手动）。不做定时器、不做自动轮询。"""
        if self._busy:
            self._say("正在刷新中 · 等当前这轮结束")
            return
        try:
            codes = [code for code, _name in get_map().stock_options()]
        except Exception as exc:  # noqa: BLE001 —— 映射表坏了不该让页面炸掉
            log.exception("读取申万映射表失败")
            self._hint(f"申万映射表不可用 · {friendly_error(str(exc))}")
            return
        if not codes:
            self._hint("申万映射表为空 · 先在诊股评分页刷新申万数据，再回来点刷新")
            return

        self._emit_busy(True)
        self.btn_refresh.setEnabled(False)
        self.btn_refresh.setText("刷新中…")
        self._batch_done = 0
        self._batch_total = max(1, math.ceil(len(codes) / BATCH_SIZE))
        self._t0 = time.perf_counter()
        self._set_progress(f"第 0/{self._batch_total} 批 · 已用 0.0s")
        self._tick.start()
        self._set_dim(True)
        self._hint(f"正在拉取 {len(codes)} 只 A 股的实时快照 · "
                   f"{self._batch_total} 批串行，约 4 秒…")
        self._say(f"刷新全市场实时行情 · {self._batch_total} 批 · 不写数据库")

        worker = QuoteWorker(codes)
        worker.progress.connect(self._on_batch)
        self._run_worker(worker, self._on_snapshot, self._on_refresh_failed)

    def _on_batch(self, done: int, total: int, elapsed: float) -> None:
        self._batch_done = done
        self._batch_total = total
        self._set_progress(f"第 {done}/{total} 批 · 已用 {elapsed:.1f}s")
        self._say(f"拉取实时快照 · 第 {done}/{total} 批 · 已用 {elapsed:.1f}s")

    def _on_tick(self) -> None:
        if not self._busy:
            self._tick.stop()
            return
        elapsed = time.perf_counter() - self._t0
        self._set_progress(f"第 {self._batch_done}/{self._batch_total} 批 · 已用 {elapsed:.1f}s")

    def _set_progress(self, text: str) -> None:
        self.lb_progress.setText(text)

    def _set_dim(self, on: bool) -> None:
        """刷新期间旧数据降透明度 0.6：让"这是上一版"看得见，而不是靠用户记。"""
        if on:
            if self._fx is None:
                self._fx = QGraphicsOpacityEffect(self.stack)
                self.stack.setGraphicsEffect(self._fx)
            self._fx.setOpacity(0.6)
            return
        self.stack.setGraphicsEffect(None)   # Qt 会顺带 delete 旧 effect
        self._fx = None

    def _finish_busy(self) -> None:
        self._tick.stop()
        self._emit_busy(False)
        self.btn_refresh.setEnabled(True)
        self.btn_refresh.setText("刷新全市场")
        self._set_dim(False)
        self._set_progress("")

    def _on_snapshot(self, res: dict) -> None:
        self._finish_busy()
        snapshot: Snapshot = res["snapshot"]

        # 全批失败：**不落地这份空快照**。用 5581 行 INVALID 覆盖屏幕，等于把上一份
        # 还能看的行情弄丢 —— docs/17 §3.5 要求"保留旧数据 + 时间戳转橙"。
        if snapshot.all_failed:
            self._report_total_failure(snapshot)
            return

        raw_stats = res.get("stats") or {}
        stats: dict[str, list[IndustryStat]] = {
            level: list(raw_stats.get(level) or []) for level in INDUSTRY_VIEWS
        }
        quotes: list[StockQuote] = list(res.get("quotes") or [])
        summary: MarketSummary = res["summary"]

        self._snapshot = snapshot
        self._stats = stats
        self._quotes = quotes
        self._summary = summary

        self._update_time(snapshot)
        self._update_badge(snapshot)
        self._update_overview(summary)

        dropped = self._restore_path(stats)
        self._use_view(self._view, reset_sort=False)

        counts = snapshot.counts()
        text = (f"刷新完成 · 耗时 {snapshot.elapsed:.1f}s · "
                f"数据时间 {snapshot.data_time or '—'} · "
                f"有效 {counts['valid']} / 无效 {counts['invalid']}")
        if snapshot.batch_failed:
            text += f" · {snapshot.batch_failed}/{snapshot.batch_total} 批失败（可再点刷新重试）"
        if dropped:
            text += f" · 原行业「{dropped}」已不在分类表中，已退回上级"
        self._hint(text)
        self._say(text)

    def _report_total_failure(self, snapshot: Snapshot) -> None:
        """全批失败的反馈。有旧数据就保住它，并把时间戳标黄（数据可能已滞后）。"""
        detail = clip(snapshot.errors[0], 60) if snapshot.errors else "无更多信息"
        # `_stats` 从三层 list 改成了 dict，判"有没有旧数据"必须看值而不是容器本身
        # —— 空 dict 也是真值，会把"首次刷新就全失败"误报成"屏幕上是上一次的快照"。
        if any(self._stats.values()):
            stamp = self._snapshot.stamp if self._snapshot is not None else "—"
            self._update_time(self._snapshot, lagging=True)
            text = (f"刷新失败：{snapshot.batch_total} 批全部失败 · 屏幕上是上一次的快照"
                    f"（{stamp}）· 数据可能已滞后，可点【刷新全市场】重试")
        else:
            text = ("刷新失败：全部批次都没拿到数据 · 检查网络后点【刷新全市场】重试"
                    f"（{detail}）")
        self._hint(text)
        self._say(text)

    def _on_refresh_failed(self, msg: str) -> None:
        self._finish_busy()
        text = friendly_error(msg)
        self._hint(f"刷新失败 · {text} · 旧数据保留，可点【刷新全市场】重试")
        self._say(f"刷新失败 · {text}")

    # ---------------- 顶部状态 ----------------
    def _paint(self, widget: QWidget, object_name: str) -> None:
        """换 objectName 触发 QSS 重绘（Qt 不会自动重新套样式）。"""
        if widget.objectName() == object_name:
            return
        widget.setObjectName(object_name)
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def _update_time(self, snapshot: Snapshot | None, lagging: bool = False) -> None:
        """时间戳 + 新鲜度警示。

        `lagging=True` 用于"这次刷新全失败了"：屏幕上仍是旧快照，时间戳必须转橙，
        否则用户会以为看到的是刚拉回来的数据。
        """
        if snapshot is None or not snapshot.data_date:
            self.lb_time.setText("数据时间 — · 可能已滞后" if lagging else "数据时间 —")
            self._paint(self.lb_time, "warnHint" if lagging else "hint")
            return
        text = f"数据时间 {snapshot.data_date} {snapshot.data_time}".strip()
        warn = lagging or snapshot.is_stale
        if snapshot.is_stale:
            # 盘前取到的是上一交易日：这不是 bug，但绝不能让人当成实时
            text += " · 非当日"
        if lagging:
            text += " · 可能已滞后"
        if warn:
            self.lb_time.setToolTip(
                "源端返回的日期不是今天，或最近一次刷新失败：\n"
                "可能是盘前（尚未开盘）、源端缓存，或网络问题导致屏幕上是旧快照。\n"
                "这份数据仍然可用，但不要当作实时行情做判断。"
            )
            self._paint(self.lb_time, "warnHint")
        else:
            self.lb_time.setToolTip("数据时间取自源端返回体的日期 + 时间字段，不是本机时钟")
            self._paint(self.lb_time, "hint")
        self.lb_time.setText(text)

    def _update_badge(self, snapshot: Snapshot) -> None:
        counts = snapshot.counts()
        self.lb_badge.setText(f"● 有效 {counts['valid']} / 无效 {counts['invalid']}")
        self._paint(self.lb_badge, "warnHint" if counts["invalid"] else "hint")
        self.lb_badge.setToolTip(
            f"有效 {counts['valid']}（含停牌 {counts['suspended']}） / 无效 {counts['invalid']}\n"
            f"批次 {snapshot.batch_ok}/{snapshot.batch_total} 成功 · 数据源 {snapshot.source}\n"
            "无效 = 源端空串或字段不全；不占行业成分数、不进任何统计"
        )

    @staticmethod
    def _set_stat(label: QLabel, name: str, value: str, color: str) -> None:
        label.setText(
            f'<span style="color:{FLAT_HEX}">{name}</span> '
            f'<span style="color:{color}; font-weight:600">{value}</span>'
        )

    def _reset_overview(self) -> None:
        for label, name in (
            (self.lb_up, "上涨"), (self.lb_down, "下跌"), (self.lb_flat, "平盘"),
            (self.lb_susp, "停牌"), (self.lb_limit_up, "涨停"),
            (self.lb_limit_down, "跌停"), (self.lb_amount, "总成交"),
        ):
            self._set_stat(label, name, "—", MUTED_HEX)

    def _update_overview(self, summary: MarketSummary) -> None:
        self._set_stat(self.lb_up, "上涨", str(summary.up), UP_HEX)
        self._set_stat(self.lb_down, "下跌", str(summary.down), DOWN_HEX)
        self._set_stat(self.lb_flat, "平盘", str(summary.flat), FLAT_HEX)
        self._set_stat(self.lb_susp, "停牌", str(summary.suspended), MUTED_HEX)
        self._set_stat(self.lb_limit_up, "涨停", str(summary.limit_up), UP_HEX)
        self._set_stat(self.lb_limit_down, "跌停", str(summary.limit_down), DOWN_HEX)
        self._set_stat(self.lb_amount, "总成交", fmt_total_amount(summary.amount), FLAT_HEX)

    # ---------------- 下钻 / 返回 ----------------
    @staticmethod
    def _path_for_row(level: str, row: IndustryStat) -> list[tuple[str, str, str]]:
        """双击某行 → 从一级到该行的**完整**路径。

        为什么补齐祖先而不是只 push 当前层：用户可能先用档位看「全部二级」，
        此时 path 是空的，直接 push 会得到「全部 › 白酒Ⅱ」这种缺一级的面包屑，
        而个股过滤又需要一级归属。补齐后路径与下钻入口无关，永远同一形状。
        """
        if level == VIEW_L1:
            return [(VIEW_L1, row.code, row.name)]
        if level == VIEW_L2:
            return [(VIEW_L1, row.l1_code, row.l1_name),
                    (VIEW_L2, row.code, row.name)]
        return [(VIEW_L1, row.l1_code, row.l1_name),
                (VIEW_L2, row.parent_code, row.parent_name),
                (VIEW_L3, row.code, row.name)]

    def _on_drill(self, index: QModelIndex, level: str) -> None:
        model = {VIEW_L1: self.model_l1,
                 VIEW_L2: self.model_l2,
                 VIEW_L3: self.model_l3}[level]
        row = model.row_at(index.row())
        if row is None:
            return
        self._path = self._path_for_row(level, row)
        self._clear_search()
        self._use_view(self._view_of_depth(len(self._path)))

    def _switch_level(self, level: str) -> None:
        """档位按钮：看全部该层行业，不限定上级（面包屑回「全部」）。"""
        if self._view == level and not self._path:
            return
        self._path = []
        self._clear_search()
        self._use_view(level)

    def _on_stock_double(self, index: QModelIndex) -> None:
        quote = self.model_b.row_at(index.row())
        if quote is None:
            return
        StockDialog(quote, self).exec()

    def go_back(self) -> None:
        """退一层：个股→三级→二级→一级。不在下钻态且已在一级时什么都不做。"""
        if self._path:
            self._path = self._path[:-1]
            self._clear_search()
            self._use_view(self._view_of_depth(len(self._path)))
            return
        if self._view != VIEW_L1:
            self._clear_search()
            self._use_view(VIEW_L1)

    def _restore_path(self, stats: dict[str, list[IndustryStat]]) -> str:
        """刷新后把下钻路径对齐到新统计；返回被丢掉的那一层名字（无则空串）。

        分类调整会让某个节点消失。此时退到"还能找到的最深一级"，并把视图同步
        退到该层 —— 否则会停在个股视图却按一个不存在的一级过滤，看起来像"刷新后
        全部股票消失了"。
        """
        if not self._path:
            return ""
        kept: list[tuple[str, str, str]] = []
        dropped = ""
        for level, code, name in self._path:
            if any(row.code == code for row in stats.get(level) or []):
                kept.append((level, code, name))
            else:
                dropped = name
                break
        self._path = kept
        depth = {VIEW_L1: 1, VIEW_L2: 2, VIEW_L3: 3, VIEW_STOCK: 4}[self._view]
        if len(kept) + 1 < depth:
            self._view = self._view_of_depth(len(kept))
        return dropped

    # ---------------- 状态栏 ----------------
    def status_payload(self) -> dict:
        snapshot = self._snapshot
        snap_at = ""
        if snapshot is not None and snapshot.data_date:
            snap_at = f"{snapshot.data_date[5:]} {snapshot.data_time}".strip()
        return {
            "label": "行情",
            "unit": self.ROW_UNIT,
            "snap_at": snap_at,
            "rows": len(self._rows_all),
            "hits": len(self._rows_filtered),
            "criteria": self._criteria.label() if self._criteria else "",
        }

    # ---------------- 导出 ----------------
    def export_csv(self) -> None:
        if not self._rows_view:
            self._hint("当前没有可导出的行情 · 先点【刷新全市场】")
            return
        if self._view == VIEW_STOCK:
            columns = STOCK_COLUMNS
            formatter = format_stock_cell
            who = self._path[-1][2] if self._path else "个股"
        else:
            columns = self._columns_of(self._view)
            formatter = format_industry_cell
            # 文件名体现层级：`申万实时行情_二级行业_...` / `申万实时行情_白酒Ⅱ_...`
            who = self._path[-1][2] if self._path else f"{LEVEL_LABELS[self._view]}行业"
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path, _selected = QFileDialog.getSaveFileName(
            self, "导出 CSV",
            f"申万实时行情_{who}_{stamp}.csv",
            "CSV 文件 (*.csv)",
        )
        if not path:
            return
        headers = [title for _key, title, _width in columns]
        # 去掉千分位：`1,521.50` 在 CSV 里会被引号包起来，按逗号切列就整行错位
        rows = [
            [formatter(key, row).replace(",", "") for key, _title, _width in columns]
            for row in self._rows_view
        ]
        try:
            self._write_csv(path, headers, rows)
        except OSError as exc:
            log.exception("导出实时行情 CSV 失败 · %s", path)
            self._hint(f"导出失败 · {clip(str(exc), 40)}")
            return
        self._hint(f"已导出 {len(rows)} 行 → {path}")
        log.info("已导出实时行情 CSV · %s · %s 行 · %s", who, len(rows), path)

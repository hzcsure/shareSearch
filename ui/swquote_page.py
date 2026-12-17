"""全市场个股实时行情页：5581 只 A 股一屏可筛、可搜、可排序、可落库。

与既有「申万行业实时行情」（`ui/swlive_page.py`）的分工，是本页第一件要说清的事：

| 维度 | swlive | 本页 swquote |
|---|---|---|
| 主体 | 31 一级 / 131 二级 / 336 三级行业（聚合行） | 5581 只个股（明细行） |
| 回答的问题 | 今天哪个板块强、强在哪一支 | 今天哪些票符合我的条件 |
| 查询 | 本层行业内搜代码/名称 | 跨行业关键词 + 六维条件组合 |
| 下钻 | 一级 → 二级 → 三级 → 个股 → 详情 | 个股 → 详情（无中间层） |

**为什么是独立页而不是 swlive 的第五个视图**：swlive 的工具条、概览条、面包屑都是为
「行业口径」设计的；塞进全市场视图后，「概览条统计的是行业还是全市场」「返回按钮返回
到哪」立刻变成歧义。两页各自持有快照、刷新互不干扰，认知负担反而更低。

三条与"另一个页面长得像"无关、但**写错不会报错只会给出错数据**的约束：

1. **涨跌幅只用源端昨收现算**。本页从头到尾没有任何读库拿昨收的路径 ——
   `StockQuote.pct` 内部只碰同一返回体里的 idx2。快照落库也只存源端原始字段，
   不存 `pct`（docs/17 R1：库内日线最新只到上一交易日，混用必错）。
2. **停牌/无效不给涨跌幅**（`pct` 为 None → 「—」）。停牌股现价 0，套公式是 −100%，
   而「现价==昨收 且 量 0」套公式是 0%，两者都是错的。
3. **快照落库是旁路**。落库在 worker 线程里做，失败只写一行提示，绝不阻断展示；
   全批失败**不写库**（用空快照覆盖上一份可用数据是不可逆的损失）。

刷新只有一个入口（工具条 / F5），**不做定时器、不做自动轮询**：会把免费接口打成爬虫。

关于落库的价值：它只解决一件事 —— 打开页面时能先看到上一份快照，而不是一张空表。
库里读到的时间戳会明确标成「上次快照」；源端日期不是今天还会转橙并标「非当日」，
避免把昨天的价格当成今天的。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QObject,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QAction, QColor, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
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
    SUSPENDED,
    MarketSummary,
    QuoteClient,
    Snapshot,
    StockQuote,
    attach_sw,
    board_name,
    build_summary,
    fmt_pct,
    fmt_total_amount,
    today_iso,
)
from core.quote_store import QuoteStore, SaveResult
from core.strategy_filter import AdapterField, TargetAdapter
from core.swmap import get_map
from ui.strategy_mixin import StrategyPageMixin
from ui.swlive_page import StockDialog
from ui.table_page import PageSplitter, TablePage, clip, friendly_error

log = get_logger("swquote")

# ---------------------------------------------------------------- 常量
#: 涨红跌绿（docs/18 §4.1 指定的色值，与 swlive 同色）
UP_HEX = "#d93025"
DOWN_HEX = "#1e8e3e"
FLAT_HEX = "#5f6368"
MUTED_HEX = "#9aa0a6"

UP = QColor(UP_HEX)
DOWN = QColor(DOWN_HEX)
FLAT = QColor(FLAT_HEX)
MUTED = QColor(MUTED_HEX)

HINT_LIMIT = 126
SEARCH_DEBOUNCE_MS = 300
TICK_MS = 200                     # 「已用 3.1s」的刷新间隔
ROW_UNIT = "只"

EMPTY_TEXT = "暂无数据 · 点【刷新全市场】加载 5581 只 A 股实时快照"
NO_MATCH_TEXT = "无匹配个股"

#: 列定义：(键, 标题, 宽度, 是否默认可见)。
#: 默认 11 列（首屏不横向滚动）+ 7 列可选（「列▾」勾选，默认关）。
COLUMNS: tuple[tuple[str, str, int, bool], ...] = (
    ("code", "代码", 78, True),
    ("name", "名称", 96, True),
    ("price", "现价", 76, True),
    ("pct", "涨跌幅", 84, True),
    ("change", "涨跌额", 80, True),
    ("open", "今开", 72, True),
    ("high", "最高", 72, True),
    ("low", "最低", 72, True),
    ("amount", "成交额", 92, True),
    ("status", "状态", 62, True),
    ("l1_name", "一级行业", 96, True),
    ("pre_close", "昨收", 72, False),
    ("amp", "振幅", 72, False),
    ("volume", "成交量", 88, False),
    ("up_limit", "涨停价", 76, False),
    ("down_limit", "跌停价", 76, False),
    ("l2_name", "二级行业", 118, False),
    ("l3_name", "三级行业", 130, False),
)
ALL_KEYS: tuple[str, ...] = tuple(key for key, _t, _w, _v in COLUMNS)
DEFAULT_KEYS: tuple[str, ...] = tuple(key for key, _t, _w, visible in COLUMNS if visible)
OPTIONAL_KEYS: tuple[str, ...] = tuple(key for key, _t, _w, visible in COLUMNS if not visible)
COL_TITLE: dict[str, str] = {key: title for key, title, _w, _v in COLUMNS}
COL_WIDTH: dict[str, int] = {key: width for key, _t, width, _v in COLUMNS}

#: 排序键 → 行属性。`amount` 排 `amount_yi`（避免大数比较的浮点误差）、
#: `status` 排 `status_rank`（权重：涨停 5 > 正常 4 > 跌停 3 > 停牌 2 > 无效 1）。
#: `pct`/`change`/`amp` 是 property，排序时逐行现算（5581 次实测 23ms，可接受）。
SORT_ATTR: dict[str, str] = {
    "code": "code", "name": "name", "price": "price",
    "pct": "pct", "change": "change", "open": "open",
    "high": "high", "low": "low", "pre_close": "pre_close",
    "amp": "amp", "volume": "volume", "amount": "amount_yi",
    "status": "status_rank", "up_limit": "up_limit",
    "down_limit": "down_limit",
    "l1_name": "l1_name", "l2_name": "l2_name", "l3_name": "l3_name",
}

#: 文本列：换列排序时默认**升序**（找人先按名字/代码找）；其余（数值）默认降序。
TEXT_SORT_KEYS = frozenset({"code", "name", "l1_name", "l2_name", "l3_name"})

#: 板块下拉：(文案, 值)。值直接喂 `core.quote.board_name` 的输出。
BOARD_FILTERS: tuple[tuple[str, str], ...] = (
    ("全部", ""),
    ("主板", "主板"),
    ("创业板", "创业板"),
    ("科创板", "科创板"),
    ("北交所", "北交所"),
)

#: 状态下拉：(文案, 值)。「正常」不含涨停/跌停 —— 那两者各自单列，
#: 否则「正常 + 涨停」会与概览条的上涨家数对不上（docs/18 R10）。
STATUS_FILTERS: tuple[tuple[str, str], ...] = (
    ("全部", ""),
    ("正常", "valid"),
    ("停牌", "suspended"),
    ("涨停", "limit_up"),
    ("跌停", "limit_down"),
    ("无效", "invalid"),
)
STATUS_FILTER_LABELS = {value: text for text, value in STATUS_FILTERS if value}

#: 涨跌幅预设：(文案, 模式)。「自定义」才启用两个 QDoubleSpinBox。
PCT_FILTERS: tuple[tuple[str, str], ...] = (
    ("不限", ""),
    ("≥5%", "ge5"),
    ("≤−5%", "le-5"),
    ("≥9.9%", "ge9.9"),
    ("≤−9.9%", "le-9.9"),
    ("自定义", "custom"),
)
PCT_BOUNDS: dict[str, tuple[float | None, float | None]] = {
    "ge5": (5.0, None),
    "le-5": (None, -5.0),
    "ge9.9": (9.9, None),
    "le-9.9": (None, -9.9),
}
PCT_LABELS: dict[str, str] = {
    "ge5": "涨跌幅≥5%",
    "le-5": "涨跌幅≤−5%",
    "ge9.9": "涨跌幅≥9.9%",
    "le-9.9": "涨跌幅≤−9.9%",
}


# ---------------------------------------------------------------- 格式化
def _num_text(value: float | None, digits: int = 2) -> str:
    """数值列：None → 「—」。**不用 0 冒充缺失**（停牌的今开是缺省，不是 0.00）。"""
    return "—" if value is None else f"{value:.{digits}f}"


def format_cell(key: str, quote: StockQuote) -> str:
    """单元格口径。表格与 CSV 导出共用这一份，避免「表里 +2.35%、CSV 里 2.35」。"""
    if key == "code":
        return quote.code or "—"
    if key == "name":
        return quote.name or "—"
    if key == "price":
        if quote.price is None or quote.price == 0:
            return "—"
        return f"{quote.price:.2f}"
    if key == "pct":
        return fmt_pct(quote.pct)                       # 停牌/无效恒「—」
    if key == "change":
        change = quote.change
        return "—" if change is None else f"{change:+.2f}"
    if key == "amount":
        return "—" if not quote.amount else f"{quote.amount / 1e8:,.2f}亿"
    if key == "volume":
        return "—" if quote.volume is None else f"{quote.volume / 1e6:,.2f}万手"
    if key == "amp":
        amp = quote.amp
        return "—" if amp is None else f"{amp:.2f}%"
    if key == "status":
        return quote.status_label
    if key in {"open", "high", "low", "pre_close", "up_limit", "down_limit"}:
        return _num_text(getattr(quote, key, None))
    if key in {"l1_name", "l2_name", "l3_name"}:
        return getattr(quote, key, "") or "—"
    return str(getattr(quote, key, "") or "—")


# ---------------------------------------------------------------- 导出单元格 / 策略筛选适配器
def export_cell(quote: StockQuote, key: str) -> str:
    """导出单元格文本（导出 CSV / 右键复制 / 策略筛选字段值共用）。

    去掉千分位逗号：`1,521.50` 在 CSV 里会被引号包住，按逗号切列就整行错位；
    策略筛选按这份文本做字符串精确匹配（CSV 里写的就是这里导出的字符串）。
    """
    return format_cell(key, quote).replace(",", "")


#: 字段 = 输出列表的全部列（标签与导出表头一致），全部按字符串匹配。
SWQUOTE_ADAPTER = TargetAdapter(
    key="swquote",
    label="全市场实时行情",
    fields=tuple(
        AdapterField(
            key=col_key,
            label=col_label,
            kind="code" if col_key == "code" else "text",
            getter=(lambda row, _k=col_key: export_cell(row, _k)),
        )
        for col_key, col_label, _w, _v in COLUMNS
    ),
)


def _align_for(key: str) -> int:
    """数值右对齐（小数点对齐的视觉基础）、文本左对齐、状态居中。"""
    if key in {"name", "l1_name", "l2_name", "l3_name"}:
        return int(Qt.AlignLeft | Qt.AlignVCenter)
    if key in {"code", "status"}:
        return int(Qt.AlignCenter)
    return int(Qt.AlignRight | Qt.AlignVCenter)


def _pct_color(pct: float | None) -> QColor:
    """涨红跌绿平灰。None（停牌/无效）走浅灰，**绝不按 0 处理**。"""
    if pct is None:
        return MUTED
    if pct > 0:
        return UP
    if pct < 0:
        return DOWN
    return FLAT


def _parse_float(text: str) -> float | None:
    """价格框 → float。空串/非法输入一律 None（= 该端不限），不报错不弹窗。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _gtxt(value: float) -> str:
    """条件摘要里的数值：整数不带小数点（`5%` 而不是 `5.0%`）。"""
    return f"{value:g}"


# ---------------------------------------------------------------- 筛选条件
@dataclass
class ScreenCriteria:
    """本页的**全部**筛选条件：搜索词 + 板块 + 状态 + 涨跌幅 + 价格 + 成交额 + 行业。

    所有条件作用于**同一份内存快照**、彼此 AND、**不重新取数**（docs/18 §3.4）。

    为什么把 `*_text` 也存进来：条件摘要要显示"用户选的是哪个选项"，而
    `pct_mode` 这类代码值直接给人看是 `ge5`。摘要与判据分手，判据只认代码值。
    """

    text: str = ""
    board: str = ""
    board_text: str = ""
    status: str = ""
    status_text: str = ""
    pct_mode: str = ""
    pct_text: str = ""
    pct_lo: float | None = None
    pct_hi: float | None = None
    price_lo: float | None = None
    price_hi: float | None = None
    amount_min_yi: float = 0.0
    l1_code: str = ""
    l1_text: str = ""
    l2_name: str = ""
    l2_text: str = ""

    def is_noop(self) -> bool:
        """全部条件都在默认位置 → 等价于"未筛选"（表标题改回「共 N 只」）。"""
        return not any((
            self.text, self.board, self.status, self.pct_mode,
            self.price_lo is not None, self.price_hi is not None,
            self.amount_min_yi, self.l1_code, self.l2_name,
        ))

    def label(self) -> str:
        """条件摘要：`创业板 · 涨跌幅≥5% · 价格 5~20 · 关键词「银行」`。"""
        parts: list[str] = []
        if self.board_text:
            parts.append(self.board_text)
        if self.status_text:
            parts.append(f"状态 {self.status_text}")
        if self.pct_text:
            parts.append(self.pct_text)
        if self.price_lo is not None and self.price_hi is not None:
            parts.append(f"价格 {_gtxt(self.price_lo)}~{_gtxt(self.price_hi)}")
        elif self.price_lo is not None:
            parts.append(f"价格≥{_gtxt(self.price_lo)}")
        elif self.price_hi is not None:
            parts.append(f"价格≤{_gtxt(self.price_hi)}")
        if self.amount_min_yi:
            parts.append(f"成交额≥{_gtxt(self.amount_min_yi)}亿")
        if self.l1_text:
            parts.append(f"行业 {self.l1_text}")
        if self.l2_text:
            parts.append(f"二级 {self.l2_text}")
        if self.text:
            parts.append(f"关键词「{self.text}」")
        return " · ".join(parts)

    # ---------- 判据 ----------
    def match(self, quote: StockQuote) -> bool:
        """一只股票是否命中全部条件。顺序按"最便宜的判据在前"排（文本 → 枚举 → 数值）。"""
        if self.text:
            needle = self.text.lower()
            haystack = (
                f"{quote.code}{quote.name}{quote.l1_name}{quote.l2_name}{quote.l3_name}"
            ).lower()
            if needle not in haystack:
                return False
        if self.board and board_name(quote.code) != self.board:
            return False
        if self.status and not self._match_status(quote):
            return False
        if not self._match_pct(quote):
            return False
        if not self._match_price(quote):
            return False
        if self.amount_min_yi and quote.amount_yi < self.amount_min_yi:
            return False
        if self.l1_code and quote.l1_code != self.l1_code:
            return False
        if self.l2_name and quote.l2_name != self.l2_name:
            return False
        return True

    def _match_status(self, quote: StockQuote) -> bool:
        if self.status == "valid":
            # 「正常」= 有效且没触板：涨停/跌停各有独立筛选项，混进来两边计数会打架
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

    def _match_pct(self, quote: StockQuote) -> bool:
        """涨跌幅区间。`pct` 为 None（停牌/无效）**恒不命中** —— 它们没有涨跌幅，
        把「—」当成 0 参与比较会让「≥5%」筛出停牌股，那是最容易犯且最难发现的错。"""
        if not self.pct_mode:
            return True
        pct = quote.pct
        if pct is None:
            return False
        if self.pct_lo is not None and pct < self.pct_lo:
            return False
        if self.pct_hi is not None and pct > self.pct_hi:
            return False
        return True

    def _match_price(self, quote: StockQuote) -> bool:
        if self.price_lo is None and self.price_hi is None:
            return True
        if quote.price is None:
            return False
        if self.price_lo is not None and quote.price < self.price_lo:
            return False
        if self.price_hi is not None and quote.price > self.price_hi:
            return False
        return True


# ---------------------------------------------------------------- 模型
class QuoteModel(QAbstractTableModel):
    """个股表格模型。列集合可变（「列▾」勾选），所以列键由 `set_columns` 注入。"""

    def __init__(self) -> None:
        super().__init__()
        self._rows: list[StockQuote] = []
        self._offset = 0
        self._keys: list[str] = list(DEFAULT_KEYS)

    def set_columns(self, keys: list[str]) -> None:
        self.beginResetModel()
        self._keys = list(keys)
        self.endResetModel()

    def set_rows(self, rows: list[StockQuote], offset: int = 0) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self._offset = offset
        self.endResetModel()

    def row_at(self, row: int) -> StockQuote | None:
        """双击/右键用：视图行号 → 行对象。越界返 None（翻页瞬间会短暂错位）。"""
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def column_keys(self) -> list[str]:
        return list(self._keys)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._keys)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if orientation == Qt.Horizontal:
            if role == Qt.DisplayRole and 0 <= section < len(self._keys):
                return COL_TITLE.get(self._keys[section], "")
            if role == Qt.TextAlignmentRole:
                return int(Qt.AlignLeft | Qt.AlignVCenter)
            return None
        if role == Qt.DisplayRole:
            return str(self._offset + section + 1)
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._rows)):
            return None
        quote = self._rows[index.row()]
        if not (0 <= index.column() < len(self._keys)):
            return None
        key = self._keys[index.column()]

        if role == Qt.DisplayRole:
            return format_cell(key, quote)
        if role == Qt.TextAlignmentRole:
            return _align_for(key)
        if role == Qt.ForegroundRole:
            # 无效股整行浅灰；停牌股除涨跌幅外整行浅灰（涨跌幅本身也是「—」）
            if quote.status == INVALID:
                return MUTED
            if key in {"price", "pct", "change"}:
                return _pct_color(quote.pct)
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
        if role == Qt.FontRole:
            if key == "status" and quote.status_label in {"涨停", "跌停"}:
                font = QFont()
                font.setBold(True)
                return font
            return None
        if role == Qt.ToolTipRole:
            if key == "pct" and quote.pct is None:
                if quote.status == SUSPENDED:
                    return "停牌：涨跌幅不可算，显示「—」（现价 0 套公式会得 −100%，那是错的）"
                return "无效：源端返回为空或字段不全，不参与任何统计"
            if key == "status":
                up = quote.up_limit
                down = quote.down_limit
                return (f"源端状态码 {quote.status_code or '—'} · 数据源 {quote.source}\n"
                        f"涨停价 {up if up is not None else '—'} / "
                        f"跌停价 {down if down is not None else '—'}"
                        f"（幅度 {quote.ratio * 100:.0f}%，按板块不按 ST 特判）")
            if key == "amount":
                return "成交额（源端元 → 亿元）"
            if key == "volume":
                return "成交量（源端股 ÷ 1e6 = 万手）"
            if key in {"l1_name", "l2_name", "l3_name"}:
                return "申万行业归属（来自本地映射表，零请求；只做展示与筛选）"
            if key == "code":
                return f"{quote.code} · {board_name(quote.code)} · 数据时间 {quote.stamp or '—'}"
            return None
        return None


# ---------------------------------------------------------------- 线程
class QuoteRefreshWorker(QObject):
    """全市场抓取 + 申万回填 + **快照落库**，整体跑在 QThread 里。

    为什么落库也放进这个线程：写 5581 行实测几十毫秒，放在主线程会让刷新完成的那一帧
    卡一下；更重要的是**写库失败不能影响取数结果** —— 两者在同一个 try 里，
    落库的异常由 `QuoteStore.save_snapshot` 自己吞掉（返回 `SaveResult`），
    这里只负责把结果原样带回主线程。

    `QuoteStore` 实例可以跨线程传：它不持有连接，每次操作开新连接（见 `core/quote_store.py`）。
    """

    done = Signal(dict)
    failed = Signal(str)
    progress = Signal(int, int, float)      # 已完成批数 / 总批数 / 已用秒数

    def __init__(self, codes: list[str], store: QuoteStore) -> None:
        super().__init__()
        self._codes = list(codes)
        self._store = store

    def run(self) -> None:
        try:
            snapshot = QuoteClient().fetch_all(self._codes, on_progress=self._on_batch)
            attach_sw(snapshot.quotes)      # 本地 CSV，零请求（5581 只约 114ms）
            if snapshot.all_failed or not snapshot.quotes:
                # 绝不写库：用 5581 行 INVALID 覆盖上一份可用快照是不可逆的损失
                result = SaveResult(ok=False, rows=0, elapsed_ms=0,
                                    error="全部批次失败，未写库")
            else:
                result = self._store.save_snapshot(snapshot, trigger="manual")
            self.done.emit({"snapshot": snapshot, "save": result})
        except Exception as exc:  # noqa: BLE001 —— 线程里抛异常没人接，必须自己兜住
            log.exception("全市场实时行情刷新失败")
            self.failed.emit(str(exc))

    def _on_batch(self, done: int, total: int, elapsed: float) -> None:
        self.progress.emit(done, total, elapsed)


class RetryWorker(QObject):
    """「重试无效」：只补那些上次没拿到数据的代码（`fetch_codes`，一次请求）。

    只补这些代码而不是重跑全市场：用户点「重试」是因为 500 只失败，不是想再等 4 秒。
    """

    done = Signal(list)        # list[StockQuote]
    failed = Signal(str)

    def __init__(self, codes: list[str]) -> None:
        super().__init__()
        self._codes = list(codes)

    def run(self) -> None:
        try:
            quotes = QuoteClient().fetch_codes(self._codes)
            attach_sw(quotes)
            self.done.emit(quotes)
        except Exception as exc:  # noqa: BLE001
            log.exception("重试无效个股失败")
            self.failed.emit(str(exc))


# ---------------------------------------------------------------- 页面
def default_store() -> QuoteStore:
    """生产路径的快照库：`data/quote.db`。

    单独抽成一个函数只为一件事：`scripts/selfcheck.py` 要离线构造本页，
    必须把库换成临时文件，否则会读到（或写脏）用户的真实快照库。
    自检用 `ui.swquote_page.default_store = lambda: QuoteStore(tmp)` 替换它，
    与 `core.store` 那边替换单例是同一种做法。
    """
    return QuoteStore()


class SwQuotePage(StrategyPageMixin, TablePage):
    """全市场个股实时行情。复用 `TablePage` 的排序 / 分页 / 后台线程 / 折叠面板。"""

    PAGE_SIZES = ["50", "100", "200", "500", "全部"]
    HINT_LIMIT = HINT_LIMIT
    DEFAULT_SORT = "pct"
    DEFAULT_SORT_ATTR = "pct"
    SORT_ATTR = SORT_ATTR
    COL_KEYS = list(DEFAULT_KEYS)
    EMPTY_STAT = EMPTY_TEXT
    ROW_UNIT = ROW_UNIT

    def __init__(self, store: QuoteStore | None = None) -> None:
        """`store` 只为自检注入临时库用；生产路径 `SwQuotePage()` 走 `default_store()`。"""
        super().__init__()
        self._init_page_state()
        self._init_strategy("swquote", SWQUOTE_ADAPTER)
        self._store = store if store is not None else default_store()
        self._snapshot: Snapshot | None = None
        self._quotes: list[StockQuote] = []
        self._summary = MarketSummary()
        self._visible_keys: list[str] = list(DEFAULT_KEYS)
        self._t0 = 0.0
        self._batch_done = 0
        self._batch_total = 0
        self._fx: QGraphicsOpacityEffect | None = None
        self._col_actions: dict[str, QAction] = {}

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

        # 300ms 防抖：搜索框每敲一个字就重算 5581 行会让输入发涩（docs/18 §3.4）
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._apply_filters)

        # 「已用 3.1s」的节拍器：12 批之间约 0.33s，光等批次回调数字会一顿一顿地跳
        self._tick = QTimer(self)
        self._tick.setInterval(TICK_MS)
        self._tick.timeout.connect(self._on_tick)

        # F5 = 刷新（**仍是手动触发，不是定时器**）
        self._f5 = QShortcut(QKeySequence(Qt.Key_F5), self)
        self._f5.setContext(Qt.WindowShortcut)
        self._f5.activated.connect(self.refresh)

        # Ctrl+F = 聚焦搜索框
        self._find = QShortcut(QKeySequence("Ctrl+F"), self)
        self._find.setContext(Qt.WindowShortcut)
        self._find.activated.connect(self.focus_search)

        self._wire_signals()
        self._fill_industry_options()
        self._reset_overview()
        self._apply_columns()
        self._restore()

        # Esc 清空搜索：**只挂在搜索框上**（WidgetShortcut 只在焦点落在该控件时生效），
        # 否则 Esc 会在任何时候清掉用户刚打的字。必须持有引用，否则包装对象被回收后静默失效。
        self._esc = QShortcut(QKeySequence(Qt.Key_Escape), self.ed_search)
        self._esc.setContext(Qt.WidgetShortcut)
        self._esc.activated.connect(self.clear_search)
        # 空库时 _restore() 提前返回也要把已保存策略链的状态明示出来
        self._update_strategy_ui()

    # ---------------- 界面构建 ----------------
    def _build_top(self) -> QWidget:
        """① 工具条 + ② 概览条 + ③ 筛选条，三行同属一个可折叠面板。"""
        box = QFrame()
        box.setObjectName("panel")
        outer = QVBoxLayout(box)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        # ① 工具条
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        title = QLabel("全市场个股")
        title.setObjectName("panelTitle")
        row1.addWidget(title)
        row1.addSpacing(10)

        self.btn_refresh = QPushButton("⟳ 刷新全市场")
        self.btn_refresh.setObjectName("primary")
        self.btn_refresh.setToolTip(
            "拉取全市场 5581 只 A 股的实时快照：12 批串行 / 约 4 秒 / 零 token\n"
            "只手动触发，不做定时器、不做自动轮询\n"
            "成功后会写一份快照到 data/quote.db（独立库，与评分库零耦合）\n"
            "涨跌幅一律用源端昨收现算，停牌与无效个股不参与任何统计"
        )
        row1.addWidget(self.btn_refresh)

        self.btn_retry = QPushButton("重试无效")
        self.btn_retry.setToolTip("只补上次没拿到数据的那部分（一次请求），不重跑全市场")
        self.btn_retry.setVisible(False)
        row1.addWidget(self.btn_retry)

        self.lb_time = QLabel("上次快照 —")
        self.lb_time.setObjectName("hint")
        self.lb_time.setToolTip("数据时间取自源端返回体，不是本机时钟")
        row1.addWidget(self.lb_time)

        self.lb_badge = QLabel("● 有效 0 / 无效 0")
        self.lb_badge.setObjectName("hint")
        row1.addWidget(self.lb_badge)

        self.lb_progress = QLabel("")
        self.lb_progress.setObjectName("hint")
        row1.addWidget(self.lb_progress)
        row1.addStretch(1)

        # 策略筛选入口放在顶部工具条（与【刷新】同一视觉层级，打开页面即可见）；
        # 状态标签独立于底部 lb_hint：刷新/补数提示覆盖 lb_hint 时不丢失效警示。
        row1.addWidget(self._make_strategy_state_label())
        row1.addWidget(self._make_strategy_button())
        row1.addSpacing(4)

        self.btn_cols = QPushButton("列 ▾")
        self.btn_cols.setToolTip("勾选可选列（昨收/振幅/成交量/涨跌停价/二三级行业）")
        self._build_column_menu()
        row1.addWidget(self.btn_cols)

        self.ed_search = QLineEdit()
        self.ed_search.setFixedWidth(184)
        self.ed_search.setPlaceholderText("代码/名称/行业")
        self.ed_search.setClearButtonEnabled(True)
        self.ed_search.setToolTip(
            "过滤当前快照（300ms 防抖，不重新取数）：\n"
            "· 代码子串（600000、023）\n"
            "· 名称子串（浦发、*ST）\n"
            "· 申万一/二/三级行业名（银行、股份制）\n"
            "Ctrl+F 聚焦 · Esc 清空"
        )
        row1.addWidget(self.ed_search)
        outer.addLayout(row1)

        # ② 概览条（**全市场口径，不随筛选变化** —— docs/18 R10）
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

        # ③ 筛选条
        row3 = QHBoxLayout()
        row3.setSpacing(8)

        self.cb_board = QComboBox()
        self.cb_board.setFixedWidth(86)
        for text, value in BOARD_FILTERS:
            self.cb_board.addItem(text, value)
        self.cb_board.setToolTip("按代码前缀判板块：主板 / 300·301 创业板 / 688·689 科创板 / 8·4·920 北交所")
        row3.addWidget(self._label("板块"))
        row3.addWidget(self.cb_board)

        self.cb_status = QComboBox()
        self.cb_status.setFixedWidth(84)
        for text, value in STATUS_FILTERS:
            self.cb_status.addItem(text, value)
        self.cb_status.setToolTip(
            "「正常」= 有效且未触板；涨停/跌停/停牌/无效各自单列\n"
            "停牌与无效没有涨跌幅，任何涨跌幅条件都不会命中它们"
        )
        row3.addWidget(self._label("状态"))
        row3.addWidget(self.cb_status)

        self.cb_pct = QComboBox()
        self.cb_pct.setFixedWidth(84)
        for text, mode in PCT_FILTERS:
            self.cb_pct.addItem(text, mode)
        self.cb_pct.setToolTip("涨跌幅条件（只对有效个股成立；停牌/无效恒不命中）")
        row3.addWidget(self._label("涨跌幅"))
        row3.addWidget(self.cb_pct)

        self.sp_pct_lo = QDoubleSpinBox()
        self.sp_pct_hi = QDoubleSpinBox()
        for spin, value in ((self.sp_pct_lo, -5.0), (self.sp_pct_hi, 5.0)):
            spin.setRange(-30.0, 30.0)
            spin.setDecimals(2)
            spin.setSingleStep(0.5)
            spin.setSuffix(" %")
            spin.setFixedWidth(76)
            spin.setValue(value)
            spin.setVisible(False)      # 「自定义」才出现，省掉常驻的 160px
            row3.addWidget(spin)

        self.ed_price_lo = QLineEdit()
        self.ed_price_hi = QLineEdit()
        row3.addWidget(self._label("价格"))
        for edit, holder in ((self.ed_price_lo, "最低"), (self.ed_price_hi, "最高")):
            edit.setFixedWidth(58)
            edit.setPlaceholderText(holder)
            edit.setToolTip("价格区间，任一可空；非法输入忽略（不弹窗、不阻断筛选）")
            row3.addWidget(edit)

        self.sp_amount = QDoubleSpinBox()
        self.sp_amount.setRange(0.0, 50000.0)
        self.sp_amount.setDecimals(2)
        self.sp_amount.setSingleStep(1.0)
        self.sp_amount.setSuffix(" 亿")
        self.sp_amount.setFixedWidth(92)
        self.sp_amount.setToolTip("成交额下限（亿元）。停牌股成交额≈0，会被自然排除")
        row3.addWidget(self._label("成交额≥"))
        row3.addWidget(self.sp_amount)

        self.cb_l1 = QComboBox()
        self.cb_l1.setFixedWidth(96)
        self.cb_l1.setToolTip("申万一级行业（本地映射表，零请求）")
        self.cb_l2 = QComboBox()
        self.cb_l2.setFixedWidth(112)
        self.cb_l2.setToolTip(
            "申万二级行业，随一级联动（选一级时二级复位为「全部」）\n"
            "重名二级在「全部一级」下合并成一项：这里按**二级名**过滤"
        )
        row3.addWidget(self._label("行业"))
        row3.addWidget(self.cb_l1)
        row3.addWidget(self.cb_l2)

        row3.addStretch(1)
        self.btn_clear_filter = QPushButton("清空")
        self.btn_clear_filter.setToolTip("复位全部筛选条件与搜索词（快捷）")
        row3.addWidget(self.btn_clear_filter)
        outer.addLayout(row3)

        outer.addStretch(1)
        return box

    def _build_column_menu(self) -> None:
        """「列▾」菜单：只放 7 个可选列。默认全关（首屏 11 列，不横向滚动）。"""
        menu = QMenu(self.btn_cols)
        for key in OPTIONAL_KEYS:
            action = QAction(COL_TITLE[key], menu)
            action.setCheckable(True)
            action.setChecked(False)
            action.toggled.connect(self._on_column_toggled)
            menu.addAction(action)
            self._col_actions[key] = action
        self.btn_cols.setMenu(menu)

    def _build_output(self) -> QWidget:
        """④ 表标题 + 表格 + 分页，⑤ 分页条与⑥提示行同属一个面板。"""
        box = QFrame()
        box.setObjectName("panel")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        self.lb_stat = QLabel(EMPTY_TEXT)
        self.lb_stat.setObjectName("hint")
        self.btn_fold = QPushButton("收起面板")
        self.btn_fold.setObjectName("foldBtn")
        self.btn_fold.setCursor(Qt.PointingHandCursor)
        self.btn_fold.setToolTip("收起上方筛选面板，把高度全给表格（也可双击分隔条）")
        head.addWidget(self.lb_stat)
        head.addWidget(self.btn_fold)
        head.addStretch(1)

        self.cb_sort = QComboBox()
        self.cb_order = QComboBox()
        self.cb_order.addItems(["降序", "升序"])
        self.cb_page = QComboBox()
        self.cb_page.addItems(self.PAGE_SIZES)
        self.cb_page.setCurrentText("200")      # docs/18：默认 200 行/页
        self.page_combo = self.cb_page          # 基类按它算每页条数

        self.btn_export = QPushButton("导出 CSV")
        self.btn_export.setToolTip("导出**当前筛选 + 当前排序**的全量（不是当前页），列按当前可见列")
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

        self.model = QuoteModel()
        self.table = self._make_table(self.model)
        self.table.setToolTip("双击查看个股快照详情 · 右键复制代码 · 点表头排序（缺失值恒置底）")
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        for index, key in enumerate(self._visible_keys):
            self.table.setColumnWidth(index, COL_WIDTH.get(key, 90))

        # 三种状态各占一页：空态（未刷新）/ 无匹配（有快照但条件太严）/ 表格
        self.empty_box, self.empty_btn = self._build_state(
            EMPTY_TEXT, "刷新全市场", self.refresh,
            tip="12 批串行 · 约 4 秒 · 成功后会写一份快照到 data/quote.db",
        )
        self.no_match_box, self.no_match_btn = self._build_state(
            f"{NO_MATCH_TEXT} · 当前条件：—", "清空条件", self.clear_filters,
            tip="条件彼此 AND，去掉其中最严的一条通常就能命中",
        )
        self.lb_no_match = self.no_match_box.findChild(QLabel, "stateText")

        self.stack = QStackedWidget()
        self.stack.addWidget(self.table)         # 0
        self.stack.addWidget(self.empty_box)     # 1
        self.stack.addWidget(self.no_match_box)  # 2
        self.stack.setCurrentIndex(1)
        layout.addWidget(self.stack, 1)

        hint_row = QHBoxLayout()
        hint_row.setSpacing(8)
        self.lb_hint = QLabel(EMPTY_TEXT)
        self.lb_hint.setObjectName("hint")
        # 异常串可达数百字符，必须隔离 sizeHint，否则会顶宽整个面板
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        self.lb_hint.setWordWrap(False)
        hint_row.addWidget(self.lb_hint, 1)
        layout.addLayout(hint_row)
        return box

    def _build_state(self, text: str, button_text: str, slot,
                     tip: str = "") -> tuple[QWidget, QPushButton]:
        """居中提示 + 一个按钮（空态/无匹配态共用）。标签名固定为 `stateText`。"""
        box = QWidget()
        outer = QVBoxLayout(box)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)
        outer.addStretch(1)
        label = QLabel(text)
        label.setObjectName("stateText")
        label.setAlignment(Qt.AlignCenter)
        label.setWordWrap(True)
        outer.addWidget(label)
        row = QHBoxLayout()
        row.addStretch(1)
        button = QPushButton(button_text)
        if tip:
            button.setToolTip(tip)
            label.setToolTip(tip)
        button.clicked.connect(lambda _checked=False: slot())
        row.addWidget(button)
        row.addStretch(1)
        outer.addLayout(row)
        outer.addStretch(1)
        return box, button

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
        从 −1 推到 0 并发出 `currentIndexChanged`，那一刻 `self.model` / `self.lb_page`
        还不存在，槽里直接 AttributeError。
        """
        self.btn_refresh.clicked.connect(lambda _checked=False: self.refresh())
        self.btn_retry.clicked.connect(lambda _checked=False: self.retry_invalid())
        self.btn_fold.clicked.connect(lambda _checked=False: self.toggle_panel_fold())
        self.btn_export.clicked.connect(lambda _checked=False: self.export_csv())
        self.btn_prev.clicked.connect(lambda: self._flip_page(-1))
        self.btn_next.clicked.connect(lambda: self._flip_page(1))
        self.btn_clear_filter.clicked.connect(lambda _checked=False: self.clear_filters())

        self.ed_search.textChanged.connect(self._on_search_changed)
        self.ed_price_lo.textChanged.connect(self._on_search_changed)
        self.ed_price_hi.textChanged.connect(self._on_search_changed)
        self.cb_board.currentIndexChanged.connect(self._apply_filters_soon)
        self.cb_status.currentIndexChanged.connect(self._apply_filters_soon)
        self.cb_pct.currentIndexChanged.connect(self._on_pct_mode_changed)
        self.sp_pct_lo.valueChanged.connect(self._apply_filters_soon)
        self.sp_pct_hi.valueChanged.connect(self._apply_filters_soon)
        self.sp_amount.valueChanged.connect(self._apply_filters_soon)
        self.cb_l1.currentIndexChanged.connect(self._on_l1_changed)
        self.cb_l2.currentIndexChanged.connect(self._apply_filters_soon)
        self.cb_sort.currentIndexChanged.connect(self._on_sort_changed)
        self.cb_order.currentIndexChanged.connect(self._on_sort_changed)
        self.cb_page.currentIndexChanged.connect(lambda _index: self._render_page(reset=True))
        self.table.doubleClicked.connect(self._on_row_double)
        self.table.customContextMenuRequested.connect(self._on_context_menu)

    # ---------------- 列显隐 ----------------
    def _compose_visible_keys(self) -> list[str]:
        """按 COLUMNS 的原始顺序拼出可见列（勾选顺序不影响列序）。"""
        keys: list[str] = []
        for key, _title, _width, always in COLUMNS:
            if always or (key in self._col_actions and self._col_actions[key].isChecked()):
                keys.append(key)
        return keys

    def _on_column_toggled(self, _checked: bool) -> None:
        self._apply_columns()

    def _apply_columns(self) -> None:
        """把可见列同步到 模型 / 表宽 / `COL_KEYS` / 排序下拉。

        `COL_KEYS` 必须跟着变：基类 `_on_header_clicked(section)` 直接用
        `self.COL_KEYS[section]` 反查列键，不同步就会"点第 8 列按第 6 列排序"。
        """
        keys = self._compose_visible_keys()
        self._visible_keys = keys
        self.COL_KEYS = list(keys)
        self.model.set_columns(keys)
        for index, key in enumerate(keys):
            self.table.setColumnWidth(index, COL_WIDTH.get(key, 90))
        self._rebuild_sort_combo()
        self._refresh_view(reset_page=False)

    def _rebuild_sort_combo(self) -> None:
        """排序下拉只放当前可见列：列键不可见的排序项会让用户找不到自己选了什么。"""
        self.cb_sort.blockSignals(True)
        self.cb_sort.clear()
        for key in self._visible_keys:
            self.cb_sort.addItem(COL_TITLE.get(key, key), key)
        if self._sort_key not in self._visible_keys:
            self._sort_key = self.DEFAULT_SORT
            self._sort_desc = True
        index = self.cb_sort.findData(self._sort_key)
        self.cb_sort.setCurrentIndex(max(index, 0))
        self.cb_sort.blockSignals(False)

        self.cb_order.blockSignals(True)
        self.cb_order.setCurrentIndex(0 if self._sort_desc else 1)
        self.cb_order.blockSignals(False)

    # ---------------- 行业下拉 ----------------
    def _fill_industry_options(self) -> None:
        """一级 31 项 + 二级联动。**零请求**，全部来自本地 `sw_l2_map.csv`。

        二级按**名字**过滤（`StockQuote` 只带 `l2_name`）。重名二级在「全部一级」下
        合并成一项 —— 选中它等于选中所有同名二级；先选一级这个歧义就消失了。
        """
        try:
            sw = get_map()
            l1_options = sw.l1_options()
            catalog = sw.catalog()
        except Exception as exc:  # noqa: BLE001 —— 映射表坏了只该让行业筛选变灰
            log.exception("读取申万映射表失败，行业筛选不可用")
            self._hint(f"申万映射表不可用 · {friendly_error(str(exc))} · 行业筛选已禁用")
            l1_options, catalog = [], []

        self.cb_l1.blockSignals(True)
        self.cb_l1.clear()
        self.cb_l1.addItem("全部", "")
        for name, code in l1_options:
            self.cb_l1.addItem(name, code)
        self.cb_l1.blockSignals(False)
        self._catalog = catalog
        self._sync_l2_options("")
        self.cb_l1.setEnabled(bool(l1_options))
        self.cb_l2.setEnabled(bool(l1_options))

    def _sync_l2_options(self, l1_code: str) -> None:
        """重建二级下拉并把选择复位为「全部」。选一级时二级必须复位 ——
        否则会留下「一级=银行、二级=乘用车」这种零命中的组合（docs/17 §4.4 踩过）。"""
        names: list[str] = []
        for item in self._catalog:
            if l1_code and item["l1_code"] != l1_code:
                continue
            name = str(item.get("l2_name") or "").strip()
            if name and name not in names:
                names.append(name)
        self.cb_l2.blockSignals(True)
        self.cb_l2.clear()
        self.cb_l2.addItem("全部", "")
        for name in names:
            self.cb_l2.addItem(name, name)
        self.cb_l2.blockSignals(False)

    def _on_l1_changed(self, _index: int) -> None:
        self._sync_l2_options(str(self.cb_l1.currentData() or ""))
        self._apply_filters()

    # ---------------- 筛选 / 排序 ----------------
    def _on_search_changed(self, _text: str) -> None:
        self._search_timer.start()

    def _apply_filters_soon(self, *_args) -> None:
        """下拉/数值框用同一个防抖入口：一次操作可能连发多个信号，
        即时重算会把 5581 行筛好几次。300ms 后合并成一次。"""
        self._search_timer.start()

    def _on_pct_mode_changed(self, _index: int) -> None:
        custom = str(self.cb_pct.currentData() or "") == "custom"
        self.sp_pct_lo.setVisible(custom)
        self.sp_pct_hi.setVisible(custom)
        self._apply_filters()

    def _build_criteria(self) -> ScreenCriteria:
        """把控件读数拼成条件对象。**非法输入走"忽略"，不弹窗不阻断**。"""
        board_index = self.cb_board.currentIndex()
        status_index = self.cb_status.currentIndex()
        l1_index = self.cb_l1.currentIndex()
        l2_index = self.cb_l2.currentIndex()
        criteria = ScreenCriteria(
            text=self.ed_search.text().strip(),
            board=str(self.cb_board.currentData() or ""),
            board_text=self.cb_board.currentText() if board_index > 0 else "",
            status=str(self.cb_status.currentData() or ""),
            status_text=self.cb_status.currentText() if status_index > 0 else "",
            pct_mode=str(self.cb_pct.currentData() or ""),
            price_lo=_parse_float(self.ed_price_lo.text()),
            price_hi=_parse_float(self.ed_price_hi.text()),
            amount_min_yi=float(self.sp_amount.value()),
            l1_code=str(self.cb_l1.currentData() or ""),
            l1_text=self.cb_l1.currentText() if l1_index > 0 else "",
            l2_name=str(self.cb_l2.currentData() or ""),
            l2_text=self.cb_l2.currentText() if l2_index > 0 else "",
        )
        if criteria.pct_mode in PCT_BOUNDS:
            low, high = PCT_BOUNDS[criteria.pct_mode]
            criteria.pct_lo = low
            criteria.pct_hi = high
            criteria.pct_text = PCT_LABELS[criteria.pct_mode]
        elif criteria.pct_mode == "custom":
            first = float(self.sp_pct_lo.value())
            second = float(self.sp_pct_hi.value())
            # 两个框写反了不算错：按区间语义取小/大（用户想表达的显然是这段区间）
            low, high = (first, second) if first <= second else (second, first)
            criteria.pct_lo, criteria.pct_hi = low, high
            criteria.pct_text = f"涨跌幅 {_gtxt(low)}~{_gtxt(high)}%"
        return criteria

    def _apply_filters(self, reset_page: bool = True) -> None:
        """条件作用于同一份内存快照，**不重新取数**。

        结果 = 面板条件 → 本页策略链（`swquote`）；链自动生效，状态标签始终明示。
        """
        criteria = self._build_criteria()
        if criteria.is_noop():
            self._criteria = None
            base = list(self._rows_all)
        else:
            self._criteria = criteria
            base = [quote for quote in self._rows_all if criteria.match(quote)]
        self._rows_base = base
        result = self._apply_strategy(base)
        self._rows_filtered = list(result.rows)
        self._update_strategy_ui()
        self._refresh_view(reset_page=reset_page)

    def _recompute(self) -> None:
        """策略面板保存后回调：重新按「面板条件 × 策略链」计算（页码归 1）。"""
        self._apply_filters(reset_page=True)

    def clear_filters(self) -> None:
        """一键复位**全部**条件（含搜索词与价格区间）。**不动快照、不重新取数**。

        「全部」是字面意思：价格区间那两个 `QLineEdit` 也是六条件之一。
        漏掉它们的后果不是"少清一项"而是**把用户锁死**：价格 2000~3000 命中 0 时
        页面停在无匹配态，而唯一的自救按钮就是【清空条件】，按钮不清价格框
        就等于点了没反应，用户只能手工删两个输入框里的字。
        所以这份清单必须与 `_build_criteria()` 读取的控件**一一对应**。
        """
        widgets = (self.cb_board, self.cb_status, self.cb_pct, self.cb_l1, self.cb_l2,
                   self.sp_amount, self.sp_pct_lo, self.sp_pct_hi,
                   self.ed_price_lo, self.ed_price_hi)
        for widget in widgets:
            widget.blockSignals(True)
        for combo in (self.cb_board, self.cb_status, self.cb_pct, self.cb_l1, self.cb_l2):
            combo.setCurrentIndex(0)
        self.sp_amount.setValue(0.0)
        self.sp_pct_lo.setValue(-5.0)
        self.sp_pct_hi.setValue(5.0)
        # QLineEdit 没有 setValue，只能 clear()；放在 blockSignals 区间内，
        # 免得多发一次 textChanged 去撞 300ms 防抖
        for edit in (self.ed_price_lo, self.ed_price_hi):
            edit.clear()
        for widget in widgets:
            widget.blockSignals(False)
        self.ed_search.clear()                 # 会触发一次防抖，下面再立即算一遍
        self._sync_l2_options("")
        self.sp_pct_lo.setVisible(False)
        self.sp_pct_hi.setVisible(False)
        self._search_timer.stop()
        steps_n, was_enabled = self._disable_strategy_on_reset()
        self._apply_filters(reset_page=True)
        tail = " · 策略筛选已置为未生效（步骤保留）" if (steps_n and was_enabled) else ""
        self._say(f"已清空全部筛选条件{tail}")

    def clear_search(self) -> None:
        """Esc：只清搜索词（其余条件保留）。"""
        if not self.ed_search.text():
            return
        self.ed_search.clear()
        self._search_timer.stop()
        self._apply_filters(reset_page=True)

    def focus_search(self) -> None:
        self.ed_search.setFocus(Qt.ShortcutFocusReason)
        self.ed_search.selectAll()

    def _on_sort_changed(self) -> None:
        super()._on_sort_changed()
        self._say_context()

    def _on_header_clicked(self, section: int) -> None:
        super()._on_header_clicked(section)
        self._say_context()

    def _default_desc(self, key: str) -> bool:
        """换列时该列的默认方向：文本升序（找人），数值降序（找最大）。"""
        return key not in TEXT_SORT_KEYS

    def _rebuild_rows(self) -> None:
        """快照变化后重建行集合。**保留筛选条件与页码**（docs/18 R8：用户在翻第 15 页）。"""
        self._rows_all = list(self._quotes)
        self._apply_filters(reset_page=False)

    # ---------------- 渲染 ----------------
    def _render_page(self, reset: bool = False) -> None:
        """基类渲染完再补两件事：表标题带条件摘要、状态区选对那一页。"""
        super()._render_page(reset=reset)
        if not hasattr(self, "stack"):
            return
        self._sync_stat()
        self._sync_state_view()

    def _sync_stat(self) -> None:
        """④ 表标题：`命中 71 / 5581 只 · 筛选：创业板 · 涨跌幅≥5% · 价格 5~20`。

        命中数留在离表格最近的位置（状态栏只说"按什么筛的"），
        避免同一个数字在一屏里出现三处。
        """
        total = len(self._rows_all)
        hits = len(self._rows_filtered)
        if not total:
            self.lb_stat.setText(EMPTY_TEXT)
            self.lb_stat.setToolTip(EMPTY_TEXT)
            return
        res = self._chain_result
        chain_active = bool(res is not None and res.active)
        if self._criteria is None:
            text = f"共 {total} {ROW_UNIT}"
            tip = ""
        else:
            text = f"命中 {hits} / {total} {ROW_UNIT} · 筛选：{self._criteria.label()}"
            tip = self._criteria.label()
        if chain_active and res is not None:
            chain_text = res.chain_text()
            text += f" · {chain_text}"
            tip = f"{tip} · {chain_text}" if tip else chain_text
        self.lb_stat.setText(clip(text, 150))
        self.lb_stat.setToolTip(tip)

    def _sync_state_view(self) -> None:
        """空态 / 无匹配态 / 表格 三选一。两种空态的**文案必须不同**（docs/18 R7）：
        命不中时若显示「暂无数据」，用户会以为没刷新，于是白等一次 4 秒。"""
        if not self._rows_all:
            self.stack.setCurrentWidget(self.empty_box)
            return
        if not self._rows_filtered:
            base_n = len(self._rows_base)
            res = self._chain_result
            if base_n > 0 and res is not None and res.active:
                extra = (f"（{res.invalid} 步失效已跳过）" if res.invalid else "")
                msg = (f"{NO_MATCH_TEXT} · 面板条件命中 {base_n} 只 · "
                       f"策略筛选后为 0{extra}")
                self.lb_no_match.setText(clip(msg, 200))
            else:
                condition = self._criteria.label() if self._criteria is not None else "—"
                self.lb_no_match.setText(clip(f"{NO_MATCH_TEXT} · 当前条件：{condition}", 200))
            self.stack.setCurrentWidget(self.no_match_box)
            return
        self.stack.setCurrentWidget(self.table)

    def _say_context(self) -> None:
        """状态栏常驻「这批是几只、按什么排序、能做什么」。"""
        arrow = "↓" if self._sort_desc else "↑"
        title = self.cb_sort.currentText() or "—"
        total = len(self._rows_all)
        if not total:
            self._say("点【刷新全市场】加载 5581 只 A 股实时快照 · 12 批 · 约 4 秒")
            return
        hits = len(self._rows_filtered)
        prefix = f"共 {total} 只" if hits == total else f"命中 {hits} / {total} 只"
        self._say(f"{prefix} · 排序：{title}{arrow} · 双击查看详情 · F5 刷新")

    def _paint(self, widget: QWidget, object_name: str) -> None:
        """换 objectName 触发 QSS 重绘（Qt 不会自动重新套样式）。"""
        if widget.objectName() == object_name:
            return
        widget.setObjectName(object_name)
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    # ---------------- 顶部状态 ----------------
    def _counts(self) -> dict[str, int]:
        """三态计数（`valid` = VALID + SUSPENDED，与 `Snapshot.counts()` 同口径）。"""
        valid = suspended = invalid = 0
        for quote in self._quotes:
            if quote.status == INVALID:
                invalid += 1
            elif quote.status == SUSPENDED:
                suspended += 1
                valid += 1
            else:
                valid += 1
        return {"valid": valid, "suspended": suspended, "invalid": invalid}

    def _update_time(self, snapshot: Snapshot | None, *, restored: bool = False,
                     lagging: bool = False) -> None:
        """时间戳 + 新鲜度警示。

        * `restored=True`（启动从库里恢复）：前缀「上次快照」，非当日转橙 +「非当日」；
        * `lagging=True`（这次刷新全失败）：前缀仍是「数据时间」，但补「可能已滞后」
          —— 否则用户会以为屏幕上的是刚拉回来的。
        """
        prefix = "上次快照" if restored else "数据时间"
        if snapshot is None or not snapshot.data_date:
            text = f"{prefix} —" + (" · 可能已滞后" if lagging else "")
            self.lb_time.setText(text)
            self._paint(self.lb_time, "warnHint" if (lagging or restored) else "hint")
            return
        same_day = snapshot.data_date == today_iso()
        stamp = (snapshot.data_time if same_day
                 else f"{snapshot.data_date[5:]} {snapshot.data_time}".strip())
        text = f"{prefix} {stamp or '—'}"
        if lagging:
            text += " · 可能已滞后"
        if not same_day:
            text += " · 非当日"
        warn = lagging or snapshot.is_stale
        self.lb_time.setToolTip(
            "源端返回的日期不是今天，或最近一次刷新失败：\n"
            "可能是盘前（尚未开盘）、源端缓存，或网络问题导致屏幕上是旧快照。\n"
            "这份数据仍可用，但不要当作实时行情做判断。"
            if warn else
            "数据时间取自源端返回体的日期 + 时间字段，不是本机时钟"
        )
        self.lb_time.setText(text)
        self._paint(self.lb_time, "warnHint" if warn else "hint")

    def _update_badge(self, batch_text: str = "") -> None:
        counts = self._counts()
        self.lb_badge.setText(f"● 有效 {counts['valid']} / 无效 {counts['invalid']}")
        self._paint(self.lb_badge, "warnHint" if counts["invalid"] else "hint")
        detail = (f"有效 {counts['valid']}（含停牌 {counts['suspended']}） / "
                  f"无效 {counts['invalid']}")
        if batch_text:
            detail += f"\n{batch_text}"
        self.lb_badge.setToolTip(
            detail + "\n无效 = 源端空串或字段不全；不参与任何统计、不进行业成分数"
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

    def _update_overview(self) -> None:
        """② 概览条：**全市场口径**，筛选只改表标题的命中数，不改这里（docs/18 R10）。"""
        summary = self._summary
        self._set_stat(self.lb_up, "上涨", f"{summary.up}▲", UP_HEX)
        self._set_stat(self.lb_down, "下跌", f"{summary.down}▼", DOWN_HEX)
        self._set_stat(self.lb_flat, "平盘", f"{summary.flat}—", FLAT_HEX)
        self._set_stat(self.lb_susp, "停牌", f"{summary.suspended}⏸", MUTED_HEX)
        self._set_stat(self.lb_limit_up, "涨停", f"{summary.limit_up}▲", UP_HEX)
        self._set_stat(self.lb_limit_down, "跌停", f"{summary.limit_down}▼", DOWN_HEX)
        self._set_stat(self.lb_amount, "总成交", fmt_total_amount(summary.amount), FLAT_HEX)

    def _paint_hint(self, name: str = "hint") -> None:
        """提示行配色：`hint` 灰（结论）/ `warnHint` 橙（部分失败、数据可能滞后）/
        `errorHint` 红（整轮失败）。三种语气对应三种该做的事，混用会让人分不清
        「要不要重试」和「能不能继续用」。"""
        self._paint(self.lb_hint, name)

    # ---------------- 启动恢复 ----------------
    def _restore(self) -> None:
        """从 `data/quote.db` 捞上一份快照。**落库的全部价值就在这一步**：
        打开页面先看到数据，而不是一张空表等 4 秒。

        读不到（首次使用/库被删）就走空态；读出来的行 `pct` 仍由 property 现算
        （库里没有 pct 列），状态栏明确标「上次快照」。
        """
        loaded = self._store.load_latest()
        if loaded is None or not loaded.quotes:
            self._hint("点【刷新全市场】加载 5581 只 A 股实时快照 · 12 批 · 约 4 秒")
            self._say_context()
            return
        snapshot = Snapshot(
            quotes=list(loaded.quotes),
            batch_total=0, batch_ok=0, batch_failed=0, elapsed=0.0,
            data_date=loaded.data_date, data_time=loaded.data_time,
            source=loaded.source or "db",
        )
        self.apply_snapshot(snapshot, restored=True)
        self._hint(
            f"已加载上次快照（{loaded.captured_at or '—'} 写入 · {loaded.total} 只）"
            " · 点【刷新全市场】更新"
        )
        self._say(f"已加载上次快照 · {loaded.total} 只 · 点刷新更新（落库在 data/quote.db）")

    # ---------------- 快照落地 ----------------
    def apply_snapshot(self, snapshot: Snapshot, *, restored: bool = False) -> None:
        """把一份（已回填申万的）快照装进页面：刷新完成、启动恢复、自检注入共用一条路径。

        **保持筛选条件、排序键与页码**（docs/18 R8）：用户可能正停在第 15 页看某只票，
        刷新后强行回第 1 页等于让他重新找一遍；排名变化由时间戳提示，不由跳页提示。
        """
        self._snapshot = snapshot
        self._quotes = list(snapshot.quotes)
        self._summary = build_summary(self._quotes)
        self._update_time(snapshot, restored=restored)
        self._update_badge()
        self._update_overview()
        self._rebuild_rows()
        self._say_context()
        self._reset_retry()

    def _reset_retry(self) -> None:
        codes = [quote.code for quote in self._quotes if quote.status == INVALID]
        self.btn_retry.setVisible(bool(codes))
        self.btn_retry.setEnabled(True)
        self.btn_retry.setToolTip(
            f"只补这 {len(codes)} 只（一次请求，不重跑全市场）" if codes
            else "没有无效个股"
        )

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
        self.btn_refresh.setText("⟳ 刷新中…")
        self.btn_retry.setVisible(False)
        self._batch_done = 0
        self._batch_total = max(1, math.ceil(len(codes) / BATCH_SIZE))
        self._t0 = time.perf_counter()
        self._set_progress(f"第 0/{self._batch_total} 批 · 已用 0.0s")
        self._tick.start()
        self._set_dim(True)
        self._paint_hint("hint")
        self._hint(f"正在拉取 {len(codes)} 只 A 股的实时快照 · "
                   f"{self._batch_total} 批串行，约 4 秒 · 完成后写入 data/quote.db…")
        self._say(f"刷新全市场实时行情 · {self._batch_total} 批")

        worker = QuoteRefreshWorker(codes, self._store)
        worker.progress.connect(self._on_batch)
        self._run_worker(worker, self._on_result, self._on_refresh_failed)

    def retry_invalid(self) -> None:
        """只补无效个股（`fetch_codes`，一次请求）。

        **补数后不写库**：这份合并快照的批次口径已经和日志对不上了，硬写会让
        `quote_refresh_log` 里的 batch_ok/batch_total 失去意义。下次整轮刷新会写入。
        """
        if self._busy:
            self._say("正在刷新中 · 等当前这轮结束")
            return
        codes = [quote.code for quote in self._quotes if quote.status == INVALID]
        if not codes:
            self._say("当前没有无效个股")
            self.btn_retry.setVisible(False)
            return
        self._emit_busy(True)
        self.btn_retry.setEnabled(False)
        self.btn_refresh.setEnabled(False)
        self._paint_hint("hint")
        self._hint(f"正在补 {len(codes)} 只（一次请求）…")
        self._run_worker(RetryWorker(codes), self._on_retry_done, self._on_refresh_failed)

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
        """刷新期间旧数据降透明度 0.55：让"这是上一版"看得见，而不是靠用户记。"""
        if on:
            if self._fx is None:
                self._fx = QGraphicsOpacityEffect(self.stack)
                self.stack.setGraphicsEffect(self._fx)
            self._fx.setOpacity(0.55)
            return
        self.stack.setGraphicsEffect(None)      # Qt 会顺带 delete 旧 effect
        self._fx = None

    def _finish_busy(self) -> None:
        self._tick.stop()
        self._emit_busy(False)
        self.btn_refresh.setEnabled(True)
        self.btn_refresh.setText("⟳ 刷新全市场")
        self.btn_retry.setEnabled(True)
        self._set_dim(False)
        self._set_progress("")

    def _on_result(self, res: dict) -> None:
        """刷新完成。**取数成功但落库失败时，数据照常展示**（落库是旁路）。"""
        self._finish_busy()
        snapshot: Snapshot = res["snapshot"]
        save: SaveResult = res["save"]

        if snapshot.all_failed:
            self._report_total_failure(snapshot)
            return

        self.apply_snapshot(snapshot)
        counts = self._counts()
        text = (f"刷新完成 · 耗时 {snapshot.elapsed:.1f}s · "
                f"数据时间 {snapshot.data_time or '—'} · "
                f"有效 {counts['valid']} / 无效 {counts['invalid']}")
        if save.ok:
            text += f" · 快照已落库 {save.rows} 行（{save.elapsed_ms}ms）"
        else:
            text += f" · 快照已更新，落库失败：{clip(save.error, 40)}"
        if snapshot.batch_failed:
            text += f" · {snapshot.batch_failed}/{snapshot.batch_total} 批失败 · 可点【重试无效】"
            self._paint_hint("warnHint")
            self._paint(self.lb_badge, "warnHint")
        else:
            self._paint_hint("hint")
        self._hint(text)
        self._say(text)
        log.info("刷新完成 · %s", text)

    def _report_total_failure(self, snapshot: Snapshot) -> None:
        """全批失败：**保留旧数据、不写库、不清表格**，时间戳转橙提示可能已滞后。"""
        detail = clip(snapshot.errors[0], 60) if snapshot.errors else "无更多信息"
        self._set_dim(False)
        if self._quotes:
            stamp = f"{self._snapshot.data_date} {self._snapshot.data_time}".strip() \
                if self._snapshot is not None else "—"
            self._update_time(self._snapshot, lagging=True)
            text = (f"刷新失败：{snapshot.batch_total} 批全部失败 · "
                    f"屏幕上是上一次的快照（{stamp}）· 数据可能已滞后，可点【刷新全市场】重试")
        else:
            self._update_time(None, lagging=True)
            text = ("刷新失败：全部批次都没拿到数据 · 检查网络后点【刷新全市场】重试"
                    f"（{detail}）")
        self._paint_hint("errorHint")
        self._hint(text)
        self._say(text)
        log.warning("刷新全部失败 · %s", detail)

    def _on_refresh_failed(self, msg: str) -> None:
        self._finish_busy()
        text = friendly_error(msg)
        self._paint_hint("errorHint")
        self._hint(f"刷新失败 · {text} · 旧数据保留，可点【刷新全市场】重试")
        self._say(f"刷新失败 · {text}")

    def _on_retry_done(self, quotes: list[StockQuote]) -> None:
        """补数合并：只替换同代码的行，其余行原样保留（含它们的行业回填）。"""
        self._finish_busy()
        fresh = {quote.code: quote for quote in quotes}
        before = sum(1 for quote in self._quotes if quote.status == INVALID)
        merged = [fresh.get(quote.code, quote) for quote in self._quotes]
        still = sum(1 for quote in merged if quote.status == INVALID)
        self._quotes = merged
        self._summary = build_summary(merged)
        self._update_badge()
        self._update_overview()
        self._rebuild_rows()
        self._reset_retry()
        self._paint_hint("warnHint" if still else "hint")
        text = (f"已补 {len(quotes)} 只 · 无效 {before} → {still}"
                " · 补数不写库（下次整轮刷新时写入）")
        self._hint(text)
        self._say(text)

    # ---------------- 行交互 ----------------
    def _on_row_double(self, index: QModelIndex) -> None:
        quote = self.model.row_at(index.row())
        if quote is None:
            return
        StockDialog(quote, self).exec()

    def _on_context_menu(self, pos) -> None:
        """右键：复制代码 / 复制整行（Tab 分隔，可直接粘进 Excel）。"""
        index = self.table.indexAt(pos)
        if not index.isValid():
            return
        quote = self.model.row_at(index.row())
        if quote is None:
            return
        menu = QMenu(self.table)
        act_code = menu.addAction("复制代码")
        act_row = menu.addAction("复制整行（Tab 分隔）")
        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen is act_code:
            QApplication.clipboard().setText(quote.code)
            self._say(f"已复制代码 {quote.code}")
        elif chosen is act_row:
            cells = [export_cell(quote, key) for key in self._visible_keys]
            QApplication.clipboard().setText("\t".join(cells))
            self._say(f"已复制整行 {quote.code} {quote.name}")

    # ---------------- 状态栏 ----------------
    def status_payload(self) -> dict:
        snapshot = self._snapshot
        snap_at = ""
        if snapshot is not None and snapshot.data_date:
            snap_at = f"{snapshot.data_date[5:]} {snapshot.data_time}".strip()
        criteria_text = self._criteria.label() if self._criteria is not None else ""
        res = self._chain_result
        if res is not None and res.active:
            chain_text = res.chain_text()
            criteria_text = f"{criteria_text} · {chain_text}" if criteria_text else chain_text
        return {
            "label": "行情",
            "unit": ROW_UNIT,
            "snap_at": snap_at,
            "rows": len(self._rows_all),
            "hits": len(self._rows_filtered),
            "criteria": criteria_text,
        }

    # ---------------- 导出 ----------------
    def export_csv(self, path: str | None = None) -> str:
        """导出**当前筛选 + 当前排序后的全量**（不是当前页），列按当前可见列。

        `path` 为空才弹保存对话框 —— 自检直接传临时路径，不弹窗、不阻塞。
        """
        if not self._rows_view:
            self._hint("当前没有可导出的行情 · 先点【刷新全市场】")
            return ""
        if not path:
            stamp = time.strftime("%Y%m%d_%H%M%S")
            path, _selected = QFileDialog.getSaveFileName(
                self, "导出 CSV", f"全市场实时行情_{stamp}.csv", "CSV 文件 (*.csv)",
            )
            if not path:
                return ""
        headers = [COL_TITLE.get(key, key) for key in self._visible_keys]
        # 去掉千分位：`1,521.50` 在 CSV 里会被引号包住，按逗号切列就整行错位
        rows = [
            [export_cell(quote, key) for key in self._visible_keys]
            for quote in self._rows_view
        ]
        try:
            self._write_csv(path, headers, rows)
        except OSError as exc:
            log.exception("导出全市场行情 CSV 失败 · %s", path)
            self._hint(f"导出失败 · {clip(str(exc), 40)}")
            return ""
        self._hint(f"已导出 {len(rows)} 行 → {path}")
        log.info("已导出全市场行情 CSV · %s 行 · %s", len(rows), path)
        return path

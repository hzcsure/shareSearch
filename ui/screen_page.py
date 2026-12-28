"""股票筛选页：以历史日线为证据，筛「最近 M 个交易日内突破/跌破 N 日收盘极值」的票。

与另外两页的分工（写在这里防止以后又长出一个重复页面）：

* `swquote`（全市场实时行情）= 看**此刻**谁涨谁跌；条件是「当下快照的横截面」；
* `daily`（历史日线）= 看**一只票**的时间序列；
* 本页 = 看**全市场在一段时间里的形态**，证据是历史日线，实时快照只作可选加一根。

三条交互硬约束（都来自实测耗时 4–34s）：

1. 改条件**不计算**，只把摘要条置橙；必须点【开始筛选】。否则拖一下 N 就卡 10 秒。
2. 进度分母是**交易日数**（取数阶段）而不是只数，否则取数那 3–20s 里进度长期 0%。
3. 同条件（纯历史）第二次点按钮直接复用内存结果，不发 SQL。

列宽合计 916px（12 列，含一级/二级两个行业列），窗口 1320 − 侧栏后视口约 989px，
所以默认列不出现横向滚动。加「二级行业」列时没有加总宽，而是把其余 11 列按实测
自然宽度（字宽 + 14px 内边距）收紧，把腾出的 100px 让给新列。
"""
from __future__ import annotations

import time
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QStyledItemDelegate,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from core.applog import get_logger
from core.screen_agg import (
    CSV_HEADERS,
    IndStat,
    IndustryStats,
    flat_rows,
    stats_csv_rows,
    stats_note,
    stats_tip,
)
from core.screen_cache import ScreenCache
from core.screen_engine import ScreenHit, ScreenResult
from core.screen_query import (
    AGG_FIRST,
    AGG_LABEL,
    AGG_RECENT,
    AGG_STRONG,
    DIR_HIGH,
    DIR_LOW,
    MAX_M,
    MAX_N,
    MIN_POOL,
    UNCLASSIFIED,
    ScreenCondition,
)
from core.strategy_filter import AdapterField, TargetAdapter
from ui.screen_worker import ScreenWorker
from ui.stock_quote import add_quote_action, open_stock_quote
from ui.strategy_mixin import StrategyPageMixin
from ui.table_page import TablePage, clip

log = get_logger("screen")

DB_PATH = "data/rating.db"
QUOTE_PATH = "data/quote.db"

COL_TITLE = {
    "code": "代码", "name": "名称", "price": "收盘/现价", "pct": "涨跌幅",
    "dir": "方向", "brk": "突破日", "amp": "突破幅度", "ref": "前N日最高收",
    "vol": "成交量", "amount": "成交额", "l1": "一级行业", "l2": "二级行业",
    "samples": "样本数", "gap": "距突破", "since": "至今涨跌幅",
    "fbrk": "首次突破日", "diff": "至今涨跌额",
    "src": "来源", "days": "命中次数",
}
# 宽度按「实测自然宽度 = 最长内容/表头字宽 + 14px 内边距」定，不再给统一富余：
# 12 列必须同时满足「默认 ≤ 989 视口」和「抽屉展开时 −3 列 ≤ 681」。实测自然宽度
# （M=10/N=60 全量 370 行）为 code62 name66 price72 pct71 dir40 brk90 amp71 ref90
# vol83 amount70 l1 66；二级行业 7 字名（工程咨询服务Ⅱ）要 108，100 时 370 行里
# 5 行会省略，靠 tooltip 兜底——为 5 行多占 8px 不值得。
COL_WIDTH = {
    "code": 64, "name": 82, "price": 72, "pct": 72, "dir": 46, "brk": 90,
    "amp": 72, "ref": 90, "vol": 84, "amount": 72, "l1": 72, "l2": 100,
    "samples": 72, "gap": 72, "since": 90, "src": 56, "days": 72,
    "fbrk": 92, "diff": 84,
}
NUM_KEYS = {"price", "pct", "amp", "ref", "vol", "amount", "samples", "gap",
            "since", "days", "diff"}
DEFAULT_KEYS = ["code", "name", "price", "pct", "dir", "brk", "amp", "ref", "vol",
                "amount", "l1", "l2"]
OPTIONAL_KEYS = ["fbrk", "samples", "gap", "since", "diff", "src", "days"]
SORT_ATTR = {
    "code": "code", "name": "name", "price": "price", "pct": "pct", "dir": "direction",
    "brk": "brk_date", "amp": "amp", "ref": "ref", "vol": "vol", "amount": "amount",
    "l1": "l1_name", "l2": "l2_name", "samples": "samples", "gap": "brk_gap",
    "since": "since_first", "fbrk": "first_brk_date", "diff": "diff_first",
    "src": "src", "days": "day_hits",
}

EMPTY_TEXT = "尚未筛选 · 设定条件后点【开始筛选】"
NO_MATCH_TEXT = "无匹配个股"
ERROR_TEXT = "筛选失败"
ROW_UNIT = "只"

# ---- 行业抽屉 -------------------------------------------------------------
DRAWER_WIDTH = 300
#: 抽屉展开时让出的列（90 + 84 + 72 = 246px）。一级/二级行业两列都保留，
#: 正好与抽屉逐行对账（点抽屉里的行业 → 左侧按同一分类过滤）。
DRAWER_DROP_KEYS = ("ref", "vol", "amount")
IND_TITLES = ("行业", "命中/池", "命中率")
# 抽屉 300 − 内边距 20 − 边框 2 − 竖向滚动条 16 = 262。三列合计必须 ≤ 262，
# 否则一出现滚动条就把「命中率」挤掉半截（实测 272 时被裁 11px）。
IND_WIDTHS = (116, 74, 66)     # 合计 256
IND_ROW_HEIGHT = 22
#: 过滤下拉里代表「未分类」的哨兵值（空串已经被「全部」占用）
UNC = UNCLASSIFIED


# ---- 格式化 ---------------------------------------------------------------
def _num(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def _pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:+.2f}%"


def _vol(value: float | None) -> str:
    """历史 vol 单位是手，快照是股（引擎已折成手）。统一显示成「万手」。"""
    if value is None:
        return "—"
    if value >= 10000:
        return f"{value / 10000:.2f}万手"
    return f"{value:.0f}手"


def _amount(value: float | None) -> str:
    """历史 amount 单位是千元（引擎已把快照的元折成千元）。"""
    if value is None or value <= 0:
        return "—"
    if value >= 100000:
        return f"{value / 100000:.2f}亿"
    return f"{value / 10:.0f}万"


def _signed(value: float | None, digits: int = 2) -> str:
    """带符号的绝对量（涨跌额）：0 也写 +0.00，避免与「无数据」混淆。"""
    if value is None:
        return "—"
    return f"{value:+.{digits}f}"


def fmt_cell(key: str, hit: ScreenHit) -> str:
    if key == "code":
        return hit.code
    if key == "name":
        return hit.name
    if key == "price":
        return _num(hit.price)
    if key == "pct":
        return _pct(hit.pct)
    if key == "dir":
        return hit.direction_label
    if key == "brk":
        return hit.brk_date
    if key == "amp":
        return _pct(hit.amp)
    if key == "ref":
        return _num(hit.ref)
    if key == "vol":
        return _vol(hit.vol)
    if key == "amount":
        return _amount(hit.amount)
    if key == "l1":
        return hit.l1_name or "—"
    if key == "l2":
        return hit.l2_name or "—"
    if key == "samples":
        return f"{hit.samples}*" if hit.small else str(hit.samples)
    if key == "gap":
        return f"{hit.brk_gap} 日"
    if key == "since":
        return _pct(hit.since_first)
    if key == "fbrk":
        return hit.first_brk_date or "—"
    if key == "diff":
        return _signed(hit.diff_first)
    if key == "src":
        return "实时" if hit.src == "live" else "历史"
    if key == "days":
        return str(hit.day_hits)
    return ""


# ---------------------------------------------------------------- 导出单元格 / 策略筛选适配器
SCREEN_FIELD_KEYS = DEFAULT_KEYS + OPTIONAL_KEYS
SCREEN_REF_DEFAULT = "前N日最高收"


def screen_export_cell(hit: ScreenHit, key: str) -> str:
    """导出单元格文本（导出 CSV / 右键复制 / 策略筛选字段值共用，去千分位逗号）。"""
    return fmt_cell(key, hit).replace(",", "")


def build_screen_adapter(ref_title: str = SCREEN_REF_DEFAULT) -> TargetAdapter:
    """字段 = 输出列表全部 19 列（标签与导出表头一致），全部按字符串精确匹配。

    ``ref`` 的标签随当前方向/N 变化（如「前 60 日最高收」「前 20 日最低收」），
    步骤只持久化字段键 ``ref``，标签在面板打开/重算时按当前适配器显示。
    """
    return TargetAdapter(
        key="screen",
        label="股票筛选",
        fields=tuple(
            AdapterField(
                key=key,
                label=ref_title if key == "ref" else COL_TITLE[key],
                kind="code" if key == "code" else "text",
                getter=(lambda row, _k=key: screen_export_cell(row, _k)),
            )
            for key in SCREEN_FIELD_KEYS
        ),
    )


#: 默认条件（新高）下的适配器；页面运行中随 ``ref_title`` 重建以保持表头一致。
SCREEN_ADAPTER = build_screen_adapter()


class ScreenModel(QAbstractTableModel):
    def __init__(self) -> None:
        super().__init__()
        self._rows: list[ScreenHit] = []
        self._keys: list[str] = list(DEFAULT_KEYS)
        self._offset = 0
        self.ref_title = "前N日最高收"
        self.ind_date = ""          # 行业列的基准日（tooltip 用）

    def set_columns(self, keys: list[str]) -> None:
        self.beginResetModel()
        self._keys = list(keys)
        self.endResetModel()

    def set_rows(self, rows: list[ScreenHit], offset: int = 0) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self._offset = offset
        self.endResetModel()

    def row_at(self, row: int) -> ScreenHit | None:
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def column_keys(self) -> list[str]:
        return list(self._keys)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._keys)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if orientation == Qt.Vertical:
            if role == Qt.DisplayRole:
                return str(self._offset + section + 1)
            if role == Qt.TextAlignmentRole:
                return int(Qt.AlignCenter)
            return None
        if role != Qt.DisplayRole:
            return None
        if not 0 <= section < len(self._keys):
            return None
        key = self._keys[section]
        if key == "ref":
            return self.ref_title
        return COL_TITLE.get(key, key)

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        hit = self._rows[index.row()]
        key = self._keys[index.column()]
        if role == Qt.DisplayRole:
            return fmt_cell(key, hit)
        if role == Qt.TextAlignmentRole:
            if key in NUM_KEYS:
                return int(Qt.AlignRight | Qt.AlignVCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            if key in ("since", "diff"):
                # 表现列按「涨红跌绿」着色（与 A 股习惯一致），与方向无关：
                # 新高之后照样可能继续涨，新低之后也可能反弹，符号本身有意义。
                value = hit.since_first if key == "since" else hit.diff_first
                if value is None or abs(value) < 1e-9:
                    return None
                return QColor("#d93025") if value > 0 else QColor("#1e8e3e")
            if key in ("pct", "amp") and hit.direction:
                value = hit.pct if key == "pct" else hit.amp
                if value is None:
                    return None
                if key == "amp":
                    return QColor("#d93025") if hit.direction == DIR_HIGH else QColor("#1e8e3e")
                return QColor("#d93025") if value > 0 else (QColor("#1e8e3e") if value < 0 else None)
            return None
        if role == Qt.FontRole:
            if hit.small and key == "samples":
                font = QFont()
                font.setBold(True)
                return font
            return None
        if role == Qt.ToolTipRole:
            return self._tip(key, hit)
        return None

    def _tip(self, key: str, hit: ScreenHit) -> str:
        if key == "samples":
            return (f"窗口内该股有 {hit.samples} 个交易日的数据（占 {hit.sample_pct:.0f}%）"
                    "；停牌日整行缺失，因此可能小于 N")
        if key == "price" and hit.src == "live":
            return "实时价（非收盘价）· 与历史行的涨跌幅基准不同源"
        if key == "amp":
            return "判定收盘价相对前 N 日极值收盘的幅度（已前复权，统一基准）"
        if key == "gap":
            return "突破日距最新判定日之间的交易日数"
        if key == "since":
            return (f"首次突破日 {hit.first_brk_date} 收盘 → 最新可得收盘的涨跌幅。\n"
                    f"起点固定为区间内第一次突破（与左侧「突破日」列的代表日可能不是同一天）；"
                    f"勾选实时且生效时包含当日现价。")
        if key == "diff":
            anchor = f"{hit.first_price:.2f}" if hit.first_price is not None else "—"
            return (f"首次突破日 {hit.first_brk_date} 收盘 → 最新可得收盘的差额（元，前复权同基准）。\n"
                    f"与「至今涨跌幅」同一起点：差额 = 涨跌幅 × {anchor}。")
        if key == "fbrk":
            return "该股在观察区间内**第一次**命中的判定日；表现列（涨跌幅/涨跌额）以此为起点。"
        if key in ("l1", "l2"):
            # 行业取基准日快照（与行业抽屉的分母同源），不是突破日那天的分类：
            # 两者只在停牌缺行时有 1–2 只差别，统一后表格与抽屉能逐行对上。
            path = " / ".join(x for x in (hit.l1_name, hit.l2_name) if x) or "申万映射缺失"
            day = f"{self.ind_date} " if self.ind_date else "基准日"
            if key == "l1":
                return f"{path}\n取{day}的申万分类（与行业抽屉同源，不是突破日那天的分类）"
            return f"{path}\n二级行业取{day}的快照；本列宽 100px，7 字名会省略，悬停可看全名"
        return ""


class IndModel(QAbstractTableModel):
    """抽屉里的行业表：一张扁平表 + 文本缩进表现层级（不引入 QTreeView）。

    只放三列（行业 / 命中·池 / 命中率），合计 272px。次数与结构占比走 tooltip
    与导出——抽屉放不下第四列，而它们是复盘场景才看的细节。
    """

    COL_NAME, COL_POOL, COL_RATE = range(3)

    def __init__(self) -> None:
        super().__init__()
        self._rows: list[IndStat] = []
        self._active = ""

    def set_rows(self, rows: list[IndStat], active: str = "") -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self._active = active
        self.endResetModel()

    def set_active(self, code: str) -> None:
        if code == self._active:
            return
        self._active = code
        if self._rows:
            top = self.index(0, 0)
            bottom = self.index(len(self._rows) - 1, len(IND_TITLES) - 1)
            self.dataChanged.emit(top, bottom, [Qt.BackgroundRole])

    def row_at(self, row: int) -> IndStat | None:
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(IND_TITLES)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if orientation != Qt.Horizontal or role != Qt.DisplayRole:
            return None
        return IND_TITLES[section] if 0 <= section < len(IND_TITLES) else None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        stat = self._rows[index.row()]
        col = index.column()
        if role == Qt.DisplayRole:
            if col == self.COL_NAME:
                return stat.label
            if col == self.COL_POOL:
                return f"{stat.hit} / {stat.pool}"
            return stat.rate_text()
        if role == Qt.UserRole:
            return stat.rate
        if role == Qt.TextAlignmentRole:
            if col == self.COL_NAME:
                return int(Qt.AlignLeft | Qt.AlignVCenter)
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.FontRole:
            font = QFont()
            font.setBold(stat.is_l1)
            return font
        if role == Qt.ForegroundRole:
            if not stat.is_l1:
                return QColor(130, 130, 130)
            if stat.uncategorized:
                return QColor(150, 120, 60)
            return None
        if role == Qt.BackgroundRole:
            if stat.code and stat.code == self._active:
                tint = QColor(64, 132, 240)
                tint.setAlpha(42)
                return tint
            return None
        if role == Qt.ToolTipRole:
            return self._tip(stat)
        return None

    @staticmethod
    def _tip(stat: IndStat) -> str:
        parts = [
            f"命中 {stat.hit} 只 / {stat.times} 次",
            f"行业池 {stat.pool} 只",
        ]
        if stat.rate is None:
            if stat.uncategorized:
                parts.append("未分类：不参与命中率排名")
            else:
                parts.append(f"池 < {MIN_POOL} 只，不给命中率（小样本会算出 8/8=100% 的假象）")
        else:
            parts.append(f"命中率 {stat.rate * 100:.1f}%")
        if stat.share is not None:
            parts.append(f"占全部命中 {stat.share * 100:.1f}%")
        parts.append("单击按此行业过滤个股表")
        return "\n".join(parts)


class RateBarDelegate(QStyledItemDelegate):
    """命中率列的底部比例条：灰底槽 + 蓝色填充，宽度 = 命中率 × 内宽。

    两个实现细节都踩过：
    1. 必须**先** `super().paint()` 再画条——反过来会被基类的背景刷整个盖掉；
    2. 槽要够淡（alpha 85）、条要够实（alpha 200），否则 3px 的槽看起来像数字的下划线。
    不塞 QProgressBar：32 个控件会明显拖慢重绘。
    """

    def paint(self, painter: QPainter, option, index) -> None:  # noqa: N802
        # 必须先把整格交给基类画完（背景 + 右对齐的数字），再叠加底条：
        # 反过来会被基类的背景刷盖掉——这一版之前就栽在这上面（只剩一条小点）。
        super().paint(painter, option, index)
        rate = index.data(Qt.UserRole)
        if rate is None:
            return
        rect = option.rect
        inner = rect.width() - 8
        if inner <= 0:
            return
        y = rect.bottom() - 4
        painter.save()
        track = QColor(140, 140, 140)
        track.setAlpha(85)
        painter.fillRect(QRectF(rect.left() + 4, y, inner, 3), track)
        width = int(inner * max(0.0, min(1.0, float(rate))))
        if width > 0:
            fill = QColor(64, 132, 240)
            fill.setAlpha(200)
            painter.fillRect(QRectF(rect.left() + 4, y, width, 3), fill)
        painter.restore()


class ScreenPage(StrategyPageMixin, TablePage):
    """筛选页。复用 `TablePage` 的排序 / 分页 / 后台线程 / 折叠面板。"""

    PAGE_SIZES = ["50", "100", "200", "500", "全部"]
    DEFAULT_SORT = "amp"
    DEFAULT_SORT_ATTR = "amp"
    SORT_ATTR = SORT_ATTR
    COL_KEYS = list(DEFAULT_KEYS)
    EMPTY_STAT = EMPTY_TEXT
    ROW_UNIT = ROW_UNIT

    def __init__(self, db_path: str = DB_PATH, quote_path: str = QUOTE_PATH) -> None:
        super().__init__()
        self._init_page_state()
        self._init_strategy("screen", SCREEN_ADAPTER)
        self._adapter_ref_title = SCREEN_REF_DEFAULT
        self._db_path = db_path
        self._quote_path = quote_path
        self._result: ScreenResult | None = None
        self._cond_last: ScreenCondition | None = None
        self._base = None                 # MetaBase，跨查询复用
        self._sig: dict = {}
        self._cache = ScreenCache()
        self._l1_names: dict[str, str] = {}
        self._swmap = None
        self._worker: ScreenWorker | None = None
        self._dirty = False
        self._visible_keys = list(DEFAULT_KEYS)
        self._keys_restore: list[str] = []
        self._ind_stats: IndustryStats | None = None
        self._ind_expand: set[str] = set()
        self._ind_sort_key = "hit"
        self._ind_sort_desc = True
        self._t0 = 0.0
        self._tick = QTimer(self)
        self._tick.setInterval(200)
        self._tick.timeout.connect(self._on_tick)
        self._col_actions: dict[str, Any] = {}

        self.split = self._build_split()
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(0)
        root.addWidget(self.split)

        self._load_l1()
        self._probe_data_end()
        self._sync_dir_text()
        self._wire()
        # 未筛选空态也把已保存策略链的状态明示出来
        self._update_strategy_ui()

    # ---------------- 布局 ----------------
    def _build_split(self):
        from ui.table_page import PageSplitter

        split = PageSplitter(self)
        split.setObjectName("vsplit")
        split.setHandleWidth(10)
        split.setChildrenCollapsible(False)
        self.panel = self._build_top()
        self.output = self._build_output()
        split.addWidget(self.panel)
        split.addWidget(self.output)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setCollapsible(0, True)
        split.setCollapsible(1, False)
        split.handle_double_clicked.connect(self.toggle_panel_fold)
        split.splitterMoved.connect(self._on_split_moved)
        self._panel_h = self.panel.sizeHint().height()
        return split

    def _build_top(self) -> QWidget:
        box = QFrame()
        box.setObjectName("panel")
        outer = QVBoxLayout(box)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        # ① 工具条
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        title = QLabel("股票筛选")
        title.setObjectName("panelTitle")
        row1.addWidget(title)
        row1.addSpacing(10)

        self.btn_start = QPushButton("▶ 开始筛选")
        self.btn_start.setObjectName("primary")
        self.btn_start.setToolTip(
            "以历史日线为证据，找出最近 M 个交易日内「收盘价突破/跌破前 N 日收盘极值」的个股\n"
            "耗时取决于扫描天数 M+N：约 4s（M=1,N=60）到 54s（M=250,N=250，2.71M 行）\n"
            "改条件不会自动重算，必须点本按钮"
        )
        row1.addWidget(self.btn_start)

        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setVisible(False)
        self.btn_cancel.setToolTip("在当前 20 交易日分块结束时停止（通常 1 秒内）")
        row1.addWidget(self.btn_cancel)

        self.lb_time = QLabel("数据至 —")
        self.lb_time.setObjectName("hint")
        self.lb_time.setToolTip("取自 fact_daily 的 max(trade_date)，不是文件时间（WAL 下 mtime 不可信）")
        row1.addWidget(self.lb_time)

        self.lb_live = QLabel("● 纯历史")
        self.lb_live.setObjectName("hint")
        row1.addWidget(self.lb_live)
        row1.addStretch(1)

        # 策略筛选入口放在顶部工具条（与【开始筛选】同一视觉层级，打开页面即可见）；
        # 状态标签独立于底部 lb_hint：扫描/失败提示覆盖 lb_hint 时不丢失效警示。
        row1.addWidget(self._make_strategy_state_label())
        row1.addWidget(self._make_strategy_button())
        row1.addSpacing(4)
        outer.addLayout(row1)

        # ② 条件表单（两行）
        row2 = QHBoxLayout()
        row2.setSpacing(6)
        self.cb_dir = QComboBox()
        self.cb_dir.addItem("突破 60 日新高", DIR_HIGH)
        self.cb_dir.addItem("跌破 60 日新低", DIR_LOW)
        self.cb_dir.setMinimumWidth(150)
        self.cb_dir.setToolTip(
            "判据：当日收盘价 严格高于 前 N 个交易日的最高收盘价（新高）\n"
            "平前高（等于）不算突破 —— 避免一字板横盘被连续判突破"
        )
        row2.addWidget(self._label("方向"))
        row2.addWidget(self.cb_dir)

        self.sp_m = QSpinBox()
        self.sp_m.setRange(1, MAX_M)
        self.sp_m.setValue(10)
        self.sp_m.setFixedWidth(62)
        self.sp_m.setToolTip(
            "观察窗口：最近 M 个市场交易日里，任意一天突破即入选（展示默认取最近一次）\n"
            "M 必须是市场交易日，不是自然日"
        )
        row2.addWidget(self._label("观察"))
        row2.addWidget(self.sp_m)
        row2.addWidget(self._label("日(M)"))

        self.sp_n = QSpinBox()
        self.sp_n.setRange(1, MAX_N)
        self.sp_n.setValue(60)
        self.sp_n.setFixedWidth(62)
        self.sp_n.setToolTip(
            "参照窗口：每个判定日往前看 N 个交易日（不含判定日）\n"
            "N ≥ M；N 越大越严格"
        )
        row2.addWidget(self._label("参照"))
        row2.addWidget(self.sp_n)
        row2.addWidget(self._label("日(N)"))

        self._chips: list[QPushButton] = []
        for value in (20, 60, 120, 250):
            chip = QPushButton(str(value))
            chip.setObjectName("chip")
            chip.setCheckable(True)
            chip.setFixedHeight(24)
            chip.setToolTip(f"快捷把参照窗口 N 设为 {value} 个交易日")
            chip.clicked.connect(lambda _c=False, v=value: self._set_n(v))
            self._chips.append(chip)
            row2.addWidget(chip)

        self.chk_live = QCheckBox("叠加当日实时")
        self.chk_live.setToolTip(
            "勾选后【开始筛选】会先拉一次全市场实时快照（12 批串行 / 约 4–6 秒），\n"
            "再把快照现价拼成一根临时日线参与判定：\n"
            "判定价改用快照现价（不是收盘价），参照位仍是历史收盘极值\n"
            "快照同时写入 data/quote.db（与「全市场实时」页共用一份）\n"
            "快照日与库内截止日相同时会被忽略；快照不写入历史库\n"
            "取数失败只降级、不中断筛选：会退回上一份快照并在结果提示里说明"
        )
        row2.addSpacing(6)
        row2.addWidget(self.chk_live)
        row2.addStretch(1)
        outer.addLayout(row2)

        row3 = QHBoxLayout()
        row3.setSpacing(6)
        self.cb_l1 = QComboBox()
        self.cb_l1.setMinimumWidth(120)
        self.cb_l1.setToolTip(
            "只对已出结果做内存过滤，不重算；选完之后右侧行业抽屉会同步高亮\n"
            "「未分类」= 基准日没有申万分类的票（新股/退市整理期）"
        )
        row3.addWidget(self._label("一级行业"))
        row3.addWidget(self.cb_l1)

        self.cb_l2 = QComboBox()
        self.cb_l2.setMinimumWidth(120)
        self.cb_l2.setEnabled(False)
        self.cb_l2.setToolTip(
            "随一级级联：先选一级，才会列出它的二级\n"
            "也可直接在右侧行业抽屉里点二级行"
        )
        row3.addWidget(self._label("二级行业"))
        row3.addWidget(self.cb_l2)

        self.ed_kw = QLineEdit()
        self.ed_kw.setPlaceholderText("代码 / 名称")
        self.ed_kw.setFixedWidth(120)
        self.ed_kw.setToolTip("在已出结果里过滤（内存操作，毫秒级）")
        row3.addWidget(self._label("关键词"))
        row3.addWidget(self.ed_kw)

        self.cb_min = QComboBox()
        for text, value in (("80%", 80), ("50%", 50), ("100%", 100), ("不限", 0)):
            self.cb_min.addItem(text, value)
        self.cb_min.setToolTip("窗口内有效行数占比低于该值的个股标「样本不足」（不剔除）")
        row3.addWidget(self._label("最小样本"))
        row3.addWidget(self.cb_min)

        self.chk_exsmall = QCheckBox("剔除样本不足")
        row3.addWidget(self.chk_exsmall)

        self.cb_agg = QComboBox()
        for text, value in ((AGG_LABEL[AGG_RECENT], AGG_RECENT),
                            (AGG_LABEL[AGG_FIRST], AGG_FIRST),
                            (AGG_LABEL[AGG_STRONG], AGG_STRONG)):
            self.cb_agg.addItem(text, value)
        self.cb_agg.setToolTip("一只票在区间内多次突破时，展示哪一次（不影响是否入选）")
        row3.addWidget(self._label("多次突破"))
        row3.addWidget(self.cb_agg)

        self.btn_clear = QPushButton("清空条件")
        self.btn_clear.setToolTip("恢复默认条件，不弹确认（可再点开始筛选复原）")
        row3.addWidget(self.btn_clear)
        row3.addStretch(1)
        outer.addLayout(row3)

        # ③ 摘要条
        self.lb_summary = QLabel("尚未筛选")
        self.lb_summary.setObjectName("hint")
        self.lb_summary.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_summary.setMinimumWidth(1)
        outer.addWidget(self.lb_summary)
        return box

    def _build_output(self) -> QWidget:
        box = QFrame()
        box.setObjectName("panel")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        self.lb_stat = QLabel(EMPTY_TEXT)
        self.lb_stat.setObjectName("hint")
        # 长文案不参与 sizeHint：否则「陈旧结果 · 命中 … / 5583 只（条件已变…）」
        # 这句会把表头的 minWidth 撑到 990px，把表格视口从 992 压到 590。
        self.lb_stat.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_stat.setMinimumWidth(1)
        self.btn_fold = QPushButton("收起面板")
        self.btn_fold.setObjectName("foldBtn")
        self.btn_fold.setCursor(Qt.PointingHandCursor)
        self.btn_fold.setToolTip("收起上方条件面板，把高度全给表格（也可双击分隔条）")
        head.addWidget(self.lb_stat)
        head.addWidget(self.btn_fold)
        head.addStretch(1)

        self.btn_cols = QPushButton("列 ▾")
        self.btn_cols.setToolTip("勾选要显示的列；可选列打开后会横向滚动，属临时深挖场景")

        self.btn_industry = QPushButton("行业 ▸")
        self.btn_industry.setCheckable(True)
        self.btn_industry.setToolTip(
            "展开右侧行业抽屉：一级/二级行业的命中只数、行业池与命中率\n"
            "展开时会自动收起「前N日最高收 / 成交量 / 成交额」三列，避免横向滚动"
        )
        self.btn_industry.setEnabled(False)
        self.btn_cols.setMenu(self._build_column_menu())

        self.cb_sort = QComboBox()
        for key in DEFAULT_KEYS + OPTIONAL_KEYS:
            self.cb_sort.addItem(COL_TITLE[key], key)
        self.cb_sort.setCurrentIndex(max(self.cb_sort.findData(self.DEFAULT_SORT), 0))
        self.cb_order = QComboBox()
        self.cb_order.addItems(["降序", "升序"])
        self.cb_page = QComboBox()
        self.cb_page.addItems(self.PAGE_SIZES)
        self.cb_page.setCurrentText("200")
        self.page_combo = self.cb_page

        self.btn_export = QPushButton("导出 CSV")
        self.btn_export.setToolTip("导出当前过滤 + 当前排序后的全量（不是当前页）")
        self.btn_prev = QPushButton("上一页")
        self.btn_next = QPushButton("下一页")
        self.lb_page = QLabel("1 / 1")

        head.addWidget(self.btn_cols)
        head.addWidget(self.btn_industry)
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

        self.model = ScreenModel()
        self.table = self._make_table(self.model)
        self.table.setToolTip("双击跳到【历史日线】查看该股 · 右键查看行情/复制代码/整行 · 点表头排序")
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        for index, key in enumerate(self._visible_keys):
            self.table.setColumnWidth(index, COL_WIDTH.get(key, 90))

        self.empty_box, self.empty_btn = self._build_state(
            EMPTY_TEXT, "开始筛选", self._on_start,
            tip="先设条件再点开始筛选；默认 M=10 / N=60 即「最近 10 个交易日里突破 60 日新高」",
        )
        self.load_box = self._build_loading()
        self.no_match_box, self.no_match_btn = self._build_state(
            f"{NO_MATCH_TEXT} · 当前条件：—", "清空条件", self._on_clear,
            tip="放宽方向或调小 N 通常就能命中",
        )
        self.lb_no_match = self.no_match_box.findChild(QLabel, "stateText")
        self.error_box, self.error_btn = self._build_state(
            ERROR_TEXT, "重试", self._on_start,
        )
        self.lb_error = self.error_box.findChild(QLabel, "stateText")
        self.lb_error.setObjectName("errorHint")

        self.stack = QStackedWidget()
        self.stack.addWidget(self.table)        # 0
        self.stack.addWidget(self.empty_box)    # 1
        self.stack.addWidget(self.load_box)     # 2
        self.stack.addWidget(self.no_match_box) # 3
        self.stack.addWidget(self.error_box)    # 4
        self.stack.setCurrentIndex(1)

        # 右侧行业抽屉：横分，默认收起。收起时 QSplitter 的隐藏子项不占宽度，
        # 因此默认列宽预算与之前完全一致（916 ≤ 992）。
        self.drawer = self._build_drawer()
        self.body = QSplitter(Qt.Horizontal)
        self.body.setObjectName("hsplit")
        self.body.setHandleWidth(8)
        self.body.setChildrenCollapsible(False)
        self.body.addWidget(self.stack)
        self.body.addWidget(self.drawer)
        self.body.setStretchFactor(0, 1)
        self.body.setStretchFactor(1, 0)
        self.body.setCollapsible(0, False)
        self.body.setCollapsible(1, True)
        self.drawer.setVisible(False)
        layout.addWidget(self.body, 1)

        self.lb_hint = QLabel(EMPTY_TEXT)
        self.lb_hint.setObjectName("hint")
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        self.lb_hint.setWordWrap(False)
        layout.addWidget(self.lb_hint)
        return box

    def _build_loading(self) -> QWidget:
        box = QWidget()
        outer = QVBoxLayout(box)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)
        outer.addStretch(1)
        self.lb_loading = QLabel("正在准备…")
        self.lb_loading.setObjectName("stateText")
        self.lb_loading.setAlignment(Qt.AlignCenter)
        self.lb_loading.setWordWrap(True)
        outer.addWidget(self.lb_loading)
        row = QHBoxLayout()
        row.addStretch(1)
        self.btn_cancel2 = QPushButton("取消")
        self.btn_cancel2.clicked.connect(self._on_cancel)
        row.addWidget(self.btn_cancel2)
        row.addStretch(1)
        outer.addLayout(row)
        outer.addStretch(1)
        return box

    def _build_drawer(self) -> QWidget:
        """行业抽屉：宽固定 300，内宽 280，扣掉滚动条 16px 后 262 → 三列 256 放得下。"""
        box = QFrame()
        box.setObjectName("subPanel")
        box.setMinimumWidth(DRAWER_WIDTH)
        box.setMaximumWidth(DRAWER_WIDTH)
        lay = QVBoxLayout(box)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        head = QHBoxLayout()
        head.setSpacing(6)
        title = QLabel("行业分布")
        title.setObjectName("fieldLabel")
        head.addWidget(title)
        head.addStretch(1)
        self.btn_ind_export = QPushButton("导出")
        self.btn_ind_export.setToolTip("导出两级行业统计（含 0 命中的组，便于看「哪些行业没动」）")
        head.addWidget(self.btn_ind_export)
        lay.addLayout(head)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.lb_ind = QLabel("—")
        self.lb_ind.setObjectName("hint")
        self.lb_ind.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_ind.setMinimumWidth(1)
        self.lb_ind.setToolTip(
            "命中只数 = 去重个股（与左侧表格行数一致）；次数 = (代码, 判定日) 对数\n"
            "行业池 = 基准日该行业非退市票数；命中率 = 命中 / 池，池 < "
            f"{MIN_POOL} 只显示 —"
        )
        self.chk_ind_zero = QCheckBox("0 命中")
        self.chk_ind_zero.setToolTip("显示本区间内完全没有票突破的行业（默认只看有命中的）")
        row.addWidget(self.lb_ind)
        row.addWidget(self.chk_ind_zero)
        lay.addLayout(row)

        self.ind_model = IndModel()
        self.ind_table = QTableView()
        self.ind_table.setModel(self.ind_model)
        self.ind_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.ind_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.ind_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.ind_table.setAlternatingRowColors(True)
        self.ind_table.setWordWrap(False)
        self.ind_table.verticalHeader().setVisible(False)
        self.ind_table.verticalHeader().setDefaultSectionSize(IND_ROW_HEIGHT)
        self.ind_table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        header = self.ind_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setHighlightSections(False)
        header.setStretchLastSection(False)
        for index, width in enumerate(IND_WIDTHS):
            self.ind_table.setColumnWidth(index, width)
        self.ind_table.setItemDelegateForColumn(
            IndModel.COL_RATE, RateBarDelegate(self.ind_table)
        )
        self.ind_table.setToolTip("单击一级行按该行业过滤个股表（再点取消）· ▸ 展开其二级")
        lay.addWidget(self.ind_table, 1)
        return box

    def _build_state(self, text: str, button_text: str, slot, tip: str = ""):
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

    def _build_column_menu(self) -> QMenu:
        menu = QMenu(self)
        for key in OPTIONAL_KEYS:
            act = menu.addAction(COL_TITLE[key])
            act.setCheckable(True)
            act.setChecked(key in self._visible_keys)
            act.toggled.connect(lambda checked, k=key: self._on_column_toggled(k, checked))
            self._col_actions[key] = act
        return menu

    @staticmethod
    def _label(text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("fieldLabel")
        return label

    # ---------------- 信号 ----------------
    def _wire(self) -> None:
        self.btn_start.clicked.connect(self._on_start)
        self.btn_cancel.clicked.connect(self._on_cancel)
        self.btn_clear.clicked.connect(self._on_clear)
        self.btn_fold.clicked.connect(self.toggle_panel_fold)
        self.btn_export.clicked.connect(lambda: self.export_csv())
        self.btn_prev.clicked.connect(lambda: self._flip_page(-1))
        self.btn_next.clicked.connect(lambda: self._flip_page(1))
        self.cb_sort.currentIndexChanged.connect(self._on_sort_changed)
        self.cb_order.currentIndexChanged.connect(self._on_sort_changed)
        self.cb_page.currentIndexChanged.connect(lambda _i: self._refresh_view(reset_page=True))
        self.cb_dir.currentIndexChanged.connect(self._on_dir_changed)
        self.sp_m.valueChanged.connect(self._on_mn_changed)
        self.sp_n.valueChanged.connect(self._on_mn_changed)
        self.chk_live.toggled.connect(self._on_live_toggled)
        self.cb_min.currentIndexChanged.connect(self._mark_dirty)
        self.chk_exsmall.toggled.connect(self._mark_dirty)
        self.cb_agg.currentIndexChanged.connect(self._mark_dirty)
        self.cb_l1.currentIndexChanged.connect(self._on_l1_changed)
        self.cb_l2.currentIndexChanged.connect(self._apply_memory_filters)
        self.ed_kw.textChanged.connect(self._apply_memory_filters)
        self.table.doubleClicked.connect(self._on_row_double)
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        self.btn_industry.toggled.connect(self._toggle_drawer)
        self.ind_table.clicked.connect(self._on_ind_click)
        self.ind_table.doubleClicked.connect(self._on_ind_expand)
        self.ind_table.horizontalHeader().sectionClicked.connect(self._on_ind_header)
        self.chk_ind_zero.toggled.connect(lambda _c: self._rebuild_ind())
        self.btn_ind_export.clicked.connect(lambda: self.export_industry_csv())

    def _load_l1(self) -> None:
        """一级行业下拉（内存过滤用）。映射表缺失时不阻塞页面。"""
        self.cb_l1.blockSignals(True)
        self.cb_l1.clear()
        self.cb_l1.addItem("全部", "")
        try:
            from core.swmap import get_map

            swmap = get_map()
            self._swmap = swmap
            pairs = swmap.l1_options()
            self._l1_names = {code: name for name, code in pairs}
            for name, code in pairs:
                self.cb_l1.addItem(name, code)
        except Exception as exc:                      # noqa: BLE001
            log.warning("加载申万一级行业失败（行业列将显示 —）：%s", exc)
        # 「未分类」用哨兵值，不能复用空串（空串已经是「全部」）
        self.cb_l1.addItem("未分类", UNC)
        self.cb_l1.blockSignals(False)
        self._reload_l2()

    def _reload_l2(self) -> None:
        """按当前一级重建二级下拉。全部一级时不列 132 个二级，避免下拉过长。"""
        self.cb_l2.blockSignals(True)
        self.cb_l2.clear()
        self.cb_l2.addItem("全部", "")
        l1 = self.cb_l1.currentData() or ""
        if l1 == UNC:
            self.cb_l2.addItem("未分类", UNC)
        elif l1 and self._swmap is not None:
            try:
                for name, code in self._swmap.l2_options(l1, with_count=False):
                    self.cb_l2.addItem(name, code)
            except Exception as exc:                  # noqa: BLE001
                log.warning("加载二级行业失败：%s", exc)
        self.cb_l2.setEnabled(self.cb_l2.count() > 1)
        self.cb_l2.blockSignals(False)

    def _probe_data_end(self) -> None:
        """启动时只读一次 `max(trade_date)`（毫秒级），把「数据至哪天」先显示出来。

        不在这里读池子：`DISTINCT code` 是秒级操作，留到点筛选时带进度地做。
        """
        sig = self._probe_signature()
        if sig.get("end"):
            self.lb_time.setText(f"数据至 {sig['end']}")
            self._sig = sig

    def _probe_signature(self) -> dict:
        """轻量数据签名（`max/min(trade_date)` + 当日行数，约 40ms）。失败时返回空。"""
        try:
            from core.screen_query import data_signature, open_ro

            conn = open_ro(self._db_path)
            try:
                return data_signature(conn)
            finally:
                conn.close()
        except Exception as exc:                      # noqa: BLE001
            log.warning("读取日线签名失败：%s", exc)
            return {}

    # ---------------- 条件 ----------------
    def _set_n(self, value: int) -> None:
        self.sp_n.setValue(value)
        if self.sp_m.value() > value:
            self.sp_m.setValue(value)

    def _on_dir_changed(self, _index: int) -> None:
        self._sync_dir_text()
        self._mark_dirty()

    def _sync_dir_text(self) -> None:
        n = self.sp_n.value()
        self.cb_dir.setItemText(0, f"突破 {n} 日新高")
        self.cb_dir.setItemText(1, f"跌破 {n} 日新低")
        self.model.ref_title = f"前{n}日最高收" if self._direction() == DIR_HIGH else f"前{n}日最低收"
        for chip in self._chips:
            chip.setChecked(int(chip.text()) == n)
        self._sync_strategy_adapter()

    def _sync_strategy_adapter(self) -> None:
        """ref 列标签随 N/方向变化，同步到本页策略筛选适配器。"""
        title = self.model.ref_title
        if title == getattr(self, "_adapter_ref_title", ""):
            return
        self._adapter_ref_title = title
        self._strategy_adapter = build_screen_adapter(title)

    def _on_mn_changed(self, _value: int) -> None:
        # M ≤ N 是硬约束：只夹取、不弹窗（弹窗会打断连续调节的手感）
        if self.sp_m.value() > self.sp_n.value():
            self.sp_m.blockSignals(True)
            self.sp_m.setValue(self.sp_n.value())
            self.sp_m.blockSignals(False)
            self._hint(f"M 不能大于 N，已自动调整为 {self.sp_n.value()}")
        self._sync_dir_text()
        self._mark_dirty()

    def _on_live_toggled(self, checked: bool) -> None:
        self.lb_live.setText("● 含实时（筛选时先刷新）" if checked else "● 纯历史")
        self._mark_dirty()

    def _direction(self) -> str:
        return self.cb_dir.currentData() or DIR_HIGH

    def build_condition(self) -> ScreenCondition:
        return ScreenCondition(
            direction=self._direction(),
            m_days=int(self.sp_m.value()),
            n_days=int(self.sp_n.value()),
            include_live=bool(self.chk_live.isChecked()),
            min_samples_pct=int(self.cb_min.currentData() or 0),
            exclude_small=bool(self.chk_exsmall.isChecked()),
            agg_mode=self.cb_agg.currentData() or AGG_RECENT,
        )

    def _mark_dirty(self, *_args) -> None:
        """条件变了：只改文案，**不发起任何计算**（实测一次 4–34s）。"""
        if self._result is None:
            return
        self._dirty = True
        self._paint_summary(dirty=True)

    def _on_clear(self) -> None:
        for widget in (self.sp_m, self.sp_n, self.cb_min):
            widget.blockSignals(True)
        self.sp_m.setValue(10)
        self.sp_n.setValue(60)
        self.cb_min.setCurrentIndex(0)
        for widget in (self.sp_m, self.sp_n, self.cb_min):
            widget.blockSignals(False)
        self.cb_dir.blockSignals(True)
        self.cb_dir.setCurrentIndex(0)
        self.cb_dir.blockSignals(False)
        self.cb_agg.blockSignals(True)
        self.cb_agg.setCurrentIndex(0)
        self.cb_agg.blockSignals(False)
        self.chk_live.blockSignals(True)
        self.chk_live.setChecked(False)
        self.chk_live.blockSignals(False)
        self.chk_exsmall.blockSignals(True)
        self.chk_exsmall.setChecked(False)
        self.chk_exsmall.blockSignals(False)
        self.cb_l1.setCurrentIndex(0)
        self.ed_kw.clear()
        self._sync_dir_text()
        self._dirty = True
        steps_n, was_enabled = self._disable_strategy_on_reset()
        self._apply_memory_filters()
        tail = " · 策略筛选已置为未生效（步骤保留）" if (steps_n and was_enabled) else ""
        self._hint(f"条件已恢复默认 · 点【开始筛选】重新计算{tail}")
        self._paint_summary(dirty=self._result is not None)

    # ---------------- 执行 ----------------
    def _on_start(self) -> None:
        if self._busy:
            return
        cond = self.build_condition()
        errs = cond.validate()
        if errs:
            self._fail_inline("；".join(errs))
            return

        # 数据签名变了（新增一天 / 当日行数变化）就丢掉缓存的池子与结果。
        # 不比对 mtime：WAL 下主文件 mtime 会停在上一次检查点，实测停在 12-07
        # 而库里已有 12-08 数据。
        sig = self._probe_signature()
        if sig and self._base is not None and sig != self._base.signature:
            log.info("数据签名变化，缓存作废 · %s → %s", self._base.signature, sig)
            self._base = None
            self._cache.clear()
            self._result = None

        # 同条件直接复用：纯历史的结果确定可复现，没有理由再等 10 秒
        if not cond.include_live and self._base is not None:
            key = ScreenCache.make_key(cond.fingerprint(), self._base.signature)
            hit = self._cache.get(key)
            if hit is not None:
                self._result = hit
                self._cond_last = cond
                self._criteria = cond
                self._rows_all = list(hit.hits)
                self._dirty = False
                self._sync_industry(hit)
                self.stack.setCurrentIndex(0 if hit.count else 3)
                self._apply_memory_filters()
                self._paint_summary(dirty=False)
                self._hint("已复用上一次同条件结果（不发 SQL）")
                self._say(f"复用缓存 · {hit.count} 只")
                return

        self._dirty = False
        self._t0 = time.perf_counter()
        self.stack.setCurrentIndex(2)
        if cond.include_live:
            # 顺序是「先读池子拿截止日，再刷新」——刷新要先知道 data_end 才能判
            # same_day / stale，所以这里不能只写「正在刷新」，否则用户会以为刷新卡住了
            self.lb_loading.setText("正在读取日历与股票池…（随后刷新实时快照）")
        else:
            self.lb_loading.setText("正在读取日历与股票池…（首次约 3–5s）")
        self.btn_start.setEnabled(False)
        self.btn_cancel.setVisible(True)
        self._busy = True
        self._tick.start()
        self._emit_busy()
        self._say("筛选已开始")
        log.info("开始筛选 · %s", cond.label())

        worker = ScreenWorker(
            cond, self._db_path, self._quote_path,
            base=self._base, l1_names=self._l1_names,
        )
        worker.progress.connect(self._on_progress)
        worker.base_ready.connect(self._on_base_ready)
        self._worker = worker
        self._run_worker(worker, self._on_done, self._on_failed)

    def _on_cancel(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            self.lb_loading.setText("正在取消（等当前批次结束）…")
            self._say("正在取消…")

    def _on_progress(self, p) -> None:
        if p.phase == "meta":
            self.lb_loading.setText("正在读取日历与股票池…")
            return
        elapsed = p.elapsed
        if p.phase == "quote":
            self.lb_loading.setText(
                f"正在刷新全市场实时快照 · 第 {p.done} / {p.total} 批 · 已用 {elapsed:.1f}s"
            )
            return
        if p.phase == "scan":
            self.lb_loading.setText(
                f"正在扫描第 {p.done} / {p.total} 个交易日 · 已用 {elapsed:.1f}s"
                f"（已读 {p.rows:,} 行）"
            )
        else:
            self.lb_loading.setText(
                f"正在判定第 {p.done} / {p.total} 只 · 已用 {elapsed:.1f}s"
            )

    def _on_base_ready(self, base) -> None:
        self._base = base
        self.lb_time.setText(f"数据至 {base.data_end}")

    def _on_tick(self) -> None:
        if not self._busy:
            return
        text = self.lb_loading.text()
        # 只追加「已用」，不改写阶段文案：改写会让用户以为阶段退回了
        if "已用" not in text:
            self.lb_loading.setText(f"{text} · 已用 {time.perf_counter() - self._t0:.1f}s")

    def _on_done(self, res: ScreenResult) -> None:
        self._busy = False
        self._tick.stop()
        self.btn_start.setEnabled(True)
        self.btn_cancel.setVisible(False)
        self._emit_busy()
        self._worker = None

        self._result = res
        self._cond_last = res.cond
        self._rows_all = list(res.hits)
        self._criteria = res.cond
        self._dirty = False
        self._sync_industry(res)
        if res.meta is not None:
            self.lb_time.setText(f"数据至 {res.meta.data_end}")
        if self._base is not None and not res.cond.include_live:
            self._cache.put(
                ScreenCache.make_key(res.cond.fingerprint(), self._base.signature), res
            )
        self._apply_memory_filters()
        self._paint_summary(dirty=False)
        self._say(f"筛选完成 · {res.count} 只 · {res.elapsed:.1f}s")
        if res.live_note:
            self._hint(f"筛选完成 · 命中 {res.count} 只 · {res.live_note}")
        else:
            self._hint(
                f"筛选完成 · 命中 {res.count} 只 · 扫描 {res.scanned_days} 个交易日 · "
                f"用时 {res.elapsed:.1f}s"
            )

        if res.count == 0:
            cond = res.cond
            self.lb_no_match.setText(
                f"{NO_MATCH_TEXT} · 当前条件：{cond.label()} · "
                f"判定日 {res.meta.judge_first}~{res.meta.judge_last}"
            )
            self.stack.setCurrentIndex(3)
        else:
            self.stack.setCurrentIndex(0)
            self._render_page(reset=True)

    def _on_failed(self, err: dict) -> None:
        self._busy = False
        self._tick.stop()
        self.btn_start.setEnabled(True)
        self.btn_cancel.setVisible(False)
        self._emit_busy()
        self._worker = None
        code = err.get("code", "")
        msg = err.get("message", "未知错误")
        if code == "E04":
            self._hint(msg)
            self._say(msg)
            if self._result is not None:
                self.stack.setCurrentIndex(0)
                self._paint_summary(dirty=self._dirty)
            else:
                self.stack.setCurrentIndex(1)
            return
        self.lb_error.setText(f"{ERROR_TEXT} · {clip(msg, 70)}")
        self.lb_error.setToolTip(msg)
        self.stack.setCurrentIndex(4)
        self._hint(msg)
        self._say(f"筛选失败 · {msg}")

    def _fail_inline(self, msg: str) -> None:
        self._hint(msg)
        self._say(msg)

    # ---------------- 行业抽屉 ----------------
    def _sync_industry(self, res: ScreenResult) -> None:
        """结果换新时同步抽屉：保留仍然存在的展开项与过滤项，删掉已消失的行业。"""
        st = res.ind_stats
        self._ind_stats = st
        # 行业列取基准日快照，tooltip 里要能说出是哪一天（与抽屉的分母同源）
        self.model.ind_date = res.meta.base_date if res.meta is not None else ""
        if st is not None:
            alive = {s.code for s in st.l1}
            self._ind_expand &= alive
            current = self.cb_l1.currentData() or ""
            if current not in alive and current not in ("", UNC):
                log.info("原选中行业 %r 已不在本次结果中，过滤已清空", current)
                self.cb_l1.blockSignals(True)
                self.cb_l1.setCurrentIndex(0)
                self.cb_l1.blockSignals(False)
                self._reload_l2()
        enabled = st is not None and res.count > 0
        self.btn_industry.setEnabled(enabled)
        if not enabled and self.btn_industry.isChecked():
            self.btn_industry.setChecked(False)      # 触发 _toggle_drawer(False)
        self._rebuild_ind()

    def _toggle_drawer(self, open_: bool) -> None:
        """展开时让出三列宽度（670 ≤ 681），收起时还原用户原来的列集。"""
        if not open_:
            self.drawer.setVisible(False)
            self.btn_industry.setText("行业 ▸")
            if self._keys_restore:
                restore, self._keys_restore = self._keys_restore, []
                self._apply_keys(restore)
            return
        self._keys_restore = list(self._visible_keys)
        self._apply_keys([k for k in self._visible_keys if k not in DRAWER_DROP_KEYS])
        self.drawer.setVisible(True)
        self.btn_industry.setText("收起行业")
        self._rebuild_ind()

    def _active_l1(self) -> str:
        return self.cb_l1.currentData() or ""

    def _rebuild_ind(self) -> None:
        st = self._ind_stats
        if st is None:
            self.ind_model.set_rows([])
            self.lb_ind.setText("—")
            self.btn_ind_export.setEnabled(False)
            return
        rows = flat_rows(
            st, self._ind_expand, self.chk_ind_zero.isChecked(),
            self._ind_sort_key, self._ind_sort_desc,
        )
        self.ind_model.set_rows(rows, self._active_l1())
        self.lb_ind.setText(stats_note(st))
        self.lb_ind.setToolTip(stats_tip(st))
        self.btn_ind_export.setEnabled(bool(st.l1))

    def _on_ind_header(self, section: int) -> None:
        """行业表的排序**必须**走自己的状态：复用个股的 `_sort_key` 会让
        点行业表头时个股排序被改掉（不报错，但看起来「没反应」）。"""
        if not 0 <= section < len(IND_TITLES):
            return
        key = ("name", "hit", "rate")[section]
        if key == self._ind_sort_key:
            self._ind_sort_desc = not self._ind_sort_desc
        else:
            self._ind_sort_key = key
            self._ind_sort_desc = key != "name"
        self._rebuild_ind()

    def _on_ind_click(self, index: QModelIndex) -> None:
        stat = self.ind_model.row_at(index.row())
        if stat is None:
            return
        if stat.is_l1:
            code = UNC if stat.uncategorized else stat.code
            # 再点一次同一行业 = 取消过滤（否则没法回到「全部」）
            same = (self.cb_l1.currentData() or "") == code
            self._select_l1("" if same else code)
            return
        # 二级行：先切一级（会重建二级下拉），再选二级
        parent = stat.parent
        if (self.cb_l1.currentData() or "") != parent:
            self._select_l1(parent)
        code = UNC if stat.uncategorized else stat.code
        idx = self.cb_l2.findData(code)
        if idx >= 0:
            self.cb_l2.setCurrentIndex(idx)

    def _select_l1(self, code: str) -> None:
        idx = self.cb_l1.findData(code)
        if idx < 0:
            return
        self.cb_l1.setCurrentIndex(idx)

    def _on_ind_expand(self, index: QModelIndex) -> None:
        stat = self.ind_model.row_at(index.row())
        if stat is None or not stat.is_l1:
            return
        if stat.code in self._ind_expand:
            self._ind_expand.discard(stat.code)
        else:
            self._ind_expand.add(stat.code)
        self._rebuild_ind()

    def export_industry_csv(self, path: str | None = None) -> str:
        """导出两级行业统计（含 0 命中的组）。与个股导出分开，因为口径不同。"""
        st = self._ind_stats
        if st is None or not st.l1:
            self._hint("当前没有行业统计 · 先点【开始筛选】")
            return ""
        if not path:
            cond = self._cond_last or self.build_condition()
            stamp = time.strftime("%Y%m%d")
            default = f"screen_industry_{cond.direction}_N{cond.n_days}_M{cond.m_days}_{stamp}.csv"
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出行业统计", default, "CSV 文件 (*.csv)",
            )
            if not path:
                return ""
        note = (
            f"# 基准日={st.base_date}; 命中只数=去重个股; 次数=(代码,判定日)对数; "
            f"命中率=命中/行业池(池<{MIN_POOL}只记—); 未分类不参与排名; "
            f"数据截止={self._result.meta.data_end if self._result else ''}"
        )
        rows = stats_csv_rows(st)
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                fh.write(note + "\n")
                import csv as _csv

                writer = _csv.writer(fh)
                writer.writerow(CSV_HEADERS)
                writer.writerows(rows)
        except OSError as exc:
            log.exception("导出行业统计失败 · %s", path)
            self._hint(f"导出失败 · {clip(str(exc), 40)}")
            return ""
        self._hint(f"已导出行业统计 {len(rows)} 行 → {path}")
        log.info("已导出行业统计 · %s 行 · %s", len(rows), path)
        return path

    # ---------------- 结果视图 ----------------
    def _on_l1_changed(self, *_args) -> None:
        self._reload_l2()
        self._apply_memory_filters()

    def _apply_memory_filters(self, *_args) -> None:
        """内存过滤（毫秒级，不重算）。行业统计**不**跟着变：它始终是全量口径，
        否则选了计算机后其他行业就消失，没法反选。

        结果 = 扫描命中 → 面板条件（行业/关键词）→ 本页策略链（screen）。
        """
        rows = list(self._rows_all)
        l1 = self.cb_l1.currentData() or ""
        if l1 == UNC:
            rows = [h for h in rows if not h.l1_code]
        elif l1:
            rows = [h for h in rows if h.l1_code == l1]
        l2 = self.cb_l2.currentData() or ""
        if l2 == UNC:
            rows = [h for h in rows if not h.l2_code]
        elif l2:
            rows = [h for h in rows if h.l2_code == l2]
        kw = self.ed_kw.text().strip().lower()
        if kw:
            rows = [h for h in rows if kw in h.code or kw in h.name.lower()]
        self._rows_base = rows
        result = self._apply_strategy(rows)
        self._rows_filtered = list(result.rows)
        self._update_strategy_ui()
        # 未分类也要高亮（它的 code 是哨兵 "?"，不是空串）
        self.ind_model.set_active("" if l1 == "" else l1)
        self._refresh_view(reset_page=True)

    def _recompute(self) -> None:
        """策略筛选面板保存后回调：按当前扫描结果重算内存过滤/链（不重发 SQL）。"""
        self._apply_memory_filters()

    def _render_page(self, reset: bool = False) -> None:
        super()._render_page(reset=reset)
        total = len(self._rows_view)
        if self._result is None:
            return
        meta = self._result.meta
        pool = meta.pool if meta is not None else 0
        chain = self._chain_result
        chain_active = bool(chain is not None and chain.active)
        if chain_active and total == 0 and self._rows_base:
            extra = f"（{chain.invalid} 步失效已跳过）" if chain.invalid else ""
            text = (f"命中 0 / {pool} 只（面板条件命中 {len(self._rows_base)} 只，"
                    f"策略筛选后为 0）{extra}")
        else:
            text = f"命中 {total} / {pool} 只 · {self._result.cond.label()}"
            if chain_active and chain is not None:
                text += f" · {chain.chain_text()}"
        if self._dirty:
            text = f"陈旧结果 · {text}（条件已变，点【开始筛选】重算）"
        self.lb_stat.setText(text)

    def _paint_summary(self, dirty: bool) -> None:
        self.lb_summary.setObjectName("dirtyHint" if dirty else "hint")
        self.lb_summary.style().unpolish(self.lb_summary)
        self.lb_summary.style().polish(self.lb_summary)
        if self._result is None:
            self.lb_summary.setText("尚未筛选 · 设定条件后点【开始筛选】")
            return
        res = self._result
        meta = res.meta
        head = "条件已变更 · 点【开始筛选】" if dirty else "已完成"
        cost = f"用时 {res.elapsed:.1f}s"
        if res.quote_refresh > 0:
            cost = f"{cost} + 刷新 {res.quote_refresh:.1f}s"
        parts = [
            head,
            f"命中 {res.count} / {meta.pool} 只",
        ]
        chain = self._chain_result
        if chain is not None and chain.active:
            parts.append(chain.chain_text())
        parts += [
            f"判定日 {meta.judge_first}~{meta.judge_last}（M={res.cond.m_days}）",
            f"N={res.cond.n_days}",
            f"前复权（基准 {meta.base_date}）",
            f"样本不足 {res.small_count} 只",
            f"扫描 {res.scanned_days} 个交易日 / {res.scanned_rows:,} 行",
            cost,
        ]
        # 实时口径的完整文案**不进摘要行**：摘要行是单行 QLabel，超宽会被硬裁
        # （不是省略号）。那句话在下方提示行 + 左上角「● 含实时」角标里已经完整
        # 说过一遍，这里只留 tooltip 全文，摘要行只保留「刷新 4.1s」这个事实。
        self.lb_summary.setText(" · ".join(parts))
        tip = list(parts)
        if res.live_note:
            tip.append(f"实时：{res.live_note}")
        self.lb_summary.setToolTip("\n".join(tip))
        self.lb_live.setText("● 含实时" if meta.live_date else "● 纯历史")

    # ---------------- 排序 / 交互 ----------------
    def _default_desc(self, key: str) -> bool:
        return key != "code"

    def _on_column_toggled(self, key: str, checked: bool) -> None:
        """可选列显隐。列序固定为「默认列 + 被勾选的可选列（按定义顺序）」，
        否则用户每勾一次列，表头顺序都会跳一次。"""
        keep = {k for k in OPTIONAL_KEYS if k in self._visible_keys}
        if checked:
            keep.add(key)
        else:
            keep.discard(key)
        self._apply_keys(list(DEFAULT_KEYS) + [k for k in OPTIONAL_KEYS if k in keep])

    def _apply_keys(self, keys: list[str]) -> None:
        """统一的列集切换入口：按列、按宽、同步菜单勾选、重排。

        抽屉展开/收起走的也是这里，所以「紧凑列集」不会把「列 ▾」的勾选状态弄乱。
        """
        keys = list(keys)
        if keys == self._visible_keys:
            return
        self._visible_keys = keys
        self.model.set_columns(keys)
        for index, k in enumerate(keys):
            self.table.setColumnWidth(index, COL_WIDTH.get(k, 90))
        for k, act in self._col_actions.items():
            act.blockSignals(True)
            act.setChecked(k in keys)
            act.blockSignals(False)
        self._on_sort_changed()

    def _on_header_clicked(self, section: int) -> None:
        """表头点击排序。基类用的是静态 `COL_KEYS`，本页列会变，必须按当前列取。"""
        if not 0 <= section < len(self._visible_keys):
            return
        key = self._visible_keys[section]
        if key == self._sort_key:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_key = key
            self._sort_desc = self._default_desc(key)
        self.cb_sort.blockSignals(True)
        self.cb_sort.setCurrentIndex(max(self.cb_sort.findData(key), 0))
        self.cb_sort.blockSignals(False)
        self.cb_order.blockSignals(True)
        self.cb_order.setCurrentIndex(0 if self._sort_desc else 1)
        self.cb_order.blockSignals(False)
        self._refresh_view(reset_page=True)

    def _on_row_double(self, index: QModelIndex) -> None:
        hit = self.model.row_at(index.row())
        if hit is None:
            return
        win = self.window()
        # 主窗口提供 goto_operation 时切页；否则退化为复制代码（离线自检就是这条路径）
        if hasattr(win, "goto_operation"):
            win.goto_operation("daily", code=hit.code)
            self._say(f"已跳转到历史日线 · {hit.code} {hit.name}")
            return
        QApplication.clipboard().setText(hit.code)
        self._hint(f"已复制代码 {hit.code} {hit.name}")

    def _on_context_menu(self, pos) -> None:
        index = self.table.indexAt(pos)
        if not index.isValid():
            return
        hit = self.model.row_at(index.row())
        if hit is None:
            return
        menu = QMenu(self.table)
        act_quote = add_quote_action(menu, hit.code, hit.name)
        if act_quote is not None:
            menu.addSeparator()
        act_code = menu.addAction("复制代码")
        act_row = menu.addAction("复制整行（Tab 分隔）")
        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is act_quote:
            ok, msg = open_stock_quote(hit.code, hit.name)
            if ok:
                self._say(msg)
            else:
                self._hint(msg)
        elif chosen is act_code:
            QApplication.clipboard().setText(hit.code)
            self._say(f"已复制代码 {hit.code}")
        elif chosen is act_row:
            cells = [screen_export_cell(hit, k) for k in self._visible_keys]
            QApplication.clipboard().setText("\t".join(cells))
            self._say(f"已复制整行 {hit.code} {hit.name}")

    # ---------------- 状态栏 / 导出 ----------------
    def status_payload(self) -> dict:
        res = self._result
        criteria = res.cond.label() if res is not None else ""
        chain = self._chain_result
        if chain is not None and chain.active:
            chain_text = chain.chain_text()
            criteria = f"{criteria} · {chain_text}" if criteria else chain_text
        return {
            "label": "结果",
            "unit": ROW_UNIT,
            "snap_at": (self._base.data_end if self._base is not None else ""),
            "rows": len(self._rows_all),
            "hits": len(self._rows_filtered),
            "criteria": criteria,
        }

    def export_csv(self, path: str | None = None) -> str:
        """导出当前过滤 + 排序后的全量（UTF-8 BOM，首行即表头，不带注释行）。"""
        if not self._rows_view:
            self._hint("当前没有可导出的结果 · 先点【开始筛选】")
            return ""
        if not path:
            cond = self._cond_last or self.build_condition()
            stamp = time.strftime("%Y%m%d")
            default = f"screen_{cond.direction}_N{cond.n_days}_M{cond.m_days}_{stamp}.csv"
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出筛选结果", default, "CSV 文件 (*.csv)",
            )
            if not path:
                return ""
        headers = [COL_TITLE[k] if k != "ref" else self.model.ref_title
                   for k in self._visible_keys]
        rows = [[screen_export_cell(h, k) for k in self._visible_keys]
                for h in self._rows_view]
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                import csv as _csv

                writer = _csv.writer(fh)
                writer.writerow(headers)
                writer.writerows(rows)
        except OSError as exc:
            log.exception("导出筛选结果失败 · %s", path)
            self._hint(f"导出失败 · {clip(str(exc), 40)}")
            return ""
        self._hint(f"已导出 {len(rows)} 行 → {path}")
        log.info("已导出筛选结果 · %s 行 · %s", len(rows), path)
        return path

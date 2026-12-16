"""诊股评分操作页：上方「筛选与数据」面板 + 下方列表输出面板。

两种动作，判据只有一条 —— 会不会发 HTTP 请求：
1. 会发请求：【拉取数据】取全市场评分并入库；【刷新申万数据】重建本地行业映射
2. 零请求：【条件筛选】在上次快照上重算；【读取数据】从本地库恢复快照；
   【清空缓存】只清界面内存（库不动，可再读回）；【清除数据】清空入库数据

筛选为**覆盖式**：结果恒等于「快照 × 面板上当前可见的全部条件」，
因此改条件可放宽、可改回，不存在回不去的中间态，也不需要筛选栈。
条件框在应用后**保留原值**，用户能看见生效值；若框内与生效值不一致，
下方提示「条件已修改，尚未应用」，避免把未点击误认为没生效。

六个评分项**并列**参与筛选：每项各带一个比较运算符（不限 / ≥ / ≤ / > / < / =），
运算符为空即该项不参与。项间关系由「满足全部 / 满足任一」决定；
行业与关键词是硬过滤，恒为「且」，不受该开关影响。

评分值实测恒为 1–10 的整数（5225 行 × 6 项无一小数），故输入改为整数步进，
不再提供 7.5 这类数据中不存在的档位。

二级行业来自本地申万映射表（data/sw_l2_map.csv），运行时只读、不发请求；
仅在点【刷新申万数据】时才联网重建（见 core/swmap.py）。
"""
from __future__ import annotations

import csv
import time
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, Qt, QThread, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core.api import COL_KEYS, COLUMNS, BaiduRatingClient, RankRow
from core.applog import get_logger
from core.store import get_store
from core.strategy_filter import run_chain
from core.strategy_store import RATING_ADAPTER, get_strategy_store
from core.swmap import SwMap, get_map, reload_map
from ui.strategy_panel import StrategyPanel
from ui.table_page import (
    HINT_LIMIT,
    PageSplitter,
    TablePage,
    clip,
    friendly_error,
)

log = get_logger("rating")


def _repolish(widget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)

SCORE_COLS = {
    "avgScore", "techScore", "analystScore", "fundScore", "rvScore", "riskScore",
}
SCORE_DEEP = QColor("#c62828")   # ≥8
SCORE_MID = QColor("#e65100")    # 6–8

# 界面无数据时的统一提示：两条来源并列，避免用户以为只能联网
NO_DATA_HINT = "暂无快照 · 点【拉取数据】联网取数，或点【读取数据】从本地库恢复"
SCORE_LOW = QColor("#8d8d8d")    # <6
MUTED = QColor("#9aa0a6")

SORT_ATTR = {
    "avgScore": "avg_score", "techScore": "tech", "analystScore": "analyst",
    "fundScore": "fund", "rvScore": "rv", "riskScore": "risk",
    "stockCode": "code", "goUp": "go_up", "firstIndustryName": "industry",
    "secondIndustryName": "l2_name",
}


# ---------------------------------------------------------------- 筛选条件
SCORE_OPTIONS = [
    ("avg_score", "综合评分"),
    ("tech", "价格动量"),
    ("analyst", "收益预测"),
    ("fund", "财务分析"),
    ("rv", "相对估值"),
    ("risk", "风险分析"),
]
SCORE_LABEL = dict(SCORE_OPTIONS)

# 运算符：空串 = 该项不参与筛选。整数上 `>` 与 `>=` 并不等价（>8 只含 9、10），故一并保留。
OPS: list[tuple[str, str]] = [
    ("", "不限"),
    (">=", "≥"),
    ("<=", "≤"),
    (">", ">"),
    ("<", "<"),
    ("==", "="),
]
OP_SYMBOL = dict(OPS)


@dataclass(frozen=True)
class ScoreCond:
    """单个评分项的条件：一个比较运算符 + 一个 1–10 的整数阈值。

    `op` 为空表示该项不参与筛选 —— 运算符本身承担了「是否启用」，
    不需要额外的勾选框，也不会出现 min>max 这种自相矛盾的组合。
    """

    op: str = ""
    value: int = 5

    def active(self) -> bool:
        return bool(self.op)

    def match(self, score: float | None) -> bool:
        """评分缺失（接口返回 `--`）一律判不满足：区间收紧即视为不合格。"""
        if score is None:
            return False
        v = self.value
        if self.op == ">=":
            return score >= v
        if self.op == "<=":
            return score <= v
        if self.op == ">":
            return score > v
        if self.op == "<":
            return score < v
        return score == v

    def text(self, name: str) -> str:
        return f"{name} {OP_SYMBOL.get(self.op, self.op)}{self.value}"


@dataclass
class FilterCriteria:
    """一组筛选条件。覆盖式：恒以快照为基准重算，不叠加、不留历史。

    `scores` 只存参与筛选的项（运算符非空），按 `mode` 聚合；
    行业 / 二级 / 关键词恒为「且」，不受 mode 影响 —— 否则「满足任一」
    会把行业条件也变成或，与用户「在某行业内挑股」的意图相悖。
    """

    mode: str = "and"  # "and" 满足全部 / "or" 满足任一
    scores: dict[str, ScoreCond] = field(default_factory=dict)
    keyword: str = ""
    industry_code: str = ""
    industry_name: str = ""
    l2_code: str = ""       # 申万二级分类码（来自本地映射表，零请求）
    l2_name: str = ""

    def is_noop(self) -> bool:
        return not (self.scores or self.keyword or self.industry_code or self.l2_code)

    def _scores_hit(self, row: RankRow) -> bool:
        if not self.scores:  # 无评分项条件时不参与聚合，避免 any([])=False
            return True
        hits = [
            cond.match(getattr(row, attr, None))
            for attr, cond in self.scores.items()
        ]
        return all(hits) if self.mode == "and" else any(hits)

    def match(self, row: RankRow) -> bool:
        if self.industry_code and row.industry_code != self.industry_code:
            return False
        if self.l2_code:
            entry = get_map().get(row.code)
            if entry is None or entry.l2_code != self.l2_code:
                return False
        if self.keyword:
            kw = self.keyword.upper()
            if kw not in row.code.upper() and kw not in row.name.upper():
                return False
        return self._scores_hit(row)

    def label(self) -> str:
        parts: list[str] = []
        if self.industry_code:
            parts.append(f"行业 {self.industry_name or self.industry_code}")
        if self.l2_code:
            parts.append(f"二级 {self.l2_name or self.l2_code}")
        conds = [
            cond.text(SCORE_LABEL.get(attr, attr))
            for attr, cond in self.scores.items()
        ]
        if conds:
            joiner = " 且 " if self.mode == "and" else " 或 "
            # 六项全设时整串会撑爆状态行，只列前两项再报总数
            if len(conds) > 2:
                parts.append(joiner.join(conds[:2]) + f" 等 {len(conds)} 项")
            else:
                parts.append(joiner.join(conds))
        if self.keyword:
            # 关键词无长度限制，用户粘一整段也能把状态行撑爆；这里只影响呈现，不影响匹配
            parts.append(f"含「{clip(self.keyword, 24)}」")
        return " · ".join(parts) if parts else "无条件"

    def same_as(self, other: "FilterCriteria") -> bool:
        """比较条件本身（不比较呈现用的 industry_name / l2_name）。"""
        return (
            self.mode == other.mode
            and self.scores == other.scores
            and self.keyword == other.keyword
            and self.industry_code == other.industry_code
            and self.l2_code == other.l2_code
        )


# ---------------------------------------------------------------- 表格模型
class RatingModel(QAbstractTableModel):
    def __init__(self) -> None:
        super().__init__()
        self._rows: list[RankRow] = []
        self._offset = 0

    def set_rows(self, rows: list[RankRow], offset: int = 0) -> None:
        self.beginResetModel()
        self._rows = rows
        self._offset = offset
        self.endResetModel()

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
        value: Any = getattr(row, {
            "stockCode": "code", "stockName": "name", "stockExchange": "exchange",
            "avgScore": "avg_score", "techScore": "tech", "analystScore": "analyst",
            "fundScore": "fund", "rvScore": "rv", "riskScore": "risk",
            "goUp": "go_up", "firstIndustryName": "industry",
            "secondIndustryName": "l2_name",
        }[key])

        if role == Qt.DisplayRole:
            if key == "secondIndustryName":
                return value or "—"  # 未进映射表（B 股）或映射表未生成
            if key in SCORE_COLS:
                return "--" if value is None else f"{value:g}"
            return value
        if role == Qt.TextAlignmentRole:
            if key in SCORE_COLS or key in {"stockCode", "stockExchange", "goUp"}:
                return int(Qt.AlignCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            if key in SCORE_COLS:
                if value is None:
                    return MUTED
                if value >= 8:
                    return SCORE_DEEP
                if value >= 6:
                    return SCORE_MID
                return SCORE_LOW
            if key in {"goUp", "secondIndustryName"} and not value:
                return MUTED
            if key == "goUp" and str(value) == "--":
                return MUTED
        return None


# ---------------------------------------------------------------- 取数线程
class FetchWorker(QObject):
    """拉取全市场评分快照。

    恒取全市场：早期版本支持按行业下发接口参数，但那样拿到的快照只含单一行业，
    既无法跨行业后筛、又会被 store 拒收（避免与全市场快照重复计数），
    反而让按行业查看变成"必须重新联网"。全市场 5224 只仅 3 页，本地筛 13.6ms，
    直接恒取全市场更简单也更快。
    """

    finished = Signal(list, float)
    failed = Signal(str)
    progress = Signal(str)

    def run(self) -> None:
        t0 = time.perf_counter()
        try:
            rows = BaiduRatingClient().fetch_all(on_progress=self.progress.emit)
            self.finished.emit(rows, time.perf_counter() - t0)
        except Exception as exc:  # noqa: BLE001
            # 槽函数里的异常不走 sys.excepthook，必须自己记堆栈
            log.exception("拉取线程失败")
            self.failed.emit(str(exc))


class SwMapWorker(QObject):
    """从 Tushare 重建申万映射表。唯一会联网更新映射的入口。"""

    finished = Signal(dict)
    failed = Signal(str)
    progress = Signal(str)

    def run(self) -> None:
        try:
            self.finished.emit(SwMap().refresh(self.progress.emit))
        except Exception as exc:  # noqa: BLE001
            log.exception("申万映射刷新线程失败（原映射表未改动）")
            self.failed.emit(str(exc))


class StoreWorker(QObject):
    """把本次快照落进 SQLite（历史看板用）。

    必须在后台线程：实测在 47 万行库上写一天快照要 740–940ms，放主线程会明显卡顿。
    失败只上报，不影响本次查询结果（入库失败 ≠ 查询失败）。
    """

    done = Signal(dict)
    failed = Signal(str)

    def __init__(
        self,
        rows: list,
        fetched_at: str,
        cost_s: float,
        l2_hit: int,
        l2_total: int,
        map_version: str,
        dim_l2: list,
        scope_l1: str,
        scope_l2: str,
    ) -> None:
        super().__init__()
        self._rows = rows
        self._fetched_at = fetched_at
        self._cost = cost_s
        self._hit = l2_hit
        self._total = l2_total
        self._map_version = map_version
        self._dim_l2 = dim_l2
        self._scope_l1 = scope_l1
        self._scope_l2 = scope_l2

    def run(self) -> None:
        try:
            res = get_store().save_snapshot(
                self._rows,
                fetched_at=self._fetched_at,
                cost_s=self._cost,
                l2_hit=self._hit,
                l2_total=self._total,
                scope_l1=self._scope_l1,
                scope_l2=self._scope_l2,
                map_version=self._map_version,
                dim_l2=self._dim_l2,
            )
            self.done.emit(res)
        except Exception as exc:  # noqa: BLE001
            log.exception("入库线程失败（本次结果不受影响）")
            self.failed.emit(str(exc))


def rows_from_snapshot(payload: dict) -> list[RankRow]:
    """把 `store.read_latest_snapshot()` 的 dict 行还原成 `RankRow`。

    一级行业取库内反查结果（`l1_code → l1_name`），未命中二级的股票为空串——
    这与取数路径的兜底不同：实时路径保留榜单原值，读库路径没有榜单可依。
    """
    return [
        RankRow(
            code=r["code"],
            name=r["name"],
            exchange=r["exchange"],
            avg_score=r["avg_score"],
            tech=r["tech_score"],
            analyst=r["analyst_score"],
            fund=r["fund_score"],
            rv=r["rv_score"],
            risk=r["risk_score"],
            go_up=r["go_up"],
            industry=r["l1_name"] or "",
            industry_code=r["l1_code"] or "",
            l2_name=r["l2_name"] or "",
            l2_code=r["l2_code"] or "",
        )
        for r in payload["rows"]
    ]


class StoreReadWorker(QObject):
    """从 SQLite 读出最新快照并还原为 RankRow 列表（离线读取）。"""

    done = Signal(dict)
    failed = Signal(str)

    def run(self) -> None:
        try:
            res = get_store().read_latest_snapshot()
            rows = rows_from_snapshot(res)
            self.done.emit(
                {
                    "snap_date": res["snap_date"],
                    "fetched_at": res["fetched_at"],
                    "rows": rows,
                }
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("读库线程失败")
            self.failed.emit(str(exc))


class StoreClearWorker(QObject):
    """清除诊股评分的两张表（`fact_rating` + `snap`），保留表结构与其他表。

    这里刻意**不**走全库清空那条路（那会把日线、每日指标、维表一起删掉），
    2026-12-14 曾因此在本页一次删掉 790 万行别人的数据 —— 本页只调
    `store.clear_rating()`（`fact_rating` + `snap`）。
    """

    done = Signal(dict)
    failed = Signal(str)

    def run(self) -> None:
        try:
            self.done.emit(get_store().clear_rating())
        except Exception as exc:  # noqa: BLE001
            log.exception("清评分线程失败")
            self.failed.emit(str(exc))


# ---------------------------------------------------------------- 页面
class RatingPage(TablePage):
    PAGE_SIZES = ["50", "100", "200", "500", "全部"]
    HINT_LIMIT = HINT_LIMIT
    DEFAULT_SORT = "avgScore"
    DEFAULT_SORT_ATTR = "avg_score"
    SORT_ATTR = SORT_ATTR
    COL_KEYS = COL_KEYS
    EMPTY_STAT = "暂无快照 · 等待取数或读库"

    def __init__(self) -> None:
        super().__init__()
        self._init_page_state()
        self._strategy = get_strategy_store("rating")
        self._chain_result = None
        self._rows_base: list[RankRow] = []
        self._last_cost = 0.0
        self._snapshot_at = ""
        self._swmap: SwMap = get_map()   # 只读快照，刷新时整体换掉
        self._l2_hit: tuple[int, int] = (0, 0)  # (命中二级映射, 快照总数)
        self._map_busy = False
        self._store_worker: StoreWorker | None = None  # 落库线程保活
        self._store_read_worker: StoreReadWorker | None = None
        self._store_clear_worker: StoreClearWorker | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        # 面板与榜单之间放一条可拖动的横杠：默认按面板的自然高度分割（与改造前
        # 像素级一致：面板 162 + 手柄 10 → 榜单从 y=172 开始），拉伸因子 0:1
        # 保证「窗口变高只给表格」，面板不会跟着长出留白。
        self.panel = self._build_control_panel()
        self.output = self._build_output_panel()
        self.split = PageSplitter(self)
        self.split.setObjectName("vsplit")
        self.split.addWidget(self.panel)
        self.split.addWidget(self.output)
        self.split.setStretchFactor(0, 0)
        self.split.setStretchFactor(1, 1)
        self.split.setChildrenCollapsible(False)
        self.split.setCollapsible(0, True)   # 面板可收起（双击分隔条），表格不可
        self.split.setCollapsible(1, False)
        self.split.setHandleWidth(10)        # 与 root.spacing 同宽，视觉上仍是 10px 间隙
        self.split.handle_double_clicked.connect(self.toggle_panel_fold)
        # 拖动到顶也会收起（Qt 对可折叠子控件会直接归 0），按钮文案得跟着走
        self.split.splitterMoved.connect(self._on_split_moved)
        self._panel_h = self.panel.sizeHint().height()   # 「展开」时的还原高度
        self.split.setSizes([self._panel_h, 560])
        root.addWidget(self.split)

        self._load_scope_options()  # 行业选项走本地映射，启动不联网
        self._recompute()           # 空快照也走一遍，让页脚/生效条件行同为「暂无快照」

    # ---------------- 状态外发（状态栏 / 进度条） ----------------
    def status_payload(self) -> dict:
        """当前快照与筛选状态。

        主窗口在切页时调它补一次首屏同步——页面构造期就重算过一遍，
        那时 `status_changed` 还没被连上，信号发出去了也没人收。
        """
        return {
            "snap_at": self._snapshot_at,
            "rows": len(self._rows_all),
            "hits": len(self._rows_filtered),
            "criteria": self._criteria.label() if self._criteria else "",
        }

    def _is_busy(self) -> bool:
        """拉取/读库/清库与映射刷新共用一根进度条，任一在跑就算忙。"""
        return self._busy or self._map_busy

    # ---------------- 面板：筛选与数据（原「取数条件」与「后置筛选」合并） ----------------
    def _build_control_panel(self) -> QWidget:
        """单一面板：数据动作 + 六个并列评分项 + 关键词/行业，共 4 行 + 提示行。

        合并理由：取数条件去掉行业下拉后只剩 4 个按钮，独立成面板要占掉一个标题行
        加一份内外边距，而它与筛选本来就共用同一份快照与同一个提示行。
        """
        box = QFrame()
        box.setObjectName("panelAlt")
        outer = QVBoxLayout(box)
        outer.setContentsMargins(14, 10, 14, 12)
        outer.setSpacing(7)

        self.lb_hint = QLabel("就绪 · 数据源 finance.pae.baidu.com")
        self.lb_hint.setObjectName("hint")
        # 水平 Ignored：这句话不参与面板最小宽度的推导。
        # 否则一条 300+ 字符的异常串会让 minimumSizeHint 从 ~1080 涨到 ~4200，
        # 布局一旦按最小尺寸分配（缩窗、DPI 变化、模态框后的重排），面板就会横向溢出：
        # 六项评分被拉开、右侧动作按钮跑出可视区。
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        self.lb_map = QLabel()
        self.lb_map.setObjectName("hint")

        self.btn_map = QPushButton("刷新申万数据")
        self.btn_map.setToolTip(
            "从 Tushare 重新拉取申万一级/二级分类与成分股，重建本地映射表（约 10–20 秒，会联网）。\n"
            "平时无需点击：取数不会自动更新映射表，只有新增股票需要刷新。"
        )
        self.btn_map.clicked.connect(self.refresh_map)
        self._sync_map_status()

        self.btn_query = QPushButton("拉取数据")
        self.btn_query.setObjectName("primary")
        self.btn_query.setToolTip("从百度接口拉取最新全市场评分，并自动入库为当日快照")
        self.btn_query.clicked.connect(self.run_query)

        self.btn_read = QPushButton("读取数据")
        self.btn_read.setToolTip("从本地库读取最近一次入库的当日快照，恢复到列表（离线查看）")
        self.btn_read.clicked.connect(self.read_from_store)

        self.btn_clear_cache = QPushButton("清空缓存")
        self.btn_clear_cache.setToolTip(
            "清空界面内存中的快照与筛选条件，表格回到「未取数」初态。\n"
            "只清界面、不动本地库 —— 之后点【读取数据】即可原样加载回来。"
        )
        self.btn_clear_cache.clicked.connect(self.clear_cache)

        self.btn_clear_db = QPushButton("清除数据")
        self.btn_clear_db.setToolTip(
            "只清诊股评分的两张表（评分事实 + 快照），保留表结构\n"
            "不动历史日线、每日指标、股票主数据（申万维表也不动）\n"
            "清完可用【拉取数据】重新取，或用【读取数据】确认已空"
        )
        self.btn_clear_db.clicked.connect(self.clear_store)

        # 行 1：标题 + 数据动作。动作按钮放标题行右端，不额外占一整行
        # 顺序按作用对象分组：读/清空缓存管界面内存，清空库/拉取管持久层
        outer.addWidget(self._group_title(
            "筛选与数据",
            "评分项可并列 · 筛选 / 读取 / 清空缓存均零请求",
            trailing=[self.btn_map, self.btn_read, self.btn_clear_cache,
                      self.btn_clear_db, self.btn_query],
        ))

        # 行 2：六个评分项并列，每项＝名称 + 运算符 + 阈值。摊开才能同时设多个条件
        outer.addLayout(self._build_score_row())

        # 行 3：评分项聚合方式 + 关键词 + 行业 + 应用/清除
        outer.addLayout(self._build_cond_row())

        # 行 4：生效条件行（左）＋ 映射状态（右）
        self.state_row = QHBoxLayout()
        self.state_row.setSpacing(6)
        self._build_state_widgets()
        outer.addLayout(self.state_row)
        self._rebuild_state_row()

        outer.addWidget(self.lb_hint)
        # 面板被拖高时，多出来的高度落在这一条上（留白在底部），
        # 而不是把提示行撑高、让文字在框里浮到中间
        outer.addStretch(1)
        return box

    def _build_score_row(self) -> QHBoxLayout:
        self.score_labels: dict[str, QLabel] = {}
        self.score_ops: dict[str, QComboBox] = {}
        self.score_vals: dict[str, QSpinBox] = {}

        row = QHBoxLayout()
        row.setSpacing(0)
        for attr, name in SCORE_OPTIONS:
            lb = QLabel(name)
            lb.setObjectName("fieldLabel")
            lb.setMinimumWidth(56)
            if attr == "analyst":
                lb.setToolTip("接口仅约 1505/5225 只有该评分（其余返回 --）；"
                              "一旦设为条件，无值的股票会被排除")

            cb = QComboBox()
            for op, sym in OPS:
                cb.addItem(sym, op)
            cb.setFixedWidth(62)
            cb.setToolTip("选择比较方式；「不限」表示该项不参与筛选")
            cb.currentIndexChanged.connect(lambda _i, a=attr: self._on_score_op_changed(a))

            sp = QSpinBox()
            sp.setRange(1, 10)      # 实测评分恒为 1–10 整数，无小数档位
            sp.setSingleStep(1)
            sp.setValue(5)
            sp.setFixedWidth(52)
            sp.setEnabled(False)    # 运算符为「不限」时该项不参与，阈值不可改
            sp.valueChanged.connect(lambda _v, a=attr: self._on_score_value_changed(a))

            self.score_labels[attr] = lb
            self.score_ops[attr] = cb
            self.score_vals[attr] = sp

            # 每项包一个等分格：六项撑满整行，避免左挤右空
            cell = QWidget()
            cl = QHBoxLayout(cell)
            cl.setContentsMargins(0, 0, 0, 0)
            cl.setSpacing(3)
            cl.addWidget(lb)
            cl.addWidget(cb)
            cl.addWidget(sp)
            cl.addStretch(1)
            row.addWidget(cell, 1)
        return row

    def _build_cond_row(self) -> QHBoxLayout:
        self.cb_mode = QComboBox()
        self.cb_mode.addItem("全部满足", "and")
        self.cb_mode.addItem("任一满足", "or")
        self.cb_mode.setFixedWidth(92)
        self.cb_mode.setToolTip(
            "多个评分项之间的关系。「满足全部」＝同时达标（筛精选）；"
            "「满足任一」＝有一项达标即可（找亮点）。\n行业与关键词恒为「且」，不受此项影响。"
        )
        self.cb_mode.currentIndexChanged.connect(lambda _i: self._on_filter_input_changed())

        self.ed_keyword = QLineEdit()
        self.ed_keyword.setPlaceholderText("代码 / 名称，模糊匹配")
        self.ed_keyword.setClearButtonEnabled(True)
        self.ed_keyword.setMinimumWidth(150)
        self.ed_keyword.returnPressed.connect(self.apply_filter)
        self.ed_keyword.textChanged.connect(self._on_filter_input_changed)

        self.cb_scope = QComboBox()
        self.cb_scope.addItem("全部行业", "")
        self.cb_scope.setMinimumWidth(104)
        self.cb_scope.currentIndexChanged.connect(self._on_scope_changed)

        # 申万二级：选项来自本地映射表，选中即按分类码匹配，不发请求
        self.cb_scope_l2 = QComboBox()
        self.cb_scope_l2.setMinimumWidth(140)
        self._rebuild_l2_combo()
        self.cb_scope_l2.currentIndexChanged.connect(self._on_filter_input_changed)

        self.btn_strategy = QPushButton("策略筛选")
        self.btn_strategy.setToolTip("打开策略筛选面板：用公共 CSV 文件库对输出列表做交集/排除后置筛选")
        self.btn_strategy.clicked.connect(self.open_strategy_panel)
        self.btn_apply = QPushButton("条件筛选")
        self.btn_apply.setObjectName("primary")
        self.btn_apply.setToolTip("按上方条件在上次查询快照上重算（不发请求）")
        self.btn_apply.clicked.connect(self.apply_filter)
        self.btn_clear = QPushButton("清除筛选")
        self.btn_clear.clicked.connect(self.clear_filters)

        row = QHBoxLayout()
        row.setSpacing(7)
        row.addWidget(self._label("评分项"))
        row.addWidget(self.cb_mode)
        row.addSpacing(6)
        row.addWidget(self._label("关键词"))
        row.addWidget(self.ed_keyword, 1)
        row.addSpacing(6)
        row.addWidget(self._label("行业"))
        row.addWidget(self.cb_scope)
        row.addWidget(self.cb_scope_l2)
        row.addSpacing(4)
        row.addWidget(self.btn_strategy)
        row.addWidget(self.btn_apply)
        row.addWidget(self.btn_clear)
        return row

    def _build_state_widgets(self) -> None:
        """一次性建好生效条件行的控件。

        早期版本每次刷新都 deleteLater + 重建 QLabel，新建控件在布局重算前会保持
        默认几何 (0,0,640,480)，把左侧控件整片遮住 —— 必须复用，不能重建。
        """
        self.lb_state_caption = QLabel("生效条件")
        self.lb_state_caption.setObjectName("fieldLabel")

        self.lb_state_idle = QLabel()
        self.lb_state_idle.setObjectName("hint")

        self.chip_state = QPushButton()
        self.chip_state.setObjectName("chip")
        self.chip_state.setCursor(Qt.PointingHandCursor)
        self.chip_state.setToolTip("清除筛选，回到快照全量")
        self.chip_state.clicked.connect(lambda _checked=False: self.clear_filters())

        self.lb_state_hits = QLabel()
        self.lb_state_hits.setObjectName("hint")

        self.lb_state_dirty = QLabel("· 条件已修改，点【条件筛选】生效")
        self.lb_state_dirty.setObjectName("dirtyHint")

        self.lb_strategy_state = QLabel()
        self.lb_strategy_state.setObjectName("hint")
        self.lb_strategy_state.setVisible(False)

        for widget in (
            self.lb_state_caption, self.lb_state_idle, self.chip_state,
            self.lb_state_hits, self.lb_state_dirty, self.lb_strategy_state,
        ):
            self.state_row.addWidget(widget)
        self.state_row.addStretch(1)
        self.state_row.addWidget(self.lb_map)

    def _group_title(self, title: str, note: str, trailing: list[QWidget] | None = None) -> QWidget:
        wrap = QWidget()
        row = QHBoxLayout(wrap)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        lb = QLabel(title)
        lb.setObjectName("groupTitle")
        note_lb = QLabel(note)
        note_lb.setObjectName("hint")
        row.addWidget(lb)
        row.addWidget(note_lb)
        row.addStretch(1)
        for widget in trailing or []:
            row.addWidget(widget)
        return wrap

    @staticmethod
    def _label(text: str) -> QLabel:
        lb = QLabel(text)
        lb.setObjectName("fieldLabel")
        return lb

    # ---------------- 面板 3：输出 ----------------
    def _build_output_panel(self) -> QWidget:
        box = QFrame()
        box.setObjectName("panel")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        head = QHBoxLayout()
        title = QLabel("评分榜单")
        title.setObjectName("panelTitle")
        self.lb_stat = QLabel("共 0 只")
        self.lb_stat.setObjectName("hint")
        # 面板收起后，分隔条缩到顶部且平时透明 —— 必须留一个常驻入口，
        # 否则「面板去哪了」无从得知。按钮在榜单标题行，行恒在。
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
        for key, label in COLUMNS:
            if key in SCORE_COLS or key in {"stockCode", "goUp"}:
                self.cb_sort.addItem(label, key)
        self.cb_sort.setCurrentIndex(self.cb_sort.findData("avgScore"))
        self.cb_sort.currentIndexChanged.connect(self._on_sort_changed)

        self.cb_order = QComboBox()
        self.cb_order.addItems(["降序", "升序"])
        self.cb_order.currentIndexChanged.connect(self._on_sort_changed)

        self.cb_size = QComboBox()
        self.cb_size.addItems(self.PAGE_SIZES)
        self.cb_size.setCurrentText("100")
        self.cb_size.currentIndexChanged.connect(lambda _: self._render_page(reset=True))

        self.btn_export = QPushButton("导出 CSV")
        self.btn_export.clicked.connect(self.export_csv)

        head.addWidget(self._label("排序"))
        head.addWidget(self.cb_sort)
        head.addWidget(self.cb_order)
        head.addWidget(self._label("每页"))
        head.addWidget(self.cb_size)
        head.addSpacing(8)
        head.addWidget(self.btn_export)
        head.addSpacing(4)
        self.btn_prev = QPushButton("上一页")
        self.btn_next = QPushButton("下一页")
        self.lb_page = QLabel("1 / 1")
        self.btn_prev.clicked.connect(lambda: self._flip_page(-1))
        self.btn_next.clicked.connect(lambda: self._flip_page(1))
        head.addWidget(self.btn_prev)
        head.addWidget(self.lb_page)
        head.addWidget(self.btn_next)
        layout.addLayout(head)

        self.model = RatingModel()
        self.table = self._make_table(self.model)
        # 6 个评分列取 76：实测表头「综合评分」等需 76，74 会临界截断；交易所 63 同理
        widths = {
            "stockCode": 82, "stockName": 108, "stockExchange": 63, "goUp": 62,
            "firstIndustryName": 96, "secondIndustryName": 120,
        }
        for i, (key, _label_) in enumerate(COLUMNS):
            self.table.setColumnWidth(i, widths.get(key, 76))
        self.page_combo = self.cb_size      # 基类按它算每页条数
        layout.addWidget(self.table, 1)
        return box

    # ---------------- 行业选项（本地，零请求） ----------------
    def _load_scope_options(self) -> None:
        """筛选面板的一级行业选项来自本地申万映射表。

        选项与判定同源：`annotate()` 已把榜单行的一级行业回填为申万口径（码取自 `l1_code`），
        下拉里的码必然能在行上命中，不再依赖「百度行业码恰好等于申万分类码」这一巧合；
        填下拉也不必联网打一次行业树接口：
        启动即可用，也不存在"行业列表加载失败"这条失败路径。
        未生成映射表时下拉只有「全部行业」，但取数与列表的「一级行业」列仍正常（走接口原值）。
        """
        keep = self.cb_scope.currentData() or ""
        self.cb_scope.blockSignals(True)
        self.cb_scope.clear()
        self.cb_scope.addItem("全部行业", "")
        for name, code in self._swmap.l1_options():
            self.cb_scope.addItem(name, code)
        idx = self.cb_scope.findData(keep)
        self.cb_scope.setCurrentIndex(max(idx, 0))
        self.cb_scope.blockSignals(False)
        self._rebuild_l2_combo(keep="")
        log.debug(
            "行业选项已就绪（本地）· 一级 %s 个 · 二级 %s 个",
            self.cb_scope.count() - 1, len(self._swmap.l2_options("")),
        )

    def _on_scope_changed(self) -> None:
        """一级行业变了：二级选项随之收敛，避免选到跨一级的组合。"""
        self._rebuild_l2_combo(keep="")
        self._on_filter_input_changed()

    def _rebuild_l2_combo(self, keep: str | None = None) -> None:
        if keep is None:  # None = 保持当前选择；"" = 重置到「全部二级」
            keep = self.cb_scope_l2.currentData() or ""
        l1_code = self.cb_scope.currentData() or ""
        self.cb_scope_l2.blockSignals(True)
        self.cb_scope_l2.clear()
        self.cb_scope_l2.addItem("全部二级", "")
        options = self._swmap.l2_options(l1_code)
        for name, code in options:
            self.cb_scope_l2.addItem(name, code)
        idx = self.cb_scope_l2.findData(keep)
        self.cb_scope_l2.setCurrentIndex(max(idx, 0))
        self.cb_scope_l2.blockSignals(False)

        has_map = self._swmap.rows > 0
        self.cb_scope_l2.setEnabled(has_map and bool(options))
        if not has_map:
            tip = "映射表未生成，点【刷新申万数据】拉取"
        elif not options:
            tip = "该一级行业下没有二级映射"
        else:
            tip = f"共 {len(options)} 个申万二级行业，括号内为成分股数"
        self.cb_scope_l2.setToolTip(tip)

    # ---------------- 申万映射：手动刷新（唯一联网更新映射的入口） ----------------
    def _sync_map_status(self) -> None:
        # 未生成映射表和过期都需要橙色提示，但都不阻断取数
        warn = self._swmap.is_stale() or self._swmap.rows == 0
        text = self._swmap.status_text()
        if self._l2_hit[1]:
            hit, total = self._l2_hit
            text += f" · 二级命中 {hit}/{total}"
        self.lb_map.setText(text)
        self.lb_map.setObjectName("warnHint" if warn else "hint")
        self.lb_map.style().unpolish(self.lb_map)
        self.lb_map.style().polish(self.lb_map)

    def refresh_map(self) -> None:
        if self._map_busy:
            return
        self._map_busy = True
        self.btn_map.setEnabled(False)
        self.btn_map.setText("刷新中…")
        self.lb_hint.setText("正在刷新申万映射表…")
        self._say("正在刷新申万映射表…")
        self._emit_busy()

        worker = SwMapWorker()
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_progress)  # 细粒度进度只进状态栏
        worker.finished.connect(self._on_map_refreshed)
        worker.failed.connect(self._on_map_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)
        self._threads.append(thread)
        self._map_worker = worker  # 保活，否则信号丢失
        thread.start()

    def _on_map_refreshed(self, stats: dict) -> None:
        self._map_busy = False
        self._emit_busy()
        self.btn_map.setEnabled(True)
        self.btn_map.setText("刷新申万数据")
        self._swmap = reload_map()  # 换成刚写入的新快照
        try:
            get_store().sync_dim_l2(self._swmap.catalog())  # 维表跟着刷新，失败不影响结果
        except Exception:  # noqa: BLE001
            # 以前这里是静默 pass，出问题时完全无迹可查；改记完整堆栈但仍不阻断刷新
            log.exception("申万维表同步失败（不影响本次刷新结果）")

        if self._rows_all:  # 已有快照：按新映射重标二级，条件保持不动
            hit, total = self._swmap.annotate(self._rows_all)
            self._l2_hit = (hit, total)
        self._load_scope_options()  # 映射变了，一级行业列表可能增减
        self._sync_map_status()
        self._recompute()
        self.lb_hint.setText(
            f"映射已刷新 · {stats['rows']} 只 / {stats['l2']} 个二级 · "
            f"耗时 {stats['elapsed']:.1f}s · 已按新映射重算当前结果"
        )
        self._say(f"映射已刷新 · {stats['rows']} 只 · {stats['elapsed']:.1f}s")

    def _on_map_failed(self, msg: str) -> None:
        self._map_busy = False
        self._emit_busy()
        self.btn_map.setEnabled(True)
        self.btn_map.setText("刷新申万数据")
        self._sync_map_status()
        self._report_failure("映射刷新失败", msg, "原映射表未改动，仍可正常取数与筛选")
        QMessageBox.warning(
            self, "刷新申万数据失败",
            "未能从 Tushare 更新申万映射。\n"
            f"{friendly_error(msg)}\n\n本地映射表保持原样，仍可正常取数与筛选。",
        )

    # ---------------- 查询（唯一发请求的入口） ----------------
    def run_query(self) -> None:
        if self._busy:
            log.debug("拉取被忽略：已有任务在跑")
            return
        self._busy = True
        self._set_busy_ui(True)
        self.lb_hint.setText("正在拉取数据源…")
        self._say("正在连接数据源…")
        log.info("用户触发拉取 · 全市场（按行业查看请用行业筛选）")

        worker = FetchWorker()
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_progress)  # 细粒度进度只进状态栏
        worker.finished.connect(self._on_fetched)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)
        self._threads.append(thread)
        self._worker = worker
        thread.start()

    def _set_busy_ui(self, busy: bool) -> None:
        for btn in (self.btn_query, self.btn_apply, self.btn_clear, self.btn_export,
                    self.btn_read, self.btn_clear_cache, self.btn_clear_db,
                    self.btn_strategy):
            btn.setEnabled(not busy)
        self.btn_map.setEnabled(not busy and not self._map_busy)
        for widget in (self.cb_mode, self.cb_scope, self.cb_scope_l2, self.ed_keyword):
            widget.setEnabled(not busy)
        for attr, cb in self.score_ops.items():
            cb.setEnabled(not busy)
            # 阈值框的启用条件有两个：不在忙 且 该项运算符非「不限」
            self.score_vals[attr].setEnabled(not busy and bool(cb.currentData()))
        self._emit_busy()

    def _on_fetched(self, rows: list[RankRow], cost: float) -> None:
        self._busy = False
        self._set_busy_ui(False)
        self._rows_all = rows
        self._last_cost = cost
        self._snapshot_at = time.strftime("%m-%d %H:%M")  # 状态栏统一「月-日 时:分」
        # 二级行业不在接口返回里，取数后按本地映射表回填（纯内存，零请求）
        self._l2_hit = self._swmap.annotate(rows)
        self._sync_map_status()
        # 新快照保留当前后置条件（覆盖式下条件依然有效），只是基准换成新数据
        self._recompute()
        hit, total = self._l2_hit
        # 未命中通常是 B 股（如 201872 招港B）或新上市股：申万分类不覆盖，降级为 —
        miss = "" if hit == total else f"（{total - hit} 只无二级归属，显示为 —）"
        self.lb_hint.setText(
            f"拉取完成 · 快照 {len(rows)} 条 · 耗时 {cost:.1f}s · "
            f"二级命中 {hit}/{total}{miss} · 可点【条件筛选】重算（不发请求）"
        )
        self._say(f"拉取完成 · {len(rows)} 条 · {cost:.1f}s")
        log.info(
            "拉取结果已就绪 · %s 条 · 耗时 %.1fs · 二级命中 %s/%s · 当前条件命中 %s 只",
            len(rows), cost, hit, total, len(self._rows_filtered),
        )
        self._start_store(rows, cost)

    # ---------------- 快照落库（历史看板数据源） ----------------
    def _start_store(self, rows: list[RankRow], cost: float) -> None:
        """后台写入 SQLite。行业裁剪快照会被 store 拒收（避免与全市场快照重复计数）。"""
        worker = StoreWorker(
            rows=rows,
            fetched_at=time.strftime("%Y-%m-%d %H:%M:%S"),
            cost_s=cost,
            l2_hit=self._l2_hit[0],
            l2_total=self._l2_hit[1],
            map_version=self._swmap.map_version(),
            dim_l2=self._swmap.catalog(),
            scope_l1="",  # 恒为全市场快照：不再有行业裁剪批次
            scope_l2="",
        )
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.done.connect(self._on_store_done)
        worker.failed.connect(self._on_store_failed)
        for sig in (worker.done, worker.failed):
            sig.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)
        self._threads.append(thread)
        self._store_worker = worker  # 保活
        thread.start()

    def _append_hint(self, msg: str) -> None:
        """只在提示行仍是本次拉取结果时追加，避免覆盖用户后续操作产生的提示。"""
        text = self.lb_hint.text()
        if text.startswith("拉取完成"):
            self.lb_hint.setText(text + msg)

    def _on_store_done(self, res: dict) -> None:
        if res.get("skipped"):
            self._append_hint(f" · 未落库：{res.get('reason')}")
            return
        self._append_hint(f" · 已入库 {res.get('snap_date')}（{res.get('rows')} 行）")

    def _on_store_failed(self, msg: str) -> None:
        log.error("入库失败 · %s", msg)
        self._append_hint(f" · 入库失败：{friendly_error(msg)}（本次结果不受影响）")

    # ---------------- 从库读取（离线恢复最新快照） ----------------
    def read_from_store(self) -> None:
        if self._busy:
            log.debug("读取被忽略：已有任务在跑")
            return
        self._busy = True
        self._set_busy_ui(True)
        self.lb_hint.setText("正在读取本地库…")
        self._say("正在读取本地库…")
        log.info("用户触发读库（离线恢复最新快照）")

        worker = StoreReadWorker()
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.done.connect(self._on_read_done)
        worker.failed.connect(self._on_read_failed)
        for sig in (worker.done, worker.failed):
            sig.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)
        self._threads.append(thread)
        self._store_read_worker = worker  # 保活
        thread.start()

    def _on_read_done(self, res: dict) -> None:
        self._busy = False
        self._set_busy_ui(False)
        rows: list[RankRow] = res["rows"]
        day = res["snap_date"]
        if not day:
            self.lb_hint.setText("本地库为空，尚无已入库数据。请先点【拉取数据】。")
            self._say("本地库为空 · 无快照可读回")
            log.info("读库结果为空 · 提示用户先拉取")
            return
        self._rows_all = rows
        self._last_cost = 0.0
        self._snapshot_at = res["fetched_at"][5:16] if res["fetched_at"] else day
        self._l2_hit = (0, 0)
        # 二级行业已随库还原（l2_name/l2_code 直接落进 RankRow），无需再 annotate
        self._sync_map_status()
        # 读库恢复全量：只重置面板条件；已保存的策略链照常自动套用
        self._criteria = None
        self._reset_condition_inputs()
        self._recompute()
        self.lb_hint.setText(
            f"已读取本地库快照 {day[5:] if len(day) == 10 else day} · 共 {len(rows)} 只 · "
            f"可继续【条件筛选】重算（不发请求）"
        )
        self._say(f"已读取本地快照 {self._snapshot_at} · {len(rows)} 只")
        log.info("读库结果已恢复到列表 · 快照 %s · %s 只", day, len(rows))

    def _on_read_failed(self, msg: str) -> None:
        self._busy = False
        self._set_busy_ui(False)
        self._report_failure("读取失败", msg)
        QMessageBox.warning(
            self, "读取失败", f"读取本地库失败。\n{friendly_error(msg)}"
        )

    # ---------------- 清空界面缓存（不动本地库） ----------------
    def clear_cache(self) -> None:
        """清掉界面内存里的快照与筛选，把页面退回「未取数」初态。

        与【清除数据】的分工：那条清的是 SQLite、不可撤销；这条只清界面，
        库里的快照仍在，清空后点【读取数据】即可原样加载回来。因此不设二次确认，
        只在提示行告知「库是否还有可读回的快照」，让用户知道自己站在哪一边。
        """
        if not self._rows_all:
            self.lb_hint.setText("界面缓存已是空的 · 无需清空")
            self._say("界面缓存已是空的 · 无需清空")
            log.debug("清空缓存被忽略：界面无快照")
            return
        if self._busy:  # 与读取/清库同一把锁：任务在跑时不动状态
            log.debug("清空缓存被忽略：已有任务在跑")
            return

        rows = len(self._rows_all)
        # 先把条件框退回默认，再清快照，最后让空集合走一遍重算刷新表格与页脚
        self._criteria = None
        self._reset_condition_inputs()
        self._rows_all = []
        self._rows_filtered = []
        self._rows_view = []
        self._page = 0
        self._snapshot_at = ""
        self._last_cost = 0.0
        self._l2_hit = (0, 0)
        self._sync_map_status()   # 抹掉「二级命中 x/y」
        self._recompute()

        recoverable = get_store().has_snapshot()
        if recoverable:
            self.lb_hint.setText(
                f"已清空界面缓存 {rows} 只 · 本地库未受影响 · 点【读取数据】可恢复"
            )
        else:
            self.lb_hint.setText(
                f"已清空界面缓存 {rows} 只 · 本地库无快照，需重新【拉取数据】"
            )
        self._say(
            f"界面缓存已清空 · {rows} 只" + ("，库中仍可读回" if recoverable else "，需重新拉取")
        )
        log.info(
            "清空界面缓存 · %s 只 · 库内快照%s",
            rows, "可读回" if recoverable else "不可读回（需重新拉取）",
        )

    # ---------------- 清除诊股评分数据 ----------------
    def clear_store(self) -> None:
        if self._busy:
            log.debug("清库被忽略：已有任务在跑")
            return
        if not get_store().exists():
            QMessageBox.information(self, "清除数据", "本地库尚无数据，无需清除。")
            return
        # 行数实时查（`stats()` 只 COUNT `snap` / `fact_rating`，轻量）：
        # 确认框里报出"即将删掉多少"，用户才知道自己点的是哪个范围。
        info = get_store().stats()
        facts = info.get("facts", 0)
        snapshots = info.get("snapshots", 0)
        ret = QMessageBox.question(
            self,
            "清除数据",
            f"将清空诊股评分的数据（评分事实 + 快照），此操作不可撤销。\n\n"
            f"不会动：历史日线、每日指标、股票主数据。\n"
            f"当前库内：{facts} 行评分 / {snapshots} 份快照。\n\n"
            f"确定继续吗？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if ret != QMessageBox.Yes:
            log.info("用户取消清库")
            return
        self._busy = True
        self._set_busy_ui(True)
        self.lb_hint.setText("正在清除诊股评分…")
        self._say("正在清除诊股评分…")
        log.warning("用户确认清除诊股评分数据（范围：fact_rating + snap）")

        worker = StoreClearWorker()
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.done.connect(self._on_clear_done)
        worker.failed.connect(self._on_clear_failed)
        for sig in (worker.done, worker.failed):
            sig.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)
        self._threads.append(thread)
        self._store_clear_worker = worker  # 保活
        thread.start()

    def _on_clear_done(self, res: dict) -> None:
        self._busy = False
        self._set_busy_ui(False)
        self.lb_hint.setText(
            f"已清除诊股评分 · 删除 {res.get('removed_facts', 0)} 行评分 / "
            f"{res.get('removed_snapshots', 0)} 份快照"
        )
        self._say(
            f"已清除诊股评分 · 删除 {res.get('removed_facts', 0)} 行评分 / "
            f"{res.get('removed_snapshots', 0)} 份快照"
        )
        log.info(
            "清评分完成 · 删除 %s 行评分 / %s 份快照（其他表未动）",
            res.get("removed_facts", 0), res.get("removed_snapshots", 0),
        )

    def _on_clear_failed(self, msg: str) -> None:
        self._busy = False
        self._set_busy_ui(False)
        self._report_failure("清除失败", msg)
        QMessageBox.warning(
            self, "清除失败", f"清除诊股评分失败。\n{friendly_error(msg)}"
        )

    def _report_failure(self, prefix: str, msg: str, tail: str = "") -> None:
        """失败提示统一出口：提示行只放人话，原文进 tooltip 与日志。

        原文（requests 异常）常含完整 URL 与 SSL 栈，300+ 字符：既看不懂，
        又会把单行标签撑到数千像素宽（见 `lb_hint` 的 Ignored 策略）。
        """
        self.lb_hint.setText(f"{prefix}：{friendly_error(msg)}{(' · ' + tail) if tail else ''}")
        self.lb_hint.setToolTip(f"原始错误（{len(msg)} 字符）：\n{msg}")
        self._say(f"{prefix} · {friendly_error(msg)}")  # 模态框关掉后底部仍留痕
        log.error("%s · %s", prefix, msg)

    def _on_failed(self, msg: str) -> None:
        self._busy = False
        self._set_busy_ui(False)
        self._report_failure("拉取失败", msg, "悬停提示可看原始错误")
        QMessageBox.warning(
            self,
            "拉取失败",
            "数据获取失败。\n"
            f"{friendly_error(msg)}\n\n"
            "完整异常已写入 logs/app.log；界面提示行悬停同样可见。",
        )

    # ---------------- 条件筛选（零请求，覆盖式） ----------------
    def _inputs_as_criteria(self) -> FilterCriteria:
        """把面板上的当前值读成一条件（不代表已生效）。"""
        ind_code = self.cb_scope.currentData() or ""
        l2_code = self.cb_scope_l2.currentData() or ""
        scores = {
            attr: ScoreCond(op=cb.currentData() or "", value=self.score_vals[attr].value())
            for attr, cb in self.score_ops.items()
            if cb.currentData()          # 只收集运算符非空的项
        }
        return FilterCriteria(
            mode=self.cb_mode.currentData() or "and",
            scores=scores,
            keyword=self.ed_keyword.text().strip(),
            industry_code=ind_code,
            industry_name=self.cb_scope.currentText() if ind_code else "",
            l2_code=l2_code,
            l2_name=self._swmap.l2_name_of(l2_code) if l2_code else "",
        )

    def apply_filter(self) -> None:
        if not self._rows_all:
            QMessageBox.information(
                self, "条件筛选", "还没有取数结果。\n请先点【拉取数据】联网取数，或点【读取数据】从本地库恢复。"
            )
            return

        criteria = self._inputs_as_criteria()
        # 覆盖式下"全默认条件"就是合法的放宽请求 → 等价于清除筛选，不再拒绝
        self._criteria = None if criteria.is_noop() else criteria
        self._recompute()
        res = self._chain_result
        chain_active = bool(res is not None and res.active)
        log.info(
            "条件筛选 · %s · %s · 命中 %s/%s 只（零请求）",
            self._criteria.label() if self._criteria else "无条件",
            res.chain_text() if res is not None else "无策略链",
            len(self._rows_filtered), len(self._rows_all),
        )

        if self._criteria is None:
            if chain_active and res is not None:
                self.lb_hint.setText(
                    f"条件已全部重置 · {res.chain_text()} · 命中 {len(self._rows_filtered)} 只"
                )
            else:
                self.lb_hint.setText(f"条件已全部重置 · 显示快照全量 {len(self._rows_all)} 只")
            return
        if self._rows_filtered:
            extra = f" · {res.chain_text()}" if chain_active and res is not None else ""
            self.lb_hint.setText(
                f"筛选已应用 · {self._criteria.label()}{extra} · "
                f"命中 {len(self._rows_filtered)} 只"
            )
            return
        if self._rows_base:
            # 面板条件有命中，但被策略筛选筛空（含失效全部跳过/链本身命中 0）
            if res is not None and res.invalid:
                self.lb_hint.setText(
                    "当前条件下命中 0 只 · 策略筛选有失效步骤（已跳过），请打开【策略筛选】检查"
                )
            else:
                self.lb_hint.setText(
                    "当前条件下命中 0 只 · 策略筛选后为 0，打开【策略筛选】调整步骤"
                )
        else:
            # 命中 0 条只可能是条件互相冲突（快照恒为全市场，不会再被取数条件裁剪）
            self.lb_hint.setText(
                "当前条件下命中 0 只 · 放宽所选评分项区间或清空关键词后重新筛选"
            )

    def _reset_condition_inputs(self) -> None:
        """把条件框全部退回默认值。只动控件，不重算、不写提示。

        抽出来是因为「清除筛选」和「清空缓存」都要回到同一起点，
        而两者对数据的处理不同（前者保留快照，后者清掉快照）。
        """
        widgets: list[QWidget] = [self.cb_mode, self.cb_scope, self.cb_scope_l2, self.ed_keyword]
        widgets += list(self.score_ops.values()) + list(self.score_vals.values())
        for widget in widgets:
            widget.blockSignals(True)
        self.cb_mode.setCurrentIndex(0)  # 回到「满足全部」
        for attr, cb in self.score_ops.items():
            cb.setCurrentIndex(0)        # 回到「不限」
            self.score_vals[attr].setValue(5)
            self.score_vals[attr].setEnabled(False)
            self.score_labels[attr].setStyleSheet("")
        self.cb_scope.setCurrentIndex(0)
        self._rebuild_l2_combo(keep="")
        self.ed_keyword.clear()
        for widget in widgets:
            widget.blockSignals(False)

    def clear_filters(self) -> None:
        """重置条件框并回到全量快照；同时把本页策略筛选置为「未生效」。

        链配置与步骤保留（不删），重新启用需到策略筛选面板打开总开关并保存。
        """
        self._criteria = None
        self._reset_condition_inputs()
        chain = self._strategy.chain("rating")
        has_steps = bool(chain.get("steps"))
        was_enabled = bool(chain.get("enabled"))
        self._strategy.set_chain_enabled("rating", False)
        self._recompute()
        if self._rows_all:
            tail = " · 策略筛选已置为未生效（步骤保留）" if (has_steps and was_enabled) else ""
            self.lb_hint.setText(f"已清除筛选 · 显示快照全量 {len(self._rows_all)} 只{tail}")
        else:
            self.lb_hint.setText(NO_DATA_HINT)
        log.debug(
            "筛选已清除 · 回到全量 %s 只 · 策略筛选未生效（%s 步保留）",
            len(self._rows_all), len(chain.get("steps") or []),
        )

    def _on_score_op_changed(self, attr: str) -> None:
        """运算符决定该项是否参与：选「不限」时阈值框禁用、标签回落为灰色。"""
        active = bool(self.score_ops[attr].currentData())
        self.score_vals[attr].setEnabled(active)
        self.score_labels[attr].setStyleSheet(
            "color:#1a73e8; font-weight:700;" if active else ""
        )
        self._on_filter_input_changed()

    def _on_score_value_changed(self, attr: str) -> None:  # noqa: ARG002
        self._on_filter_input_changed()

    def _on_filter_input_changed(self) -> None:
        """只刷新提示，不触发重算（本次采用点按钮生效）。"""
        self._rebuild_state_row()

    def _is_dirty(self) -> bool:
        """框内条件与已生效条件是否不一致。"""
        current = self._inputs_as_criteria()
        if self._criteria is None:
            return not current.is_noop()
        return not current.same_as(self._criteria)

    def _recompute(self) -> None:
        """以快照为唯一基准：先面板条件，再已保存的策略链（自动生效）。"""
        if self._criteria is None:
            base = list(self._rows_all)
        else:
            base = [row for row in self._rows_all if self._criteria.match(row)]
        self._rows_base = base
        result = self._strategy.apply_chain("rating", base, RATING_ADAPTER)
        self._chain_result = result
        self._rows_filtered = list(result.rows)
        self._rebuild_state_row()
        self._refresh_view(reset_page=True)

    def _rebuild_state_row(self) -> None:
        """只切换已建好控件的文本与可见性，绝不创建/销毁 widget。"""
        has_criteria = self._criteria is not None
        if has_criteria:
            self.chip_state.setText(f"{self._criteria.label()}  ✕")
            self.lb_state_hits.setText(f"命中 {len(self._rows_filtered)} 只")
        else:
            self.lb_state_idle.setText(
                f"未筛选 · 显示快照全量 {len(self._rows_all)} 只"
                if self._rows_all else NO_DATA_HINT
            )

        self.lb_state_idle.setVisible(not has_criteria)
        self.chip_state.setVisible(has_criteria)
        self.lb_state_hits.setVisible(has_criteria)
        self.lb_state_dirty.setVisible(self._is_dirty())
        self._update_strategy_ui()

    def _update_strategy_ui(self) -> None:
        """按钮与生效条件行的策略筛选状态（含失效/未生效，始终明示不静默）。"""
        res = self._chain_result
        if res is None:
            chain = self._strategy.chain("rating")
            res = run_chain([], chain, RATING_ADAPTER, self._strategy.resolve_step)
        steps_n = len(res.steps)
        if steps_n == 0:
            self.btn_strategy.setText("策略筛选")
            self.lb_strategy_state.setVisible(False)
            self.btn_strategy.setToolTip(
                "打开策略筛选面板：用公共 CSV 文件库对输出列表做交集/排除后置筛选"
            )
            return
        obj = "hint"
        if not res.master_enabled:
            btn_text = "策略筛选·未生效"
            label = f"策略筛选：未生效（{steps_n} 步已保存，不作用于列表）"
        elif res.state == "all_invalid":
            btn_text = f"策略筛选·{res.invalid}步失效"
            label = f"策略筛选：{res.invalid} 步失效（已跳过，当前不筛选）"
            obj = "errorHint"
        elif res.state == "empty":
            btn_text = "策略筛选·未生效"
            label = f"策略筛选：无启用步骤（共 {steps_n} 步）"
        elif res.state == "degraded":
            btn_text = f"策略筛选·{res.executed}步生效"
            label = f"策略筛选：生效 {res.executed} 步 · {res.invalid} 步失效已跳过"
            obj = "warnHint"
        else:
            btn_text = f"策略筛选·{res.executed}步生效"
            label = f"策略筛选：生效 {res.executed} 步"
        self.btn_strategy.setText(btn_text)
        self.lb_strategy_state.setText(label)
        self.lb_strategy_state.setObjectName(obj)
        _repolish(self.lb_strategy_state)
        self.lb_strategy_state.setVisible(True)
        tips = [
            "打开策略筛选面板（公共 CSV 文件库 → 交集/排除后置筛选）",
            f"状态：{res.state_label()}",
        ]
        for oc in res.steps:
            if oc.status == "ok":
                rule = "保留命中" if oc.op == "include" else "排除命中"
                tips.append(f"{oc.index}. {rule} · {oc.before}→{oc.after} 只")
            elif oc.status == "invalid":
                tips.append(f"{oc.index}. 失效：{oc.reason}")
            else:
                tips.append(f"{oc.index}. 已停用")
        self.btn_strategy.setToolTip("\n".join(tips))

    # ---------------- 策略筛选面板（CSV 名单后置筛选） ----------------
    def open_strategy_panel(self) -> None:
        if self._busy:
            return
        dlg = StrategyPanel(
            self, "rating", "诊股评分", RATING_ADAPTER, self._strategy,
            base_rows=self._rows_base,
        )
        dlg.saved.connect(self._on_strategy_saved)
        dlg.exec()

    def _on_strategy_saved(self) -> None:
        self._recompute()
        res = self._chain_result
        if res is None or not res.steps:
            msg = "策略筛选已保存 · 当前无步骤"
        else:
            msg = (
                f"策略筛选已保存 · {res.state_label()} · "
                f"命中 {len(self._rows_filtered)}/{len(self._rows_all)} 只"
            )
        self.lb_hint.setText(msg)
        self._say(f"策略筛选已保存 · 命中 {len(self._rows_filtered)}/{len(self._rows_all)} 只")
        log.info(
            "策略筛选已保存并重算 · 命中 %s/%s 只 · %s",
            len(self._rows_filtered), len(self._rows_all),
            res.state if res is not None else "none",
        )

    # ---------------- 视图：排序 / 分页（基类实现，评分列一律「大的在前」） ----------------
    # `_on_sort_changed` / `_on_header_clicked` / `_page_size` / `_flip_page` /
    # `_sorted_rows` / `_refresh_view` / `_render_page` 都在 ui/table_page.py。

    # ---------------- 导出 ----------------
    def export_csv(self) -> None:
        if not self._rows_view:
            QMessageBox.information(
                self, "导出", "当前没有可导出的数据，请先【拉取数据】或【读取数据】。"
            )
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出 CSV", f"诊股评分_{time.strftime('%Y%m%d_%H%M')}.csv", "CSV 文件 (*.csv)"
        )
        if not path:
            return
        headers = [label for _key, label in COLUMNS]
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(headers)
                for row in self._rows_view:
                    d = row.as_dict()
                    writer.writerow([
                        d["stockCode"],
                        d["stockName"],
                        d["stockExchange"],
                        "--" if d["avgScore"] is None else f"{d['avgScore']:g}",
                        "--" if d["techScore"] is None else f"{d['techScore']:g}",
                        "--" if d["analystScore"] is None else f"{d['analystScore']:g}",
                        "--" if d["fundScore"] is None else f"{d['fundScore']:g}",
                        "--" if d["rvScore"] is None else f"{d['rvScore']:g}",
                        "--" if d["riskScore"] is None else f"{d['riskScore']:g}",
                        d["goUp"],
                        d["firstIndustryName"],
                        d["secondIndustryName"],
                    ])
        except OSError as exc:
            log.exception("导出 CSV 失败 · %s", path)
            QMessageBox.critical(self, "导出失败", str(exc))
            return
        self.lb_hint.setText(f"已导出 {len(self._rows_view)} 行 → {path}")
        log.info("已导出 CSV · %s 行 · %s", len(self._rows_view), path)

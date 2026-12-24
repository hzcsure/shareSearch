"""历史日线操作页：两种正交视图（都读 `fact_daily`）+ 全市场逐日入库。

| 标的框 | 视图 | 用什么日期 | 行数量级 | 典型问句 |
|---|---|---|---|---|
| **留空** | 横截面（单日 × 全市场） | 只用【止】那一天 | 5573 | 「11-19 这天谁涨得最多」 |
| 填 6 位代码 | 时间序列（单只 × 时间） | 【起】~【止】 | 243（1 年） | 「这只票这一年怎么走的」 |

两个视图共用同一张表、同一套筛选与排序，但**有两处必须分开处理**（写错不会报错，只会给出错数据）：

1. **前复权**。两个视图**都要算，但算法不同**，因为前者是"一条序列内的基准"，
   后者是"全市场共用一个外部基准"：
   * 时间序列 → `apply_qfq()`，基准 = 区间内最后一根有因子的 K 线；
   * 横截面 → `apply_qfq_cross()`，基准 = **库里最新交易日**的全市场因子，
     每行用自己当日的因子除以自己的基准因子。绝不能用 `apply_qfq()` ——
     它会拿最后一只票的因子去除全市场，得到一堆看起来正常、实际无意义的数字。
   * 横截面的「前复权涨跌%」取当日 `pct_chg`：`pre_close` 已含除权调整，
     两者数学等价（实测差 <3e-4%），不需要额外查上一交易日。
2. **停牌缺口**。缺口是时间序列概念（"这只票在应有交易日里缺了几天"）。
   横截面只有一天，所有行都是同一天，缺口恒为 0 但毫无信息量 —— 改为
   「台账该日 N 行 / 本次 N 行」，说明这天入库是否完整。

**两个动作的语义必须分清**（本页与既有两页最大的不同）：

* 【查询本地】只读 `fact_daily`，**0 请求**；库里没有就提示去【批量入库】。
* 【批量入库】逐日拉全市场（**5 请求/日**：daily + adj_factor + daily_basic +
  stk_limit + suspend_d），
  语义恒为「**只补库里缺的交易日**」——幂等，可反复点，进度栏显示「第 k/N 天」。
  每次开跑前先同步一次**股票主数据**（`stock_basic`，3 请求、一天最多一次）：
  日线里只有"当天有成交的票"，没有上市/退市日期就只能做"活到今天的票"的回测 ——
  那是幸存者偏差。这 3 个请求与入库天数无关，所以单独计数、单独汇报。
* 【清除数据】只清本页的三张表（`fact_daily` + `daily_ingest` + `dim_adj_event`，
  连带 `fact_suspend`），**不动**每日指标与诊股评分（见 `core.store.clear_daily`）。

**数据来源只有本地库这一条**：单只 × 区间的联网查询按钮已按用户决策移除
（docs/13 §11）——那 1 个 `daily` 请求拿不到 `adj_factor` / `total_mv`，
前复权与市值 5 列恒空，与其为残缺路径加请求，不如"先批量入库，之后所有查询读库"。

复权口径（用户已拍板，见 docs/12 §10）：**保留不复权原值 + 另加前复权列**，
不做后复权、不做复权方式下拉。前复权基准 = 区间内最后一个有因子的交易日，
基准日必须写进提示行 —— 同一根 K 线在不同区间里前复权价不同，不写清楚会被当成 bug。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.applog import get_logger
from core.basic import StockBasicClient
from core.daily import (
    DailyClient,
    DailyRow,
    apply_qfq,
    apply_qfq_cross,
    annotate,
    ingest_target_days,
    normalize_code,
    patch_names,
    rows_from_records,
    suspension_gap,
)
from core.store import get_store
from core.swmap import get_map
from core.tsdaily import MAX_ROWS, SIZE_COLOR_HEX, bucket_range, normalize_date, today_iso
from ui.table_page import PageSplitter, TablePage, clip, friendly_error

log = get_logger("daily")

PAGE_SIZES = ["50", "100", "200", "500", "全部"]

NO_DATA_HINT = ("本地暂无日线 · 点【批量入库】补全市场（逐日 5 请求）；"
                "标的留空 = 查最近交易日全市场，填代码 = 查该股时间序列")

HINT_LIMIT = 118

#: 保留窗口的**下限**（交易日）。1 年 ≈ 243 天，取 250 留余量。
#: 注意：它已经不是"每天删到 250"。实际保留窗口由 `retain_days_for()` 算 ——
#: 写死 250 会把用户刚花两小时取的 3 年数据在一分钟内删光。
RETAIN_DAYS = 250

#: 批量入库档位：(文案, 目标)。**正数 = 交易日个数，负数 = 自然年**
#: （编码与理由见 `core.daily.ingest_target_days`）。
#:
#: 3 年 / 5 年两个档位是给回测用的：243 天只够看一个季度级的行情，
#: 不足一个完整牛熊，任何"择时"结论都站不住。代价也要说清楚（写在 tooltip 里）：
#: 5 年 ≈ 1215 个交易日 × 5 请求 ≈ 6000 请求、串行约 5–6 小时、库增约 700MB。
RANGE_CHOICES: tuple[tuple[str, int], ...] = (
    ("近 5 年全量", -5),
    ("近 3 年全量", -3),
    ("近 1 年全量", -1),
    ("最近 250 个交易日", 250),
    ("最近 60 个交易日", 60),
    ("最近 20 个交易日", 20),
    ("最近 5 个交易日", 5),
    ("最近 1 个交易日", 1),
)


def retain_days_for(want: int, have: int) -> int:
    """本次入库后保留多少个交易日 = `max(下限 250, 本次目标, 库里已有天数)`。

    为什么不能写死 250：`prune_daily()` 挂在每次批量入库的末尾，写死就等于
    "用户选了 3 年、入库两小时、末尾一秒删掉 2 年多"。

    为什么还要带 `have`：库里已有 3 年，用户这次只想补最近 5 天，
    按 `max(250, 5)` 算会把 3 年删光 —— 补数动作绝不该销毁历史。

    三条合起来的后果是：**正常使用下自动裁剪不再删任何东西**。这是刻意的取舍：
    库是给回测用的，静默删数据比多占 500MB 糟得多。要真正缩减库，
    走【清除数据】重新入库（那里有二次确认与范围说明）。
    """
    return max(int(RETAIN_DAYS), int(want), int(have))

#: 列定义：(键, 标题, 宽度)。
#: 全部列 `Interactive` + `setStretchLastSection(True)`，**不对单列设 Stretch**
#: （docs/09 已定：Stretch 列不接受拖拽，会让整表看起来"调不动"）。
#: 21 列合计 1710px，超出窗口视口 → 横向滚动，这是可接受的；
#: 压到视口内必须砍列或砍宽度，而这两样都会让报价信息不全。
#:
#: 前两列是「股票代码 / 股票名称」而不是交易日：横截面视图下交易日整列同一天，
#: 放第一列等于把最有价值的位置让给一个常量。单股视图下这两列内容重复，但
#: 列位置恒定比"按模式换列序"更可预期（导出列也才不会跟着模式变）。
COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("code", "股票代码", 84),
    ("name", "股票名称", 96),
    ("trade_date", "交易日", 92),
    ("open", "开盘", 72),
    ("high", "最高", 72),
    ("low", "最低", 72),
    ("close", "收盘", 72),
    ("pre_close", "昨收", 72),
    ("change", "涨跌额", 72),
    ("pct_chg", "涨跌幅%", 78),
    ("vol", "成交量(手)", 96),
    ("amount", "成交额(亿)", 92),
    ("amp", "振幅%", 72),
    ("avg_price", "均价", 72),
    ("qfq_close", "前复权收盘", 96),
    ("qfq_pct", "前复权涨跌%", 92),
    ("adj_factor", "复权因子", 84),
    ("total_mv", "总市值(亿)", 88),
    ("size", "规模", 56),
    ("l1", "申万一级", 84),
    ("l2", "申万二级", 96),
)
COL_KEYS = [c[0] for c in COLUMNS]

# 排序键 → 行属性。`size` 按市值排而不是按「微盘/小盘」字面，否则会按拼音乱序。
SORT_ATTR = {
    "code": "code", "name": "name",
    "trade_date": "trade_date", "open": "open", "high": "high", "low": "low",
    "close": "close", "pre_close": "pre_close", "change": "change",
    "pct_chg": "pct_chg", "vol": "vol", "amount": "amount", "amp": "amp",
    "avg_price": "avg_price", "qfq_close": "qfq_close", "qfq_pct": "qfq_pct",
    "adj_factor": "adj_factor", "total_mv": "total_mv", "size": "total_mv",
    "l1": "l1_name", "l2": "l2_name",
}

# 需要两位小数的价格/金额列
NUM2 = {"open", "high", "low", "close", "pre_close", "change", "qfq_close",
        "amp", "amount", "total_mv"}
# 带正负号的百分比列（A 股习惯：红涨绿跌，符号必须显式写出来）
PCT = {"pct_chg", "qfq_pct"}

MUTED = QColor("#9aa0a6")
UP = QColor("#c62828")       # 红涨
DOWN = QColor("#2e7d32")     # 绿跌
FLAT = QColor("#5f6368")     # 平盘
# 五档配色与「每日指标」页同源（色值在 core.tsdaily.SIZE_COLOR_HEX）
SIZE_COLORS = {name: QColor(hex_text) for name, hex_text in SIZE_COLOR_HEX.items()}


# ---------------------------------------------------------------- 筛选条件
@dataclass
class DailyCriteria:
    """本页的筛选条件。全部零请求的内存条件。

    空值（None）= 不参与；**空值行在条件收窄时一律排除**（与每日指标页同一套语义）：
    "成交额 ≥ 1 亿" 不应该把成交额为空的停牌类行算进来。

    四组条件统一支持上下限（涨跌幅一直是双向的，成交额与振幅本轮补齐）：
    只填下限 = "≥"，只填上限 = "≤"，两个都填 = 闭区间，都不填 = 不参与。
    """

    pct_min: float | None = None
    pct_max: float | None = None
    amount_min: float | None = None   # 亿元
    amount_max: float | None = None   # 亿元
    amp_min: float | None = None      # %
    amp_max: float | None = None      # %

    def is_noop(self) -> bool:
        return not (self.pct_min is not None or self.pct_max is not None
                    or self.amount_min is not None or self.amount_max is not None
                    or self.amp_min is not None or self.amp_max is not None)

    def match(self, row: DailyRow) -> bool:
        if self.pct_min is not None and (row.pct_chg is None or row.pct_chg < self.pct_min):
            return False
        if self.pct_max is not None and (row.pct_chg is None or row.pct_chg > self.pct_max):
            return False
        if self.amount_min is not None or self.amount_max is not None:
            yi = row.amount_yi
            if yi is None:
                return False
            if self.amount_min is not None and yi < self.amount_min:
                return False
            if self.amount_max is not None and yi > self.amount_max:
                return False
        if self.amp_min is not None or self.amp_max is not None:
            amp = row.amp
            if amp is None:
                return False
            if self.amp_min is not None and amp < self.amp_min:
                return False
            if self.amp_max is not None and amp > self.amp_max:
                return False
        return True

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

    def label(self) -> str:
        parts: list[str] = []
        pct = self._span(self.pct_min, self.pct_max, "%")
        if pct:
            parts.append(f"涨跌幅 {pct}")
        amt = self._span(self.amount_min, self.amount_max, " 亿")
        if amt:
            parts.append(f"成交额 {amt}")
        amp = self._span(self.amp_min, self.amp_max, "%")
        if amp:
            parts.append(f"振幅 {amp}")
        return " · ".join(parts)


# ---------------------------------------------------------------- 表格模型
class DailyModel(QAbstractTableModel):
    def __init__(self) -> None:
        super().__init__()
        self._rows: list[DailyRow] = []
        self._offset = 0
        #: 横截面视图。只影响"前复权为空"的 tooltip 解释 —— 横截面下前复权列
        #: 是**按设计**不计算（每只票基准不同），不能说成"该日无复权因子"，
        #: 那会把用户引向"是不是数据缺了"，而实际是他自己切到了全市场视图。
        self.cross = False

    def set_rows(self, rows: list[DailyRow], offset: int = 0) -> None:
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
            return int(Qt.AlignCenter)
        return None

    @staticmethod
    def _value(row: DailyRow, key: str) -> Any:
        """列键 → 值。派生列（振幅/均价/亿/复权）在这里统一出口，导出复用同一份。"""
        if key == "amount":
            return row.amount_yi
        if key == "total_mv":
            return row.total_mv_yi
        if key == "l1":
            return row.l1_name
        if key == "l2":
            return row.l2_name
        if key == "size":
            return row.size
        return getattr(row, key, None)

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        key = COL_KEYS[index.column()]
        value = self._value(row, key)

        if role == Qt.DisplayRole:
            return format_cell(key, value)
        if role == Qt.TextAlignmentRole:
            if key in {"l1", "l2"}:
                return int(Qt.AlignLeft | Qt.AlignVCenter)
            if key in {"trade_date", "size", "code"}:
                return int(Qt.AlignCenter)
            if key == "name":
                return int(Qt.AlignLeft | Qt.AlignVCenter)
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            if key in PCT:
                if value is None:
                    return MUTED
                if value > 0:
                    return UP
                if value < 0:
                    return DOWN
                return FLAT
            if key == "size":
                return SIZE_COLORS.get(str(value or ""), MUTED)
            if key in {"l1", "l2", "name", "qfq_close", "total_mv", "adj_factor"} and not value:
                return MUTED
        if role == Qt.ToolTipRole:
            if key in {"qfq_close", "qfq_pct"} and value is None:
                if self.cross:
                    return ("前复权为空：该股在基准日没有复权因子（长期停牌，或该日无因子）\n"
                            "横截面前复权以库里最新交易日为统一基准折算，逐行独立计算")
                return "前复权为空：该日无复权因子（adj_factor 缺失）"
            if key == "size" and value:
                rng = bucket_range(str(value))
                if rng:
                    lo, hi = rng
                    if hi == float("inf"):
                        return f"{value}：总市值 ≥{lo:g} 亿"
                    return f"{value}：总市值 {lo:g}–{hi:g} 亿"
            if key == "amp" and value is not None:
                return "振幅% =（最高 − 最低）/ 昨收 × 100（派生列，不入库）"
            if key == "avg_price" and value is not None:
                return "均价 = 成交额 ÷ 成交量（amount×10/vol，派生列，不入库）"
            if key == "pct_chg" and value is None:
                return "涨跌幅为空：接口当日未给（新股首日等），不是 0"
        return None


def format_cell(key: str, value: Any) -> str:
    """按列键格式化单元格。派生与缺失口径集中在这里，表格与导出共用。

    缺失一律 `—`（不用 0，也不用空串）：空串在表里看起来像"渲染丢了"，
    `—` 明确表达"这里没有值"。前复权列因子缺失时显示 `—` 是**规格要求**。
    """
    if key in PCT:
        return "—" if value is None else f"{value:+.2f}"
    if key in NUM2:
        return "—" if value is None else f"{value:,.2f}"
    if key == "avg_price":
        return "—" if value is None else f"{value:,.3f}"
    if key == "vol":
        return "—" if value is None else f"{value:,.0f}"
    if key == "adj_factor":
        return "—" if value is None else f"{value:,.4f}"
    return str(value) if value not in (None, "") else "—"


# ---------------------------------------------------------------- 线程
class _MapLink(QLabel):
    """可点击的申万映射状态标签。

    只做「跳转」，**不做「刷新」**：刷新映射表的唯一实现是【诊股评分】页的
    【刷新申万数据】（`ui/rating_page.py`，带线程/进度/失败提示）。在这里复制
    一份会有两套状态不同步，且 Tushare 积分会被两个入口重复消耗。
    """

    clicked = Signal()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 —— Qt 命名
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class ReadWorker(QObject):
    """读本地 `fact_daily`（零请求）。复权与申万/名称回填都在这里做，界面只渲染。

    `code` 为空 = 横截面（该交易日全市场）。两者的加工方式**不同**，不是同一个
    函数换个参数：

    * 时间序列 → `apply_qfq()` 按区间最后一个有因子行做基准，算前复权；
      `suspension_gap()` 用台账算这只票缺了几个交易日。
    * 横截面 → `apply_qfq_cross()` 按**库里最新交易日**这一个统一基准折算，
      每行用自己当日的因子除以**自己**的基准因子（不跨票混算）；
      另把「台账该日行数」与「本次取回行数」一起交出去，判断这天入库全不全。
    """

    done = Signal(dict)
    failed = Signal(str)

    def __init__(self, code: str, start: str, end: str) -> None:
        super().__init__()
        self._code = code
        self._start = start
        self._end = end

    def run(self) -> None:
        try:
            st = get_store()
            rows = rows_from_records(st.read_daily(self._code, self._start, self._end))
            annotate(rows)      # 库里只存码与代码，名称/申万名必须读回后反查
            # 申万映射表是在市快照：快照后上市的新股、以及已退市股都不在里面，
            # 名称会空成 `—`。dim_stock（stock_basic 每日同步）才是权威名称源，
            # 只查缺名的那几只，实测 2 只 2.07ms，不影响读库耗时。
            missing = list(dict.fromkeys(r.code for r in rows if not r.name))
            if missing:
                named = {
                    code: str(info.get("name") or "")
                    for code, info in st.read_stock_basic(missing).items()
                }
                if patch_names(rows, named):
                    log.info("名称回退补全 %s 只（申万快照未收录）", len(missing))
            ledger = st.daily_ingest_map()
            cross = not self._code
            if cross:
                # 横截面：前复权用「库里最新交易日」当全市场统一基准。
                # 不能套 apply_qfq()（那会拿最后一只票的因子去除全市场），
                # 也不能各票各用各的基准（失去横向可比性）。
                # 停牌缺口不谈：只有一天，缺口恒 0 且无信息量。
                base_day, base_factors = st.daily_latest_factors()
                qfq = apply_qfq_cross(rows, base_factors, base_day)
                expect = int((ledger.get(self._end) or {}).get("row_count") or 0)
                self.done.emit({
                    "code": "",
                    "cross": True,
                    "start": self._end,
                    "end": self._end,
                    "rows": rows,
                    "base_date": str(qfq.get("base_date") or ""),
                    "missing_factor": int(qfq.get("missing") or 0),
                    "gap": {},
                    "ledger_rows": expect,
                })
                return
            qfq = apply_qfq(rows)
            gap = suspension_gap(self._start, self._end, [r.trade_date for r in rows],
                                 list(ledger))
            self.done.emit({
                "code": self._code,
                "cross": False,
                "start": self._start,
                "end": self._end,
                "rows": rows,
                "base_date": str(qfq.get("base_date") or ""),
                "missing_factor": int(qfq.get("missing") or 0),
                "gap": gap,
                "ledger_rows": 0,
            })
        except Exception as exc:  # noqa: BLE001 —— 槽函数里的异常不走 sys.excepthook
            log.exception("读取本地日线失败")
            self.failed.emit(str(exc))


class ClearDailyWorker(QObject):
    """清空本页的三张表（含派生的除权事件）。走后台线程：135 万行 DELETE 在主线程会明显卡顿。

    只清 `fact_daily` + `daily_ingest`（`core.store.clear_daily`），
    **不动** `fact_ts_daily`（每日指标页）与评分数据 —— 按钮的范围必须与页面一致。
    """

    done = Signal(dict)
    failed = Signal(str)

    def run(self) -> None:
        try:
            self.done.emit(get_store().clear_daily())
        except Exception as exc:  # noqa: BLE001
            log.exception("清空历史日线失败")
            self.failed.emit(str(exc))


class BatchIngestWorker(QObject):
    """全市场逐日入库：每天 5 请求（daily + adj_factor + daily_basic
    + stk_limit + suspend_d）。

    **为什么必须逐日**：`daily` 单次 6000 行封顶且静默截断，2 天区间就超
    （5573×2 > 6000），丢掉的是较早整天。任何"合并区间省请求"的想法都会得到
    一份看起来正常、实际残缺的数据。

    **为什么顺手写 daily_basic**：5 件套里已经拿了 `daily_basic`（为了 `total_mv`
    供规模分档），不写进 `fact_ts_daily` 就白拿了一次请求 —— 每日指标页立刻受益。

    **为什么顺手写 suspend_d**：同理，停复牌已经请求过了，不写进 `fact_suspend`
    就白拿。它决定回测能否区分"停牌 / 未上市 / 已退市"（三者都是"这天没有行情行"）。

    幂等性是硬要求："只补台账里没有的交易日"，点第二次应当 0 请求 0 写入。
    单日失败只记日志不中断整批（与每日指标页的 `BackfillWorker` 同一套语义）。

    **遍历方向：从新到旧**。`ingest_target_days()` 给的是旧→新，这里显式倒序再取。
    理由很实际：一次近 1 年入库是 243 天 ≈ 25 分钟，用户中途关窗口/断网是常态；
    正序取会留下"最老的 23 天"，最近的日期一条都没有 —— 而看盘的人要的正是最近。
    倒序后中断也保住了近期数据；补齐逻辑本身与顺序无关（看的是台账，不是位置）。

    **入库前先同步股票主数据**（3 请求、一天最多一次，见 `_sync_basic`）：
    日线里只有"当天有成交的票"，退市股退市之后就再也没有行了；没有上市/退市日期，
    回测永远只用得到"活到今天"的样本 —— 那就是幸存者偏差。3 个请求换一条
    正确的股票池，是全项目性价比最高的一次请求。

    **批量入库与增量入库都同步**（定向补缺跳过）：【增量入库】是每天都会点的
    日常入口，若它也跳过主数据，`dim_stock` 会一直停在最后一次批量入库那天 ——
    期间上市的新股在「股票筛选」页名称空白（2026-12-24 实测 301639 / 920097）。
    `_sync_basic` 自带"一天只发一次"，所以当天第二次点仍是 0 请求。
    """

    done = Signal(dict)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, count: int = 0, days: list[str] | None = None,
                 force: bool = False, mode: str = "") -> None:
        """`count` = 目标交易日个数（常规入库）；`days` = 定向补缺的显式清单。

        两者互斥：给了 `days` 就不再算 `ingest_target_days()`（省 1 个日历请求）。
        主数据同步则按 mode 区分：`incremental` 会同步（它是日常入口，不能让
        `dim_stock` 过期），`repair` 仍跳过（体检补 1 天却打 4 个无关请求没道理）。

        `force=True` 时**不再问台账**：清单里每天都重取。
        为什么必须这样（2026-12-06 实测）：体检用**事实表证据**判"需补"，台账说
        "这天已入完"，两边一不一致就互相打脸 —— 真实库唯一那天的台账是完整的，
        非强制路径会直接跳过它，表现为"点了补缺，0 请求 0 变化"。
        代价只是多打几个请求，换来"体检说哪几天、就真去补哪几天"。

        `mode` 显式标注本次是哪种入库，留空时按"有清单 = 补缺、无清单 = 批量"推断：
        * `""`（默认）→ 推断，等价于历史上的 `"repair"`/`"batch"`；
        * `"incremental"` → 【增量入库】。它同样走 `days` 通道（因此不查日历），
          但**会同步主数据**（当天最多 3 请求，`dim_stock` 靠它保持新鲜）；
          **对 0 行的判据也不同**：见 `run()` 里的 `not_ready`。
        为什么要这个开关而不是再加一个布尔：`done` 信号里要靠 mode 决定提示文案
        （批量报"新补几天"、补缺报"补成几天仍不符"、增量报"哪天还没就绪"），
        三种语义写在一个分支里必然互相污染。
        """
        super().__init__()
        self._count = int(count)
        self._days = [str(d).strip() for d in (days or []) if str(d).strip()]
        self._force = bool(force) and bool(self._days)
        self._mode = mode or ("repair" if self._days else "batch")

    def _sync_basic(self, st) -> tuple[dict, int]:
        """同步股票主数据（上市日 / 退市日 / 上市状态）。返回 `(结果, 请求数)`。

        **一天只发一次**：`meta.stock_basic_at` 记着上次同步的时间，同一天再点
        【批量入库】直接跳过 —— 主数据一天变不了几只票，没必要为它重复付费
        （Tushare 有调用频次限制，省下来的额度留给日线）。

        **失败不阻断日线入库**，这是刻意的不对称：主数据缺失只是回测口径不完整，
        而日线缺失会让整页空白。但异常必须报上去 —— 悄悄跳过会让人以为
        "退市日期已经有了"，那比没有更危险。
        """
        today = today_iso()
        try:
            if (st.stock_basic_at() or "")[:10] == today:
                log.info("股票主数据今天已同步过，跳过（省 3 请求）")
                return {"skipped": True, "reason": "今天已同步"}, 0
        except Exception as exc:  # noqa: BLE001 —— 读不到就当作没同步过
            log.warning("读主数据同步时间失败，按未同步处理：%s", exc)
        self.progress.emit("同步股票主数据（上市日 / 退市日）…")
        try:
            snap = StockBasicClient().fetch_all()
            info = st.sync_stock_basic(snap.rows)
            info["counts"] = dict(snap.counts)
            info["warnings"] = list(snap.warnings)
            return info, snap.calls
        except Exception as exc:  # noqa: BLE001 —— 主数据失败不该让日线入库整批作废
            log.warning("股票主数据同步失败（日线入库继续）：%s", exc)
            return {"skipped": True, "error": str(exc)}, 0

    def run(self) -> None:
        t0 = time.perf_counter()
        client = DailyClient()
        try:
            st = get_store()
            if self._days:
                # 定向补缺：清单由【数据体检】给出，日期可能零散、也可能跨月，
                # 所以不做任何"区间推导"—— 直接把清单当成目标集合。
                want = sorted(set(self._days))
                if self._mode == "incremental":
                    # 日常入口必须同步主数据：否则 `dim_stock` 永远停在最后一次
                    # 批量入库那天，期间上市的新股在「股票筛选」页名称空白
                    # （2026-12-24 实测 301639 / 920097）。`_sync_basic` 自带
                    # "一天只发一次"，当天后续点击仍是 0 请求。
                    basic_info, basic_calls = self._sync_basic(st)
                else:
                    basic_info, basic_calls = {"skipped": True,
                                               "reason": "定向补缺不同步主数据"}, 0
            else:
                want = ingest_target_days(client, self._count)
                basic_info, basic_calls = self._sync_basic(st)
            ledger = st.daily_ingest_map()
            have = set(ledger)

            # 补缺判据有两层（2026-11-20 扩接口后新增第二层）：
            #   1. 台账里没有这天 → 全新日期，必补；
            #   2. 台账有这天，但 `has_limit` / `has_suspend` 为 0 → 该日是扩接口
            #      **之前**入库的，涨跌停价与停牌记录都是空的。不补的话回测判不了
            #      "能不能成交"，所以也算待补。
            # 第二层的陷阱：若账号没有 `stk_limit` 权限，`has_limit` 永远是 0，
            # 就会每次都重取这几百天却永远补不上（白跑十几分钟）。所以加 `refill_ok`
            # 开关：一旦确认补列接口不可用，就退回只看第一层。
            state = {"refill_ok": True}
            # 第三层（对账）：**半完成日** —— 台账说这天的日线入库了，但
            # `fact_ts_daily` 里没有它。成因是 `save_daily` 与 `save_ts_daily`
            # 是两个事务，崩在中间就只写了前一半。这类天必须进 todo，否则上面
            # 两层判据看 `has_limit`/`has_suspend` 都是 1，会把它**永久跳过**，
            # 而且界面和日志都看不出异常（docs/14 §4.4）。
            # 补它只要 1 个请求（只重取 `daily_basic`），不值得重跑整天。
            # **必须传 `want` 收窄**：全量对账要 `SELECT DISTINCT trade_date FROM
            # fact_ts_daily`（394 万行），实测冷 14.2s / 热 1.16s；而【增量入库】
            # 日常只补 1~3 天，为 3 天付 1 秒以上（冷缓存 14 秒）不可接受。
            # 收窄后走 `fact_ts_daily` 主键索引，实测 0.1~0.2ms（docs/26 §9）。
            # 语义不变：`want` 之外的天本来也进不了 `todo`（`_need` 只被 `want` 调用）。
            half = set(st.daily_missing_basic(want))
            if half:
                log.warning(
                    "对账发现 %s 个半完成日（本次目标内 · 日线已入库、每日指标缺）："
                    "%s ~ %s，本次只补指标（1 请求/天）",
                    len(half), min(half), max(half),
                )

            def _need(day: str) -> bool:
                if self._force:
                    # 定向补缺：清单是体检按**事实表证据**判出来的，不再拿台账反驳它。
                    # 台账说"已入完"的天里，"缺行/多行/行数突变/台账有数据无"这四类
                    # 恰恰是台账看不出来的，只有重取才知道（见 __init__ 的说明）。
                    return True
                rec = ledger.get(day)
                if rec is None:
                    return True
                if day in half and rec.get("has_limit") and rec.get("has_suspend"):
                    return True     # 轻量补：日线齐了，只缺 fact_ts_daily
                return state["refill_ok"] and not (
                    rec.get("has_limit") and rec.get("has_suspend"))

            # 从新到旧：中断时优先保住近期数据（见类 docstring）。
            todo = [d for d in reversed(want) if _need(d)]
            refill_days = [d for d in todo if d in have and d not in half]
            log.info(
                "日线%s开始 · 目标 %s 天（%s ~ %s）· 台账已有 %s 天 · 待补 %s 天"
                "（其中 %s 天是补齐涨跌停/停牌，%s 天是半完成日补指标）",
                "定向补缺" if self._days else "批量入库",
                len(want), want[0] if want else "-", want[-1] if want else "-",
                len(ledger), len(todo), len(refill_days), len(half),
            )
            filled: list[str] = []
            failed: list[dict[str, str]] = []
            truncated: list[str] = []
            lite_filled: list[str] = []
            # 增量入库专用的第三类结果：「该日数据还没生成」。必须与 `failed` 分开，
            # 否则【增量入库】在盘中点一次就会报"失败 1 天"，而它其实什么都没做错；
            # 反过来，批量入库的既有语义也不能改（0 行仍是失败，见下方分支）。
            not_ready: list[str] = []
            written: dict[str, int] = {}      # 补缺后核对"到底写进去几行"
            susp_ok: dict[str, bool] = {}     # 该日停复牌表取到了没有（核对的前提）
            aborted: dict[str, Any] | None = None
            rows_total = 0
            basic_total = 0
            for i, day in enumerate(todo, 1):
                rec = ledger.get(day) or {}
                # 半完成日 + 涨跌停/停牌都齐 → 走 1 请求的轻量路径
                lite = (day in half and bool(rec.get("has_limit"))
                        and bool(rec.get("has_suspend")))
                if day in have and not state["refill_ok"] and not lite:
                    # 补列接口已确认不可用，剩余"只为补两列"的天就跳过，
                    # 否则会把几百天白跑一遍（数据的其余部分本来就在库里）。
                    if not self._force:
                        continue
                    # 定向补缺不能静默跳过 —— 那会变成"点了补缺，一天没补还不说"。
                    # 直接中止并报出来，剩下的天留给用户处理（换 token / 开权限）。
                    aborted = {
                        "day": day, "remain": len(todo) - i + 1,
                        "error": "补列接口不可用（多为 stk_limit 权限），已中止剩余天数",
                    }
                    log.warning("定向补缺中止于 %s：补列接口不可用，剩余 %s 天未执行",
                                day, aborted["remain"])
                    break
                action = "补指标" if lite else ("补齐" if day in have else "入库")
                self.progress.emit(f"{action} 第 {i}/{len(todo)} 天 · 正在取 {day}")
                if lite:
                    # 日线在库里、且是对的：**不要**重跑 fetch_all —— 那会多打 4 个
                    # 请求并把已正确的日线整段重写。只补 fact_ts_daily 这一张表。
                    try:
                        brows = client.fetch_basic_only(day)
                        if not brows:
                            failed.append({"day": day,
                                           "error": "每日指标空返回或触顶，未补"})
                            continue
                        st.save_ts_daily(day, brows)
                        basic_total += len(brows)
                        lite_filled.append(day)
                        half.discard(day)
                    except Exception as exc:  # noqa: BLE001 —— 单日失败不该中断整批
                        log.warning("半完成日补指标失败 %s · %s", day, exc)
                        failed.append({"day": day, "error": str(exc)})
                    continue
                try:
                    market = client.fetch_all(day)
                    if market.warnings and state["refill_ok"]:
                        state["refill_ok"] = False
                        log.warning(
                            "补列接口不可用（多为权限问题），本次起不再把「缺涨跌停/停牌」"
                            "当作待补：%s", "；".join(market.warnings),
                        )
                    if market.truncated:
                        # 触顶 = 该日可能残缺。宁可整天不入库并把它报出来，
                        # 也不要静默写进一份"看起来正常"的数据（docs/12 §2.1）。
                        log.warning("日线 %s 返回触顶 %s 行，跳过入库", day, MAX_ROWS)
                        truncated.append(day)
                        continue
                    info = st.save_daily(market.trade_date, market.rows,
                                         cost_s=market.cost_s,
                                         suspended=market.suspended)
                    if not info.get("written"):
                        # 取到 0 行 = 该日数据还没生成（16:30 前常见，docs/12 §8 第 3 条）。
                        # 不能记成功：`save_daily` 什么都没写，台账里也没有这天，
                        # 若报成"新补 1 天"，用户会以为已入库而不再重试。
                        if self._mode == "incremental":
                            # 增量入库的目标集合**含今天**（口径已拍板），盘中点一下
                            # 就会碰到"今天还没有数据"。这是预期内的状态，不是失败：
                            # 记进 `not_ready` 单独报，且不写台账 —— 下次再点仍会重试。
                            log.info("增量入库 %s 无行情数据（当日可能未就绪），跳过", day)
                            not_ready.append(day)
                            continue
                        log.warning("日线 %s 无行情数据（当日可能未就绪），未入库", day)
                        failed.append({"day": day,
                                       "error": "该日无行情数据 · 可能当日数据未就绪，16:30 后再试"})
                        continue
                    rows_total += int(info.get("rows") or 0)
                    if market.basic_rows:
                        st.save_ts_daily(market.trade_date, market.basic_rows)
                        basic_total += len(market.basic_rows)
                    filled.append(market.trade_date or day)
                    written[market.trade_date or day] = int(info.get("rows") or 0)
                    # `suspended is None` = 该日停复牌表没取到，此时"应有行数"里的
                    # 停牌减项是缺的，核对会得到假偏差 —— 只对取到的天做核对。
                    susp_ok[market.trade_date or day] = market.suspended is not None
                except Exception as exc:  # noqa: BLE001 —— 单日失败不该中断整批
                    log.warning("日线入库失败 %s · %s", day, exc)
                    failed.append({"day": day, "error": str(exc)})
            # 除权事件（**零请求**）：入库结束后按交易日增量推。
            # 必须 `sorted()` 从旧到新 —— 本批是按新到旧取的，边取边推会让"前一日因子"
            # 落到更早的某天，ratio 全错而且不会报错（有值、只是错值）。
            events = 0
            if filled:
                for ev_day in sorted(filled):
                    events += st.sync_adj_events(ev_day)
                # 缺口重推：本次补的是「库里更早的一端」或「中间缺口」时，**缺口之后
                # 第一个已入库交易日**的前一日变了（从"缺口前那天"变成"缺口最后一天"），
                # 它自己不在 `filled` 里，不重推就永远错着（docs/14 §9.7）：
                #   场景 A —— 它记的 `ratio` 是跨缺口的累积值（把两次除权并成一次）；
                #   场景 B —— 除权恰好落在首批最早那天，当时无前一日可比而漏记，
                #             往后补更早历史也不会再推它一次。
                # 逐日重推"后一天"：批量入库的 `filled` 是**连续批次**，除最后一天外
                # 每天的后一天都在 `filled` 里，所以以前只推 `max(filled)` 的后一天就够。
                # 但**定向补缺的清单是稀疏的**（09-15、10-20 这种），被补日的后一天
                # 不在清单里，它的 `factor_prev` 变了却不会重推，ratio 会留旧值。
                filled_set = set(filled)
                for d in sorted(filled):
                    nxt = st.next_trade_day_after(d)
                    if nxt and nxt not in filled_set:
                        events += st.sync_adj_events(nxt)
            # 补缺后核对：重取到的行数 vs 应有行数（体检恒等式的单日版）。
            # 用户决策是"先不做收敛"，但必须把"补完还是不对"说出来 ——
            # 否则那天会永远留在体检清单里，用户只会以为补缺没生效。
            mismatch: list[dict[str, Any]] = []
            if self._days:
                for d in sorted(filled):
                    if not susp_ok.get(d):
                        continue
                    try:
                        expect = st.expected_rows(d)
                    except Exception as exc:  # noqa: BLE001 —— 核对失败不该让补缺作废
                        log.warning("补缺核对失败 %s · %s", d, exc)
                        continue
                    got = int(written.get(d) or 0)
                    if expect and got != expect:
                        mismatch.append({"day": d, "rows": got, "expect": expect,
                                         "diff": got - expect})
            # 保留窗口跟着本次目标走，不能写死 250（否则 3 年入库末尾被删剩 250 天）。
            # `len(ledger)` 是**入库前**已有的天数，一起参与取最大值，避免"只想补 5 天
            # 却把库里 3 年删掉"。
            pruned = st.prune_daily(retain_days_for(len(want), len(ledger)))
            # 入库后**不再自动体检**（2026-12-06 按用户要求去掉）。
            # 原因：体检要独立扫一遍事实表，冷缓存下首次要 20–30 秒，挂在入库
            # 末尾会让"已入完"的提示迟迟不出现；而且它与入库结果无关 ——
            # 入库只对"这次取到的天"负责，全库对不对是【数据体检】的事。
            # 判据保留在 `st.daily_health()`，随时可手动跑，不丢能力。
            self.done.emit({
                "wanted": len(want),
                "todo": len(todo),
                "filled": filled,
                "refilled": [d for d in filled if d in have],
                "basic_only": lite_filled,
                "skipped": len(want) - len(todo),
                "failed": failed,
                "truncated": truncated,
                "rows": rows_total,
                "basic_rows": basic_total,
                "pruned_days": int(pruned.get("removed_days") or 0),
                "pruned_rows": int(pruned.get("removed_rows") or 0),
                "kept_days": int(pruned.get("kept_days") or 0),
                "basic": basic_info,
                "events": events,
                "calls": client.calls + basic_calls,
                "cost_s": time.perf_counter() - t0,
                "mode": self._mode,
                "not_ready": not_ready,
                "mismatch": mismatch,
                "aborted": aborted,
            })
        except Exception as exc:  # noqa: BLE001
            log.exception("日线批量入库线程失败")
            self.failed.emit(str(exc))


# ---------------------------------------------------------------- 数据体检
def _sync_calendar(st, client: DailyClient, start: str, end: str) -> int:
    """确保本地交易日历覆盖 `[start, end]`，返回本次消耗的请求数（0 = 已覆盖）。

    为什么不直接用 `open_days_between()` 的结果：体检要判断「缺了哪些交易日」，
    判据必须**独立于被检查的事实表**（`docs/16` §4）。台账做不到 —— 整日缺失时
    那天会从 `fact_daily` 和 `daily_ingest` 里一起消失，等于用被检查的对象自证完整。

    日历落库后，同一个区间再体检是 **0 请求**；换更早的区间才需要补拉一次。
    """
    if not start or not end:
        return 0
    if st.trade_cal_covers(start, end):
        return 0
    before = client.calls
    rows = client.trade_cal_rows(start, end)
    st.sync_trade_cal(rows)
    log.info("交易日历已同步 %s ~ %s（%s 天，%s 请求）",
             start, end, len(rows), client.calls - before)
    return client.calls - before


class CheckWorker(QObject):
    """数据体检：连续性 + 逐日完整性（+ 可选深度层）。

    只读，**不改任何数据** —— 修数据是【批量入库】的事，两者混在一起，
    用户就分不清是"体检改了数据"还是"入库改了数据"。
    """

    done = Signal(dict)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, start: str, end: str, deep: bool = False) -> None:
        super().__init__()
        self._start = start
        self._end = end
        self._deep = bool(deep)

    def run(self) -> None:
        try:
            st = get_store()
            client = DailyClient()
            self.progress.emit("核对交易日历…")
            calls = _sync_calendar(st, client, self._start, self._end)
            self.progress.emit("逐交易日核对完整性（本机 SQL，不联网）…")
            res = st.daily_health(self._start, self._end, deep=self._deep)
            res["calls"] = calls
            self.done.emit(res)
        except Exception as exc:  # noqa: BLE001 —— 体检失败不该让界面卡在忙碌态
            log.exception("数据体检失败")
            self.failed.emit(str(exc))


_FLAG_TEXT = {
    "缺失": "整日未入库",
    "缺行": "行数少于应有",
    "多行": "行数多于应有",
    "触顶": f"返回 >= {MAX_ROWS} 行，可能被截断",
    "字段缺失": "涨跌停/市值/因子有空值",
    "行数突变": "行数较前一交易日突变",
    "无台账": "台账缺这天",
    "无指标": "fact_ts_daily 缺这天",
    "无停牌表": "fact_suspend 缺这天",
}


def _explain(item: dict) -> str:
    """把一个交易日的 `flags` 翻成人话，并把守恒式的算式写出来。

    写算式不是为了好看：差额是 −1 还是 −37，处置动作完全不同（前者多半是
    单只股票的记录问题，后者是整天截断），而只看"少 1 只"是分不出来的。
    """
    flags = item.get("flags") or []
    parts = [_FLAG_TEXT.get(f, f) for f in flags]
    if "缺行" in flags or "多行" in flags:
        parts.append(
            f"（池 {item['pool']} − 停牌 {item['suspend']} − 退市日 {item['delist']}"
            f" − 无基础表 {item['nobase']} = {item['expect']}，实有 {item['rows']}）"
        )
    return " · ".join(parts)


class CheckDialog(QDialog):
    """体检报告：**一行一个交易日**（用户要的就是逐日判断，不是分类统计）。

    默认只列有问题的天 —— 60 行全绿的表没有信息量，异常顶到最前面才有用；
    想看全量再勾「显示全部交易日」。
    """

    HEADERS = ("交易日", "状态", "股票池", "实有", "应有", "差", "说明")

    def __init__(self, res: dict, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._res = res
        self._rows_all = self._build_rows(show_all=True)
        self._rows_bad = self._build_rows(show_all=False)
        self.setWindowTitle("数据体检 · 历史日线")
        self.resize(1000, 560)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        head = QLabel(self._summary())
        head.setWordWrap(True)
        head.setObjectName("panelTitle")
        outer.addWidget(head)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.chk_all = QCheckBox("显示全部交易日")
        self.chk_all.setChecked(not self._rows_bad)
        self.chk_all.toggled.connect(self._reload)
        bar.addWidget(self.chk_all)
        # 补缺按钮：把「体检说的这几天」直接变成一次可执行的任务。
        # 没有可补的天就置灰 —— 否则用户会点进一个 0 请求的空任务。
        self.choice: dict | None = None
        self.btn_fix = QPushButton(self._fix_text())
        self.btn_fix.setEnabled(bool(self._res.get("need_days") or self._res.get("half")))
        self.btn_fix.setToolTip(
            "按本报告的清单定向补缺（只重取这些交易日，不扫区间）\n"
            "强制重取：不再拿台账判断\"这天补过没有\" —— 体检看的是事实表，\n"
            "台账说已入完的天里仍可能有缺行/多行/数据丢失，只有重取才知道\n"
            "补完会核对行数：重取后仍不符的天会单独列出来（多为源端缺行）"
        )
        self.btn_fix.clicked.connect(self._on_fix)
        bar.addWidget(self.btn_fix)
        bar.addStretch(1)
        self.btn_export = QPushButton("导出 CSV")
        self.btn_export.clicked.connect(self._export)
        bar.addWidget(self.btn_export)
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.accept)
        bar.addWidget(self.btn_close)
        outer.addLayout(bar)

        self.table = QTableWidget(0, len(self.HEADERS))
        self.table.setHorizontalHeaderLabels(list(self.HEADERS))
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(len(self.HEADERS) - 1, QHeaderView.Stretch)
        outer.addWidget(self.table, 1)
        self._reload()

    # ---------------- 内容 ----------------
    def _fix_text(self) -> str:
        need = self._res.get("need_days") or []
        half = self._res.get("half") or []
        n = len(need) + len(half)
        if not n:
            return "补缺（无待补交易日）"
        return f"补缺 {n} 天（{len(need) * 5 + len(half)} 请求）"

    def _on_fix(self) -> None:
        """把清单交回页面执行。**对话框自己不动数据** —— 体检是只读的，
        执行放在页面的后台线程里，否则关掉对话框就把任务带走了。"""
        need = list(self._res.get("need_days") or [])
        half = list(self._res.get("half") or [])
        days = sorted(set(need) | set(half))
        if not days:
            return
        cost = len(need) * 5 + len(half)
        if len(days) > 20:
            # 只对大清单二次确认：1–3 天的日常补缺点两下太啰嗦，
            # 但几十天就是几分钟、几百个请求，值得拦一下。
            ok = QMessageBox.question(
                self, "确认补缺",
                f"将对 {len(days)} 个交易日重取（约 {cost} 个请求，"
                f"预计 {len(days) * 5.25 / 60:.0f} 分钟）。\n\n"
                f"其中 {len(half)} 天只缺每日指标，走 1 请求的轻量路径；\n"
                f"其余 {len(need)} 天整日重取，已入库的那天会被**整日覆盖**"
                "（先删后插，单事务，不会留下半天空日）。\n\n继续吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ok != QMessageBox.Yes:
                return
        self.choice = {"days": days, "need": need, "half": half}
        self.accept()

    def _summary(self) -> str:
        res = self._res
        if res.get("error"):
            return f"体检失败 · {res['error']}"
        cal = res.get("calendar") or {}
        cont = res.get("continuity") or {}
        comp = res.get("completeness") or []
        bad = res.get("bad") or []
        need = res.get("need_days") or []
        half = res.get("half") or []
        lines = [f"区间 {res.get('start', '')} ~ {res.get('end', '')} · "
                 f"{res.get('rows', 0):,} 行"]
        if not cal.get("covered"):
            lines.append(f"⚠️ {cont.get('warning') or '交易日历未覆盖该区间'}")
        else:
            miss = cont.get("missing") or []
            lines.append(
                f"连续性：应有 {cal.get('expect', 0)} 个交易日 · 实有 {cal.get('have', 0)} · "
                + ("连续 ✅" if not miss else f"缺 {len(miss)} 天 ❌")
            )
        lines.append(
            f"完整性：{len(comp) - len(bad)} / {len(comp)} 天齐全"
            + ("" if not bad else f" · {len(bad)} 天有问题 ⚠️")
        )
        if need or half:
            bits = []
            if need:
                bits.append(f"需重跑 {len(need)} 天（{len(need) * 5} 请求）")
            if half:
                bits.append(f"只补指标 {len(half)} 天（{len(half)} 请求）")
            lines.append("建议补数：" + " · ".join(bits))
        else:
            lines.append("建议补数：无需补数 ✅")
        deep = res.get("deep")
        if deep:
            lines.append(
                f"深度层：pre_close 衔接 {deep.get('pre_close', 0)} 条 · "
                f"OHLC {deep.get('ohlc', 0)} 条 · pct_chg {deep.get('pct_chg', 0)} 条 · "
                f"涨跌停越界 {deep.get('limit', 0)} 条"
            )
        return "\n".join(lines)

    def _build_rows(self, show_all: bool) -> list[tuple[str, ...]]:
        res = self._res
        out: list[tuple[str, ...]] = []
        seen: set[str] = set()
        if show_all:
            for item in res.get("completeness") or []:
                if not item.get("ok"):
                    continue
                seen.add(item["day"])
                out.append((item["day"], "✅", str(item["pool"]), str(item["rows"]),
                            str(item["expect"]), f"{item['diff']:+d}", ""))
        for item in res.get("bad") or []:
            seen.add(item["day"])
            status = "❌ 整日缺失" if "缺失" in (item.get("flags") or []) else "⚠️ 不完整"
            out.append((item["day"], status, str(item["pool"]), str(item["rows"]),
                        str(item["expect"]), f"{item['diff']:+d}", _explain(item)))
        cont = res.get("continuity") or {}
        for day in cont.get("extra") or []:
            if day in seen:
                continue
            seen.add(day)
            out.append((day, "⚠️ 非交易日", "-", "-", "-", "-",
                        "不是交易日却有行情数据（日期解析或数据源异常）"))
        for day in cont.get("ledger_only") or []:
            if day in seen:
                continue
            seen.add(day)
            out.append((day, "⚠️ 台账不一致", "-", "0", "-", "-",
                        "台账记着已入库，但 fact_daily 这天没有行"))
        for day in cont.get("data_only") or []:
            if day in seen:
                continue
            seen.add(day)
            out.append((day, "⚠️ 台账不一致", "-", "-", "-", "-",
                        "有行情数据但台账没有记录（多为清库残留）"))
        out.sort(key=lambda r: r[0])
        return out

    def _reload(self) -> None:
        rows = self._rows_all if self.chk_all.isChecked() else self._rows_bad
        self.table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            for j, text in enumerate(row):
                cell = QTableWidgetItem(text)
                if j >= 2 and j <= 5:
                    cell.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if j == 1:
                    if text.startswith("❌"):
                        cell.setForeground(QColor("#c0392b"))
                    elif text.startswith("⚠️"):
                        cell.setForeground(QColor("#b8860b"))
                self.table.setItem(i, j, cell)
        if not rows:
            self.table.setRowCount(1)
            self.table.setItem(0, 0, QTableWidgetItem("—"))
            self.table.setItem(0, 1, QTableWidgetItem("✅ 全部通过"))
            for j in range(2, len(self.HEADERS)):
                self.table.setItem(0, j, QTableWidgetItem(""))

    def _export(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "导出体检报告", "日线体检.csv", "CSV (*.csv)")
        if not path:
            return
        rows = self._rows_all if self.chk_all.isChecked() else self._rows_bad
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                fh.write(",".join(self.HEADERS) + "\n")
                for row in rows:
                    fh.write(",".join(f'"{str(c).replace(chr(34), chr(34) * 2)}"'
                                      for c in row) + "\n")
            log.info("体检报告已导出 %s（%s 行）", path, len(rows))
        except OSError as exc:
            QMessageBox.warning(self, "导出失败", str(exc))


# ---------------------------------------------------------------- 页面
class DailyPage(TablePage):
    PAGE_SIZES = PAGE_SIZES
    HINT_LIMIT = HINT_LIMIT
    DEFAULT_SORT = "trade_date"
    DEFAULT_SORT_ATTR = "trade_date"
    SORT_ATTR = SORT_ATTR
    COL_KEYS = COL_KEYS
    EMPTY_STAT = "暂无日线 · 等待取数或读库"
    ROW_UNIT = "行"

    def __init__(self) -> None:
        super().__init__()
        self._init_page_state()
        self._code = ""
        self._base_date = ""
        self._cross = False     # True = 横截面（标的留空），影响提示行与默认排序
        self._pending_read = False   # 忙碌期间用户又点了查询：结束后补跑一次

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
        self._reload_dates()
        self._recompute()
        self._sync_mode()       # 标的默认留空 → 起框置灰、按钮/提示按横截面呈现

        # 打开页面就查一次最近交易日（0 请求，纯读库）。用 singleShot 而不是直接调：
        # `__init__` 里起线程会让构造中的对象被 worker 回调，且自检（可能不起事件循环）
        # 也会被动触发一次查询。延迟到事件循环第一拍，既保证构造完成，又天然安全。
        QTimer.singleShot(0, self._auto_read)

    def _auto_read(self) -> None:
        """首屏自动查询。库空时什么都不做 —— 0 行的读库只会换来一句"先批量入库"，
        而提示行本来就写着那句话，没必要多跑一个线程。

        用户在这之前已经开始填标的（比如手快敲了代码）就跳过：他要看的显然不是
        "最近交易日的全市场"，别拿一次横截面把屏幕刷成 5000 多行。
        """
        if self.cb_stock.currentText().strip():
            log.info("首屏自动查询跳过：用户已指定标的")
            return
        try:
            empty = not get_store().daily_dates(limit=1)
        except Exception as exc:  # noqa: BLE001
            log.warning("首屏自动查询跳过（库不可读）：%s", exc)
            return
        if not empty and not self._busy:
            self.read_local()

    # ---------------- 状态信号 ----------------
    def status_payload(self) -> dict:
        """状态栏四段式。`label`/`unit` 是本页与另两页的区别（日线 / 行）。"""
        days = sorted({r.trade_date for r in self._rows_all if r.trade_date})
        if len(days) > 1:
            span = f"{days[0]}~{days[-1]}"
        else:
            # 横截面（或单日区间）只有一个交易日：写成 "11-19~11-19" 会让人以为区间很窄
            span = days[0] if days else ""
        return {
            "label": "日线",
            "unit": self.ROW_UNIT,
            "snap_at": span,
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
        title = QLabel("日线查询")
        title.setObjectName("panelTitle")
        head.addWidget(title)
        head.addSpacing(10)
        note = QLabel("不复权原值 + 前复权派生 · 查询读本地库 0 请求 · "
                      "批量入库逐日 5 请求 + 主数据 3 请求/天")
        note.setObjectName("hint")
        head.addWidget(note)
        head.addStretch(1)
        outer.addLayout(head)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(self._label("标的"))
        # 可编辑下拉：既能从 5579 只在市股票里挑，也能手输代码（B 股/新股不在映射表里）。
        # **留空 = 查该交易日全市场**（横截面），这是本页两种视图的切换开关。
        self.cb_stock = QComboBox()
        self.cb_stock.setEditable(True)
        self.cb_stock.setMinimumWidth(168)
        self.cb_stock.setToolTip(
            "输入或选择标的：代码（600519）或「代码 名称」都可以\n"
            "留空 = 查【止】那一个交易日的全市场（横截面，默认就是这样）\n"
            "下拉里是本地申万映射表的在市区股票（零请求）；手输 6 位代码也支持"
        )
        self.cb_stock.lineEdit().setPlaceholderText("留空 = 全市场")
        self.cb_stock.lineEdit().returnPressed.connect(self.read_local)
        self.cb_stock.currentTextChanged.connect(self._on_stock_text_changed)
        row1.addWidget(self.cb_stock)

        row1.addSpacing(6)
        self.lb_start = self._label("起")
        row1.addWidget(self.lb_start)
        self.cb_start = self._date_combo("YYYY-MM-DD")
        self.cb_start.lineEdit().returnPressed.connect(self.read_local)
        row1.addWidget(self.cb_start)

        row1.addWidget(self._label("止"))
        self.cb_end = self._date_combo("YYYY-MM-DD")
        self.cb_end.lineEdit().returnPressed.connect(self.read_local)
        row1.addWidget(self.cb_end)

        row1.addStretch(1)
        self.btn_read = QPushButton("查询本地")
        self.btn_read.setObjectName("primary")
        self.btn_read.setToolTip(
            "从本地库读 fact_daily（0 请求，不联网）\n"
            "标的留空 = 查【止】那天的全市场；填了代码 = 查【起】~【止】的该股序列\n"
            "库里没有这段区间就先点【批量入库】把全市场补进来"
        )
        self.btn_read.clicked.connect(self.read_local)
        # 【查询本地】不放本行：它与【条件筛选】【重置】同属"看数据"的一组，
        # 统一落在第三行（见 row3）。本行（标的/起/止）显示在第二行。
        # 注意**构造顺序 ≠ 显示顺序**：三行的 `outer.addLayout()` 统一放在
        # 两段构造之后，按「入库 → 标的 → 条件」排列。

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        row2.addWidget(self._label("入库范围"))
        self.cb_range = QComboBox()
        for text, count in RANGE_CHOICES:
            self.cb_range.addItem(text, count)
        # 默认选「近 1 年全量」，**刻意不是第一项**：第一项是近 5 年（约 6000 请求、
        # 5–6 小时）。让一个几小时的任务成为默认值，等于给用户埋一个"点一下就卡一天"的坑。
        self.cb_range.setCurrentIndex(max(0, self.cb_range.findData(-1)))
        self.cb_range.setMinimumWidth(140)
        self.cb_range.setToolTip(
            "批量入库的目标区间（按交易日历算，只补库里缺的，可反复点）\n"
            "「近 N 年全量」按自然年窗口取；「最近 N 个交易日」按交易日个数取\n"
            "两个口径不等价：一年开市约 243 天，而 250 个交易日约 366 天，差 7 天\n"
            "近 1 年 ≈ 243 天 / 1218 请求 / 约 21 分钟 / 库增约 0.5GB\n"
            "近 3 年 ≈ 730 天 / 3653 请求 / 约 1.1 小时 / 库增约 1.5GB\n"
            "近 5 年 ≈ 1215 天 / 6078 请求 / 约 1.8 小时 / 库增约 2.5GB\n"
            "耗时按稳态 5.25s/天（取数 1.15 + 写库 4.1）估；中途可停，"
            "停在哪天就补到哪天（从新到旧取）"
        )
        row2.addWidget(self.cb_range)
        self.btn_batch = QPushButton("批量入库")
        self.btn_batch.setToolTip(
            "逐日拉全市场日线并入库（5 请求/日，稳态约 5.25s/天）\n"
            "恒为幂等补缺：只补库里还没有的交易日，已入库自动跳过，可反复点\n"
            "开跑前先同步股票主数据（3 请求，一天一次）：补上市日/退市日，"
            "回测才不会只剩活到今天的票\n"
            "末尾只做安全阀裁剪：绝不删掉本次目标窗口内的任何一天\n"
            "入库后不做体检：数据对不对请点【数据体检】（只读，随时可跑）"
        )
        self.btn_batch.clicked.connect(self.run_batch)
        row2.addWidget(self.btn_batch)
        self.btn_incr = QPushButton("增量入库")
        self.btn_incr.setToolTip(
            "把库里最新交易日之后、到今天为止还没入库的开市日，按日精准补入（5 请求/日）\n"
            "目标清单本地算（0 请求）；每日首次同步股票主数据（3 请求，当天仅一次）\n"
            "今天盘中时接口尚无当日数据，该日记为「未就绪·跳过」，不算失败\n"
            "与【批量入库】的区别：批量按你选的区间补，增量只补库尾到今天的缺口\n"
            "末尾沿用安全阀裁剪：保留窗口 = max(250, 本次目标, 入库前已有天数)"
        )
        self.btn_incr.clicked.connect(self.run_incremental)
        row2.addWidget(self.btn_incr)
        self.btn_check = QPushButton("数据体检")
        self.btn_check.setToolTip(
            "逐交易日核对「连续性 + 完整性」（只读，不改任何数据）\n"
            "连续性 = 区间内该有的交易日一天不缺（判据是本地交易日历，首次会拉 1 次）\n"
            "完整性 = 每个交易日：行数守恒（池 − 停牌 − 退市日 − 无基础表）、四表齐全、\n"
            "          字段无空值、未触及 6000 行上限\n"
            "区间取本页的「起 / 止」；起止相同或留空时自动扩到库内全区间\n"
            "（单日区间判不了连续性，所以默认查全库）\n"
            "报告一行一个交易日，默认只列有问题的天，可导出 CSV"
        )
        self.btn_check.clicked.connect(self.run_check)
        row2.addWidget(self.btn_check)
        self.chk_deep = QCheckBox("深度")
        self.chk_deep.setToolTip(
            "额外跑 4 项值域检查（默认关闭，因为随行数线性变慢）：\n"
            "· pre_close 跨日衔接（唯一能发现「未记录的除权」的判据）\n"
            "· OHLC 高低逻辑 · pct_chg 自洽 · 涨跌停越界\n"
            "33 万行约 +3.4s；3 年 400 万行约 +22s"
        )
        row2.addWidget(self.chk_deep)
        self.btn_clear = QPushButton("清除数据")
        self.btn_clear.setToolTip(
            "清空历史日线的三张表：fact_daily（行情）+ daily_ingest（入库台账）\n"
            "  + dim_adj_event（除权事件，由因子派生）\n"
            "只影响本页；每日指标的 fact_ts_daily 与诊股评分都**不动**\n"
            "不可撤销，会先弹确认框"
        )
        self.btn_clear.clicked.connect(self.clear_data)
        row2.addWidget(self.btn_clear)
        batch_note = QLabel("只补库里缺的交易日 · 已入库自动跳过（可反复点）")
        batch_note.setObjectName("hint")
        row2.addWidget(batch_note)
        row2.addStretch(1)
        outer.addLayout(row2)      # 第一行：入库范围 + 批量入库 + 清除数据
        outer.addLayout(row1)      # 第二行：标的 + 起 + 止

        row3 = QHBoxLayout()
        row3.setSpacing(6)
        row3.addWidget(self._label("涨跌幅 ≥"))
        self.ed_pct_min = self._num_edit("不限")
        row3.addWidget(self.ed_pct_min)
        row3.addWidget(self._label("% ≤"))
        self.ed_pct_max = self._num_edit("不限")
        row3.addWidget(self.ed_pct_max)
        row3.addWidget(self._label("%"))
        row3.addSpacing(8)
        row3.addWidget(self._label("成交额 ≥"))
        self.ed_amt_min = self._num_edit("不限")
        row3.addWidget(self.ed_amt_min)
        row3.addWidget(self._label("亿 ≤"))
        self.ed_amt_max = self._num_edit("不限")
        row3.addWidget(self.ed_amt_max)
        row3.addWidget(self._label("亿"))
        row3.addSpacing(8)
        row3.addWidget(self._label("振幅 ≥"))
        self.ed_amp_min = self._num_edit("不限")
        row3.addWidget(self.ed_amp_min)
        row3.addWidget(self._label("% ≤"))
        self.ed_amp_max = self._num_edit("不限")
        row3.addWidget(self.ed_amp_max)
        row3.addWidget(self._label("%"))
        row3.addStretch(1)
        # 「查询本地」→「条件筛选」→「重置」是一条链上的相邻动作：
        # 先从库里读出行（0 请求），再在内存里按条件过滤，最后清空条件。
        # 三者同置一行，按钮间距用 8（与上方两行一致），不用本行的 6。
        row3.addWidget(self.btn_read)
        self.btn_apply = QPushButton("条件筛选")
        self.btn_apply.setToolTip(
            "按面板上的全部条件重算（覆盖式：结果 = 本地行 × 当前全部条件）\n"
            "四组条件都支持只填下限（≥）、只填上限（≤）或都填（闭区间）\n"
            "改条件不会自动生效，点这里才应用；零请求"
        )
        self.btn_apply.clicked.connect(self.apply_filter)
        self.btn_reset = QPushButton("重置")
        self.btn_reset.clicked.connect(self.reset_filter)
        row3.addWidget(self.btn_apply)
        row3.addWidget(self.btn_reset)
        outer.addLayout(row3)

        self.lb_hint = QLabel(NO_DATA_HINT)
        self.lb_hint.setObjectName("hint")
        # 失败时的异常串可达数百字符，必须隔离 sizeHint，否则会顶宽整个面板
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        self.lb_hint.setWordWrap(False)
        # 映射状态单独挂在提示行右端：本页「一级/二级行业」列与该表同源，
        # 表过期时必须能看出来是"快照旧"而不是"筛错了/数据缺了"。
        # 只做跳转，不在这里复制刷新实现（见 `_MapLink` 的说明）。
        self.lb_map = _MapLink()
        self.lb_map.setObjectName("hint")
        self.lb_map.setCursor(Qt.PointingHandCursor)
        # Maximum + minimumWidth(1)：正常显示完整文案，窗口收窄时优先被压缩，
        # 不参与面板最小宽度的推高（lb_hint 那条 300+ 字符异常串的教训）。
        self.lb_map.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        self.lb_map.setMinimumWidth(1)
        self.lb_map.clicked.connect(self._goto_refresh_map)
        hint_row = QHBoxLayout()
        hint_row.setContentsMargins(0, 0, 0, 0)
        hint_row.setSpacing(8)
        hint_row.addWidget(self.lb_hint, 1)
        hint_row.addWidget(self.lb_map, 0)
        outer.addLayout(hint_row)
        self._sync_map_status()
        outer.addStretch(1)
        return box

    # ---------------- 申万映射状态（只读 + 跳转） ----------------
    def _sync_map_status(self) -> None:
        """刷新右端映射状态文案。过期或未生成时转橙色，但不阻断本页任何操作。

        本页是**纯本地读库**，映射表只影响「一级/二级行业」两列的名称；
        名称列另有 `dim_stock` 兜底（见 `patch_names`），所以表过期不等于数据错。
        """
        mp = get_map()
        warn = bool(mp.is_stale() or mp.rows == 0)
        if not mp.rows:
            text = "映射未生成 · 点此去刷新"
            tip = ("本地申万映射表未生成：本页「一级/二级行业」列会全空。\n"
                   "点这里切到【诊股评分】页，点【刷新申万数据】重建（联网，约 10–20 秒）。")
        else:
            text = f"映射 {mp.rows} 只 · {mp.map_version()}"
            if warn:
                text += f" · 已 {int(mp.age_days)} 天未更新"
            tip = (f"{mp.status_text()}\n"
                   "本页行业列与该表同源（在市快照）：表里没有的代码显示 —，不猜行业。\n"
                   "新股与退市股的**名称**已回退到 dim_stock 补全，不受本表影响。\n"
                   "点这里切到【诊股评分】页刷新申万数据（联网，约 10–20 秒）。")
        self.lb_map.setText(text)
        self.lb_map.setToolTip(tip)
        self.lb_map.setObjectName("warnHint" if warn else "hint")
        self.lb_map.style().unpolish(self.lb_map)
        self.lb_map.style().polish(self.lb_map)

    def _goto_refresh_map(self) -> None:
        win = self.window()
        if hasattr(win, "goto_operation") and win.goto_operation("rating"):
            self._say("已切到【诊股评分】页 · 点【刷新申万数据】重建映射表")
            return
        # 单页运行（离线自检）时没有主窗口：只给路径，不做跳转
        self._say("刷新入口：【诊股评分】页 →【刷新申万数据】")

    def _num_edit(self, placeholder: str) -> QLineEdit:
        # 56px 而不是 64：条件行现在有 6 个输入框（涨跌幅/成交额/振幅各上下限），
        # 每个多 8px 就是 48px，会把面板最小宽推到窗口 1284 的下界附近。
        edit = QLineEdit()
        edit.setFixedWidth(56)
        edit.setPlaceholderText(placeholder)
        edit.textChanged.connect(self._on_filter_input_changed)
        return edit

    def _date_combo(self, placeholder: str) -> QComboBox:
        """可编辑日期下拉：选项 = 库里已入库的交易日，也允许手打（认 2026/11/16 等写法）。"""
        combo = QComboBox()
        combo.setEditable(True)
        combo.setFixedWidth(112)
        combo.setToolTip(
            "交易日（2026-11-19）· 下拉里是本地库已入库的交易日\n"
            "认 2026-11-19 / 2026/11/19 / 20261119；写错只在提示行说人话，不抛异常"
        )
        combo.lineEdit().setPlaceholderText(placeholder)
        combo.lineEdit().setMaxLength(10)
        return combo

    @staticmethod
    def _label(text: str) -> QLabel:
        lb = QLabel(text)
        lb.setObjectName("fieldLabel")
        return lb

    def _load_stock_options(self) -> None:
        """标的下拉：数据源是本地申万映射表的 5579 只在市股票，零请求。

        为什么不用 `dim_stock`：那张表只在「诊股评分」成功入库后才有行，
        新装环境是 **0 行** —— 拿它做标的池会得到一个空下拉（这正是本次的需求坑）。

        **默认不选中任何股票**（`setCurrentIndex(-1)` + 空文本）：默认视图是
        "最近交易日的全市场横截面"。想回到单股序列，敲代码或从下拉里挑一只即可。
        """
        self.cb_stock.blockSignals(True)
        self.cb_stock.clear()
        try:
            for code, name in get_map().stock_options():
                self.cb_stock.addItem(f"{code} {name}".strip(), code)
        except Exception as exc:  # noqa: BLE001 —— 映射表缺失不该阻断页面
            log.warning("标的下拉加载失败：%s", exc)
        # -1 + 空文本 = "未指定标的"。editable 下拉里这等价于用户把框清空。
        self.cb_stock.setCurrentIndex(-1)
        self.cb_stock.setEditText("")
        self.cb_stock.blockSignals(False)

    def preset_code(self, code: str) -> None:
        """外部跳转入口（【股票筛选】双击行）：填入标的并切到单股视图。

        刻意**不自动读库**：跳转时起止框可能还是空的/跨度过大，直接读会把第一屏
        变成一条「区间非法」的提示。填入代码后由用户点【读取】，语义最清楚。
        """
        code = (code or "").strip()
        if not code:
            return
        idx = self.cb_stock.findData(code)
        if idx >= 0:
            self.cb_stock.setCurrentIndex(idx)
        else:
            self.cb_stock.setEditText(code)
        self._sync_mode()
        self._hint(f"已带入 {code} · 设置日期范围后点【读取】")

    def _on_stock_text_changed(self, _text: str) -> None:
        """标的框内容一变就切换视图形态（起框是否可用、默认排序）。"""
        self._sync_mode()

    def _sync_mode(self, force: bool = False, mode: bool | None = None) -> None:
        """让界面形态跟随"有没有指定标的"。

        横截面只用【止】那一天，所以【起】置灰 —— 留着可编辑但被忽略，是
        用户点了以后发现"改了不起作用"的经典来源；宁可直接灰掉并写进 tooltip。
        排序也跟着变：横截面下交易日整列同一天，默认按交易日降序等于没排，
        改为按涨跌幅降序（涨幅榜是这张表最常见的用法）。

        `mode` 显式传入时以它为准（`_on_data` 用它把"这次结果是什么视图"写回界面）。
        不传则按标的框内容推断 —— 用户改框时走这条。
        `force=True` 时即使模式没变也重刷一次控件状态。
        """
        cross = (not normalize_code(self.cb_stock.currentText())) if mode is None else bool(mode)
        changed = cross != self._cross
        if not changed and not force:
            return
        self._cross = cross
        self.cb_start.setEnabled(not cross)
        self.cb_start.setToolTip(
            "标的留空时按【止】那一天查全市场，此框不参与查询"
            if cross else
            "交易日（2026-11-19）· 下拉里是本地库已入库的交易日\n"
            "认 2026-11-19 / 2026/11/19 / 20261119；写错只在提示行说人话，不抛异常"
        )
        if cross and changed:
            # 起跟止对上，避免框里留着一段早已失效的区间，看着像还能用。
            # 只在模式真的切换时做：`force` 重刷不覆盖用户刚敲的日期。
            self.cb_start.setEditText(self.cb_end.currentText())
        # 换视图才换默认排序：横截面按涨跌幅（涨幅榜），时间序列按交易日（最新在上）。
        # 只在 `changed` 时动，用户手选的排序不会被"再查一次"抹掉。
        # 放这里而不是只放 `_on_data`，是因为用户清空/填写标的时视图语义就已经变了，
        # 拖到查询返回才改，中间那一屏是按"另一个视图"的排序在展示。
        if changed and hasattr(self, "cb_sort"):
            self._apply_default_sort(cross)

    def _align_stock_box(self, code: str) -> None:
        """让标的框显示本次结果对应的标的。

        真实交互下两者本来就一致（`code` 就是从框里取的），这里是兜底：
        程序化注入结果（自检、以后可能加的快捷方式）如果不做这步，会出现
        "标的框空着、表格却是单股序列"，用户再点一次查询就莫名跳回横截面 ——
        界面与数据自相矛盾比数据错更难排查。

        **`code` 为空时一律不动框**：横截面结果本来就没有"哪只票"，而框里此刻
        很可能是用户刚敲进去、还没点查询的代码 —— 清掉它就等于把用户的输入吃了。
        """
        if not code:
            return
        if normalize_code(self.cb_stock.currentText()) == code:
            return
        self.cb_stock.blockSignals(True)
        idx = self.cb_stock.findData(code)
        if idx >= 0:
            self.cb_stock.setCurrentIndex(idx)      # 显示「600519 贵州茅台」
        else:
            self.cb_stock.setEditText(code)         # 映射表里没有（B 股/新股）
        self.cb_stock.blockSignals(False)

    def _reload_dates(self) -> None:
        """起止日期下拉：选项 = 库里已入库的交易日（升序）。

        库空时「止 = 今天、起 = 今天」：默认视图是横截面，只用【止】那一天，
        把起也对齐过去，框里就不会留一段看起来能用、实际被忽略的区间。
        点【批量入库】补上数据后，下一次本方法会把起止吸附到库区间（最早 ~ 最新）。

        库里有数据时**吸附到库的区间**（最早 ~ 最新），不再保留手打值：
        批量入库是整批动作，做完后用户最想知道的是"现在库里到哪一天了"。
        （手打过的日期仍在选项列表里，随时可以选回来。）
        """
        days: list[str] = []
        try:
            days = get_store().daily_dates()
        except Exception as exc:  # noqa: BLE001 —— 库读不出来不该阻断取数
            log.warning("日线日期选项加载失败：%s", exc)
        if days:
            start_default, end_default = days[0], days[-1]
        else:
            end_default = today_iso()
            start_default = end_default
        for combo, value in ((self.cb_start, start_default), (self.cb_end, end_default)):
            combo.blockSignals(True)
            combo.clear()
            for day in days:
                combo.addItem(day, day)
            combo.setEditText(value)   # 选项之外的自定义日期也留在框里
            combo.blockSignals(False)

    # ---------------- 输入校验 ----------------
    def _want_code(self) -> str | None:
        """标的框 → 6 位代码。

        返回 **`""` 表示"未指定标的"**（走横截面），`None` 表示输入非法（已写进提示行，
        调用方直接 return）。把"空"和"非法"混用同一个空串，会让 `abc` 也被当成
        "查全市场"——用户以为筛了一只票，实际拿到 5573 行，还以为库里有脏数据。
        """
        text = self.cb_stock.currentText().strip()
        if not text:
            return ""
        code = normalize_code(text)
        if not code:
            msg = (f"标的「{clip(text, 24)}」不是 6 位 A 股代码 · "
                   "手输请写 600519，或留空 = 查全市场")
            self._hint(msg)
            self._say(msg)
            log.warning("标的输入非法 · 原值=%r", text)
            return None
        return code

    def _want_range(self, cross: bool) -> tuple[str, str] | tuple[()]:
        """起止框 → (start, end)。`cross=True` 时**只用【止】**，起框的内容一律不看。

        横截面为什么忽略起：视图定义就是"某一天的全市场"。允许填区间会立刻产生
        "5573 × 243 行" 的请求，界面扛不住，语义也不清。起框已置灰，这里再忽略一次
        是为了防止程序化写入（自检/快捷键）绕过置灰状态。
        """
        if cross:
            end, err = normalize_date(self.cb_end.currentText())
            if err:
                self._hint(err)
                self._say(err)
                log.warning("日期输入非法 · 止=%r", self.cb_end.currentText())
                return ()
            return end, end
        start, err1 = normalize_date(self.cb_start.currentText())
        end, err2 = normalize_date(self.cb_end.currentText())
        if err1 or err2:
            msg = err1 or err2
            self._hint(msg)
            self._say(msg)
            log.warning("日期输入非法 · 起=%r 止=%r", self.cb_start.currentText(),
                        self.cb_end.currentText())
            return ()
        if start > end:
            msg = f"起始日 {start} 晚于截止日 {end} · 请对调后再查"
            self._hint(msg)
            self._say(msg)
            return ()
        return start, end

    # ---------------- 输出面板 ----------------
    def _build_output_panel(self) -> QWidget:
        box = QFrame()
        box.setObjectName("panel")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        head = QHBoxLayout()
        title = QLabel("日线序列")
        title.setObjectName("panelTitle")
        self.lb_stat = QLabel("共 0 行")
        self.lb_stat.setObjectName("hint")
        self.btn_fold = QPushButton("收起筛选")
        self.btn_fold.setObjectName("foldBtn")
        self.btn_fold.setCursor(Qt.PointingHandCursor)
        self.btn_fold.setToolTip("收起上方筛选面板，把高度全给表格（也可双击分隔条）")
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
        self.cb_sort.setCurrentIndex(max(self.cb_sort.findData(self.DEFAULT_SORT), 0))
        self.cb_sort.currentIndexChanged.connect(self._on_sort_changed)
        self.cb_order = QComboBox()
        self.cb_order.addItems(["降序", "升序"])
        self.cb_order.setCurrentIndex(0)     # 交易日默认降序（最新在最上）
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

        self.model = DailyModel()
        self.table = self._make_table(self.model)
        for i, (_key, _label_, width) in enumerate(COLUMNS):
            self.table.setColumnWidth(i, width)
        self.page_combo = self.cb_page       # 基类按它算每页条数
        layout.addWidget(self.table, 1)
        return box

    # ---------------- 提示行 ----------------
    def _summary(self, rows: list[DailyRow], res: dict) -> str:
        """提示行。两套口径，因为两种视图能说的事完全不同。

        **横截面**（标的留空）：说全市场行数、哪一天、那天入库是否完整、前复权基准日，
        以及**有多少只算不出前复权及为什么** —— 这几句必须有，否则用户会以为数据缺了。

        **时间序列**：来源 / 行数 / 区间 / 前复权基准 / 停牌缺口 / 缺因子行数。
        前复权基准日是**必须**出现的一段（docs/12 §7.1）：同一根 K 线在"近 1 年"
        和"近 3 年"视图里前复权价不同，缺了这句话，用户第一时间会当成 bug。
        """
        if res.get("cross"):
            day = str(res.get("end") or "")
            ledger_rows = int(res.get("ledger_rows") or 0)
            parts = [f"全市场 {len(rows)} 行", day]
            if not ledger_rows:
                parts.append("该日无入库台账")
            elif ledger_rows == len(rows):
                parts.append(f"台账该日 {ledger_rows} 行 · 一致")
            else:
                # 事实表与台账不该不一致；真不一致说明该日入库不完整，必须说出来
                parts.append(f"台账 {ledger_rows} 行 / 实际 {len(rows)} 行 · 不一致")
            if res.get("base_date"):
                parts.append(f"前复权（基准 {res['base_date']}）")
                # 退市/长期停牌的票在基准日没有行 → 算不出基准因子。
                # 不猜、不用 1.0 顶替，但必须把「有多少只」说出来，否则又是"看着像缺数据"。
                miss = int(res.get("missing_factor") or 0)
                if miss:
                    parts.append(f"{miss} 只无基准因子")
            else:
                parts.append("前复权不可算（库里无复权因子）")
            return " · ".join(parts)

        parts = [f"本地 {len(rows)} 行", f"{rows[0].trade_date} ~ {rows[-1].trade_date}"]
        if rows[0].code and rows[0].name:
            parts.insert(0, f"{rows[0].code} {rows[0].name}")
        if self._base_date:
            parts.append(f"前复权（基准 {self._base_date}）")
        else:
            parts.append("前复权不可算（该区间无复权因子）")
        gap = res.get("gap") or {}
        if gap.get("covered"):
            parts.append(f"停牌缺口 {int(gap.get('gap') or 0)} 日")
        else:
            parts.append("缺口未核（该区间未批量入库）")
        if res.get("missing_factor"):
            parts.append(f"{int(res['missing_factor'])} 行缺因子")
        return " · ".join(parts)

    # ---------------- 读本地 ----------------
    def read_local(self) -> None:
        if self._busy:
            # 正在跑（多半是首屏自动查询）。用户点查询不能石沉大海 ——
            # 记一笔，等当前任务结束立刻按新条件再查一次。
            self._pending_read = True
            self._say("当前任务结束后会按新条件再查一次…")
            return
        code = self._want_code()
        if code is None:      # 非法（已提示）；空串是合法的"全市场"
            return
        cross = not code
        rng = self._want_range(cross)
        if not rng:
            return
        start, end = rng
        self._emit_busy(True)
        self.btn_read.setEnabled(False)
        target = "全市场" if cross else code
        self._hint(f"正在读取本地 {target} 的日线…")
        self._run_worker(ReadWorker(code, start, end), self._on_data, self._on_read_failed)

    def _drain_pending_read(self) -> None:
        """忙碌期间被挡下的那次查询，在这里补跑。

        不用 `QTimer.singleShot(0, ...)`：那段代码跑在 worker 的 `done` 槽里，
        实测（offscreen + 真线程）挂上去的定时器不会被执行，用户点了查询就石沉大海，
        而且不报错。直接调更可靠 —— 此刻 `_busy` 已被上游置回 False，
        `read_local` 会正常起一个新线程。
        """
        if not self._pending_read or self._busy:
            return
        self._pending_read = False
        self.read_local()

    def _on_read_failed(self, msg: str) -> None:
        self._emit_busy(False)
        self.btn_read.setEnabled(True)
        text = friendly_error(msg)
        self._hint(f"读取失败 · {text}")
        self._say(f"读取失败 · {text}")
        self._drain_pending_read()

    # ---------------- 数据落地 ----------------
    def _apply_default_sort(self, cross: bool) -> None:
        """切换默认排序：横截面按涨跌幅降序（涨幅榜），时间序列按交易日降序（最新在上）。"""
        key = "pct_chg" if cross else "trade_date"
        self._sort_key = key
        self._sort_desc = True
        self.cb_sort.blockSignals(True)
        self.cb_sort.setCurrentIndex(max(self.cb_sort.findData(key), 0))
        self.cb_sort.blockSignals(False)
        self.cb_order.blockSignals(True)
        self.cb_order.setCurrentIndex(0)
        self.cb_order.blockSignals(False)

    def _on_data(self, res: dict) -> None:
        """`ReadWorker` 回调的外壳：落地结果，并在有排队查询时补跑一次。"""
        try:
            self._apply_data(res)
        finally:
            self._drain_pending_read()

    def _apply_data(self, res: dict) -> None:
        # 每次读库结果落地都同步一次映射状态：用户可能刚在诊股评分页刷过表，
        # 回到本页不重开窗口也要能看到新快照日期。
        self._sync_map_status()
        """读库结果落地。`ReadWorker` 产出 `list[DailyRow]`，本页只认这一条来源。"""
        self._emit_busy(False)
        self.btn_read.setEnabled(True)
        rows: list[DailyRow] = list(res.get("rows") or [])
        cross = bool(res.get("cross"))
        code = str(res.get("code") or "")
        # 先让标的框与本次结果对齐，再把模式写回去 —— 顺序反了会出现
        # "框是空的、数据是单股的"这种自相矛盾状态（见 _align_stock_box）。
        # 默认排序由 `_sync_mode` 统一负责（它按"框里的标的是否为空"决定）。
        self._align_stock_box(code)
        self._cross = cross
        self.model.cross = cross
        self._sync_mode(force=True, mode=cross)
        self._code = code
        self._base_date = str(res.get("base_date") or "")
        self._rows_all = rows
        self._criteria = None
        self._reset_filter_inputs()
        self._recompute()

        if not rows:
            # 本地 0 行的下一步只能是【批量入库】——本页已没有别的取数入口，
            # 指向一个不存在的按钮会让用户反复点同一个地方却永远出不来数据。
            if cross:
                day = res.get("end")
                self._hint(
                    f"本地无 {day} 的全市场日线 · 点【批量入库】一次补全市场"
                    "（逐日 5 请求），之后查询全部读本地库"
                )
                self._say("该交易日本地无日线 · 先点【批量入库】")
            else:
                self._hint(
                    f"本地无 {self._code} 在 {res.get('start')} ~ {res.get('end')} 的日线 · "
                    "点【批量入库】一次补全市场（逐日 5 请求），之后查询全部读本地库"
                )
                self._say("该区间本地无日线 · 先点【批量入库】")
            return
        self._hint(self._summary(rows, res))
        if cross:
            self._say(f"本地全市场横截面就绪 · {res.get('end')} · {len(rows)} 行")
        else:
            self._say(
                f"本地日线就绪 · {self._code} · {len(rows)} 行 · 基准 {self._base_date or '-'}"
            )
        self._emit_status()

    # ---------------- 批量入库 ----------------
    def _data_buttons(self) -> tuple[QPushButton, ...]:
        """数据类动作按钮（互斥：跑一个就全禁）。新增数据按钮只需改这里。

        为什么收敛成一个方法：这些按钮在这页有 10 处"开跑前禁用 / 结束后恢复"的
        成对代码。逐处手写元组时，新加的按钮必然漏掉一半 —— 漏"禁用"会导致入库
        跑到一半用户又点了一次（两批同时写库），漏"恢复"会让按钮永久灰掉。
        让唯一定义处决定集合，就不会有下一个漏项。
        """
        return (self.btn_batch, self.btn_incr, self.btn_read, self.btn_clear,
                self.btn_check)

    def run_batch(self) -> None:
        if self._busy:
            return
        count = int(self.cb_range.currentData() or 0)
        self._emit_busy(True)
        for btn in self._data_buttons():
            btn.setEnabled(False)
        self._hint("正在逐日入库 · 只补库里缺的交易日…")
        self._say("批量入库准备中 · 先查交易日历")
        worker = BatchIngestWorker(count)
        worker.progress.connect(self._on_progress)
        self._run_worker(worker, self._on_batch_done, self._on_batch_failed)

    def run_incremental(self) -> None:
        """【增量入库】：只补「库尾之后 → 今天」还没入库的开市日。

        与【批量入库】的区别是**目标集合的来源**，不是取数方式：
        * 批量：用户在下拉里选窗口（近 1 年 / 近 3 年…），可能一次几百天；
        * 增量：由 `store.gap_days()` 用**本地交易日历 + 入库台账**算出缺口，
          0 请求，通常 0~5 天 —— 这就是"每天点一下"的日常动作。
        两者取数路径完全相同（`BatchIngestWorker` 逐日 5 请求），所以进度条、
        失败容错、末尾裁剪全部复用，只是 `mode="incremental"` 让 0 行归到
        「未就绪 · 跳过」。

        **含今天**：目标是闭区间到今天。今天盘中时 `daily(今天)` 返回 0 行是常态
        （实测 2026-12-11 盘中 0 行、2026-12-10 返回 5580 行），归为未就绪。

        **只补库尾**：库中间的洞不在本按钮职责内 —— 那些天要被判成"缺"需要扫描
        事实表与逐日核对，那是【数据体检】的活。混进来会让"增量入库"变成
        "一键体检+补数"，盘中点一下就转几十秒。
        """
        if self._busy:
            return
        st = get_store()
        try:
            gap = st.gap_days()
            last = (st.daily_dates(limit=1) or [""])[-1]
        except Exception as exc:  # noqa: BLE001 —— 读库失败不该让按钮卡死
            self._hint(f"读取缺口失败 · {friendly_error(str(exc))}")
            return
        if not last:
            # 空库没有"库尾"，缺口无定义。此时应走批量入库（它负责拉日历 + 主数据）。
            self._hint("库里还没有日线数据 · 先点【批量入库】建库，再用增量入库")
            return
        if not gap:
            # **假绿防线**（QA F4）：`gap_days()` 只认本地 `dim_trade_cal`，而日历只有
            # 【数据体检】的 `_sync_calendar()` 会延长（`ui/daily_page.py:824`，
            # 仅 `CheckWorker` 调用）。现网覆盖到 2026-12-31，一旦跨年（2027-01-04）
            # 而日历没补拉，`trade_days()` 在 2027 年里一天都查不到 → `gap == []`
            # → 界面显示「已是最新」，用户会以为数据没问题而其实一天没补。
            # 所以空清单**不等于**已最新，必须再看日历上界：上界早于今天就说不清
            # 今天是否开市，只能如实告知。
            # 刻意**不自动联网补日历**：这个按钮的卖点是"0 请求、点一下就有反应"，
            # 悄悄发请求会破坏这个承诺，也会让盘中那 1 个请求的账算不清。
            lo, hi = st.trade_cal_span()
            today = today_iso()
            if hi and hi < today:
                self._hint(f"本地交易日历止于 {hi}，无法判断 {today} 是否开市 · "
                           "先点一次【数据体检】补日历（1 请求）再回来")
                return
            self._hint(f"已是最新 · 库止 {last} · 无需补数（0 请求）")
            return
        self._emit_busy(True)
        for btn in self._data_buttons():
            btn.setEnabled(False)
        self._hint(f"增量入库 · 待补 {len(gap)} 天（{gap[0]} ~ {gap[-1]}）· 逐日取数…")
        self._say(f"增量入库开始 · {len(gap)} 天 · {gap[0]} ~ {gap[-1]}")
        # 走 `days` 通道：目标清单已经算好，不再查日历（省 1 请求）。
        # 主数据同步保留（当天首次 3 请求）：增量是每天点的入口，跳过它会让
        # `dim_stock` 过期 —— 新股在股票筛选页名称空白（2026-12-24 实测）。
        worker = BatchIngestWorker(days=gap, mode="incremental")
        worker.progress.connect(self._on_progress)
        self._run_worker(worker, self._on_batch_done, self._on_batch_failed)

    def _on_batch_done(self, info: dict) -> None:
        self._emit_busy(False)
        for btn in self._data_buttons():
            btn.setEnabled(True)
        self._reload_dates()      # 新入库的日期进下拉
        filled = info.get("filled") or []
        refilled = info.get("refilled") or []
        basic_only = info.get("basic_only") or []
        failed = info.get("failed") or []
        truncated = info.get("truncated") or []
        cost = float(info.get("cost_s") or 0.0)
        pruned = int(info.get("pruned_days") or 0)
        if info.get("mode") == "incremental":
            self._report_incremental(info, cost)
            log.info("增量入库结束 · %s", info)
            return
        if (info.get("mode") or "batch") == "repair":
            self._report_repair(info, cost)
            log.info("定向补缺结束 · %s", info)
            return
        # "新补"与"补齐"必须分开报：补齐的那几天行数不会变（本来就在库里），
        # 只多了涨跌停价与停牌记录，混在一起说"新补 250 天"会让人以为数据翻倍了。
        fresh = len(filled) - len(refilled)
        tail = (f" · 补齐涨跌停/停牌 {len(refilled)} 天" if refilled else "")
        # 半完成日补指标是第三类：日线一行没变、只是把缺失的每日指标补上，
        # 与"新补"混在一起报会让人以为又入了一批日线。
        if basic_only:
            tail += f" · 补每日指标 {len(basic_only)} 天（日线未变）"
        # 主数据那 3 个请求单独报一句：它跟"入库几天"没关系，混进日线的计数会让人
        # 以为多入了一天。失败时必须说出来 —— 悄悄跳过会让人以为退市日期已经有了。
        basic = info.get("basic") or {}
        b_tail = ""
        if basic.get("error"):
            b_tail = " · 主数据同步失败（上市/退市日期未更新）"
        elif int(basic.get("inserted") or 0) or int(basic.get("delisted") or 0):
            b_tail = f" · 主数据 +{int(basic.get('inserted') or 0)} 只"
            if int(basic.get("delisted") or 0):
                b_tail += f"（含退市 {int(basic.get('delisted') or 0)}）"
        # 入库后不再自动体检（2026-12-06 去掉）：入库只对"这次取到的天"负责，
        # 全库连不连续、哪天缺行，是【数据体检】的职责。混在入库结果里说，
        # 会让人以为"入库失败"和"库里有历史问题"是同一件事。
        if not info.get("wanted"):
            self._hint("交易日历没返回任何开市日 · 换个区间或稍后重试（0 行入库）")
        elif not info.get("todo"):
            self._hint(f"目标 {info.get('wanted', 0)} 个交易日库里都有 · 无需入库（0 请求）")
        elif truncated:
            self._hint(
                f"入库中断于触顶 · {truncated[0]} 返回 >= {MAX_ROWS} 行，该日可能残缺已跳过 · "
                f"成功 {len(filled)} 天"
            )
        elif failed:
            first = failed[0]
            self._hint(
                f"入库部分失败 · 成功 {len(filled)} 天 / 失败 {len(failed)} 天 · "
                f"{first['day']}：{friendly_error(first['error'])}"
            )
        else:
            self._hint(
                f"入库完成 · 新补 {fresh} 天{tail} · 跳过 {info.get('skipped', 0)} 天 · "
                f"{info.get('rows', 0)} 行 · {cost:.0f}s"
                + (f" · 裁剪 {pruned} 天" if pruned else "")
                + b_tail
            )
        self._say(
            f"批量入库结束 · 新补 {fresh} 天{tail} · 失败 {len(failed)} 天 · "
            f"跳过 {info.get('skipped', 0)} 天 · {info.get('calls', 0)} 请求 · {cost:.0f}s"
            + b_tail
            + (f" · 除权事件 {int(info.get('events') or 0)} 条" if info.get("events") else "")
        )
        log.info("批量入库结束 · %s", info)
        self._emit_status()

    def _report_repair(self, info: dict, cost: float) -> None:
        """定向补缺的结果文案。与批量入库分开写，因为语义不同：

        批量入库报"新补了几天"（库里原来没有），补缺报"补成了几天 / 还有几天
        重取后仍不符" —— 后者是用户唯一关心的，混在"新补"里等于没说。
        """
        filled = info.get("filled") or []
        basic_only = info.get("basic_only") or []
        failed = info.get("failed") or []
        truncated = info.get("truncated") or []
        mismatch = info.get("mismatch") or []
        aborted = info.get("aborted") or {}
        calls = int(info.get("calls") or 0)
        # 日线重取成功的天 = filled 里排除"只补指标"的那些
        full = [d for d in filled if d not in set(basic_only)]
        parts = [f"成功 {len(full)} 天"]
        if basic_only:
            parts.append(f"补指标 {len(basic_only)} 天")
        if mismatch:
            parts.append(f"仍不符 {len(mismatch)} 天")
        if failed:
            parts.append(f"失败 {len(failed)} 天")
        if truncated:
            parts.append(f"触顶跳过 {len(truncated)} 天")
        head = "补缺中止" if aborted else "补缺完成"
        self._hint(f"{head} · {' · '.join(parts)} · {calls} 请求 · {cost:.0f}s")
        detail = [f"定向补缺{'中止' if aborted else '完成'} · {' · '.join(parts)}"]
        if mismatch:
            shown = "、".join(
                f"{m['day']}（{m['rows']}/{m['expect']}，差 {m['diff']:+d}）"
                for m in mismatch[:5])
            if len(mismatch) > 5:
                shown += f" 等 {len(mismatch)} 天"
            detail.append(f"重取后仍不符：{shown} —— 行数与重取前一致，多为源端缺行，"
                          "再点补缺不会变化，建议人工核对")
        if aborted:
            detail.append(f"中止于 {aborted.get('day')}：{aborted.get('error')}，"
                          f"剩余 {aborted.get('remain')} 天未执行")
        if failed:
            detail.append(f"失败示例 {failed[0]['day']}：{friendly_error(failed[0]['error'])}")
        self._say(" · ".join(detail))
        if mismatch:
            log.warning("定向补缺后仍不符 %s 天：%s", len(mismatch), mismatch[:10])
        if aborted:
            log.warning("定向补缺中止 · %s", aborted)

    def _report_incremental(self, info: dict, cost: float) -> None:
        """增量入库的结果文案。与批量/补缺分开：增量最关心「补了几天、哪天还没就绪」。

        为什么"未就绪"必须单独报：目标集合**含今天**，盘中点一下必然出现
        「今天 0 行」。若混进"失败 N 天"，用户会以为增量入库坏了；而不提它，
        用户又会以为今天已经补上了。所以既不算失败，也要说出来是哪天。
        「未就绪」与「失败」的区别：前者是源端还没生成数据（重试无害），
        后者是请求报错/写库失败（要查 token、权限或磁盘）。
        """
        filled = info.get("filled") or []
        not_ready = info.get("not_ready") or []
        failed = info.get("failed") or []
        truncated = info.get("truncated") or []
        pruned = int(info.get("pruned_days") or 0)
        calls = int(info.get("calls") or 0)
        parts = [f"新补 {len(filled)} 天"]
        if not_ready:
            # 只报**最新**那天（通常就是今天）：多天未就绪多半是"补了未来日期"的误操作，
            # 逐天列出反而噪音。
            # **必须 `max()` 而不是 `[-1]`**：worker 的 `todo` 是 `reversed(want)`
            # 即新→旧，所以 `not_ready` 也是新→旧，`[-1]` 拿到的是**最老**那天 ——
            # 报出去会变成"12-10 未就绪"而真正该提醒的是 12-11。用 `max()` 与
            # 顺序解耦，日后 worker 改了遍历方向也不会再错（QA F1）。
            parts.append(f"未就绪跳过 {len(not_ready)} 天（{max(not_ready)} 当日数据尚未生成）")
        if failed:
            parts.append(f"失败 {len(failed)} 天")
        if truncated:
            parts.append(f"触顶跳过 {len(truncated)} 天")
        if pruned:
            parts.append(f"裁剪最老 {pruned} 天")
        self._hint(f"增量入库完成 · {' · '.join(parts)} · {calls} 请求 · {cost:.0f}s")
        detail = [f"增量入库完成 · {' · '.join(parts)}"]
        if failed:
            detail.append(f"失败示例 {failed[0]['day']}：{friendly_error(failed[0]['error'])}")
        self._say(" · ".join(detail))
        if failed:
            log.warning("增量入库失败 %s 天：%s", len(failed), failed[:5])

    def _on_batch_failed(self, msg: str) -> None:
        self._emit_busy(False)
        for btn in self._data_buttons():
            btn.setEnabled(True)
        text = friendly_error(msg)
        self._hint(f"批量入库失败 · {text}")
        self._say(f"批量入库失败 · {text}")
        log.warning("批量入库失败 · %s", msg)

    # ---------------- 数据体检 ----------------
    def _check_range(self) -> tuple[str, str]:
        """体检区间：用面板上的「起 / 止」；起止相同或留空时**自动扩到库内全区间**。

        为什么起止相同要扩：面板打开时「起」和「止」都预填成最新交易日（横截面视图），
        照字面用就变成"只体检一天" —— 而连续性（缺不缺天）在单日区间里恒为通过，
        等于什么都没查。体检的用途是回答「我这一库数据靠不靠得住」，默认必须是全库。
        """
        s = (self.cb_start.currentText() or "").strip()
        e = (self.cb_end.currentText() or "").strip()
        ledger = get_store().daily_ingest_map()
        if len(s) != 10 or len(e) != 10 or s >= e:
            s = min(ledger) if ledger else s
            e = max(ledger) if ledger else e
        return s, e

    def run_check(self) -> None:
        if self._busy:
            return
        start, end = self._check_range()
        if not start or not end:
            self._hint("库里还没有日线数据 · 先点【批量入库】再来体检")
            return
        self._emit_busy(True)
        for btn in self._data_buttons():
            btn.setEnabled(False)
        deep = self.chk_deep.isChecked()
        self._hint(f"正在体检 {start} ~ {end}" + ("（含深度层）" if deep else "") + "…")
        self._say(f"数据体检开始 · {start} ~ {end}")
        worker = CheckWorker(start, end, deep)
        worker.progress.connect(self._on_progress)
        self._run_worker(worker, self._on_check_done, self._on_check_failed)

    def _on_check_done(self, res: dict) -> None:
        self._emit_busy(False)
        for btn in self._data_buttons():
            btn.setEnabled(True)
        if res.get("error"):
            self._hint(f"体检失败 · {res['error']}")
            self._say(f"体检失败 · {res['error']}")
            return
        need = res.get("need_days") or []
        half = res.get("half") or []
        cont = res.get("continuity") or {}
        cal = res.get("calendar") or {}
        miss = cont.get("missing") or []
        bad = res.get("bad") or []
        if not cal.get("covered"):
            self._hint(f"体检完成 · ⚠️ {cont.get('warning')}")
        elif not miss and not bad and not half:
            self._hint(f"体检通过 · {cal.get('expect', 0)} 个交易日连续且完整 · "
                       f"{res.get('rows', 0):,} 行")
        else:
            bits = []
            if miss:
                bits.append(f"缺 {len(miss)} 天")
            if bad:
                bits.append(f"{len(bad)} 天不完整")
            if half:
                bits.append(f"只缺指标 {len(half)} 天")
            self._hint(f"体检发现问题 · {' · '.join(bits)} · 建议补数 {len(need) + len(half)} 天")
        self._say(
            f"体检完成 · {cal.get('expect', 0)} 个交易日 · "
            f"不完整 {len(bad)} 天 · 需重跑 {len(need)} 天 · "
            f"{res.get('calls', 0)} 请求 · 详见报告"
        )
        log.info("数据体检完成 · %s", {k: res.get(k) for k in
                                       ("start", "end", "need_days", "half", "calls")})
        dlg = CheckDialog(res, self)
        dlg.exec()
        if dlg.choice:
            self.run_repair(dlg.choice)

    def run_repair(self, choice: dict) -> None:
        """按体检清单定向补缺：只重取清单里的交易日，`force` 绕过台账判据。

        为什么不做成"取 min~max 区间再补"：清单可能横跨半年却只有 3 天，
        按区间跑会把中间那几十天全重取一遍（几百个请求换 0 收益）。
        """
        if self._busy:
            return
        days = [str(d) for d in (choice.get("days") or []) if len(str(d)) == 10]
        if not days:
            return
        need = choice.get("need") or []
        half = choice.get("half") or []
        cost = len(need) * 5 + len(half)
        self._emit_busy(True)
        for btn in self._data_buttons():
            btn.setEnabled(False)
        self._hint(f"正在定向补缺 {len(days)} 天（约 {cost} 请求）…")
        self._say(f"定向补缺开始 · {len(days)} 天 · {min(days)} ~ {max(days)} · 强制重取")
        worker = BatchIngestWorker(0, days=days, force=True)
        worker.progress.connect(self._on_progress)
        self._run_worker(worker, self._on_batch_done, self._on_batch_failed)

    def _on_check_failed(self, msg: str) -> None:
        self._emit_busy(False)
        for btn in self._data_buttons():
            btn.setEnabled(True)
        text = friendly_error(msg)
        self._hint(f"体检失败 · {text}")
        self._say(f"体检失败 · {text}")
        log.warning("数据体检失败 · %s", msg)

    # ---------------- 清除数据 ----------------
    def clear_data(self) -> None:
        """清空历史日线的三张表（含派生的除权事件）。二次确认 + 后台线程。

        为什么不用 `QMessageBox` 提问后又同步 `DELETE`：1 年 135 万行在主线程删
        要几百毫秒到秒级，界面会假死；而全库清空那种量级更糟。

        确认文案必须写清**范围**：「只清本页的三张表」与「不动每日指标/评分」。
        用户在「历史日线」页看到"清除数据"，最怕的是把几个月攒的每日指标一起清了。
        """
        if self._busy:
            log.debug("清除日线被忽略：已有任务在跑")
            return
        days = 0
        rows = 0
        try:
            days = len(get_store().daily_dates())
            rows = sum(int((v or {}).get("row_count") or 0)
                       for v in get_store().daily_ingest_map().values())
        except Exception as exc:  # noqa: BLE001 —— 数不出来不影响清空判定
            log.warning("清空前统计失败：%s", exc)
        if not days and not rows:
            QMessageBox.information(self, "清除数据", "本地没有历史日线数据，无需清除。")
            return
        ret = QMessageBox.question(
            self,
            "清除数据",
            f"将清空历史日线：{days} 个交易日 / {rows:,} 行行情 + 入库台账。\n\n"
            "· 只清 fact_daily / daily_ingest / dim_adj_event，不动每日指标与诊股评分\n"
            "· 不可撤销，清完得要重新【批量入库】（每天 5 请求）\n\n"
            "确定继续吗？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if ret != QMessageBox.Yes:
            log.info("用户取消清除历史日线")
            return
        self._emit_busy(True)
        for btn in self._data_buttons():
            btn.setEnabled(False)
        self._hint("正在清空历史日线…")
        self._say("正在清空历史日线…")
        log.warning("用户确认清空历史日线")
        self._run_worker(ClearDailyWorker(), self._on_clear_done, self._on_clear_failed)

    def _on_clear_done(self, res: dict) -> None:
        self._emit_busy(False)
        for btn in self._data_buttons():
            btn.setEnabled(True)
        # 界面内存也要一起清：只清库不清表，用户会看到一张"数据还在、查询却没结果"的假象
        self._rows_all = []
        self._criteria = None
        self._reset_filter_inputs()
        self._code = ""
        self._base_date = ""
        self._reload_dates()
        self._recompute()
        removed_rows = int(res.get("removed_rows") or 0)
        removed_days = int(res.get("removed_days") or 0)
        self._hint(
            f"已清空历史日线 · 删除 {removed_days} 个交易日 / {removed_rows:,} 行 · "
            "每日指标与评分未受影响"
        )
        self._say(f"历史日线已清空 · {removed_days} 天 / {removed_rows:,} 行")
        log.warning("历史日线已清空 · %s 天 / %s 行", removed_days, removed_rows)

    def _on_clear_failed(self, msg: str) -> None:
        self._emit_busy(False)
        for btn in self._data_buttons():
            btn.setEnabled(True)
        text = friendly_error(msg)
        self._hint(f"清除失败 · {text}")
        self._say(f"清除失败 · {text}")
        log.warning("清除历史日线失败 · %s", msg)

    # ---------------- 筛选 ----------------
    def _inputs(self) -> DailyCriteria:
        def num(edit: QLineEdit) -> float | None:
            text = edit.text().strip()
            if not text:
                return None
            try:
                return float(text)
            except ValueError:
                return None

        return DailyCriteria(
            pct_min=num(self.ed_pct_min),
            pct_max=num(self.ed_pct_max),
            amount_min=num(self.ed_amt_min),
            amount_max=num(self.ed_amt_max),
            amp_min=num(self.ed_amp_min),
            amp_max=num(self.ed_amp_max),
        )

    def apply_filter(self) -> None:
        if not self._rows_all:
            self._hint("没有可筛选的日线 · 先点【查询本地】（库空就先点【批量入库】）")
            return
        self._criteria = self._inputs()
        self._recompute()
        if self._criteria.is_noop():
            self._hint(f"未设置条件 · 共 {len(self._rows_all)} 行")
        else:
            self._hint(
                f"命中 {len(self._rows_filtered)} / {len(self._rows_all)} 行 · "
                f"{self._criteria.label()}"
            )

    def reset_filter(self) -> None:
        self._reset_filter_inputs()
        self._criteria = None
        self._recompute()
        self._hint(f"条件已重置 · 共 {len(self._rows_all)} 行" if self._rows_all else NO_DATA_HINT)

    def _reset_filter_inputs(self) -> None:
        for edit in (self.ed_pct_min, self.ed_pct_max, self.ed_amt_min,
                     self.ed_amt_max, self.ed_amp_min, self.ed_amp_max):
            edit.blockSignals(True)
            edit.clear()
            edit.blockSignals(False)

    def _on_filter_input_changed(self) -> None:
        # 条件框变化只标记「待应用」，不自动重算（与另两页同一套覆盖式语义）
        if self._criteria is None:
            return
        if self._inputs().label() != self._criteria.label():
            self.lb_hint.setText("条件已修改，尚未应用 · 点【条件筛选】生效")

    def _recompute(self) -> None:
        self._rows_filtered = (
            list(self._rows_all) if self._criteria is None
            else [r for r in self._rows_all if self._criteria.match(r)]
        )
        self._refresh_view(reset_page=True)
        self._emit_status()

    # ---------------- 排序默认方向 ----------------
    def _default_desc(self, key: str) -> bool:
        # 价格/涨跌/量额等数值列「大的在前」；行业与文本列按名称升序更好找
        return key not in {"l1", "l2", "code", "name"}

    # ---------------- 导出 ----------------
    def _export_cell(self, row: DailyRow, key: str) -> str:
        """按列键取导出值。与表格同一套格式化（`format_cell`），不另写一份口径。

        **去掉千分位**：`1,521.50` 在 CSV 里会被引号包起来，用户拿文本工具按逗号
        切列就整行错位。表格里显千分位是给人看的，导出要的是能被程序读的裸数字
        （与「每日指标」页的导出口径一致）。
        """
        return format_cell(key, DailyModel._value(row, key)).replace(",", "")

    def export_csv(self) -> None:
        if not self._rows_view:
            self._hint("当前没有可导出的日线 · 先点【查询本地】（库空就先点【批量入库】）")
            return
        # 文件名用**数据实际区间**而不是输入框原文：输入框可能写着 2026/11/19，
        # 斜杠在 Windows 路径里非法；而且导出的是哪一段，看文件名最直观。
        days = sorted({r.trade_date for r in self._rows_all if r.trade_date})
        first = days[0] if days else ""
        last = days[-1] if days else ""
        span = (first if first == last else f"{first}_{last}") if first else time.strftime("%Y%m%d")
        who = self._code or "全市场"
        path, _ = QFileDialog.getSaveFileName(
            self, "导出 CSV",
            f"历史日线_{who}_{span}.csv",
            "CSV 文件 (*.csv)",
        )
        if not path:
            return
        headers = [label for _key, label, _w in COLUMNS]
        rows = [
            [self._export_cell(row, key) for key, _label_, _w in COLUMNS]
            for row in self._rows_view
        ]
        try:
            self._write_csv(path, headers, rows)
        except OSError as exc:
            log.exception("导出日线 CSV 失败 · %s", path)
            self._hint(f"导出失败 · {clip(str(exc), 40)}")
            return
        self._hint(f"已导出 {len(rows)} 行 → {path}")
        log.info("已导出历史日线 CSV · %s · %s 行 · %s", self._code, len(rows), path)

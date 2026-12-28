"""十大股东页（docs/33 + docs/36 方案 A）：一页三视角。

* **单股视角**：这只股票谁在持——两期十大股东 / 十大流通股东对比（12 列：名次变化 /
  变动比例%、档案条 + KPI 摘要条、全列 tooltip）；同名重复、手工合并；可点【拉取数据】按「近 4 期 / 全部历史」幂等入库（仅此一个联网入口）。
  股票选择框支持输入代码 / 名称片段实时过滤下拉候选（弹窗补全，子串匹配忽略大小写），
  右侧常亮箭头 + 淡蓝底与普通输入框区分；输入名称唯一命中回车即选股，多只候选提示从下拉选。
* **跨股视角**：这个股东还持哪些股——把本地缓存按股东名称跨股票归集，给出
  持股只数 / 合计持股 / 四类变动只数；双击行打开「股东持仓明细」弹窗。
* **多股视角**（docs/36 方案 A）：按期看全市场十大股东明细——行 = 股票 × 股东，
  含股票代码 + 股票名称 + 股东信息 + 申万行业（`一级 / 二级`，本地 SwMap 映射表）；
  按期回填（可多次刷新幂等）、档期状态标签、
  每页 50–1000 条内存分页；行业取本地申万映射；双击不弹窗。

同一类 `Top10Page(TablePage)` 承载三个视角：切视角时把「列定义 + 排序映射 +
默认排序 + 量词」写到实例属性上（遮蔽类属性），不改 `ui/table_page.py`。
打开页面只读本地库（0 请求）；【回填本期】/【回填对比期】只在跨股与多股视角
共享显示（S4 回填包，是按期全市场回填的唯一入口）；【报告期管理】**三视角恒显**
（单股也可用：按「报告期 × 口径」操作，不是只针对当前这只股票，docs/45 P1-8）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QEvent, QModelIndex, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QCompleter,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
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
from ui.stock_quote import add_quote_action, normalize_stock_code, open_stock_quote
from ui.table_page import PageSplitter, TablePage, clip, friendly_error

log = get_logger("top10")

PAGE_SIZES = ["50", "100", "200", "500", "全部"]
#: 多股视角每页条数（**不含「全部」**：5 万+ 行一次性进表格会明显卡顿；导出仍全量）
MULTI_PAGE_SIZES = ["50", "100", "200", "500", "1000"]
HINT_LIMIT = 126

NO_STOCK_TEXT = "请选择股票 · 输入代码（如 600519）或从下拉选择 · 再点【拉取数据】"
NO_MATCH_STOCK_TEXT = "无匹配股东 · 放宽条件或点【重置】"
NO_LOCAL_AGG_TEXT = "本地暂无十大股东数据 · 先到【单股】视角拉取（1 请求/股，入库后可跨股归集）"
NO_MATCH_AGG_TEXT = "无匹配股东 · 放宽条件或点【重置】"

#: 单股视角列：(键, 标题, 宽度)。合计 1004px ≤ 面板内宽 1006
STOCK_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("rank", "排名", 42),
    ("rank_change", "名次变化", 60),
    ("holder_name", "股东名称", 176),
    ("holder_type", "股东类型", 68),
    ("cur_amount", "本期持股(股)", 96),
    ("prev_amount", "上期持股(股)", 96),
    ("change_amount", "较上期变动(股)", 92),
    ("change_pct", "变动比例%", 72),
    ("hold_ratio", "持股比例%", 72),
    ("hold_float_ratio", "流通持股%", 72),
    ("change_state", "变动状态", 72),
    ("note", "备注", 86),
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

#: 多股视角列（docs/36 §5.4 + docs/37 方案 A2）：(键, 标题, 宽度)。合计 990px ≤ 面板内宽 1006
MULTI_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("stock_code", "股票代码", 70),
    ("stock_name", "股票名称", 88),
    ("holder_name", "股东名称", 180),
    ("holder_type", "股东类型", 76),
    ("industry", "行业", 130),
    ("hold_amount", "持股数(股)", 96),
    ("hold_ratio", "持股比例%", 72),
    ("hold_float_ratio", "流通比例%", 72),
    ("hold_change", "变动(股)", 88),
    ("rank", "名次", 40),
    ("ann_date", "公告日", 78),
)
MULTI_COL_KEYS = [c[0] for c in MULTI_COLUMNS]

#: 多股表头 tooltip（列键 → 文本）：口径与单股的差异写在这里
MULTI_COLUMN_TIPS: dict[str, str] = {
    "stock_code": "6 位股票代码（完整 ts_code 见单元格 tooltip）· 默认按代码升序、同票名次升序",
    "stock_name": "股票名称来自本地申万映射表（SwMap，零请求）；缺名显示 —",
    "holder_name": "股东名称（接口原值；同名多行原样保留，可在单股视角手工合并）",
    "holder_type": "股东类型（接口原值）",
    "industry": "申万一级 / 二级行业（本地 SwMap 映射表，零请求；缺映射显示 —）",
    "hold_amount": "持股数（股；接口原值；手工合并行已是合并后合计）",
    "hold_ratio": "持股比例%（接口原值两位小数，不 ×100）· 期次 · 口径 · 全市场/样本",
    "hold_float_ratio": "流通持股比例%（接口原值两位小数，不 ×100）",
    "hold_change": (
        "接口原始变动字段（hold_change 原值）：正=增持 / 负=减持；"
        "与单股由两期差算的「较上期变动」口径不同"
    ),
    "rank": "名次 = 该票该期榜单内按持股数降序派生（1..10；手工合并后重排）",
    "ann_date": "该榜最新公告日（多公告时取最新整榜）",
}

#: 单股表头 tooltip（列键 → 文本）：口径 / 两期对比 / 缺失处理写在这里
STOCK_COLUMN_TIPS: dict[str, str] = {
    "rank": "本期名次 = 该票本期榜单内按持股数降序派生（1..10；同名多行取最小名次）",
    "rank_change": (
        "名次变化 = 对比期名次 − 本期名次：↑上升 / ↓下降 / 持平 / 新进 / 退出；"
        "未选对比期或无名次可比显示 —"
    ),
    "holder_name": "股东名称（接口原值；同名多行逐行保留，可选中后用【合并同名】折叠）",
    "holder_type": "股东类型（接口原值；缺失显示 — 并在备注标「类型缺失」）",
    "cur_amount": "本期持股数（股；同名合计；手工合并后为合并合计）",
    "prev_amount": "对比期持股数（股；同名合计）；无对比期或上期不在榜显示 —",
    "change_amount": (
        "较上期变动（股）= 本期 − 上期（同名合计）；"
        "新进 / 退出 / 未对比不写 0，显示 —"
    ),
    "change_pct": (
        "变动比例% = 较上期变动 ÷ 上期持股 × 100（保留两位）；"
        "上期缺失或 ≤0 显示 —；新进 / 退出不写 ±100%"
    ),
    "hold_ratio": "持股比例%（接口原值两位小数，不 ×100；同名合计）",
    "hold_float_ratio": "流通持股比例%（接口原值两位小数，不 ×100；同名合计）",
    "change_state": "与对比期同名合计持股数比较；无对比期或持股数缺失时显示「未对比」",
    "note": "标注：名次并列 / 同名重复 / 手工合并（k 行） / 比例缺失 / 类型缺失 / 接口变动不一致",
}


def _stock_tip(row: "StockCompareRow", key: str) -> str:
    """单股明细单元格 tooltip（全列统一）：名次变化 / 两期持股 / 变动比例 / 公告日 / 备注。"""
    rank_txt = "—" if row.rank is None else str(row.rank)
    prev_rank = getattr(row, "prev_rank", None)
    prev_rank_txt = "—" if prev_rank is None else str(prev_rank)
    rc = getattr(row, "rank_change", "—")
    pct = getattr(row, "change_pct", None)
    pct_txt = fmt_signed_pct(pct) if pct is not None else "—"
    lines = [
        f"{row.holder_name} · {row.holder_type or '类型缺失'} · "
        f"本期第 {rank_txt} 名（对比期第 {prev_rank_txt} 名 · {rc}）",
        f"本期 {fmt_int(row.cur_amount)} 股 · 占比 {fmt_pct(row.hold_ratio)}% · "
        f"流通 {fmt_pct(row.hold_float_ratio)}%",
        f"上期 {fmt_int(row.prev_amount)} 股 · 较上期 {fmt_signed(row.change_amount)}"
        f"（{pct_txt}） · {row.change_state}",
        f"本期公告 {row.cur_ann_date or '—'} · 对比期公告 {row.prev_ann_date or '—'}",
    ]
    if row.note:
        lines.append(f"备注：{row.note}")
    return "\n".join(lines)


def _period_tip(row: "PeriodBoardRow", key: str) -> str:
    """多股明细单元格 tooltip：完整代码 / 名称 / 期次 / 名次 / 持股数 / 比例 / 行业 / 标注。"""
    detail = (
        f"第 {row.rank} 名 · 持股 {fmt_int(row.hold_amount)} 股 · "
        f"占比 {fmt_pct(row.hold_ratio)}% · 流通 {fmt_pct(row.hold_float_ratio)}% · "
        f"变动 {fmt_signed(row.hold_change)} · 公告日 {row.ann_date or '—'}"
        + (f" · 行业 {row.industry}" if row.industry else "")
    )
    extras: list[str] = []
    if row.merged_rows > 1:
        extras.append(f"已手工合并 {row.merged_rows} 行")
    if row.versions > 1:
        extras.append(f"多公告 {row.versions} 版 · 取最新")
    if row.dup_name:
        extras.append("同名重复 · 原样保留")
    tail = ("\n" + "；".join(extras)) if extras else ""
    title = f"{row.ts_code} {row.stock_name or '（本地映射表无名称）'} · {row.end_date}"
    # 股东列也带「完整代码 + 名称 + 期次」标题行，与其它列信息一致（便于跨票核对）
    if key == "holder_name":
        return f"{row.holder_name}\n{title}\n{detail}{tail}"
    return f"{title}\n{detail}{tail}"


SORT_ATTR_STOCK = {
    "rank": "rank", "rank_change": "rank_delta", "holder_name": "holder_name",
    "holder_type": "holder_type",
    "cur_amount": "cur_amount", "prev_amount": "prev_amount",
    "change_amount": "change_amount", "change_pct": "change_pct",
    "hold_ratio": "hold_ratio", "hold_float_ratio": "hold_float_ratio",
    "change_state": "change_state", "note": "note",
}
SORT_ATTR_HOLDER = {
    "holder_name": "holder_name", "holder_type": "holder_type",
    "stock_count": "stock_count", "total_amount": "total_amount",
    "total_change": "total_change", "new_count": "new_count",
    "add_count": "add_count", "cut_count": "cut_count",
    "exit_count": "exit_count", "note": "note",
}
#: 多股视角：列键与页面行属性同名（缺省排序 ``stock_code`` 升序 + 原顺序名次升序）
SORT_ATTR_MULTI = {k: k for k in MULTI_COL_KEYS}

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

_NUM_STOCK_KEYS = {
    "rank", "cur_amount", "prev_amount", "hold_ratio", "hold_float_ratio",
    "change_amount", "change_pct",
}
_NUM_HOLDER_KEYS = {
    "stock_count", "total_amount", "total_change",
    "new_count", "add_count", "cut_count", "exit_count",
}
#: 多股明细的数值列（右对齐 / 数值排序 / 导出写整数）
_NUM_MULTI_KEYS = {"hold_amount", "hold_ratio", "hold_float_ratio", "hold_change", "rank"}


# ---------------------------------------------------------------- 多股明细行（docs/36 方案 A）
@dataclass
class PeriodBoardRow:
    """多股视角一行：某只票在某期的一名股东（= ``PeriodHolderRow`` + 股票名称 + 行业）。

    * ``stock_code``：6 位代码（保前导零）；``ts_code``：完整代码（导出首列）；
    * ``stock_name``：本地 SwMap 映射名（缺名空串，显示 ``—``）；
    * ``l1_name / l2_name``：申万一级 / 二级行业（本地 SwMap 映射表；缺映射空串）；
      展示用只读属性 ``industry`` 合并为 ``一级 / 二级``；
    * ``rank``：名次（= 数据层 ``rank_no``；手工合并后已重排）；
    * ``merged_rows > 1``：该行是读取层手工合并折叠出的行；
    * ``versions > 1``：该票本期多公告（取最新整榜）；``dup_name``：同名重复原样保留。
    """

    ts_code: str
    stock_code: str
    stock_name: str = ""
    end_date: str = ""
    ann_date: str = ""
    rank: int = 0
    holder_name: str = ""
    holder_type: str = ""
    hold_amount: float | None = None
    hold_ratio: float | None = None
    hold_float_ratio: float | None = None
    hold_change: float | None = None
    dup_name: bool = False
    tie: bool = False
    merged_rows: int = 0
    versions: int = 1
    l1_name: str = ""
    l2_name: str = ""

    @property
    def industry(self) -> str:
        """申万一级 / 二级（合并展示）：两者都有 → '一级 / 二级'；只有一个 → 显示那一个；都缺 → ''。"""
        return " / ".join(x for x in (self.l1_name, self.l2_name) if x)

    def tip(self, key: str) -> str:
        """某列单元格的 tooltip（转发纯函数 ``_period_tip``）。"""
        return _period_tip(self, key)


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


def fmt_signed_pct(value: float | None) -> str:
    """百分比带符号两位小数：正数带 +，0 不加号，缺失 ``—``。"""
    if value is None:
        return "—"
    return f"+{value:.2f}%" if value > 0 else f"{value:.2f}%"


# ---------------------------------------------------------------- 单股 KPI 摘要（纯函数）
#: 前十机构占比口径：以下持有人类型视为「非机构」（自然人 / 产业法人 / 国资 / 院校 / 工会）；
#: 其余类型（基金 / 社保 / 保险 / 券商 / 信托 / 银行 / 资管产品 / 投资公司等）计入机构。
NON_INSTITUTION_TYPES: frozenset[str] = frozenset({
    "自然人", "一般企业", "国资局", "院校—研究院", "院校—高校", "职工工会",
})


def is_institution(holder_type: str | None) -> bool:
    """持有人类型是否算「机构 / 产品类」（空或未知 → False；排除口径见 NON_INSTITUTION_TYPES）。"""
    t = str(holder_type or "").strip()
    return bool(t) and t not in NON_INSTITUTION_TYPES


def per_holder_shares(
    total_mv_wan: float | None, close: float | None, holder_num: float | None
) -> float | None:
    """户均持股（股/户）= 总市值(万元)×10000 ÷ 收盘价 ÷ 期末股东户数。

    三个输入缺任意一个 / 收盘价或户数 ≤0 → ``None``（不估算、不取邻近交易日）。
    """
    if total_mv_wan is None or close is None or holder_num is None:
        return None
    if close <= 0 or holder_num <= 0:
        return None
    return total_mv_wan * 10000.0 / close / holder_num


@dataclass(frozen=True)
class StockKpi:
    """单股视角 KPI 摘要（按当前股当前期全榜计算，不受筛选影响）。

    * 合计：``cur_total`` 本期合计持股 / ``ratio_total`` 持股比例合计 /
      ``float_total`` 流通比例合计；同名多行只计一次（按股东名去重）。
    * 较上期：``prev_total`` 对比期合计（仅非空值参与）；两期都有才算
      ``change_total`` / ``change_pct``（上期 ≤0 不算比例）。
    * 集中度：按本期持股数降序取前 3 / 前 5 名，合计其持股比例。
    * 机构：``inst_ratio`` 本期在榜（``hold_ratio`` 非空，退出行不计）机构 / 产品类持有人
      的持股比例合计（占总股本，按股东名去重）；``inst_count`` 机构家数。口径见 ``is_institution``。
    * 计数：按行计数（与提示行 / 状态筛选口径一致，同名重复逐行计）。
    """

    names: int = 0
    cur_total: float | None = None
    ratio_total: float | None = None
    float_total: float | None = None
    prev_total: float | None = None
    change_total: float | None = None
    change_pct: float | None = None
    top3_ratio: float | None = None
    top5_ratio: float | None = None
    inst_ratio: float | None = None
    inst_count: int = 0
    new_count: int = 0
    add_count: int = 0
    cut_count: int = 0
    flat_count: int = 0
    exit_count: int = 0
    none_count: int = 0


def _sum_opt(values: list[float]) -> float | None:
    return float(sum(values)) if values else None


def stock_kpi(rows: list[Any]) -> StockKpi:
    """单股视角行 → ``StockKpi``（空列表返回全『无』的零值）。"""
    if not rows:
        return StockKpi()
    uniq: dict[str, Any] = {}
    for r in rows:
        if r.holder_name not in uniq:
            uniq[r.holder_name] = r
    names = list(uniq.values())
    cur_total = _sum_opt([r.cur_amount for r in names if r.cur_amount is not None])
    prev_total = _sum_opt([r.prev_amount for r in names if r.prev_amount is not None])
    change_total = None
    change_pct = None
    if cur_total is not None and prev_total is not None:
        change_total = cur_total - prev_total
        if prev_total > 0:
            change_pct = change_total / prev_total * 100.0
    ranked = sorted(
        [r for r in names if r.cur_amount is not None],
        key=lambda r: (-r.cur_amount, r.rank if r.rank is not None else 0, r.holder_name),
    )

    def conc(n: int) -> float | None:
        return _sum_opt([r.hold_ratio for r in ranked[:n] if r.hold_ratio is not None])

    inst = [
        r for r in names
        if is_institution(getattr(r, "holder_type", "")) and r.hold_ratio is not None
    ]
    states = [getattr(r, "change_state", "") for r in rows]
    return StockKpi(
        names=len(names),
        cur_total=cur_total,
        ratio_total=_sum_opt([r.hold_ratio for r in names if r.hold_ratio is not None]),
        float_total=_sum_opt(
            [r.hold_float_ratio for r in names if r.hold_float_ratio is not None]
        ),
        prev_total=prev_total,
        change_total=change_total,
        change_pct=change_pct,
        top3_ratio=conc(3),
        top5_ratio=conc(5),
        inst_ratio=_sum_opt([r.hold_ratio for r in inst]),
        inst_count=len(inst),
        new_count=states.count(STATE_NEW),
        add_count=states.count(STATE_ADD),
        cut_count=states.count(STATE_CUT),
        flat_count=states.count(STATE_FLAT),
        exit_count=states.count(STATE_EXIT),
        none_count=states.count(STATE_NONE),
    )


def stock_kpi_text(k: StockKpi) -> str:
    """KPI 摘要条文案；空榜返回空串。"""
    if k.names <= 0:
        return ""
    bits = [
        f"本期合计 {fmt_int(k.cur_total)} 股",
        f"占比合计 {fmt_pct(k.ratio_total)}%",
        f"流通合计 {fmt_pct(k.float_total)}%",
    ]
    if k.change_total is None:
        bits.append("较上期 —")
    else:
        pct = "" if k.change_pct is None else f"（{fmt_signed_pct(k.change_pct)}）"
        bits.append(f"较上期 {fmt_signed(k.change_total)}{pct}")
    bits.append(f"集中度 前3 {fmt_pct(k.top3_ratio)}% / 前5 {fmt_pct(k.top5_ratio)}%")
    bits.append(
        f"前十机构 {fmt_pct(k.inst_ratio)}%（{k.inst_count} 家）" if k.inst_count
        else "前十机构 0 家"
    )
    counts = [
        f"新进 {k.new_count}", f"增持 {k.add_count}", f"减持 {k.cut_count}",
        f"不变 {k.flat_count}", f"退出 {k.exit_count}",
    ]
    if k.none_count:
        counts.append(f"未对比 {k.none_count}")
    bits.append(" / ".join(counts))
    return " · ".join(bits)


def display_text(row: Any, key: str) -> str:
    """表格显示：缺失统一 ``—``；持股数千分位；变动带 +/−；比例两位小数。

    多股明细行（``PeriodBoardRow``）：股票代码 / 名称 / 股东名 / 类型 / 行业缺失均 ``—``；
    持股数走 ``fmt_int``、变动走 ``fmt_signed``（正数带 +）、比例走 ``fmt_pct``。
    """
    if isinstance(row, PeriodBoardRow):
        if key == "stock_code":
            return row.stock_code or "—"
        if key == "stock_name":
            return row.stock_name or "—"
        if key == "holder_name":
            return row.holder_name or "—"
        if key == "industry":
            return row.industry or "—"
        if key == "ann_date":
            return row.ann_date or "—"
        if key == "hold_amount":
            return fmt_int(row.hold_amount)
        if key == "hold_change":
            return fmt_signed(row.hold_change)
        if key == "rank":
            return "—" if row.rank is None else str(row.rank)
        # holder_type / hold_ratio / hold_float_ratio 继续走下方通用分支
    if key == "holder_name":
        return row.holder_name or "—"
    if key == "holder_type":
        return row.holder_type or "—"
    if key == "rank":
        return "—" if row.rank is None else str(row.rank)
    if key == "rank_change":
        return getattr(row, "rank_change", "") or "—"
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
    if key == "change_pct":
        return fmt_signed_pct(getattr(row, "change_pct", None))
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

    多股明细行（``PeriodBoardRow``）：``stock_code`` 原样保前导零（不转 int）、
    ``industry`` 写合并串（与屏显同串，缺映射留空）、``ann_date`` 原样、数值列写整数、缺失留空。
    """
    if isinstance(row, PeriodBoardRow):
        if key == "stock_code":
            return str(row.stock_code or "")
        if key == "stock_name":
            return str(row.stock_name or "")
        if key == "industry":
            return str(row.industry or "")
        if key == "ann_date":
            return str(row.ann_date or "")
    if key == "change_pct":
        v = getattr(row, "change_pct", None)
        return "" if v is None else f"{float(v):.2f}"
    if key == "rank_change":
        v = getattr(row, "rank_change", "")
        return "" if v in ("", "—") else str(v)
    val = getattr(row, key, None)
    if key in {"holder_name", "holder_type", "change_state", "note"}:
        return str(val or "")
    if val is None:
        return ""
    if key in {"hold_ratio", "hold_float_ratio"}:
        return f"{float(val):.2f}"
    if key in _NUM_STOCK_KEYS or key in _NUM_HOLDER_KEYS or key in _NUM_MULTI_KEYS:
        return str(int(round(float(val))))
    return str(val)


def foreground(row: Any, key: str) -> QColor | None:
    """三视角的着色（新进/增持红、减持/退出绿、不变灰、未对比浅灰、备注琥珀）。

    多股明细行：``hold_change`` 正红 / 负绿 / 0 与缺失灰；其余列缺失值灰。
    """
    if isinstance(row, PeriodBoardRow):
        if key == "hold_change":
            v = row.hold_change
            if v is None or v == 0:
                return MUTED
            if v > 0:
                return RED
            return GREEN
        if key in {"holder_name", "holder_type", "stock_name", "ann_date", "industry"}:
            if not getattr(row, key, ""):
                return MUTED
        return None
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
        if key == "change_pct":
            if getattr(row, "change_pct", None) is None:
                return MUTED
            state = row.change_state
            if state == STATE_ADD:
                return RED
            if state == STATE_CUT:
                return GREEN
            if state == STATE_FLAT:
                return FLAT
            return MUTED
        if key == "rank_change":
            delta = getattr(row, "rank_delta", None)
            if delta is None:
                state = row.change_state
                if state == STATE_NEW:
                    return RED
                if state == STATE_EXIT:
                    return GREEN
                return MUTED
            if delta > 0:
                return RED
            if delta < 0:
                return GREEN
            return FLAT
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
            if key in _NUM_STOCK_KEYS or key in _NUM_HOLDER_KEYS or key in _NUM_MULTI_KEYS:
                return int(Qt.AlignRight | Qt.AlignVCenter)
            if key in {"change_state", "rank_change"}:
                return int(Qt.AlignCenter)
            if key in {"stock_code", "ann_date"}:
                return int(Qt.AlignCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            return foreground(row, key)
        if role == Qt.ToolTipRole:
            if isinstance(row, PeriodBoardRow):
                return _period_tip(row, key)
            if isinstance(row, StockCompareRow):
                return _stock_tip(row, key)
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


@dataclass(frozen=True)
class MultiCriteria:
    """多股明细筛选（纯内存）：关键词三合一（股东名 / 6 位代码 / 股票名称）+ 类型。"""

    keyword: str = ""
    holder_type: str = ""

    def tokens(self) -> list[str]:
        """关键词拆词：全角 / 半角空白都当分隔符（多词 AND）。"""
        raw = str(self.keyword or "").replace("\u3000", " ").replace("\xa0", " ")
        return raw.split()

    def is_noop(self) -> bool:
        return not (self.tokens() or self.holder_type)

    def match(self, row: PeriodBoardRow) -> bool:
        if self.holder_type and row.holder_type != self.holder_type:
            return False
        tokens = self.tokens()
        if not tokens:
            return True
        hay = "\n".join((
            row.holder_name or "",
            row.stock_name or "",
            row.stock_code or "",
            row.ts_code or "",
        )).lower()
        return all(tok.lower() in hay for tok in tokens)

    def label(self) -> str:
        kw = " ".join(self.tokens())
        if kw and self.holder_type:
            return f"关键词 {kw} · {self.holder_type}"
        if kw:
            return f"关键词 {kw}"
        if self.holder_type:
            return self.holder_type
        return ""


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
    #: 跨页刷新广播（docs/46 C1）：本页拉取 / 回填成功后发自身 op_id
    data_changed = Signal(str)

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
        self._stock_cov: dict[str, PeriodCoverage] = {}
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
        # 多股视角（docs/36 方案 A）：期次池（period_catalog ∪ 本地已有数据期）
        self._multi_periods: list[PeriodCoverage] = []
        self._stock_names_cache: dict[str, str] | None = None
        self._stock_names_map: Any = None   # 名称缓存对应的 SwMap 单例（reload_map() 换快照后重建）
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
            "unit": "位" if self._view == "cross" else ("行" if self._view == "multi" else "名"),
            "snap_at": snap,
            "rows": len(self._rows_all),
            "hits": len(self._rows_filtered),
            "criteria": crit,
        }

    # ---------------- 股票下拉箭头 ----------------
    def eventFilter(self, obj: Any, event: Any) -> bool:
        if obj is getattr(self, "cb_stock", None) and event.type() == QEvent.Resize:
            self._place_stock_arrow()
        return super().eventFilter(obj, event)

    def _place_stock_arrow(self) -> None:
        """把下拉箭头贴到股票选择框右侧（随控件尺寸变化重排）。"""
        arrow = getattr(self, "lb_stock_arrow", None)
        if arrow is None:
            return
        h = self.cb_stock.height()
        if h <= 0:
            h = self.cb_stock.sizeHint().height()
        if h <= 0:
            h = 30
        arrow.resize(18, max(18, h - 2))
        arrow.move(max(1, self.cb_stock.width() - 19), 1)

    # ---------------- 面板 ----------------
    def _build_control_panel(self) -> QWidget:
        box = QFrame()
        box.setObjectName("panel")
        outer = QVBoxLayout(box)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        row1 = QHBoxLayout()
        # 间距 8→6、cb_scope 96→84：给单股常显的【报告期管理】腾位置（9 项不溢出，docs/45 §2.3.1）
        row1.setSpacing(6)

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
                "多股：按期看全市场十大股东明细（行=股票×股东，含代码 / 名称 / 股东信息）\n"
                "按期回填、档期状态管理、可多次刷新（幂等）\n"
                "行业取本地申万映射 · 悬停看完整代码 / 比例 / 公告 / 合并标注",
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

        # 股票（可编辑下拉，仅单股；输入文本即按代码/名称子串过滤候选）
        self.cb_stock = QComboBox()
        self.cb_stock.setEditable(True)
        self.cb_stock.setObjectName("stockPicker")
        self.cb_stock.setFixedWidth(150)
        self.cb_stock.setInsertPolicy(QComboBox.NoInsert)
        self.cb_stock.setToolTip(
            "输入或选择股票：代码（600519）或「代码 名称」均可\n"
            "直接输入代码 / 名称片段（如 600 或 茅台）→ 下拉候选实时过滤，↑↓ 选择回车确认\n"
            "下拉池来自本地申万映射表（沪深，零请求）；回车或选中即切换"
        )
        # 与普通输入框拉开视觉差异：淡蓝底 + 常亮边框 + 右侧箭头区（下拉池显而易见）
        self.cb_stock.setStyleSheet(
            "QComboBox { border: 1px solid #a8c7fa; background: #f8fbff; padding: 1px 3px; }"
            "QComboBox:hover { border-color: #1a73e8; background: #ffffff; }"
            "QComboBox:focus { border-color: #1a73e8; background: #ffffff; }"
            "QComboBox::drop-down { border: none; width: 20px; }"
        )
        self.cb_stock.lineEdit().setPlaceholderText("代码 / 名称 · 可筛选")
        self.cb_stock.lineEdit().setTextMargins(0, 0, 16, 0)
        comp = self.cb_stock.completer()
        if comp is not None:
            comp.setCompletionMode(QCompleter.PopupCompletion)
            comp.setFilterMode(Qt.MatchContains)
            comp.setCaseSensitivity(Qt.CaseInsensitive)
            comp.setMaxVisibleItems(12)
        self.cb_stock.currentIndexChanged.connect(lambda _i: self._on_stock_changed())
        self.cb_stock.lineEdit().returnPressed.connect(self._on_stock_changed)
        # 原生箭头被全局 QSS 隐藏：用轻量 QLabel 叠加在右侧（鼠标事件穿透给 QComboBox）
        self.lb_stock_arrow = QLabel("▾", self.cb_stock)
        self.lb_stock_arrow.setObjectName("stockPickerArrow")
        self.lb_stock_arrow.setAlignment(Qt.AlignCenter)
        self.lb_stock_arrow.setStyleSheet(
            "color: #1a56b0; font-size: 12px; background: #e8f0fe;"
            " border-left: 1px solid #c6dafc; border-top-right-radius: 4px;"
            " border-bottom-right-radius: 4px;"
        )
        self.lb_stock_arrow.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.lb_stock_arrow.setToolTip("点击展开股票列表（支持输入代码 / 名称片段过滤）")
        self.cb_stock.installEventFilter(self)
        self._place_stock_arrow()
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
        self.cb_cur.setToolTip(
            "报告期（本期）· 选项来自本地已入库榜单；\n"
            "多股池 = 最近 8 个季末 + 本地已有数据期（未回填季末带「（未回填）」标记）"
        )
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
            "查看各报告期覆盖与回填状态、按期回填/刷新（只读写 top10_* 表）\n"
            "三视角都可用：按「报告期 × 口径」操作，不是只针对当前这只股票\n"
            "点击后在新页选中该期次与当前口径"
        )
        self.btn_periods.clicked.connect(self.open_period_dialog)
        row1.addWidget(self.btn_periods)

        # 范围（仅单股）
        self.cb_scope = QComboBox()
        self.cb_scope.addItems(list(STOCK_WINDOW_CHOICES))
        self.cb_scope.setFixedWidth(84)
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
        """多股视角第三栈（docs/36 §5.5）：状态标签 + 关键词（股东/代码/名称三合一）
        + 股东类型 + 重置（单行）。"""
        page = QWidget()
        row = QHBoxLayout(page)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)

        self.lb_state_multi = QLabel("暂无报告期")
        self.lb_state_multi.setObjectName("hint")
        self.lb_state_multi.setStyleSheet(f"color: {MUTED_HEX}; font-weight: 600;")
        self.lb_state_multi.setMinimumWidth(170)
        self.lb_state_multi.setToolTip("档期状态（全市场 / 样本 / 未回填 / 回填中）")
        row.addWidget(self.lb_state_multi)

        self.ed_kw_multi = QLineEdit()
        self.ed_kw_multi.setPlaceholderText("股东 / 代码 / 名称")
        self.ed_kw_multi.setFixedWidth(130)
        self.ed_kw_multi.setToolTip(
            "关键词三合一：股东名称 / 6 位股票代码 / 股票名称，任一子串命中（不区分大小写）\n"
            "空格分隔多个词 = AND（每个词都要命中）"
        )
        self.ed_kw_multi.textChanged.connect(self._apply_filters)
        row.addWidget(self.ed_kw_multi)

        row.addWidget(self._label("股东类型"))
        self.cb_type_multi = QComboBox()
        self.cb_type_multi.addItem("全部", "")
        self.cb_type_multi.setFixedWidth(110)
        self.cb_type_multi.setToolTip("股东类型（从当前多股明细行集现取，不硬编码）")
        self.cb_type_multi.currentIndexChanged.connect(self._apply_filters)
        row.addWidget(self.cb_type_multi)

        row.addStretch(1)
        self.btn_reset_multi = QPushButton("重置")
        self.btn_reset_multi.setFixedWidth(60)
        self.btn_reset_multi.setToolTip("清空关键词 / 股东类型（不动期次与口径）")
        self.btn_reset_multi.clicked.connect(self.reset_filters)
        row.addWidget(self.btn_reset_multi)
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

        # 单股档案条 + KPI 摘要条（仅单股视角可见；跨股 / 多股隐藏）
        self.lb_profile = QLabel("")
        self.lb_profile.setObjectName("hint")
        self.lb_profile.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_profile.setMinimumWidth(1)
        self.lb_profile.setWordWrap(False)
        layout.addWidget(self.lb_profile)
        self.lb_kpi = QLabel("")
        self.lb_kpi.setObjectName("hint")
        self.lb_kpi.setStyleSheet("font-weight: 600;")
        self.lb_kpi.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_kpi.setMinimumWidth(1)
        self.lb_kpi.setWordWrap(False)
        layout.addWidget(self.lb_kpi)

        self.model = Top10Model(STOCK_COLUMNS)
        self.table = self._make_table(self.model)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideRight)
        self.table.setToolTip(
            "单股视角：双击股东行 → 跳到跨股看该股东还持哪些股\n"
            "跨股视角：双击股东行 → 打开该股东的持仓明细\n"
            "多股视角：行 = 股票 × 股东；行业 / 完整代码 / 比例 / 公告 / 合并标注见单元格悬停提示"
        )
        for i, (_key, _label_, width) in enumerate(STOCK_COLUMNS):
            self.table.setColumnWidth(i, width)
        self.table.activated.connect(self._on_table_activated)
        self.table.doubleClicked.connect(self._on_table_double_clicked)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_context_menu)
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
        show_backfill = is_cross or is_multi
        self.btn_view_stock.setChecked(is_stock)
        self.btn_view_cross.setChecked(is_cross)
        self.btn_view_multi.setChecked(is_multi)
        for w in (self.cb_stock, self.cb_scope, self.btn_fetch):
            w.setVisible(is_stock)
        # 对比期只在单股 / 跨股可见（多股是单期明细，无对比期）
        self.cb_prev.setVisible(is_stock or is_cross)
        # 两枚回填按钮只在跨股与多股共享显示（文案与启用见 _sync_backfill_controls）；
        # 【报告期管理】三视角恒显（docs/45 P1-8：按「报告期 × 口径」操作，不限于当前这只股票）
        self.btn_backfill_cur.setVisible(show_backfill)
        self.btn_backfill_prev.setVisible(is_cross and bool(self._prev_end))
        self.btn_periods.setVisible(True)
        self.stack_filters.setCurrentIndex(0 if is_stock else (1 if is_cross else 2))
        # 档案条 / KPI 摘要条只属于单股视角
        self.lb_profile.setVisible(is_stock)
        self.lb_kpi.setVisible(is_stock)
        self._sync_backfill_controls()

    def _running_backfill_end(self) -> str:
        """回填运行中的目标期次（空闲返回空串）。"""
        if self._backfill and self._backfill[0] and self._backfill[2]:
            return str(self._backfill[2])
        return ""

    def _sync_backfill_controls(self) -> None:
        """统一两枚回填按钮 + 【报告期管理】的文案 / 显隐 / 启用（唯一入口）。

        * 运行中：当前那枚变【取消】（请求取消后「取消中…」并禁用），另一枚禁用；
          期次 / 口径 / 视角 / 读取本地 / 报告期管理 / 多股筛选一并禁用（单期互斥、防串状态）。
        * 空闲：本期已全市场 → 【刷新本期】，否则【回填本期】（对比期同理）；
          启用看「跨股或多股 + 有该期 + 非忙碌」。
        * 【报告期管理】三视角恒显（docs/45 P1-8），启用只看「非忙碌」。
        * 空闲分支**不碰** ``cb_cur`` / ``cb_prev`` 的启用（由 combos 同步逻辑管）。
        """
        running = self._backfill is not None
        is_cross = self._view == "cross"
        is_multi = self._view == "multi"
        show_backfill = is_cross or is_multi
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
                # 回填运行中同样禁止改多股筛选（防串状态）
                self.ed_kw_multi, self.cb_type_multi, self.btn_reset_multi,
            ):
                w.setEnabled(False)
            self.btn_backfill_cur.setVisible(show_backfill)
            self.btn_backfill_prev.setVisible(is_cross and bool(self._prev_end))
            self.btn_periods.setVisible(True)
            self._update_multi_state_label()
            return
        cov_cur = self._period_map.get(self._cur_end)
        cur_full = cov_cur is not None and cov_cur.is_full_market(self._universe)
        cov_prev = self._period_map.get(self._prev_end)
        prev_full = cov_prev is not None and cov_prev.is_full_market(self._universe)
        self.btn_backfill_cur.setText("刷新本期" if cur_full else "回填本期")
        self.btn_backfill_prev.setText("刷新对比期" if prev_full else "回填对比期")
        self.btn_backfill_cur.setVisible(show_backfill)
        self.btn_backfill_prev.setVisible(is_cross and bool(self._prev_end))
        self.btn_periods.setVisible(True)
        self.btn_backfill_cur.setEnabled(show_backfill and bool(self._cur_end) and not busy)
        self.btn_backfill_prev.setEnabled(is_cross and bool(self._prev_end) and not busy)
        self.btn_periods.setEnabled(not busy)
        if not busy:
            for w in (
                self.btn_view_stock, self.btn_view_cross, self.btn_view_multi,
                self.cb_dataset, self.btn_read,
                self.ed_kw_multi, self.cb_type_multi, self.btn_reset_multi,
            ):
                w.setEnabled(True)
        self._update_multi_state_label()

    def _apply_view_columns(self) -> None:
        """切视角的唯一列/排序入口：列定义、排序下拉、列宽、排序状态一起换。"""
        if self._view == "stock":
            cols = STOCK_COLUMNS
            sort_attr: dict[str, str] = SORT_ATTR_STOCK
            default = "cur_amount"
            unit = "名"
            col_tips: dict[str, str] = STOCK_COLUMN_TIPS
            default_desc = True
        elif self._view == "cross":
            cols = HOLDER_COLUMNS
            sort_attr = SORT_ATTR_HOLDER
            default = "total_amount"
            unit = "位"
            col_tips = {}
            default_desc = True
        else:
            cols = MULTI_COLUMNS
            sort_attr = SORT_ATTR_MULTI
            default = "stock_code"
            unit = "行"
            col_tips = MULTI_COLUMN_TIPS
            default_desc = False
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
        self.cb_order.setCurrentIndex(0 if default_desc else 1)   # 0=降序 / 1=升序
        self.cb_order.blockSignals(False)
        # 每页条数：多股不含「全部」（50–1000），其它视角照旧；切视角设回 100
        sizes = MULTI_PAGE_SIZES if self._view == "multi" else PAGE_SIZES
        self.cb_page.blockSignals(True)
        self.cb_page.clear()
        self.cb_page.addItems(list(sizes))
        self.cb_page.setCurrentText("100")
        self.cb_page.blockSignals(False)
        self._sort_key = default
        self._sort_desc = default_desc

    # ---------------- 股票下拉 ----------------
    def _load_stock_options(self) -> None:
        self.cb_stock.blockSignals(True)
        try:
            self.cb_stock.clear()
            for code, name in get_map().stock_options():
                self.cb_stock.addItem(f"{code} {name}".strip(), code)
        except Exception as exc:  # noqa: BLE001 —— 映射表缺失不阻断页面
            log.warning("股票下拉加载失败：%s", exc)
        self.cb_stock.setCurrentIndex(-1)
        self.cb_stock.setEditText("")
        self.cb_stock.blockSignals(False)

    def _stock_names(self) -> dict[str, str]:
        """6 位码 → 名称（本地申万映射表，零请求；拿不到返回空 dict）。

        缓存与 ``get_map()`` 当前快照绑定：运行中刷新申万数据（``reload_map()`` 换单例）后
        再次调用自动重建，避免页面名称停在旧快照、行业却是新快照（两源不一致）。
        """
        try:
            mp = get_map()
        except Exception as exc:  # noqa: BLE001 —— 映射表缺失不阻断页面
            log.warning("股票名称缓存失败：%s", exc)
            # 瞬时失败保留已有缓存（不要把名称清空）；下次成功时再按快照判断是否重建
            return self._stock_names_cache or {}
        if self._stock_names_cache is None or self._stock_names_map is not mp:
            try:
                self._stock_names_cache = (
                    {c: n for c, n in mp.stock_options()} if mp is not None else {}
                )
            except Exception as exc:  # noqa: BLE001 —— 映射表缺失不阻断页面
                log.warning("股票名称缓存失败：%s", exc)
                self._stock_names_cache = {}
            self._stock_names_map = mp
        return self._stock_names_cache

    def _stock_identity(self, code: str) -> tuple[str, str]:
        """6 位码 → (股票名称, 申万一级 / 二级行业)；本地 SwMap 映射，零请求；缺失返回空串。"""
        try:
            mp = get_map()
        except Exception as exc:  # noqa: BLE001 —— 映射表缺失不阻断页面
            log.warning("股票档案读取失败：%s", exc)
            return "", ""
        if mp is None:
            return "", ""
        entry = None
        try:
            entry = mp.get(code)
        except Exception:  # noqa: BLE001
            entry = None
        name = (getattr(entry, "name", "") or "") if entry is not None else ""
        industry = " / ".join(
            x for x in (
                (getattr(entry, "l1_name", "") or "") if entry is not None else "",
                (getattr(entry, "l2_name", "") or "") if entry is not None else "",
            ) if x
        )
        if not name:
            try:
                name = self._stock_names().get(code, "")
            except Exception:  # noqa: BLE001
                name = ""
        return name, industry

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

    def _match_stock_text(self, text: str) -> tuple[str, int]:
        """输入不是代码时按「代码 名称」子串匹配下拉项；唯一命中返回 (6位码, 1)。

        返回 ``("", 命中数)`` 表示未唯一命中（0 不匹配 / >1 多只候选，提示从下拉选）。
        """
        q = (text or "").strip().lower()
        if not q:
            return "", 0
        hits: list[int] = [
            i for i in range(self.cb_stock.count())
            if q in self.cb_stock.itemText(i).lower()
        ]
        if len(hits) == 1:
            data = self.cb_stock.itemData(hits[0])
            if data:
                return str(data), 1
        return "", len(hits)

    def _on_stock_changed(self) -> None:
        if self._suspend or self._view != "stock":
            return
        code = self._current_stock_code()
        self._jump_note = ""
        if not code:
            # 输入名称片段（如「茅台」）且只命中一只 → 直接选中；多只则提示从下拉选
            code, matched = self._match_stock_text(self.cb_stock.currentText())
            if not code:
                if matched > 1:
                    self._hint(f"匹配到 {matched} 只 · 请从下拉候选里选择一只（↑↓ 回车）")
                else:
                    self._hint("请输入正确代码或名称（如 600519 / 茅台）· 或从下拉选择")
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
        """多股视角期次下拉：池 = ``period_catalog``（最近 8 个季末）+ 本地已有数据期；
        未回填季末带「（未回填）」标记（选中后空态提示点【回填本期】）。"""
        from ui.top10_period_dialog import period_tooltip

        pool = self._multi_periods
        universe = self._universe
        running_end = self._running_backfill_end()
        self.cb_cur.blockSignals(True)
        self.cb_cur.clear()
        if not pool:
            self.cb_cur.addItem("暂无报告期", "")
            self.cb_cur.setCurrentIndex(0)
            self.cb_cur.setEnabled(False)
        else:
            for p in pool:
                text = p.end_date if p.boards > 0 else f"{p.end_date}（未回填）"
                self.cb_cur.addItem(text, p.end_date)
                self.cb_cur.setItemData(
                    self.cb_cur.count() - 1,
                    period_tooltip(p, universe, running_end),
                    Qt.ToolTipRole,
                )
            idx = self.cb_cur.findData(self._cur_end)
            self.cb_cur.setCurrentIndex(idx if idx >= 0 else 0)
            self.cb_cur.setEnabled(True)
        self.cb_cur.blockSignals(False)

    def _update_multi_state_label(self) -> None:
        """多股档期状态标签（四态色复用 ``top10_period_dialog`` 纯函数 / 常量）。"""
        if self._view != "multi":
            return
        from ui.top10_period_dialog import (
            STATE_FULL,
            STATE_NONE,
            STATE_RUNNING,
            STATE_SAMPLE,
            STATE_COLORS,
            period_state,
            period_tooltip,
        )

        cov = self._period_map.get(self._cur_end) if self._cur_end else None
        if cov is None:
            self.lb_state_multi.setText("暂无报告期")
            self.lb_state_multi.setStyleSheet(f"color: {MUTED_HEX}; font-weight: 600;")
            self.lb_state_multi.setToolTip("点【报告期管理】选择并回填")
            return
        running_end = self._running_backfill_end()
        st = period_state(cov, self._universe, running_end)
        color = STATE_COLORS.get(st, MUTED)
        if st == STATE_FULL:
            text = f"{st} · {cov.end_date} · {cov.shsz_stocks} 只"
        elif st == STATE_SAMPLE:
            text = f"{st} · {cov.end_date} · 仅 {cov.shsz_stocks} 只"
        else:
            text = f"{st} · {cov.end_date}"
        self.lb_state_multi.setText(text)
        self.lb_state_multi.setStyleSheet(f"color: {color.name()}; font-weight: 600;")
        tip = period_tooltip(cov, self._universe, running_end)
        if st == STATE_SAMPLE:
            univ = self._universe
            tip += (
                f"\n全市场基准 {univ} 只（阈值 80% = {int(univ * 0.8)} 只）"
                " · 点【回填本期】补齐"
            )
        elif st == STATE_NONE:
            tip += "\n点【回填本期】获取全市场（约 9–10 页 / 45–50 秒）"
        elif st == STATE_RUNNING:
            tip += "\n正在回填 · 可点【取消】（当前页返回后停止，本期不写入）"
        self.lb_state_multi.setToolTip(tip)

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
            pool = [p.end_date for p in self._multi_periods]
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
        # 档案条里的「本期覆盖（全市场 / 样本 N 只）」：全口径期次覆盖统计（零请求）
        if ts:
            try:
                self._stock_cov = {p.end_date: p for p in self._store.list_periods(ds)}
            except Exception as exc:  # noqa: BLE001 —— 覆盖统计失败不阻断单股读取
                log.warning("单股期次覆盖读取失败：%s", exc)
                self._stock_cov = {}
        else:
            self._stock_cov = {}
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

    def _multi_period_pool(self, ds: str) -> list[PeriodCoverage]:
        """多股期次池 = ``period_catalog``（最近 8 个已完成季末 + 覆盖）∪ 本地已有数据期。

        未回填季末以 ``boards=0`` 占位保留（选择后空态提示点【回填本期】）；
        早于最近 8 个季末但本地已有数据的期次也并入。按 ``end_date`` 降序。
        """
        merged: dict[str, PeriodCoverage] = {}
        for p in self._store.period_catalog(ds, limit=8):
            merged[p.end_date] = p
        for p in self._store.list_periods(ds):
            if p.end_date not in merged:
                merged[p.end_date] = p
        return sorted(merged.values(), key=lambda p: p.end_date, reverse=True)

    def _reload_multi(self, cur: str | None, prev: str | None) -> None:
        """多股视角读本地（docs/36 方案 A）：按期全市场十大股东明细（行 = 股票 × 股东）。

        * 期次池 = ``period_catalog``（最近 8 个季末）+ 本地已有数据期（降序）；
        * 当前期无数据（未回填）→ ``_rows_all = []``，状态标签「未回填」+ 提示点【回填本期】；
        * 行 = ``Top10Store.period_holders``（已套手工合并口径、按代码+名次升序）；
          股票名称由页面用本地 SwMap 映射（缺名空串 → 显示 —）；申万一级 / 二级行业
          同取该映射（``SwMap.get(6 位码)``，零请求；缺映射空串 → 显示 —，导出留空）；
        * 单期明细，无对比期（``_prev_end`` 恒为空）。
        """
        ds = self._dataset
        if self._universe <= 0:
            self._universe = self._store.universe_shsz()
        pool = self._multi_period_pool(ds)
        self._multi_periods = pool
        self._period_map = {p.end_date: p for p in pool}
        self._periods = [p for p in pool if p.boards > 0]
        want = self._cur_end if cur is None else cur
        if not want or want not in self._period_map:
            # 不在池内 → 最新有数据期；若该口径完全无数据 → 池首（未回填占位）
            want = self._periods[0].end_date if self._periods else (pool[0].end_date if pool else "")
        self._cur_end = want
        self._prev_end = ""
        self._sync_multi_period_combos()
        cov = self._period_map.get(want) if want else None
        if want and cov is not None and cov.boards > 0:
            mp = None
            try:
                mp = get_map()
            except Exception as exc:  # noqa: BLE001 —— 映射表缺失不阻断页面（名称/行业留空）
                log.warning("多股映射加载失败：%s", exc)
            # 名称与行业统一取自同一次 get_map() 快照（docs/37 §8.4 P2-3）：避免刷新申万数据后
            # 名称是旧快照、行业是新快照；mp 缺失时才退回名称缓存（行业留空）。
            names = self._stock_names() if mp is None else {}
            meta_cache: dict[str, tuple[str, str, str]] = {}
            app = QApplication.instance()
            if app is not None:
                QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                raw_rows = self._store.period_holders(ds, want)
                rows: list[PeriodBoardRow] = []
                for r in raw_rows:
                    c6 = r.ts_code.split(".")[0]
                    if mp is not None:
                        meta = meta_cache.get(c6)
                        if meta is None:
                            entry = mp.get(c6)
                            meta = (
                                (entry.name or "", entry.l1_name or "", entry.l2_name or "")
                                if entry is not None else ("", "", "")
                            )
                            meta_cache[c6] = meta
                        sname, l1, l2 = meta
                    else:
                        sname, l1, l2 = names.get(c6, ""), "", ""
                    rows.append(
                        PeriodBoardRow(
                            ts_code=r.ts_code,
                            stock_code=c6,
                            stock_name=sname,
                            end_date=r.end_date,
                            ann_date=r.ann_date,
                            rank=r.rank_no,
                            holder_name=r.holder_name,
                            holder_type=r.holder_type,
                            hold_amount=r.hold_amount,
                            hold_ratio=r.hold_ratio,
                            hold_float_ratio=r.hold_float_ratio,
                            hold_change=r.hold_change,
                            dup_name=r.dup_name,
                            tie=r.tie,
                            merged_rows=r.merged_rows,
                            versions=r.versions,
                            l1_name=l1,
                            l2_name=l2,
                        )
                    )
            finally:
                if app is not None:
                    QApplication.restoreOverrideCursor()
            self._rows_all = rows
        else:
            self._rows_all = []
        self._sync_backfill_controls()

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
                self._reload_from_local(cur=self._cur_end, prev="")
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
            self._hint(
                f"已读取本地 · {self._cur_end or '无数据'} · {len(self._rows_all)} 行"
            )
            self._say(f"已读取本地多股明细 · {self._cur_end or '无数据'}")

    # ---------------- 拉取数据 ----------------
    def _set_fetch_enabled(self, enabled: bool) -> None:
        for w in (
            self.btn_fetch, self.btn_read, self.btn_view_stock, self.btn_view_cross,
            self.btn_view_multi,
            self.cb_dataset, self.cb_stock, self.cb_scope,
            # 多股筛选控件（拉取运行中一并禁用，防串状态）
            self.ed_kw_multi, self.cb_type_multi, self.btn_reset_multi,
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
        self.data_changed.emit("top10")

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
        """开跑一期回填（自检可传 fake poster；跨股/多股视角 + 有该期 + 非忙碌才放行）。

        多股是单期明细：只允许 ``which == "cur"``。
        """
        if self._busy or self._view not in ("cross", "multi"):
            return
        if self._view == "multi" and which != "cur":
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
        self.data_changed.emit("top10")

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

    def refresh_from_peer(self, source: str) -> None:
        """跨页刷新广播的接收端（docs/46 C1）：只读重读本地，绝不反发 data_changed。"""
        if self._busy:
            return
        self._store.invalidate()
        if self._view in {"cross", "multi"}:
            if self._cur_end:
                self._reload_from_local(cur=self._cur_end, prev=self._prev_end)
            else:
                self._reload_from_local()
            self._sync_backfill_controls()

    def open_period_dialog(self) -> None:
        """【报告期管理】：切到【报告期管理】页并预选当前期次 + 当前口径（docs/46 C2/C3）。

        旧对话框类 ``Top10PeriodDialog`` 已在 C3 退场（``ui/top10_period_dialog.py`` 只留
        period_state / period_tooltip / PERIOD_COLUMNS 等纯函数与常量）；
        宿主（MainWindow）没有 `goto_operation` 时（单页离线构造）本按钮不做事。
        """
        if self._busy:
            return
        win = self.window()
        goto = getattr(win, "goto_operation", None)
        if callable(goto):
            goto("periods", end_date=self._cur_end or "", dataset=self._dataset)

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
        """清关键词 / 股东类型（**不动期次与口径**）。"""
        self._suspend = True
        try:
            self.ed_kw_multi.blockSignals(True)
            self.ed_kw_multi.clear()
            self.ed_kw_multi.blockSignals(False)
            self.cb_type_multi.blockSignals(True)
            self.cb_type_multi.setCurrentIndex(0)
            self.cb_type_multi.blockSignals(False)
        finally:
            self._suspend = False
        self._jump_note = ""
        self._criteria = self._multi_inputs()
        self._recompute()
        if self._rows_all:
            self._hint(f"条件已重置 · 共 {len(self._rows_all)} 行")
        self._say("多股明细条件已重置")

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
        # 所选类型在新行集里已不存在 → 下拉已归「全部」，同步把失效类型从 _criteria 里丢掉
        # （由 _recompute 先调用本方法、再按 _criteria 过滤，避免「下拉显示全部但表里 0 行」）
        if want and want not in types:
            if combo is self.cb_type_stock:
                self._criteria = self._stock_inputs()
            elif combo is self.cb_type_agg:
                self._criteria = self._agg_inputs()
            else:
                self._criteria = self._multi_inputs()

    def _recompute(self) -> None:
        # 先同步类型下拉：所选类型不在新行集 → 下拉归「全部」且 _criteria 同步丢类型，
        # 随后再按（已修正的）criteria 过滤 / 刷新，保证下拉、条件、表格三者一致。
        self._sync_type_options()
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

    def _update_stock_profile(self) -> None:
        """单股档案条 + KPI 摘要条（只读当前已加载数据，零请求）。"""
        if not self._ts_code:
            self.lb_profile.setText(NO_STOCK_TEXT)
            self.lb_profile.setToolTip(NO_STOCK_TEXT)
            self.lb_kpi.setText("")
            self.lb_kpi.setToolTip("")
            return
        code = self._ts_code.split(".")[0]
        name, industry = self._stock_identity(code)
        ds_label = DATASET_LABELS.get(self._dataset, self._dataset)
        cur_b, prev_b = self._cur_board, self._prev_board

        def _board_txt(b: StockBoard | None, end: str) -> str:
            if b is None:
                return f"{end}（无数据）"
            ann = b.ann_date or "—"
            extra = f" · {b.versions} 份公告" if b.versions > 1 else ""
            return f"{end}（公告 {ann}{extra}）"

        if not self._cur_end:
            period_txt = "本地暂无数据"
        elif self._prev_end:
            period_txt = (
                f"本期 {_board_txt(cur_b, self._cur_end)} vs "
                f"对比期 {_board_txt(prev_b, self._prev_end)}"
            )
        else:
            period_txt = f"本期 {_board_txt(cur_b, self._cur_end)} · 不对比"
        cov = self._stock_cov.get(self._cur_end) if self._cur_end else None
        cov_txt = ""
        if cov is not None:
            cov_txt = (
                "本期覆盖 全市场" if cov.is_full_market(self._universe)
                else f"本期覆盖 样本 {cov.shsz_stocks} 只"
            )
        bits = [f"{code} {name or '（本地映射表无名称）'}"]
        if industry:
            bits.append(f"行业 {industry}")
        bits += [ds_label, period_txt, f"本地 {len(self._stock_periods)} 期"]
        if cov_txt:
            bits.append(cov_txt)
        text = " · ".join(bits)
        self.lb_profile.setText(text)
        self.lb_profile.setToolTip(text)
        k = stock_kpi(self._rows_all)
        ktxt = stock_kpi_text(k) if self._rows_all else ""
        ctx = self._store.stock_context(self._ts_code, self._cur_end) if self._cur_end else {}
        ph = per_holder_shares(ctx.get("total_mv"), ctx.get("close"), ctx.get("holder_num"))
        ctx_tip = ""
        if ph is not None:
            if ktxt:
                ktxt = f"{ktxt} · 户均持股 {fmt_int(ph)} 股/户"
            ctx_tip = (
                f"\n户均持股 = 期末总市值 ÷ 期末收盘价 ÷ 期末股东户数"
                f"（{self._cur_end}：总市值 {fmt_int(ctx.get('total_mv'))} 万元"
                f" ÷ 收盘 {ctx.get('close'):g} 元 ÷ 股东户数 {fmt_int(ctx.get('holder_num'))} 户）"
            )
        elif ktxt:
            why = []
            if not ctx.get("holder_num"):
                why.append("本地缺该期股东户数")
            if ctx.get("total_mv") is None or ctx.get("close") is None:
                why.append("本地缺该日总市值 / 收盘价")
            if why:
                ctx_tip = "\n户均持股：—（" + "、".join(why) + "）"
        self.lb_kpi.setText(ktxt)
        self.lb_kpi.setToolTip(
            (ktxt + "\n（按当前股票当前期全榜计算，不受关键词 / 类型 / 状态筛选影响）"
             + "\n前十机构占比口径：前十名中剔除自然人 / 一般企业 / 国资局 / 院校 / 职工工会 后"
             + "的持股比例合计（占总股本，按股东名去重，退出行不计）" + ctx_tip)
            if ktxt else "本期榜单为空 · 无 KPI"
        )

    def _update_stock_hint(self) -> None:
        self._update_stock_profile()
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
        if not self._cur_end:
            self._hint("暂无报告期 · 请到【报告期管理】选择并回填")
            return
        cov = self._period_map.get(self._cur_end)
        if cov is None or cov.boards <= 0:
            self._hint(
                f"{self._cur_end} 尚未回填 · 点【回填本期】获取全市场十大股东"
                "（约 9–10 页 / 45–50 秒）"
            )
            return
        if not rows_all:
            self._hint(f"{self._cur_end} 本地无十大股东明细")
            return
        if not rows:
            self._hint(f"无匹配 · {len(rows_all)} 行中命中 0 · 放宽条件或点【重置】")
            return
        crit = self._criteria if isinstance(self._criteria, MultiCriteria) else self._multi_inputs()
        cond = f"（{crit.label()}）" if not crit.is_noop() else ""
        head = (
            f"共 {len(rows_all)} 行" if len(rows) == len(rows_all)
            else f"命中 {len(rows)} / {len(rows_all)} 行"
        )
        scope = "全市场" if cov.is_full_market(self._universe) else "样本"
        ds_label = DATASET_LABELS.get(self._dataset, self._dataset)
        self._hint(
            f"{head}{cond} · {ds_label} · {self._cur_end} · {scope} {cov.shsz_stocks} 只"
        )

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
        """多股警示：样本视图 + 多公告 / 同名重复（未回填走 hint，这里返回空）。"""
        if self._view != "multi" or not self._cur_end:
            return "", ""
        cov = self._period_map.get(self._cur_end)
        if cov is None or cov.boards <= 0:
            return "", ""
        from ui.top10_period_dialog import period_tooltip

        bits: list[str] = []
        tips: list[str] = []
        if not cov.is_full_market(self._universe):
            univ = self._universe
            bits.append(
                f"样本视图 · 基于本地 {cov.shsz_stocks} 只（沪深全市场 {univ} 只，未回填）"
            )
            if univ:
                tips.append(
                    f"全市场基准 {univ} 只（阈值 80% = {int(univ * 0.8)} 只）"
                    " · 点【回填本期】或去【报告期管理】补齐"
                )
        if cov.multi_ann_codes > 0:
            bits.append(f"{cov.multi_ann_codes} 只票多公告 · 取最新")
            tips.append("多公告的票已按最新公告整榜展示（旧公告留在 raw 不参与当前口径）")
        if cov.dup_name_codes > 0:
            bits.append(f"{cov.dup_name_codes} 只票同名重复 · 原样保留（可到单股手工合并）")
            tips.append("同名重复未静默合并；需要合并请到【单股】选中该行点【合并同名】")
        tips.insert(0, period_tooltip(cov, self._universe, self._running_backfill_end()))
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
                "change_amount", "change_pct", "rank_change", "rank",
            }
        if self._view == "cross":
            return key in {
                "stock_count", "total_amount", "total_change",
                "new_count", "add_count", "cut_count", "exit_count",
            }
        # 多股：数值列默认降序，文本列默认升序
        return key in {"hold_amount", "hold_ratio", "hold_float_ratio", "hold_change", "rank"}

    def _active_columns(self) -> tuple[tuple[str, str, int], ...]:
        if self._view == "stock":
            return STOCK_COLUMNS
        if self._view == "cross":
            return HOLDER_COLUMNS
        return MULTI_COLUMNS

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
            label = DATASET_LABELS.get(self._dataset, self._dataset)
            default = f"十大股东全市场_{label}_{self._cur_end}_{today}.csv"
        if not path:
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出十大股东", default, "CSV 文件 (*.csv)"
            )
            if not path:
                return ""
        if self._view == "stock":
            code6 = self._ts_code.split(".")[0] if self._ts_code else ""
            s_name, s_ind = self._stock_identity(code6) if code6 else ("", "")
            ds_label = DATASET_LABELS.get(self._dataset, self._dataset)
            cur_ann = self._cur_board.ann_date if self._cur_board is not None else ""
            prev_ann = self._prev_board.ann_date if self._prev_board is not None else ""
            meta_headers = [
                "ts_code", "stock_name", "industry", "dataset",
                "cur_end", "prev_end", "cur_ann_date", "prev_ann_date",
            ]
            meta_vals = [
                self._ts_code, s_name, s_ind, ds_label,
                self._cur_end, self._prev_end, cur_ann, prev_ann,
            ]
            headers = meta_headers + [label for _k, label, _w in cols]
            rows = [
                meta_vals + [export_cell(r, k) for k, _l, _w in cols]
                for r in self._rows_view
            ]
        elif self._view == "multi":
            headers = ["ts_code"] + [label for _k, label, _w in cols]
            rows = [
                [r.ts_code] + [export_cell(r, k) for k, _l, _w in cols]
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

    # ---------------- 右键行情 ----------------
    def _quote_target(self, index: QModelIndex) -> tuple[str, str]:
        """右键行 → (6 位代码, 名称)；取不到（跨股视角 / 非法行 / 空行）返回 ("", "")。

        单股视角整个表都是当前这只票：取 ``self._ts_code`` 规范成 6 位码，
        名称用本地映射 ``_stock_identity(code6)[0]``（缺失为空串）；
        多股视角一行 = 股票 × 股东，取 ``PeriodBoardRow.stock_code / stock_name``；
        跨股视角一行是股东（无股票代码）→ 不弹行情菜单。
        """
        if self._view == "cross":
            return "", ""
        if index is None or not index.isValid():
            return "", ""
        if self._view == "stock":
            code = normalize_stock_code(self._ts_code)
            if not code:
                return "", ""
            return code, self._stock_identity(code)[0]
        if self._view == "multi":
            row = self.model.row_at(index.row())
            if not isinstance(row, PeriodBoardRow):
                return "", ""
            return normalize_stock_code(row.stock_code), row.stock_name
        return "", ""

    def _on_context_menu(self, pos) -> None:
        """右键行 →「查看行情（百度股市通）」。

        只挂 customContextMenuRequested，不动 activated / doubleClicked /
        _activate_row 链路（双击切换 / 明细弹窗照旧）。
        """
        index = self.table.indexAt(pos)
        code, name = self._quote_target(index)
        if not code:
            return
        menu = QMenu(self.table)
        act_quote = add_quote_action(menu, code, name)
        if act_quote is None:
            return
        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen is not act_quote:
            return
        ok, msg = open_stock_quote(code, name)
        if ok:
            self._say(msg)
        else:
            self._hint(msg)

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
                # 延迟到事件循环下一拍再开窗：同一次双击里 Qt 先发 doubleClicked、槽返回后
                # 同步再发 activated；若在槽内模态 exec() 阻塞，activated 会被推迟到关窗后
                # （超过去抖窗口）→ 弹两次。singleShot 在槽返回后只触发一次，第二个信号
                # 仍落在 0.25s 去抖窗口内被挡住。
                QTimer.singleShot(0, lambda r=row: self._open_detail(r))
        elif self._view == "multi":
            # 多股视角：双击无动作（行业 / 比例 / 公告 / 合并标注已在列表列 + 单元格悬停提示里）
            return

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
        # 冷缓存同步重载 > 0.25s 时，Qt 在本槽返回后补发的 activated 会穿过去抖，按跨股同序号行
        # 误开明细（docs/37 §8.4 P2-1）。跳转结束时刷新去抖时间戳，把补发的信号挡在窗口内。
        self._last_activate = time.monotonic()

    def build_detail_dialog(self, holder_name: str, ts_code: str | None = None) -> Any:
        """构造明细弹窗（不 exec；自检直接调用它检查内容）。

        ``ts_code`` 非空时在**页面层**按票过滤（``holder_detail`` 返回该股东两期在榜的
        全部股票，不按票筛选）：跨股 / 按票明细复用保留该能力，0 数据层改动。
        （多股视角双击已取消弹窗，行业等信息见列表「行业」列与单元格悬停提示。）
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

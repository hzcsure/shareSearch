# -*- coding: utf-8 -*-
"""市场阶段页的纯计算层：日级市场特征、量级分档、阶段判定、统计与扫描基线。

口径与 ``流动市值与股价新低扫描命中关系/脚本/run_market_stage_features.py``
完全一致（该脚本与 05 产物是验收基准，但本模块**不读实验目录**，运行时只用
只读连接 ``data/rating.db`` 现算）：

* 日级特征：对股票池（``base.codes - base.delisted``，5,584 只）逐日取
  ``fact_daily`` 的 ``pct_chg``（为空用 ``(close/pre_close-1)*100`` 补）；
  ``R_t`` = 中位涨跌幅、``B_down`` = 下跌占比、``B_crash5`` = ≤−5% 占比、
  ``B_limit`` = ≤−9.5% 占比、``DISP`` = 总体标准差；等权中位指数 ``I_t``
  自 ``BASE_DATE=2026-08-03`` 收 100 起按 ``× (1 + R_t/100)`` 链接，
  ``R5/DD20/REB20/VOL20`` 均按 20 日窗口滚动。
* 量级分档：沿用 ``core.tsdaily.SIZE_BUCKETS``（左闭右开，单位亿元），
  静态取 ``fact_ts_daily.circ_mv``（万元 ÷ 10000）的基准日快照；
  缺市值（6 只）保留事件数，但不进入五档事件率、比值与秩相关。
* 事件：``run_screen`` 的 ``day_hit_set``（股票×判定日）；扫描级命中率用
  ``ScreenResult.hits`` 每只票一行的档内只数 / ``tier_n`` × 100。
* 分档统计：日级 6 特征（R_t/B_down/B_crash5/DISP/DD20/REB20）与扫描期
  5 特征（REB_start/MDD/MIN_R/CUM/AVG_DOWN）；阈值参数只替换 REB 类第一边界，
  默认 3.0 时与 05 脚本逐格一致。

本模块**不 import Qt、不写库**；所有函数都是纯计算（只读传入的连接）。
"""
from __future__ import annotations

import math
import sqlite3
import statistics
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Iterable, Sequence

from core.applog import get_logger
from core.screen_engine import ScreenHit, run_screen
from core.screen_query import (
    AGG_RECENT,
    DIR_LOW,
    MetaBase,
    ScreenCondition,
    ScreenError,
    build_meta,
)
from core.tsdaily import SIZE_BUCKETS

log = get_logger("stage")

# ---- 常量（口径固定；与 05 脚本一致） --------------------------------------
TIERS: list[str] = ["微盘", "小盘", "中盘", "大盘", "超大盘"]
MISSING = "缺市值"
TRAIL_WIN = 20
#: 等权中位指数基期（该日收盘 = 100）
BASE_DATE = "2026-08-03"
#: 20 次扫描序列：第 k 次 (M, N) = (k+2, 4k+3)，k=1..20
SCANS: tuple[tuple[int, int], ...] = tuple((k + 2, 4 * k + 3) for k in range(1, 21))
#: 主特征阈值敏感性四值（06）
THRESHOLDS: tuple[float, ...] = (2.5, 3.0, 3.5, 4.0)
DEFAULT_THRESHOLD = 3.0
#: 默认观察日 / 参照日（= 第 20 次扫描）
DEFAULT_M = 22
DEFAULT_N = 83
#: N 敏感性（P1-a，05）：固定观察日 M=22，参照日 N 四值
NS_SENS_M: int = 22
NS_SENS_NS: tuple[int, ...] = (22, 41, 59, 83)
#: 05 脚本同义别名
NS_FOR_SENS: tuple[int, ...] = NS_SENS_NS
FIXED_M_FOR_NS: int = NS_SENS_M
#: N 敏感性复用的阶段结果参照日（= 默认 N）
NS_REUSE_N: int = 83
#: 五档的桶序号（tier_of 找不到 → 5 = 缺市值）
_TIER_INDEX: dict[str, int] = {t: i for i, t in enumerate(TIERS)}
_ZERO6: tuple[int, int, int, int, int, int] = (0, 0, 0, 0, 0, 0)

DAILY_FEATURES: tuple[str, ...] = ("R_t", "B_down", "B_crash5", "DISP", "DD20", "REB20")
SCAN_FEATURES: tuple[str, ...] = ("REB_start", "MDD", "MIN_R", "CUM", "AVG_DOWN")

DAILY_FEATURE_NAMES: dict[str, str] = {
    "R_t": "当日中位涨跌幅R_t(%)",
    "B_down": "下跌广度B_down(%)",
    "B_crash5": "重挫≥5%占比B_crash5(%)",
    "DISP": "横截面离散度DISP(pp)",
    "DD20": "20日高点回撤DD20(%)",
    "REB20": "20日低点反弹REB20(%)",
}
SCAN_FEATURE_NAMES: dict[str, str] = {
    "REB_start": "期初20日低点反弹REB_start(%)",
    "MDD": "期间最大回撤MDD(%)",
    "MIN_R": "最差单日中位涨跌幅MIN_R(%)",
    "CUM": "期间累计收益CUM(%)",
    "AVG_DOWN": "日均下跌广度AVG_DOWN(%)",
}
#: 特征在行对象上的字段名
DAILY_ATTR: dict[str, str] = {
    "R_t": "ret_med", "B_down": "down_share", "B_crash5": "crash5_share",
    "DISP": "disp", "DD20": "dd20", "REB20": "rebound20",
}
SCAN_ATTR: dict[str, str] = {
    "REB_start": "reb_start", "MDD": "mdd", "MIN_R": "min_r",
    "CUM": "cum", "AVG_DOWN": "avg_down",
}
#: 「能否分离反转」（07 §3/§4.3）
DAILY_CAN_SEPARATE: dict[str, str] = {
    "R_t": "不能稳定分离", "B_down": "不能稳定分离",
    "B_crash5": "不能稳定分离", "DISP": "不能稳定分离",
    "DD20": "能（两端）", "REB20": "能（两端）",
}
SCAN_CAN_SEPARATE: dict[str, str] = {
    "REB_start": "能（分段）", "MDD": "不能", "MIN_R": "不能",
    "CUM": "不能", "AVG_DOWN": "不能（非单调/样本少）",
}
#: 页面「特征分档」下方的一句话结论
DAILY_FEATURE_SUMMARY: dict[str, str] = {
    "REB20": "≤阈值（低位）：微盘占优；>8%：超大盘占优；中间档对 N 敏感，不单凭此档下结论",
    "DD20": "≤-15%：微盘占优；(-10%,-5%]：超大盘占优；其余不稳定",
    "R_t": "不能稳定分离反转（仅作描述）",
    "B_down": "不能稳定分离反转（仅作描述）",
    "B_crash5": "不能稳定分离反转（仅作描述）",
    "DISP": "不能稳定分离反转（仅作描述）",
}
SCAN_FEATURE_SUMMARY: dict[str, str] = {
    "REB_start": "≤阈值（低位）：微盘占优、随量级递减；>阈值：超大盘占优；阈值属样本内断点",
    "MDD": "不能分离反转（中档混入扫描 9–18）",
    "MIN_R": "不能分离反转（分档组与 MDD 相同）",
    "CUM": "不能分离反转（各档内均有正负 rho）",
    "AVG_DOWN": "不能分离反转（非单调、最高档仅 2 次）",
}


# ---- 格式化小工具 -----------------------------------------------------------
def _fmt_num(value: float) -> str:
    """阈值显示：3.0 → '3'、3.5 → '3.5'。"""
    return f"{float(value):g}"


def _opt_float(value: object) -> float | None:
    return None if value is None else float(value)


def _check_cancel(should_cancel: Callable[[], bool] | None, where: str) -> None:
    if should_cancel is not None and should_cancel():
        raise ScreenError("E04", f"已取消（{where}）")


def _notify(on_progress: Callable[[object], None] | None, payload: object) -> None:
    if on_progress is not None:
        on_progress(payload)


# ---- 1. 流通市值量级快照 ----------------------------------------------------
def tier_for_mv_yi(circ_mv_yi: float | None) -> str:
    """按 ``SIZE_BUCKETS``（左闭右开，亿元）给单只票打档；None / ≤0 → 缺市值。"""
    if circ_mv_yi is None or circ_mv_yi <= 0:
        return MISSING
    value = float(circ_mv_yi)
    for name, lo, hi in SIZE_BUCKETS:
        if lo <= value < hi:
            return name
    return MISSING


@dataclass
class TierSnapshot:
    """某一基准日的静态流通市值五档快照。"""

    snapshot_date: str = ""
    tier_of: dict[str, str] = field(default_factory=dict)      # code -> 档名 / 缺市值
    tier_n: dict[str, int] = field(default_factory=dict)       # 五档只数（不含缺市值）
    circ_mv_yi: dict[str, float] = field(default_factory=dict)  # code -> 亿元（仅非缺市值）
    missing: int = 0                                           # 缺市值只数

    @property
    def pool_size(self) -> int:
        return len(self.tier_of)


def latest_circ_mv_date(conn: sqlite3.Connection, data_end: str) -> str:
    """库内 ``<= data_end`` 且存在非空 ``circ_mv`` 的最新交易日（刷新市值分档用）。"""
    try:
        row = conn.execute(
            "SELECT trade_date FROM fact_ts_daily "
            "WHERE trade_date <= ? AND circ_mv IS NOT NULL "
            "ORDER BY trade_date DESC LIMIT 1",
            (data_end,),
        ).fetchone()
    except sqlite3.Error as exc:
        raise ScreenError("E05", f"读取流通市值基准日失败：{exc}") from exc
    return row[0] if row else ""


def build_tier_snapshot(
    conn: sqlite3.Connection,
    base: MetaBase,
    snapshot_date: str | None = None,
    *,
    latest: bool = False,
) -> TierSnapshot:
    """读取 ``fact_ts_daily`` 某日 ``circ_mv`` 并给池内每只票打五档。

    Args:
        snapshot_date: 指定基准日；``None`` 时默认用 ``base.data_end``。
        latest: 为 True 且未指定日期时，用 ``<= data_end`` 最新含 ``circ_mv`` 日
            （「刷新市值分档」按钮走这条；无数据则回退 ``base.data_end``）。
    """
    date = snapshot_date
    if not date:
        date = base.data_end
        if latest:
            date = latest_circ_mv_date(conn, base.data_end) or base.data_end
    try:
        rows = conn.execute(
            "SELECT code, circ_mv FROM fact_ts_daily WHERE trade_date = ?", (date,)
        ).fetchall()
    except sqlite3.Error as exc:
        raise ScreenError("E05", f"读取流通市值失败（{date}）：{exc}") from exc
    if not rows:
        raise ScreenError("E05", f"{date} 无流通市值数据（fact_ts_daily）")

    mv = {code: circ for code, circ in rows}
    pool = [c for c in base.codes if c not in base.delisted]
    tier_of: dict[str, str] = {}
    circ_mv_yi: dict[str, float] = {}
    counts: Counter[str] = Counter()
    missing = 0
    for code in pool:
        raw = mv.get(code)
        yi = None if raw is None else float(raw) / 10000.0
        tier = tier_for_mv_yi(yi)
        tier_of[code] = tier
        if tier == MISSING:
            missing += 1
            continue
        circ_mv_yi[code] = float(yi)
        counts[tier] += 1
    tier_n = {t: int(counts.get(t, 0)) for t in TIERS}
    return TierSnapshot(
        snapshot_date=date, tier_of=tier_of, tier_n=tier_n,
        circ_mv_yi=circ_mv_yi, missing=missing,
    )


# ---- 2. 日级市场特征 --------------------------------------------------------
def compute_daily_features(
    conn: sqlite3.Connection,
    pool: Iterable[str],
    dates: Sequence[str],
    *,
    on_progress: Callable[[int, int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, dict]:
    """计算区间内每个交易日的市场特征与滚动 20 日指标（与 05 脚本逐行一致）。

    Returns:
        ``{date: {"n", "ret_med", "ret_mean", "down_share", "crash5_share",
        "limit_share", "disp", "index", "R5", "dd20", "rebound20", "vol20"}}``
        （``dates`` 升序；预热不足 20 日时后四项为 None）。
    """
    pool_set = set(pool)
    date_list = list(dates)
    total = len(date_list)
    raw: dict[str, dict] = {}
    for i, day in enumerate(date_list, start=1):
        if should_cancel is not None and should_cancel():
            raise ScreenError("E04", f"已取消（日级特征第 {i}/{total} 日）")
        pcts: list[float] = []
        try:
            for code, pct, close, pre in conn.execute(
                "SELECT code, pct_chg, close, pre_close FROM fact_daily WHERE trade_date = ?",
                (day,),
            ):
                if code not in pool_set:
                    continue
                if pct is None and close and pre:
                    pct = (close / pre - 1.0) * 100.0
                if pct is not None:
                    pcts.append(float(pct))
        except sqlite3.Error as exc:
            raise ScreenError("E05", f"读取 {day} 日线失败：{exc}") from exc
        if len(pcts) < 1000:
            raise ScreenError("E05", f"{day} 有效涨跌幅样本异常：{len(pcts)}")
        n = len(pcts)
        pcts_sorted = sorted(pcts)
        raw[day] = {
            "n": n,
            "ret_med": float(statistics.median(pcts_sorted)),
            "ret_mean": float(statistics.fmean(pcts_sorted)),
            "down_share": sum(1 for x in pcts_sorted if x < 0) / n * 100.0,
            "crash5_share": sum(1 for x in pcts_sorted if x <= -5.0) / n * 100.0,
            "limit_share": sum(1 for x in pcts_sorted if x <= -9.5) / n * 100.0,
            "disp": float(statistics.pstdev(pcts_sorted)),
        }
        if on_progress is not None:
            on_progress(i, total)

    # 等权中位指数：I_t = I_{t-1} * (1 + R_t/100)，基期（dates[0]）净值 100。
    # 注意脚本对「基期当天」也乘了当日 R_t，这里保持一致。
    level: dict[str, float] = {}
    lv = 100.0
    for day in date_list:
        lv *= 1.0 + raw[day]["ret_med"] / 100.0
        level[day] = lv
        raw[day]["index"] = lv
    for i, day in enumerate(date_list):
        if i >= 5:
            raw[day]["R5"] = (level[day] / level[date_list[i - 5]] - 1.0) * 100.0
        else:
            raw[day]["R5"] = None
        if i >= TRAIL_WIN - 1:
            win = [level[date_list[j]] for j in range(i - TRAIL_WIN + 1, i + 1)]
            lo, hi = min(win), max(win)
            raw[day]["dd20"] = (level[day] / hi - 1.0) * 100.0
            raw[day]["rebound20"] = (level[day] / lo - 1.0) * 100.0
            rets = [
                raw[date_list[j]]["ret_med"]
                for j in range(i - TRAIL_WIN + 1, i + 1)
            ]
            raw[day]["vol20"] = float(statistics.stdev(rets))
        else:
            raw[day]["dd20"] = None
            raw[day]["rebound20"] = None
            raw[day]["vol20"] = None
    return raw


def spearman5(vals: Sequence[float]) -> float:
    """5 个量级（秩 1=微盘 … 5=超大盘）与指标值的 Spearman 秩相关；并列取平均秩。"""
    xs = [1.0, 2.0, 3.0, 4.0, 5.0]
    values = [float(v) for v in vals]
    order = sorted(range(5), key=lambda i: values[i])
    ranks = [0.0] * 5
    i = 0
    while i < 5:
        j = i
        while j + 1 < 5 and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    mx, my = statistics.fmean(xs), statistics.fmean(ranks)
    num = sum((a - mx) * (b - my) for a, b in zip(xs, ranks))
    dx = sum((a - mx) ** 2 for a in xs) ** 0.5
    dy = sum((b - my) ** 2 for b in ranks) ** 0.5
    return num / (dx * dy) if dx and dy else 0.0


# 兼容 05 脚本的命名（部分脚本/对照会叫 spearman_5）
spearman_5 = spearman5


# ---- 3. 分档定义与分档统计 --------------------------------------------------
def _daily_buckets(feature_key: str, threshold: float) -> list[tuple[str, Callable[[float], bool]]]:
    """日级特征分档（阈值只替换 REB20 第一边界）。标签与 05 脚本一致。"""
    thr = float(threshold)
    ts = _fmt_num(thr)
    if feature_key == "R_t":
        return [
            ("≤-3%", lambda x: x <= -3.0),
            ("(-3%,-1%]", lambda x: -3.0 < x <= -1.0),
            ("(-1%,1%]", lambda x: -1.0 < x <= 1.0),
            (">1%", lambda x: x > 1.0),
        ]
    if feature_key == "B_down":
        return [
            ("<50%", lambda x: x < 50.0),
            ("[50%,70%)", lambda x: 50.0 <= x < 70.0),
            ("[70%,85%)", lambda x: 70.0 <= x < 85.0),
            ("≥85%", lambda x: x >= 85.0),
        ]
    if feature_key == "B_crash5":
        return [
            ("<5%", lambda x: x < 5.0),
            ("[5%,30%)", lambda x: 5.0 <= x < 30.0),
            ("≥30%", lambda x: x >= 30.0),
        ]
    if feature_key == "DISP":
        return [
            ("<2.5", lambda x: x < 2.5),
            ("[2.5,3.0)", lambda x: 2.5 <= x < 3.0),
            ("[3.0,4.0)", lambda x: 3.0 <= x < 4.0),
            ("≥4.0", lambda x: x >= 4.0),
        ]
    if feature_key == "DD20":
        return [
            ("≤-15%", lambda x: x <= -15.0),
            ("(-15%,-10%]", lambda x: -15.0 < x <= -10.0),
            ("(-10%,-5%]", lambda x: -10.0 < x <= -5.0),
            (">-5%", lambda x: x > -5.0),
        ]
    if feature_key == "REB20":
        return [
            (f"≤{ts}%", lambda x, t=thr: x <= t),
            (f"({ts}%,6%]", lambda x, t=thr: t < x <= 6.0),
            ("(6%,8%]", lambda x: 6.0 < x <= 8.0),
            (">8%", lambda x: x > 8.0),
        ]
    raise KeyError(feature_key)


def _scan_buckets(feature_key: str, threshold: float) -> list[tuple[str, Callable[[float], bool]]]:
    """扫描期特征分档（阈值只替换 REB_start 第一边界）。"""
    thr = float(threshold)
    ts = _fmt_num(thr)
    if feature_key == "REB_start":
        return [
            (f"≤{ts}%", lambda x, t=thr: x <= t),
            (f"({ts}%,8%]", lambda x, t=thr: t < x <= 8.0),
            (">8%", lambda x: x > 8.0),
        ]
    if feature_key == "MDD":
        return [
            (">-2%", lambda x: x > -2.0),
            ("[-6%,-2%]", lambda x: -6.0 <= x <= -2.0),
            ("<-6%", lambda x: x < -6.0),
        ]
    if feature_key == "MIN_R":
        return [
            (">-2%", lambda x: x > -2.0),
            ("[-5%,-2%]", lambda x: -5.0 <= x <= -2.0),
            ("<-5%", lambda x: x < -5.0),
        ]
    if feature_key == "CUM":
        return [
            ("<-2%", lambda x: x < -2.0),
            ("[-2%,2%]", lambda x: -2.0 <= x <= 2.0),
            (">2%", lambda x: x > 2.0),
        ]
    if feature_key == "AVG_DOWN":
        return [
            ("<50%", lambda x: x < 50.0),
            ("[50%,55%)", lambda x: 50.0 <= x < 55.0),
            ("≥55%", lambda x: x >= 55.0),
        ]
    raise KeyError(feature_key)


def daily_bucket_label(
    feature_key: str, value: float | None, threshold: float = DEFAULT_THRESHOLD
) -> str:
    """给定日级特征值与阈值，返回所在分档标签（预热不足返回空串）。"""
    if value is None:
        return ""
    for label, pred in _daily_buckets(feature_key, threshold):
        if pred(float(value)):
            return label
    return ""


def scan_bucket_label(
    feature_key: str, value: float | None, threshold: float = DEFAULT_THRESHOLD
) -> str:
    if value is None:
        return ""
    for label, pred in _scan_buckets(feature_key, threshold):
        if pred(float(value)):
            return label
    return ""


@dataclass
class DailyRow:
    """判定期内一个交易日的市场特征、事件计数与量级统计。"""

    date: str = ""
    n: int = 0
    ret_med: float = 0.0
    ret_mean: float = 0.0
    down_share: float = 0.0
    crash5_share: float = 0.0
    limit_share: float = 0.0
    disp: float = 0.0
    index: float = 0.0
    r5: float | None = None
    dd20: float | None = None
    rebound20: float | None = None
    vol20: float | None = None
    events: list[int] = field(default_factory=list)       # 五档事件数（TIERS 顺序）
    missing_events: int = 0                               # 缺市值事件数
    total_events: int = 0                                 # 六类合计（含缺市值）
    rates: list[float] = field(default_factory=list)      # 五档事件率 %
    ratio: float | None = None                            # 微盘事件率 / 超大盘事件率
    rho: float = 0.0                                      # 五档事件率 Spearman


@dataclass
class BinRow:
    """一个特征分档的聚合结果（日级与扫描级共用）。"""

    feature_key: str = ""
    feature: str = ""
    bucket: str = ""
    count: int = 0
    items: list[str] = field(default_factory=list)        # 日级=日期；扫描级=两位序号
    span: str = ""                                        # 日级起止 "first~last"
    events: int = 0                                       # 日级：五档事件数合计（不含缺市值）
    rates: list[float] = field(default_factory=list)      # 五档事件率/平均命中率 %
    ratio: float | None = None
    rho_mean: float | None = None
    rho_min: float | None = None
    rho_max: float | None = None
    can_separate: str = ""


@dataclass
class ScanRow:
    """一次扫描（M, N）的判定期特征、量级命中率与秩相关。"""

    k: int = 0
    m: int = 0
    n: int = 0
    first: str = ""
    last: str = ""
    reb_start: float | None = None
    dd_start: float | None = None
    cum: float = 0.0
    mdd: float = 0.0
    min_r: float = 0.0
    avg_down: float = 0.0
    vol: float = 0.0
    max_crash5: float = 0.0
    rates: list[float] = field(default_factory=list)      # 五档命中率 %
    ratio: float | None = None
    rho: float = 0.0


@dataclass
class ThresholdSensRow:
    """主特征（REB_start）阈值敏感性一行（06）。"""

    threshold: float = 0.0
    low_items: list[str] = field(default_factory=list)    # 两位扫描序号
    low_count: int = 0
    low_ratio: float | None = None
    low_rho_mean: float | None = None
    rest_count: int = 0
    rest_ratio: float | None = None
    rest_rho_mean: float | None = None


@dataclass
class ScanFeatures:
    """当前判定期的扫描期特征（阶段卡/说明用）。"""

    first: str = ""
    last: str = ""
    m: int = 0
    REB_start: float | None = None
    DD_start: float | None = None
    CUM: float = 0.0
    MDD: float = 0.0
    MIN_R: float = 0.0
    AVG_DOWN: float = 0.0
    VOL: float = 0.0
    MAX_CRASH5: float = 0.0

    def __getitem__(self, key: str) -> object:
        return getattr(self, key)

    def as_dict(self) -> dict:
        return {
            "first": self.first, "last": self.last, "m": self.m,
            "REB_start": self.REB_start, "DD_start": self.DD_start,
            "CUM": self.CUM, "MDD": self.MDD, "MIN_R": self.MIN_R,
            "AVG_DOWN": self.AVG_DOWN, "VOL": self.VOL,
            "MAX_CRASH5": self.MAX_CRASH5,
        }


@dataclass
class StageVerdict:
    """阶段卡判定结果（规则固定，阈值只影响 REB20 低位边界）。"""

    tag: str = ""
    label: str = ""
    tone: str = ""          # low / high / mid / na
    rule: str = ""


def stage_verdict(row: DailyRow, threshold: float = DEFAULT_THRESHOLD) -> StageVerdict:
    """按 07 §4.3 的阶段判定规则给出标签与依据。"""
    thr = float(threshold)
    reb = row.rebound20
    if reb is None:
        return StageVerdict(
            tag="预热不足", label="预热不足 · 该日无 20 日特征（不参与分档）",
            tone="na", rule="REB20 / DD20 为空",
        )
    if reb <= thr:
        return StageVerdict(
            tag="低位", label="低位 · 微盘占优（微盘命中率随量级递减）",
            tone="low", rule=f"REB20 ≤ {_fmt_num(thr)}%",
        )
    if reb > 8.0:
        return StageVerdict(
            tag="高位", label="高位 · 超大盘占优（随量级递增）",
            tone="high", rule="REB20 > 8%",
        )
    dd = row.dd20
    if dd is not None and dd <= -15.0:
        return StageVerdict(
            tag="深回撤", label="深回撤 · 微盘占优", tone="low",
            rule="REB20 中位 · DD20 ≤ -15%",
        )
    if dd is not None and -10.0 < dd <= -5.0:
        return StageVerdict(
            tag="中浅回撤", label="中浅回撤 · 超大盘占优", tone="high",
            rule="REB20 中位 · DD20 ∈ (-10%, -5%]",
        )
    return StageVerdict(
        tag="方向不稳", label="中位 · 方向不明确（DD20 辅助：方向不稳）", tone="mid",
        rule="REB20 中位 · DD20 其余",
    )


def summarize_daily_bins(
    daily_rows: Sequence[DailyRow], threshold: float = DEFAULT_THRESHOLD
) -> dict[str, list[BinRow]]:
    """按阈值对日级行重新分档统计（纯内存；改阈值/特征时不重跑引擎）。"""
    out: dict[str, list[BinRow]] = {}
    for fkey in DAILY_FEATURES:
        attr = DAILY_ATTR[fkey]
        rows: list[BinRow] = []
        for label, pred in _daily_buckets(fkey, threshold):
            sel = [
                r for r in daily_rows
                if (val := getattr(r, attr)) is not None and pred(float(val))
            ]
            if not sel:
                rows.append(BinRow(
                    feature_key=fkey, feature=DAILY_FEATURE_NAMES[fkey],
                    bucket=label, count=0, can_separate=DAILY_CAN_SEPARATE[fkey],
                ))
                continue
            rates = [statistics.fmean(r.rates[i] for r in sel) for i in range(5)]
            ratio = rates[0] / rates[4] if rates[4] else None
            rhos = [r.rho for r in sel]
            rows.append(BinRow(
                feature_key=fkey, feature=DAILY_FEATURE_NAMES[fkey], bucket=label,
                count=len(sel),
                items=[r.date for r in sel],
                span=f"{sel[0].date}~{sel[-1].date}",
                events=sum(sum(r.events) for r in sel),
                rates=rates, ratio=ratio,
                rho_mean=statistics.fmean(rhos),
                rho_min=min(rhos), rho_max=max(rhos),
                can_separate=DAILY_CAN_SEPARATE[fkey],
            ))
        out[fkey] = rows
    return out


def summarize_scan_bins(
    scan_rows: Sequence[ScanRow], threshold: float = DEFAULT_THRESHOLD
) -> dict[str, list[BinRow]]:
    """按阈值对 20 次扫描重新分档统计（纯内存）。"""
    out: dict[str, list[BinRow]] = {}
    for fkey in SCAN_FEATURES:
        attr = SCAN_ATTR[fkey]
        rows: list[BinRow] = []
        for label, pred in _scan_buckets(fkey, threshold):
            sel = [
                s for s in scan_rows
                if (val := getattr(s, attr)) is not None and pred(float(val))
            ]
            if not sel:
                rows.append(BinRow(
                    feature_key=fkey, feature=SCAN_FEATURE_NAMES[fkey],
                    bucket=label, count=0, can_separate=SCAN_CAN_SEPARATE[fkey],
                ))
                continue
            rates = [statistics.fmean(s.rates[i] for s in sel) for i in range(5)]
            ratio = rates[0] / rates[4] if rates[4] else None
            rhos = [s.rho for s in sel]
            rows.append(BinRow(
                feature_key=fkey, feature=SCAN_FEATURE_NAMES[fkey], bucket=label,
                count=len(sel),
                items=[f"{s.k:02d}" for s in sel],
                events=0, rates=rates, ratio=ratio,
                rho_mean=statistics.fmean(rhos),
                rho_min=min(rhos), rho_max=max(rhos),
                can_separate=SCAN_CAN_SEPARATE[fkey],
            ))
        out[fkey] = rows
    return out


def threshold_sensitivity(
    scan_rows: Sequence[ScanRow], thresholds: Sequence[float] = THRESHOLDS
) -> list[ThresholdSensRow]:
    """主特征阈值敏感性四行（06）：低位组 vs 其余组的微/超与 rho 均值。"""
    def _agg(sel: list[ScanRow]) -> tuple[list[float], float | None, float | None]:
        if not sel:
            return [], None, None
        rates = [statistics.fmean(s.rates[i] for s in sel) for i in range(5)]
        ratio = rates[0] / rates[4] if rates[4] else None
        return rates, ratio, statistics.fmean(s.rho for s in sel)

    out: list[ThresholdSensRow] = []
    for thr in thresholds:
        low = [
            s for s in scan_rows
            if s.reb_start is not None and s.reb_start <= float(thr)
        ]
        rest = [
            s for s in scan_rows
            if s.reb_start is not None and s.reb_start > float(thr)
        ]
        _r1, low_ratio, low_rho = _agg(low)
        _r2, rest_ratio, rest_rho = _agg(rest)
        out.append(ThresholdSensRow(
            threshold=float(thr),
            low_items=[f"{s.k:02d}" for s in low], low_count=len(low),
            low_ratio=low_ratio, low_rho_mean=low_rho,
            rest_count=len(rest), rest_ratio=rest_ratio, rest_rho_mean=rest_rho,
        ))
    return out


# ---- 4. 扫描期特征 ----------------------------------------------------------
def scan_features_for(
    daily_raw: dict[str, dict], judge_dates: Sequence[str]
) -> ScanFeatures:
    """从日级特征字典计算某判定期的扫描期特征（05 脚本同款公式）。"""
    dates = list(judge_dates)
    if not dates:
        return ScanFeatures()
    absent = [d for d in dates if d not in daily_raw]
    if absent:
        raise ScreenError("E05", f"缺少 {absent[0]} 等 {len(absent)} 日的日级特征")
    meds = [float(daily_raw[d]["ret_med"]) for d in dates]
    cum = (math.prod(1.0 + x / 100.0 for x in meds) - 1.0) * 100.0
    y = 100.0
    peak = 100.0
    mdd = 0.0
    for x in meds:
        y *= 1.0 + x / 100.0
        peak = max(peak, y)
        mdd = min(mdd, y / peak - 1.0)
    mdd *= 100.0
    first = daily_raw[dates[0]]
    return ScanFeatures(
        first=dates[0], last=dates[-1], m=len(dates),
        REB_start=_opt_float(first.get("rebound20")),
        DD_start=_opt_float(first.get("dd20")),
        CUM=cum,
        MDD=mdd,
        MIN_R=min(meds),
        AVG_DOWN=statistics.fmean(float(daily_raw[d]["down_share"]) for d in dates),
        VOL=statistics.stdev(meds) if len(meds) > 1 else 0.0,
        MAX_CRASH5=max(float(daily_raw[d]["crash5_share"]) for d in dates),
    )


# ---- 5. 命中明细下钻 -------------------------------------------------------
@dataclass
class HitDetailRow:
    code: str = ""
    name: str = ""
    tier: str = ""
    circ_mv_yi: float | None = None
    day: str = ""
    price: float | None = None
    pct: float | None = None
    amp: float | None = None
    ref: float | None = None
    samples: int = 0
    sample_pct: float = 0.0
    brk_date: str = ""
    on_day: bool = False          # 该股代表命中日 == 所选判定日
    small: bool = False


@dataclass
class HitDetail:
    day: str = ""
    rows: list[HitDetailRow] = field(default_factory=list)
    tier_counts: dict[str, int] = field(default_factory=dict)
    total: int = 0


# ---- 6. 阶段结果 ------------------------------------------------------------
@dataclass
class StageResult:
    """一次「市场阶段」计算的全部结果（日级 + 阶段卡 + 下钻所需）。"""

    params: dict = field(default_factory=dict)
    data_end: str = ""
    judge_dates: list[str] = field(default_factory=list)
    daily_rows: list[DailyRow] = field(default_factory=list)
    daily_bins: dict[str, list[BinRow]] = field(default_factory=dict)
    hits: list[ScreenHit] = field(default_factory=list)
    day_hit_set: set[tuple[str, str]] = field(default_factory=set)
    scan_features: ScanFeatures = field(default_factory=ScanFeatures)
    tier: TierSnapshot | None = None
    elapsed: float = 0.0
    feature_elapsed: float = 0.0
    engine_elapsed: float = 0.0

    def row_for(self, day: str) -> DailyRow | None:
        for row in self.daily_rows:
            if row.date == day:
                return row
        return None

    def bins_for_threshold(self, threshold: float) -> dict[str, list[BinRow]]:
        """阈值切换的纯内存重分档（不重跑引擎）。"""
        return summarize_daily_bins(self.daily_rows, threshold)

    def hit_detail(self, day: str, sort: str = "amp") -> HitDetail:
        """所选判定日的命中事件股票列表 + 各档计数汇总。

        ``hits`` 每只票只有一行（代表日 ``brk_date``）；若某只票在所选日命中但
        代表日不是所选日，行的 ``on_day=False``，且 ``price/pct/amp/ref`` 是该
        代表日的取值（界面/导出需标注）。
        """
        by_code = {h.code: h for h in self.hits}
        tier = self.tier or TierSnapshot()
        codes = [code for code, d in self.day_hit_set if d == day]
        rows: list[HitDetailRow] = []
        for code in codes:
            hit = by_code.get(code)
            tier_name = tier.tier_of.get(code, MISSING)
            circ = tier.circ_mv_yi.get(code)
            if hit is None:
                rows.append(HitDetailRow(
                    code=code, tier=tier_name, circ_mv_yi=circ, day=day,
                    brk_date="", on_day=False,
                ))
                continue
            rows.append(HitDetailRow(
                code=code, name=hit.name, tier=tier_name, circ_mv_yi=circ,
                day=day, price=hit.price, pct=hit.pct, amp=hit.amp, ref=hit.ref,
                samples=hit.samples, sample_pct=hit.sample_pct,
                brk_date=hit.brk_date, on_day=(hit.brk_date == day),
                small=hit.small,
            ))
        if sort == "code":
            rows.sort(key=lambda r: r.code)
        else:
            rows.sort(key=lambda r: (r.amp is None, -(r.amp or 0.0), r.code))
        counts: dict[str, int] = {t: 0 for t in TIERS}
        counts[MISSING] = 0
        for r in rows:
            counts[r.tier] = counts.get(r.tier, 0) + 1
        return HitDetail(day=day, rows=rows, tier_counts=counts, total=len(rows))


@dataclass
class ScanBaselineResult:
    """扫描级 20 次基线结果（固定实验序列，不随顶部 M/N 变化）。"""

    params: dict = field(default_factory=dict)
    data_end: str = ""
    tier_snapshot_date: str = ""
    scans: list[ScanRow] = field(default_factory=list)
    scan_bins: dict[str, list[BinRow]] = field(default_factory=dict)
    threshold_sens: list[ThresholdSensRow] = field(default_factory=list)
    elapsed: float = 0.0
    feature_elapsed: float = 0.0

    def bins_for_threshold(self, threshold: float) -> dict[str, list[BinRow]]:
        return summarize_scan_bins(self.scans, threshold)

    def scan_for(self, k: int) -> ScanRow | None:
        for row in self.scans:
            if row.k == k:
                return row
        return None


# ---- 6.5 P1：N 敏感性（固定 M=22）与扫描次 k 命中明细 -----------------------
@dataclass
class NSensRow:
    """N 敏感性表的一行（05 口径：一个 N × 一个 REB20 分档）。"""

    n: int = 0
    bucket: str = ""
    days: int = 0
    dates: list[str] = field(default_factory=list)
    rates: list[float] = field(default_factory=list)      # 五档事件率 %（不含缺市值）
    ratio: float | None = None                            # 微盘事件率 ÷ 超大盘事件率
    rho_mean: float | None = None
    rho_min: float | None = None
    rho_max: float | None = None


@dataclass
class NSensResult:
    """N 敏感性结果：只落逐日六类事件计数 + 22 个 REB20，阈值变化纯内存重分档。"""

    params: dict = field(default_factory=dict)
    data_end: str = ""
    tier_snapshot_date: str = ""
    m: int = NS_SENS_M
    n_values: list[int] = field(default_factory=list)
    judge_dates: list[str] = field(default_factory=list)
    rebound20: dict[str, float | None] = field(default_factory=dict)
    events_by_n: dict[int, dict[str, list[int]]] = field(default_factory=dict)
    tier_n: dict[str, int] = field(default_factory=dict)
    rows: list[NSensRow] = field(default_factory=list)
    elapsed: float = 0.0
    _cache: dict[float, list[NSensRow]] = field(default_factory=dict, repr=False)

    def rows_for_threshold(self, threshold: float) -> list[NSensRow]:
        """按给定阈值重分档（纯内存，ms 级；不动 ``events_by_n``）。"""
        key = round(float(threshold), 6)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        tier_n = self.tier_n or {
            str(k): int(v) for k, v in (self.params.get("tier_n") or {}).items()
        }
        n_values = list(self.n_values) or list(NS_SENS_NS)
        rows = summarize_n_sensitivity(
            self.events_by_n, self.rebound20, self.judge_dates, tier_n,
            float(threshold), n_values,
        )
        if len(self._cache) >= 8:
            self._cache.clear()
        self._cache[key] = rows
        return rows


def events_from_day_hit_set(
    day_hit_set: Iterable[tuple[str, str]],
    tier_of: dict[str, str],
    judge_dates: Sequence[str],
) -> dict[str, list[int]]:
    """把 ``day_hit_set``（股票×判定日）按判定日聚成六类计数 [五档…, 缺市值]。

    * 不在 ``judge_dates`` 内的事件忽略；
    * ``tier_of`` 找不到的代码计入缺市值（与 05 脚本 ``tier_of.get(code, MISSING)`` 同）。
    """
    events: dict[str, list[int]] = {str(d): [0, 0, 0, 0, 0, 0] for d in judge_dates}
    for code, day in day_hit_set or ():
        counts = events.get(day)
        if counts is None:
            continue
        idx = _TIER_INDEX.get(tier_of.get(code, MISSING), 5)
        counts[idx] += 1
    return events


def summarize_n_sensitivity(
    events_by_n: dict[int, dict[str, list[int]]],
    rebound20: dict[str, float | None],
    judge_dates: Sequence[str],
    tier_n: dict[str, int],
    threshold: float = DEFAULT_THRESHOLD,
    n_values: Sequence[int] = NS_SENS_NS,
) -> list[NSensRow]:
    """按 05 口径聚合 N 敏感性表（4 个 N × 4 档 = 16 行）。

    * 每档天数 = REB20 落入该档的判定日数（REB20 为空/预热不足跳过）；
    * 每档五档事件率 = Σ事件 / (档内只数 × 天数) × 100（缺市值不入率）；
    * ``ratio`` = 未舍入的 微盘率 ÷ 超大盘率；``rho_*`` = 逐日 ``spearman5`` 的均值/最小/最大；
    * 空档：``days=0 / dates=[] / rates=[] / ratio=None / rho_*=None``（禁止除 0）。
    """
    thr = float(threshold)
    days_all = [str(d) for d in judge_dates]
    buckets = _daily_buckets("REB20", thr)
    out: list[NSensRow] = []
    for n_days in n_values:
        ev_map = events_by_n.get(int(n_days), {}) or {}
        for label, pred in buckets:
            ds = [
                d for d in days_all
                if rebound20.get(d) is not None and pred(float(rebound20[d]))
            ]
            if not ds:
                out.append(NSensRow(
                    n=int(n_days), bucket=label, days=0, dates=[],
                    rates=[], ratio=None, rho_mean=None, rho_min=None, rho_max=None,
                ))
                continue
            rates: list[float] = []
            rhos: list[float] = []
            for i, t in enumerate(TIERS):
                tn = int(tier_n.get(t, 0) or 0)
                total = sum(int((ev_map.get(d) or _ZERO6)[i]) for d in ds)
                rates.append(total / (tn * len(ds)) * 100.0 if tn else 0.0)
            for d in ds:
                ev = ev_map.get(d) or _ZERO6
                day_rates = [
                    int(ev[i]) / int(tier_n.get(t, 0) or 0) * 100.0
                    if int(tier_n.get(t, 0) or 0) else 0.0
                    for i, t in enumerate(TIERS)
                ]
                rhos.append(spearman5(day_rates))
            out.append(NSensRow(
                n=int(n_days), bucket=label, days=len(ds), dates=ds,
                rates=rates,
                ratio=(rates[0] / rates[4]) if rates[4] else None,
                rho_mean=statistics.fmean(rhos),
                rho_min=min(rhos), rho_max=max(rhos),
            ))
    return out


@dataclass
class ScanHitRow:
    """第 k 次扫描的一行命中（``hits``：一票一行，全判定期去重）。"""

    code: str = ""
    name: str = ""
    tier: str = ""
    circ_mv_yi: float | None = None
    price: float | None = None
    pct: float | None = None
    amp: float | None = None
    ref: float | None = None
    samples: int = 0
    sample_pct: float = 0.0
    brk_date: str = ""
    first_date: str = ""
    day_hits: int = 0
    small: bool = False


@dataclass
class DayEventRow:
    """逐判定日事件数（``day_hit_set``：股票×判定日事件，六类计数）。"""

    day: str = ""
    events: list[int] = field(default_factory=list)       # 五档事件数
    missing_events: int = 0                               # 缺市值事件数（单列）
    total_events: int = 0                                 # 六类合计（含缺市值）
    rates: list[float] = field(default_factory=list)      # 五档事件率 %
    rho: float = 0.0                                      # 量级秩相关


@dataclass
class ScanHitDetail:
    """一次扫描（第 k 次：M=k+2, N=4k+3）的命中明细（按需重算或复用阶段结果）。"""

    k: int = 0
    m: int = 0
    n: int = 0
    first: str = ""
    last: str = ""
    data_end: str = ""
    judge_dates: list[str] = field(default_factory=list)
    rows: list[ScanHitRow] = field(default_factory=list)
    tier_counts: dict[str, int] = field(default_factory=dict)   # 五档 + 缺市值（缺市值单列）
    hit_total: int = 0                                          # 命中只数（五档 + 缺市值）
    event_total: int = 0                                        # 事件数（股票×判定日）
    day_events: list[DayEventRow] = field(default_factory=list)
    day_hit_set: set[tuple[str, str]] = field(default_factory=set)
    elapsed: float = 0.0
    reused: bool = False

    @property
    def day_rows(self) -> list[DayEventRow]:
        """别名（与 ``day_events`` 同对象）。"""
        return self.day_events


def build_scan_hit_detail(
    k: int,
    m: int,
    n: int,
    judge_dates: Sequence[str],
    hits: Sequence[ScreenHit],
    day_hit_set: Iterable[tuple[str, str]],
    tier: TierSnapshot | None,
    elapsed: float = 0.0,
    reused: bool = False,
    data_end: str = "",
) -> ScanHitDetail:
    """纯函数：由 ``hits`` 与 ``day_hit_set`` 组装第 k 次扫描命中明细。

    * 主表 ``rows``：一票一行（跌破幅度降序，缺失排后），档位取静态市值快照；
    * ``tier_counts``：五档 + ``缺市值``（缺市值单列、不进率）；
    * ``day_events``：22 行逐判定日事件数（含缺市值事件数单列与合计）；
    * ``first_date``：该股在判定期内最早的命中日（缺失时回退 ``ScreenHit.first_brk_date``）。
    """
    snap = tier if tier is not None else TierSnapshot()
    tier_of = snap.tier_of
    days = [str(d) for d in judge_dates]
    day_index = {d: i for i, d in enumerate(days)}
    events: list[list[int]] = [[0, 0, 0, 0, 0, 0] for _ in days]
    first_hit: dict[str, str] = {}
    hit_days: dict[str, int] = {}
    kept: set[tuple[str, str]] = set()
    for code, day in sorted(day_hit_set or (), key=lambda p: (str(p[1]), str(p[0]))):
        di = day_index.get(day)
        if di is None:
            continue
        kept.add((code, day))
        idx = _TIER_INDEX.get(tier_of.get(code, MISSING), 5)
        events[di][idx] += 1
        if code not in first_hit or day < first_hit[code]:
            first_hit[code] = day
        hit_days[code] = hit_days.get(code, 0) + 1

    rows: list[ScanHitRow] = []
    for h in hits or ():
        code = str(getattr(h, "code", "") or "")
        rows.append(ScanHitRow(
            code=code,
            name=str(getattr(h, "name", "") or ""),
            tier=tier_of.get(code, MISSING),
            circ_mv_yi=snap.circ_mv_yi.get(code),
            price=_opt_float(getattr(h, "price", None)),
            pct=_opt_float(getattr(h, "pct", None)),
            amp=_opt_float(getattr(h, "amp", None)),
            ref=_opt_float(getattr(h, "ref", None)),
            samples=int(getattr(h, "samples", 0) or 0),
            sample_pct=float(getattr(h, "sample_pct", 0.0) or 0.0),
            brk_date=str(getattr(h, "brk_date", "") or ""),
            first_date=first_hit.get(code) or str(getattr(h, "first_brk_date", "") or ""),
            day_hits=int(getattr(h, "day_hits", 0) or 0) or hit_days.get(code, 0),
            small=bool(getattr(h, "small", False)),
        ))
    rows.sort(key=lambda r: (r.amp is None, -(r.amp or 0.0), r.code))

    counts: dict[str, int] = {t: 0 for t in TIERS}
    counts[MISSING] = 0
    for r in rows:
        counts[r.tier] = counts.get(r.tier, 0) + 1

    tier_n = {t: int(snap.tier_n.get(t, 0) or 0) for t in TIERS}
    day_rows: list[DayEventRow] = []
    for i, day in enumerate(days):
        six = events[i]
        five = [int(x) for x in six[:5]]
        missing = int(six[5])
        rates = [
            five[j] / tier_n[t] * 100.0 if tier_n[t] else 0.0
            for j, t in enumerate(TIERS)
        ]
        day_rows.append(DayEventRow(
            day=day, events=five, missing_events=missing,
            total_events=sum(five) + missing, rates=rates, rho=spearman5(rates),
        ))
    first = days[0] if days else ""
    last = days[-1] if days else ""
    return ScanHitDetail(
        k=int(k), m=int(m), n=int(n), first=first, last=last,
        data_end=str(data_end or last),
        judge_dates=days, rows=rows, tier_counts=counts,
        hit_total=len(rows),
        event_total=sum(r.total_events for r in day_rows),
        day_events=day_rows, day_hit_set=kept,
        elapsed=float(elapsed), reused=bool(reused),
    )


def stage_reuse_ok(
    stage_result: StageResult | None,
    base: MetaBase | None,
    tier: TierSnapshot | None,
    m: int,
    n: int,
    judge_dates: Sequence[str] | None = None,
) -> bool:
    """复用守卫：阶段结果与目标 (M, N)/数据截止日/分档基准日/口径全一致才为 True。

    任一条件不满足都返回 False（宁可重算，不可与 05/03 锚点不一致）。
    """
    if stage_result is None or base is None or tier is None:
        return False
    params = getattr(stage_result, "params", None)
    if not isinstance(params, dict):
        return False
    if not hasattr(stage_result, "hits") or not hasattr(stage_result, "day_hit_set"):
        return False
    pm = params.get("m", params.get("m_days"))
    pn = params.get("n", params.get("n_days"))
    try:
        if int(pm) != int(m) or int(pn) != int(n):
            return False
    except (TypeError, ValueError):
        return False
    if str(params.get("direction", DIR_LOW)) != DIR_LOW:
        return False
    try:
        if int(params.get("min_samples_pct", 80) or 0) != 80:
            return False
        if int(params.get("first_break_k", 0) or 0) != 0:
            return False
    except (TypeError, ValueError):
        return False
    if bool(params.get("exclude_small", False)) or bool(params.get("include_live", False)):
        return False
    if str(params.get("agg_mode", AGG_RECENT)) != AGG_RECENT:
        return False
    if str(params.get("tier_snapshot_date", "")) != str(tier.snapshot_date):
        return False
    if str(getattr(stage_result, "data_end", "")) != str(base.data_end):
        return False
    stored_n = params.get("tier_n")
    if isinstance(stored_n, dict) and stored_n:
        have_n = {str(k): int(v) for k, v in stored_n.items()}
        want_n = {t: int(tier.tier_n.get(t, 0) or 0) for t in TIERS}
        if have_n != want_n:
            return False
    if judge_dates is not None:
        have = [str(d) for d in (getattr(stage_result, "judge_dates", None) or [])]
        if have != [str(d) for d in judge_dates]:
            return False
    return True


# ---- 7. 计算入口 ------------------------------------------------------------
def _judge_dates(base: MetaBase, cond: ScreenCondition) -> tuple[list[str], object]:
    meta = build_meta(base, cond)
    return [meta.calendar[i] for i in meta.judge_idx], meta


def compute_stage(
    conn: sqlite3.Connection,
    base: MetaBase,
    tier: TierSnapshot,
    m: int = DEFAULT_M,
    n: int = DEFAULT_N,
    threshold: float = DEFAULT_THRESHOLD,
    daily_raw: dict[str, dict] | None = None,
    on_progress: Callable[[object], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    with_stats: bool = False,
) -> StageResult:
    """计算「市场阶段」默认视图：阶段卡 + 日级特征表 + 特征分档 + 命中明细支撑。

    只读连接；不写库。改阈值/主特征/判定日不需要再次调用本函数。
    """
    t0 = time.perf_counter()
    m = int(m)
    n = int(n)
    thr = float(threshold)
    _check_cancel(should_cancel, "开始前")

    cond = ScreenCondition(
        direction=DIR_LOW, m_days=m, n_days=n, include_live=False,
        first_break_k=0, min_samples_pct=80, exclude_small=False,
        agg_mode=AGG_RECENT,
    )
    judge_dates, meta = _judge_dates(base, cond)
    pool = {c for c in base.codes if c not in base.delisted}

    feature_s = 0.0
    raw = daily_raw
    if raw is None:
        dates = [d for d in base.calendar if BASE_DATE <= d <= base.data_end]
        if not dates:
            raise ScreenError("E08", f"数据截止 {base.data_end} 早于指数基期 {BASE_DATE}，无法计算市场特征")
        _notify(on_progress, f"正在计算日级市场特征（{len(dates)} 个交易日）…")
        t_feat = time.perf_counter()
        raw = compute_daily_features(
            conn, pool, dates,
            on_progress=(
                (lambda i, total: _notify(on_progress, f"正在计算日级特征 {i}/{total} 日…"))
                if on_progress is not None else None
            ),
            should_cancel=should_cancel,
        )
        feature_s = time.perf_counter() - t_feat

    _check_cancel(should_cancel, "引擎开始前")
    _notify(on_progress, f"正在运行筛选引擎（M={m}, N={n}）…")
    t_eng = time.perf_counter()
    res = run_screen(
        conn, cond, meta, live=None, with_stats=with_stats,
        on_progress=on_progress, should_cancel=should_cancel,
    )
    engine_s = time.perf_counter() - t_eng

    # 逐日事件计数（股票×判定日，六类：五档 + 缺市值）
    events_by_day: dict[str, Counter[str]] = {d: Counter() for d in judge_dates}
    for code, day in res.day_hit_set:
        counter = events_by_day.get(day)
        if counter is None:
            continue
        counter[tier.tier_of.get(code, MISSING)] += 1

    daily_rows: list[DailyRow] = []
    for day in judge_dates:
        feat = raw.get(day)
        if feat is None:
            raise ScreenError("E05", f"缺少 {day} 的日级市场特征")
        ev = events_by_day[day]
        counts = [int(ev.get(t, 0)) for t in TIERS]
        missing = int(ev.get(MISSING, 0))
        rates: list[float] = []
        for i, t in enumerate(TIERS):
            tn = int(tier.tier_n.get(t, 0))
            rates.append(counts[i] / tn * 100.0 if tn else 0.0)
        ratio = rates[0] / rates[4] if rates[4] else None
        rho = spearman5(rates)
        daily_rows.append(DailyRow(
            date=day, n=int(feat["n"]),
            ret_med=float(feat["ret_med"]), ret_mean=float(feat["ret_mean"]),
            down_share=float(feat["down_share"]),
            crash5_share=float(feat["crash5_share"]),
            limit_share=float(feat["limit_share"]),
            disp=float(feat["disp"]), index=float(feat["index"]),
            r5=_opt_float(feat.get("R5")),
            dd20=_opt_float(feat.get("dd20")),
            rebound20=_opt_float(feat.get("rebound20")),
            vol20=_opt_float(feat.get("vol20")),
            events=counts, missing_events=missing,
            total_events=sum(counts) + missing,
            rates=rates, ratio=ratio, rho=rho,
        ))

    scan_features = scan_features_for(raw, judge_dates)
    daily_bins = summarize_daily_bins(daily_rows, thr)
    elapsed = time.perf_counter() - t0
    params = {
        "m": m, "n": n, "direction": DIR_LOW, "threshold": thr,
        "min_samples_pct": 80, "exclude_small": False, "agg_mode": AGG_RECENT,
        "first_break_k": 0, "include_live": False,
        "base_date": BASE_DATE, "trail_win": TRAIL_WIN,
        "tier_snapshot_date": tier.snapshot_date,
        "pool": len(pool), "tier_n": dict(tier.tier_n), "missing_n": tier.missing,
        "hit_count": len(res.hits), "day_hit_count": len(res.day_hit_set),
        "engine_elapsed": engine_s, "feature_elapsed": feature_s,
    }
    return StageResult(
        params=params, data_end=base.data_end, judge_dates=judge_dates,
        daily_rows=daily_rows, daily_bins=daily_bins,
        hits=res.hits, day_hit_set=res.day_hit_set,
        scan_features=scan_features, tier=tier,
        elapsed=elapsed, feature_elapsed=feature_s, engine_elapsed=engine_s,
    )


def compute_scan_baseline(
    conn: sqlite3.Connection,
    base: MetaBase,
    tier: TierSnapshot,
    daily_raw: dict[str, dict] | None = None,
    on_progress: Callable[[object], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    with_stats: bool = False,
    stage_result: StageResult | None = None,
) -> ScanBaselineResult:
    """20 次固定扫描序列 (M,N)=(k+2,4k+3) 的扫描级基线。

    每次扫描独立调用 ``run_screen``（同条件、纯历史）；完成后回调一次进度文案。
    取消通过 ``should_cancel`` 透传（抛出 ScreenError E04）。

    ``stage_result``（P1-5 可选提速）：仅当第 20 次扫描 (M=22,N=83) 与阶段结果
    满足 ``stage_reuse_ok`` 守卫时直接复用 ``stage_result.hits`` 的档位计数
    （省 1 次 ``run_screen``，数值可证明不变；留痕 ``params["reused_scans"]``）。
    """
    t0 = time.perf_counter()
    _check_cancel(should_cancel, "基线开始前")
    pool = {c for c in base.codes if c not in base.delisted}
    reused_scans: list[int] = []

    feature_s = 0.0
    raw = daily_raw
    if raw is None:
        dates = [d for d in base.calendar if BASE_DATE <= d <= base.data_end]
        if not dates:
            raise ScreenError("E08", f"数据截止 {base.data_end} 早于指数基期 {BASE_DATE}，无法计算市场特征")
        _notify(on_progress, f"正在计算日级市场特征（{len(dates)} 个交易日）…")
        t_feat = time.perf_counter()
        raw = compute_daily_features(
            conn, pool, dates,
            on_progress=(
                (lambda i, total: _notify(on_progress, f"正在计算日级特征 {i}/{total} 日…"))
                if on_progress is not None else None
            ),
            should_cancel=should_cancel,
        )
        feature_s = time.perf_counter() - t_feat

    scans: list[ScanRow] = []
    for k, (m, n_days) in enumerate(SCANS, start=1):
        _check_cancel(should_cancel, f"第 {k}/20 次扫描前")
        cond = ScreenCondition(
            direction=DIR_LOW, m_days=m, n_days=n_days, include_live=False,
            first_break_k=0, min_samples_pct=80, exclude_small=False,
            agg_mode=AGG_RECENT,
        )
        meta = build_meta(base, cond)
        jd = [meta.calendar[i] for i in meta.judge_idx]
        counts: dict[str, int] = {t: 0 for t in TIERS}
        reused = False
        if (
            k == len(SCANS)
            and stage_result is not None
            and stage_reuse_ok(stage_result, base, tier, m=m, n=n_days, judge_dates=jd)
        ):
            # 第 20 次 (M=22,N=83) 与当前阶段结果同参：直接复用其 hits 档位计数（0 引擎）
            for hit in stage_result.hits:
                t = tier.tier_of.get(hit.code, MISSING)
                if t in counts:
                    counts[t] += 1
            reused = True
            reused_scans.append(k)
            _notify(on_progress, f"第 {k}/20 次扫描（M={m}, N={n_days}）复用当前阶段结果")
        else:
            res = run_screen(
                conn, cond, meta, live=None, with_stats=with_stats,
                should_cancel=should_cancel,
            )
            for hit in res.hits:
                t = tier.tier_of.get(hit.code, MISSING)
                if t in counts:
                    counts[t] += 1
            _notify(on_progress, f"第 {k}/20 次扫描（M={m}, N={n_days}）")
        rates: list[float] = []
        for t in TIERS:
            tn = int(tier.tier_n.get(t, 0))
            rates.append(counts[t] / tn * 100.0 if tn else 0.0)
        ratio = rates[0] / rates[4] if rates[4] else None
        sf = scan_features_for(raw, jd)
        scans.append(ScanRow(
            k=k, m=m, n=n_days, first=jd[0], last=jd[-1],
            reb_start=sf.REB_start, dd_start=sf.DD_start,
            cum=sf.CUM, mdd=sf.MDD, min_r=sf.MIN_R,
            avg_down=sf.AVG_DOWN, vol=sf.VOL, max_crash5=sf.MAX_CRASH5,
            rates=rates, ratio=ratio, rho=spearman5(rates),
        ))

    scan_bins = summarize_scan_bins(scans, DEFAULT_THRESHOLD)
    sens = threshold_sensitivity(scans, THRESHOLDS)
    elapsed = time.perf_counter() - t0
    params = {
        "scans": len(scans),
        "sequence": [[m, n] for m, n in SCANS],
        "direction": DIR_LOW,
        "min_samples_pct": 80,
        "exclude_small": False,
        "agg_mode": AGG_RECENT,
        "threshold": DEFAULT_THRESHOLD,
        "thresholds": list(THRESHOLDS),
        "base_date": BASE_DATE, "trail_win": TRAIL_WIN,
        "reused_scans": reused_scans,
    }
    return ScanBaselineResult(
        params=params, data_end=base.data_end,
        tier_snapshot_date=tier.snapshot_date,
        scans=scans, scan_bins=scan_bins, threshold_sens=sens,
        elapsed=elapsed, feature_elapsed=feature_s,
    )


def compute_n_sensitivity(
    conn: sqlite3.Connection,
    base: MetaBase,
    tier: TierSnapshot,
    daily_raw: dict[str, dict] | None = None,
    threshold: float = DEFAULT_THRESHOLD,
    stage_result: StageResult | None = None,
    on_progress: Callable[[object], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    *,
    n_values: Sequence[int] = NS_SENS_NS,
    m: int = NS_SENS_M,
    reuse_events: dict[int, dict[str, list[int]]] | None = None,
) -> NSensResult:
    """N 敏感性（05）：固定 M=22，对 N∈{22,41,59,83} 各算一次日级事件率表。

    * 只读连接；对每个 N 调 ``run_screen``（``should_cancel`` 透传进引擎，取消即时）；
    * 固定 ``M=22``，与顶栏 M/N 无关；
    * N=83 可复用 ``stage_result``（守卫见 ``stage_reuse_ok``：同 (M,N)/data_end/
      分档基准日/口径/判定日；留痕 ``params["reused_ns"]``）；
    * 事件率口径同 05：``Σ事件 / (档内只数 × 天数) × 100``，缺市值不入率/不入 rho；
    * 阈值只影响 REB20 分档（首次计算即用 ``threshold``；之后用
      ``NSensResult.rows_for_threshold`` 纯内存重分档，不需重跑引擎）。
    """
    t0 = time.perf_counter()
    m = int(m)
    thr = float(threshold)
    n_list = [int(x) for x in n_values]
    if not n_list:
        raise ScreenError("E01", "N 敏感性：N 取值列表为空")
    if m <= 0:
        raise ScreenError("E01", f"N 敏感性：观察日 M 非法（{m}）")
    if max(n_list) < m:
        raise ScreenError("E01", f"N 敏感性：参照日 N 需不小于观察日 M={m}")
    _check_cancel(should_cancel, "N 敏感性开始前")

    cond_m = ScreenCondition(
        direction=DIR_LOW, m_days=m, n_days=max(n_list), include_live=False,
        first_break_k=0, min_samples_pct=80, exclude_small=False, agg_mode=AGG_RECENT,
    )
    judge_dates, _meta = _judge_dates(base, cond_m)

    feature_s = 0.0
    raw = daily_raw
    if raw is None:
        pool = {c for c in base.codes if c not in base.delisted}
        dates = [d for d in base.calendar if BASE_DATE <= d <= base.data_end]
        if not dates:
            raise ScreenError("E08", f"数据截止 {base.data_end} 早于指数基期 {BASE_DATE}，无法计算市场特征")
        _notify(on_progress, f"正在计算日级市场特征（{len(dates)} 个交易日）…")
        t_feat = time.perf_counter()
        raw = compute_daily_features(
            conn, pool, dates,
            on_progress=(
                (lambda i, total: _notify(on_progress, f"正在计算日级特征 {i}/{total} 日…"))
                if on_progress is not None else None
            ),
            should_cancel=should_cancel,
        )
        feature_s = time.perf_counter() - t_feat

    rebound20: dict[str, float | None] = {}
    for day in judge_dates:
        feat = raw.get(day)
        if feat is None:
            raise ScreenError("E05", f"缺少 {day} 的日级市场特征")
        rebound20[day] = _opt_float(feat.get("rebound20"))

    reused_ns: list[int] = []
    events_by_n: dict[int, dict[str, list[int]]] = {}
    if reuse_events:
        for key, ev in reuse_events.items():
            nk = int(key)
            events_by_n[nk] = ev
            reused_ns.append(nk)
    if (
        stage_result is not None
        and m == NS_SENS_M
        and NS_REUSE_N in n_list
        and NS_REUSE_N not in events_by_n
        and stage_reuse_ok(stage_result, base, tier, m=m, n=NS_REUSE_N, judge_dates=judge_dates)
    ):
        events_by_n[NS_REUSE_N] = events_from_day_hit_set(
            stage_result.day_hit_set, tier.tier_of, judge_dates
        )
        reused_ns.append(NS_REUSE_N)

    total_n = len(n_list)
    for idx, n_days in enumerate(n_list, start=1):
        if n_days in events_by_n:
            _notify(on_progress, f"N 敏感性：N={n_days} 复用已加载结果（{idx}/{total_n}）")
            continue
        _check_cancel(should_cancel, f"N={n_days} 扫描前")
        cond = ScreenCondition(
            direction=DIR_LOW, m_days=m, n_days=n_days, include_live=False,
            first_break_k=0, min_samples_pct=80, exclude_small=False,
            agg_mode=AGG_RECENT,
        )
        meta = build_meta(base, cond)
        _notify(on_progress, f"正在计算 N 敏感性（固定 M={m}，N={n_days}，{idx}/{total_n}）…")
        res = run_screen(
            conn, cond, meta, live=None, with_stats=False,
            on_progress=on_progress, should_cancel=should_cancel,
        )
        events_by_n[n_days] = events_from_day_hit_set(res.day_hit_set, tier.tier_of, judge_dates)
        _check_cancel(should_cancel, f"N={n_days} 扫描后")

    tier_n = {t: int(tier.tier_n.get(t, 0) or 0) for t in TIERS}
    rows = summarize_n_sensitivity(events_by_n, rebound20, judge_dates, tier_n, thr, n_list)
    elapsed = time.perf_counter() - t0
    params = {
        "m": m, "n_values": list(n_list), "threshold": thr,
        "direction": DIR_LOW, "min_samples_pct": 80, "exclude_small": False,
        "agg_mode": AGG_RECENT, "first_break_k": 0, "include_live": False,
        "base_date": BASE_DATE, "trail_win": TRAIL_WIN,
        "tier_snapshot_date": tier.snapshot_date, "tier_n": dict(tier_n),
        "pool": tier.pool_size, "data_end": base.data_end,
        "reused_ns": sorted(set(reused_ns)),
        "feature_elapsed": feature_s,
        "judge_first": judge_dates[0] if judge_dates else "",
        "judge_last": judge_dates[-1] if judge_dates else "",
    }
    result = NSensResult(
        params=params, data_end=base.data_end,
        tier_snapshot_date=tier.snapshot_date, m=m, n_values=list(n_list),
        judge_dates=judge_dates, rebound20=rebound20, events_by_n=events_by_n,
        tier_n=tier_n, rows=rows, elapsed=elapsed,
    )
    result._cache[round(thr, 6)] = rows
    _notify(on_progress, f"N 敏感性计算完成（用时 {elapsed:.1f}s）")
    return result


def compute_scan_hits(
    conn: sqlite3.Connection,
    base: MetaBase,
    tier: TierSnapshot,
    k: int,
    daily_raw: dict[str, dict] | None = None,
    from_stage: StageResult | None = None,
    on_progress: Callable[[object], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> ScanHitDetail:
    """第 k 次扫描（k=1..20，M=k+2, N=4k+3）的命中明细（按需单次计算）。

    * 参数由 k 唯一确定，与顶栏 M/N/阈值无关；
    * ``k=20`` 且 ``from_stage`` 满足 ``stage_reuse_ok``（同 M=22,N=83/同 data_end/
      同分档基准日/同口径）时直接复用其 ``hits``/``day_hit_set``（0 引擎，``reused=True``）；
    * 其余情况调一次 ``run_screen``（``should_cancel`` 透传，取消即时）；
    * ``k`` 越界/非法 → ScreenError E01；
    * ``daily_raw`` 仅为调用方接口对称保留，本函数不使用日级特征。
    """
    t0 = time.perf_counter()
    del daily_raw  # 未使用：命中明细只依赖 hits / day_hit_set
    try:
        kk = int(k)
    except (TypeError, ValueError):
        raise ScreenError("E01", f"扫描次 k 非法：{k!r}") from None
    if not (1 <= kk <= len(SCANS)):
        raise ScreenError("E01", f"扫描次 k 需在 1–{len(SCANS)} 之间（当前 {k}）")
    m, n_days = SCANS[kk - 1]
    _check_cancel(should_cancel, f"第 {kk} 次扫描明细开始前")
    cond = ScreenCondition(
        direction=DIR_LOW, m_days=m, n_days=n_days, include_live=False,
        first_break_k=0, min_samples_pct=80, exclude_small=False, agg_mode=AGG_RECENT,
    )
    meta = build_meta(base, cond)
    judge_dates = [meta.calendar[i] for i in meta.judge_idx]

    reused = False
    if (
        kk == len(SCANS)
        and from_stage is not None
        and stage_reuse_ok(from_stage, base, tier, m=m, n=n_days, judge_dates=judge_dates)
    ):
        hits = list(from_stage.hits)
        day_hit_set = set(from_stage.day_hit_set)
        reused = True
        _notify(on_progress, f"第 {kk} 次扫描命中明细复用当前阶段结果（M={m}, N={n_days}）")
    else:
        _notify(on_progress, f"正在计算第 {kk} 次扫描命中明细（M={m}, N={n_days}）…")
        res = run_screen(
            conn, cond, meta, live=None, with_stats=False,
            on_progress=on_progress, should_cancel=should_cancel,
        )
        hits = list(res.hits)
        day_hit_set = set(res.day_hit_set)
    _check_cancel(should_cancel, f"第 {kk} 次扫描明细组装前")
    detail = build_scan_hit_detail(
        kk, m, n_days, judge_dates, hits, day_hit_set, tier,
        elapsed=0.0, reused=reused, data_end=base.data_end,
    )
    detail.elapsed = time.perf_counter() - t0
    _notify(
        on_progress,
        f"第 {kk} 次扫描命中明细完成（命中 {detail.hit_total} 只 · 事件 {detail.event_total}）",
    )
    return detail


# ---- 8. CSV 表格（对齐 05 产物列头/格式；UI 导出与验收复用） -----------------
DAILY_CSV_HEADERS: list[str] = [
    "日期", "有效样本数", "中位涨跌幅(%)", "均值涨跌幅(%)", "下跌广度(%)",
    "重挫≥5%占比(%)", "跌停近跌停≥9.5%占比(%)", "横截面离散度(pp)",
    "等权中位指数", "5日累计涨跌幅(%)", "20日高点回撤(%)", "20日低点反弹(%)",
    "20日波动率(pp)", "事件数合计", "微盘事件数", "小盘事件数", "中盘事件数",
    "大盘事件数", "超大盘事件数", "缺市值事件数", "微盘事件率(%)",
    "小盘事件率(%)", "中盘事件率(%)", "大盘事件率(%)", "超大盘事件率(%)",
    "微盘/超大盘", "量级秩相关rho",
]
DAILY_BIN_HEADERS: list[str] = [
    "特征", "分档", "天数", "日期列表", "起止日期", "五档事件数合计",
    "微盘事件率(%)", "小盘事件率(%)", "中盘事件率(%)", "大盘事件率(%)",
    "超大盘事件率(%)", "微盘/超大盘", "秩相关均值", "秩相关最小", "秩相关最大",
]
SCAN_BIN_HEADERS: list[str] = [
    "特征", "分档", "扫描次数", "扫描序号列表",
    "微盘平均命中率(%)", "小盘平均命中率(%)", "中盘平均命中率(%)",
    "大盘平均命中率(%)", "超大盘平均命中率(%)", "微盘/超大盘",
    "秩相关均值", "秩相关最小", "秩相关最大",
]
SCAN_DETAIL_HEADERS: list[str] = [
    "扫描序号", "观察日M", "参照日N", "判定期起", "判定期止",
    "期初20日低点反弹REB_start(%)", "期初20日高点回撤DD_start(%)",
    "期间累计收益CUM(%)", "期间最大回撤MDD(%)", "最差单日中位涨跌幅MIN_R(%)",
    "日均下跌广度AVG_DOWN(%)", "期间波动率VOL(pp)", "最大重挫占比MAX_CRASH5(%)",
    "微盘命中率(%)", "小盘命中率(%)", "中盘命中率(%)", "大盘命中率(%)",
    "超大盘命中率(%)", "微盘/超大盘", "量级秩相关rho",
]
THRESHOLD_SENS_HEADERS: list[str] = [
    "REB_start阈值(%)", "低位扫描序号", "低位扫描数", "低位微盘/超大盘",
    "低位秩相关均值", "其余扫描数", "其余微盘/超大盘", "其余秩相关均值",
]


def _f4(value: float | None) -> str:
    return "" if value is None else f"{value:.4f}"


def _f4s(value: float | None) -> str:
    return "" if value is None else f"{value:+.4f}"


def daily_csv_table(daily_rows: Sequence[DailyRow]) -> tuple[list[str], list[list[str]]]:
    """日级特征表导出（27 列，格式与 05/01 完全一致）。"""
    out: list[list[str]] = []
    for r in daily_rows:
        out.append([
            r.date, str(r.n), _f4(r.ret_med), _f4(r.ret_mean),
            f"{r.down_share:.2f}", f"{r.crash5_share:.2f}", f"{r.limit_share:.2f}",
            _f4(r.disp), _f4(r.index), _f4(r.r5), _f4(r.dd20), _f4(r.rebound20),
            _f4(r.vol20), str(r.total_events),
            *[str(x) for x in r.events], str(r.missing_events),
            *[_f4(x) for x in r.rates], _f4(r.ratio), _f4s(r.rho),
        ])
    return list(DAILY_CSV_HEADERS), out


def daily_bin_csv_table(rows: Sequence[BinRow]) -> tuple[list[str], list[list[str]]]:
    """日级特征分档表导出（15 列，对齐 05/02）。"""
    out: list[list[str]] = []
    for r in rows:
        if r.count == 0 or not r.rates:
            out.append([r.feature, r.bucket, "0", "", "", *([""] * 10)])
            continue
        out.append([
            r.feature, r.bucket, str(r.count), ",".join(r.items), r.span,
            str(r.events), *[_f4(x) for x in r.rates], _f4(r.ratio),
            _f4s(r.rho_mean), _f4s(r.rho_min), _f4s(r.rho_max),
        ])
    return list(DAILY_BIN_HEADERS), out


def scan_bin_csv_table(rows: Sequence[BinRow]) -> tuple[list[str], list[list[str]]]:
    """扫描期特征分档表导出（13 列，对齐 05/04）。"""
    out: list[list[str]] = []
    for r in rows:
        if r.count == 0 or not r.rates:
            out.append([r.feature, r.bucket, "0", "", *([""] * 9)])
            continue
        out.append([
            r.feature, r.bucket, str(r.count), ",".join(r.items),
            *[_f4(x) for x in r.rates], _f4(r.ratio),
            _f4s(r.rho_mean), _f4s(r.rho_min), _f4s(r.rho_max),
        ])
    return list(SCAN_BIN_HEADERS), out


def scan_detail_csv_table(scans: Sequence[ScanRow]) -> tuple[list[str], list[list[str]]]:
    """20 次扫描明细导出（20 列，对齐 05/03）。"""
    out: list[list[str]] = []
    for s in scans:
        out.append([
            str(s.k), str(s.m), str(s.n), s.first, s.last,
            _f4(s.reb_start), _f4(s.dd_start), _f4(s.cum), _f4(s.mdd),
            _f4(s.min_r), _f4(s.avg_down), _f4(s.vol), _f4(s.max_crash5),
            *[_f4(x) for x in s.rates], _f4(s.ratio), _f4s(s.rho),
        ])
    return list(SCAN_DETAIL_HEADERS), out


def threshold_sens_csv_table(rows: Sequence[ThresholdSensRow]) -> tuple[list[str], list[list[str]]]:
    """主特征阈值敏感性导出（8 列，对齐 05/06）。"""
    out: list[list[str]] = []
    for r in rows:
        out.append([
            f"{r.threshold:.1f}", ",".join(r.low_items), str(r.low_count),
            _f4(r.low_ratio), _f4s(r.low_rho_mean),
            str(r.rest_count), _f4(r.rest_ratio), _f4s(r.rest_rho_mean),
        ])
    return list(THRESHOLD_SENS_HEADERS), out


NSENS_HEADERS: list[str] = [
    "参照日N", "20日低点反弹分档", "天数", "微盘事件率(%)", "小盘事件率(%)",
    "中盘事件率(%)", "大盘事件率(%)", "超大盘事件率(%)", "微盘/超大盘",
    "秩相关均值", "秩相关最小", "秩相关最大",
]
SCAN_HIT_HEADERS: list[str] = [
    "代码", "名称", "量级", "流通市值(亿元)", "判定价", "判定日涨跌幅(%)",
    "跌破幅度(%)", "参照位", "样本数", "样本占比(%)", "代表命中日", "首次命中日",
    "区间命中次数",
]
SCAN_DAY_EVENT_HEADERS: list[str] = [
    "判定日", "微盘事件数", "小盘事件数", "中盘事件数", "大盘事件数",
    "超大盘事件数", "缺市值事件数", "事件数合计", "微盘事件率(%)",
    "小盘事件率(%)", "中盘事件率(%)", "大盘事件率(%)", "超大盘事件率(%)",
    "量级秩相关rho",
]


def nsens_csv_table(rows: Sequence[NSensRow]) -> tuple[list[str], list[list[str]]]:
    """N 敏感性导出（16 行 × 12 列，表头/格式对齐 05；空档留空）。"""
    out: list[list[str]] = []
    for r in rows:
        if r.days == 0 or not r.rates:
            out.append([str(r.n), r.bucket, "0", *([""] * 9)])
            continue
        out.append([
            str(r.n), r.bucket, str(r.days),
            *[_f4(x) for x in r.rates[:5]], _f4(r.ratio),
            _f4s(r.rho_mean), _f4s(r.rho_min), _f4s(r.rho_max),
        ])
    return list(NSENS_HEADERS), out


def scan_hits_csv_table(detail: ScanHitDetail) -> tuple[list[str], list[list[str]]]:
    """第 k 次扫描命中股票导出（一票一行，13 列；4 位小数/缺失留空/无千分位）。"""
    out: list[list[str]] = []
    for r in detail.rows:
        out.append([
            r.code, r.name, r.tier, _f4(r.circ_mv_yi), _f4(r.price), _f4(r.pct),
            _f4(r.amp), _f4(r.ref), str(r.samples), _f4(r.sample_pct),
            r.brk_date, r.first_date, str(r.day_hits),
        ])
    return list(SCAN_HIT_HEADERS), out


def scan_day_events_csv_table(detail: ScanHitDetail) -> tuple[list[str], list[list[str]]]:
    """第 k 次扫描逐判定日事件数导出（22 行 × 14 列，含缺市值单列）。"""
    out: list[list[str]] = []
    for d in detail.day_events:
        ev = list(d.events) + [0] * max(0, 5 - len(d.events))
        out.append([
            d.day, *[str(int(x)) for x in ev[:5]], str(int(d.missing_events)),
            str(int(d.total_events)), *[_f4(x) for x in d.rates[:5]], _f4s(d.rho),
        ])
    return list(SCAN_DAY_EVENT_HEADERS), out


# ---- 9. 手动自测入口（python -m core.market_stage [--scan]） ----------------
def _main(argv: list[str] | None = None) -> int:
    import sys

    from core.screen_query import data_signature, load_base, open_ro

    args = list(sys.argv[1:] if argv is None else argv)
    db = "data/rating.db"
    conn = open_ro(db)
    try:
        base = load_base(conn, data_signature(conn))
        tier = build_tier_snapshot(conn, base)
        print(f"[市值分档] {tier.snapshot_date} · 池 {tier.pool_size} · 五档 {tier.tier_n} · "
              f"缺市值 {tier.missing}")
        stage = compute_stage(conn, base, tier)
        print(f"[阶段] M={stage.params['m']} N={stage.params['n']} 阈值={stage.params['threshold']} "
              f"判定期 {stage.judge_dates[0]}~{stage.judge_dates[-1]} · "
              f"用时 {stage.elapsed:.2f}s（日级 {stage.feature_elapsed:.2f}s / "
              f"引擎 {stage.engine_elapsed:.2f}s）")
        last = stage.daily_rows[-1]
        verdict = stage_verdict(last, stage.params["threshold"])
        print(f"[阶段卡] {last.date} REB20={last.rebound20:.4f}% DD20={last.dd20:.4f}% "
              f"R_t={last.ret_med:.4f}% B_down={last.down_share:.2f}% -> {verdict.label}")
        print(f"[扫描期特征] {stage.scan_features.as_dict()}")
        if "--scan" in args:
            elapsed = compute_scan_baseline(
                conn, base, tier, daily_raw=None,
                on_progress=lambda p: None,
                stage_result=stage,
            )
            print(f"[扫描级基线] 20 次 · 用时 {elapsed.elapsed:.2f}s · "
                  f"复用扫描 {elapsed.params.get('reused_scans')}")
            for row in elapsed.scans:
                print(f"  k={row.k:02d} M={row.m:02d} N={row.n:02d} "
                      f"REB_start={row.reb_start:.4f} 微/超={row.ratio:.4f} rho={row.rho:+.4f}")
        if "--nsens" in args:
            nsens = compute_n_sensitivity(
                conn, base, tier, threshold=DEFAULT_THRESHOLD,
                stage_result=stage, on_progress=lambda p: None,
            )
            print(f"[N 敏感性] 固定 M={nsens.m} · N={nsens.n_values} · "
                  f"复用 N={nsens.params.get('reused_ns')} · 用时 {nsens.elapsed:.2f}s · "
                  f"判定日 {nsens.judge_dates[0]}~{nsens.judge_dates[-1]}")
            _h, ns_rows = nsens_csv_table(nsens.rows)
            for row in ns_rows:
                print("  " + ",".join(row))
        k_arg = 0
        for i, a in enumerate(args):
            if a == "--k" and i + 1 < len(args):
                k_arg = int(args[i + 1])
        if k_arg:
            det = compute_scan_hits(
                conn, base, tier, k_arg, from_stage=stage,
                on_progress=lambda p: None,
            )
            print(f"[第 {det.k} 次扫描命中明细] M={det.m} N={det.n} "
                  f"{det.first}~{det.last} · 命中 {det.hit_total} 只 · 事件 {det.event_total} · "
                  f"复用={det.reused} · 用时 {det.elapsed:.2f}s")
            print(f"  五档+缺市值：{det.tier_counts}")
            for r in det.rows[:5]:
                print(f"  {r.code} {r.name} {r.tier} amp={r.amp} brk={r.brk_date} "
                      f"first={r.first_date} hits={r.day_hits}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())

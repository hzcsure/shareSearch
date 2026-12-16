"""突破判定引擎：分块取数 → 紧凑装填 → 每股单遍单调队列 → 归并 → 结果。

三条不可动摇的约定（写错任何一条都不会报错，只会给出「看起来正常」的错结果）：

1. **窗口不含判定日**。判据是 `close(d) > max(close over 前 N 个交易日)`。
   若把 `d` 自己放进窗口，则 `close(d) ≤ max(...)` 恒成立，命中恒为 0。
   实现上的保证是「**先判定、后压栈**」：读一行先拿它跟队列比，再把自己压入队列。
2. **窗口按市场交易日，不按该股前 N 行**。停牌日在 `fact_daily` 里整行缺失，
   于是 `cnt < N` ——「样本不足」这个标记才成立。若按该股前 N 行，停牌不产生
   缺口、`cnt ≡ N`，标记永远触发不了，且窗口会被悄悄往前推。
3. **前复权只在判定时乘因子、不除基准**。`c·f(d) > max(c·f(w))` 两边同除基准
   会约掉，所以基准只影响展示数字；但展示必须统一到同一基准，否则同一张表里
   20 只票的价格不可比。

内存：只用 `array('i') / array('d')`，每行 20 字节。最坏档（M=250,N=250，
273 万行）约 55MB；若换成 `read_daily()` 的 dict 行（>400B/行）会到 1GB 级。
`array('d')` 不接受 `None`，因此 NULL 一律存 `0.0` 哨兵并单独计数。
"""
from __future__ import annotations

import math
import time
from array import array
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

from core.applog import get_logger
from core.screen_agg import IndustryStats, build_stats
from core.screen_query import (
    AGG_FIRST,
    AGG_STRONG,
    DIR_HIGH,
    ScreenCondition,
    ScreenError,
    ScreenMeta,
    fetch_display_rows,
    iter_blocks,
    load_industry_map,
)

log = get_logger("screen")

# 判定阶段的取消/进度检查间隔（只）。取 400 是为了让「取消 ≤1.5s」成立：
# 实测单只 0.2–0.4ms，400 只约 0.1s。
CHECK_EVERY = 400


class _Acc:
    """一只票的紧凑序列。三个等长数组按下标对齐，避免逐行造对象。"""

    __slots__ = ("idx", "close", "fac")

    def __init__(self) -> None:
        self.idx = array("i")
        self.close = array("d")
        self.fac = array("d")

    def __len__(self) -> int:
        return len(self.idx)


@dataclass
class ScreenHit:
    """结果表的一行。字段与 `ui/screen_page.py` 的列定义一一对应。"""

    code: str = ""
    name: str = ""
    price: float | None = None          # 判定价（已前复权到基准日）
    pct: float | None = None            # 判定日涨跌幅
    direction: str = DIR_HIGH
    brk_date: str = ""
    amp: float | None = None            # 突破幅度 %
    ref: float | None = None            # 前 N 日最高/最低收盘（同基准）
    vol: float | None = None            # 手（原始单位，展示层换算）
    amount: float | None = None         # 千元
    l1_code: str = ""
    l1_name: str = ""
    l2_code: str = ""
    l2_name: str = ""
    samples: int = 0                    # 窗口内该股有效行数
    sample_pct: float = 0.0
    small: bool = False
    brk_gap: int = 0                    # 距最新判定日多少个交易日
    first_brk_date: str = ""            # 区间内**首次**突破日（可能与 brk_date 不同）
    first_price: float | None = None    # 首次突破日收盘（已前复权到基准日）
    since_first: float | None = None    # 首次突破日 → 最新可得收盘 的涨跌幅 %
    diff_first: float | None = None     # 首次突破日 → 最新可得收盘 的差额（元，同前复权口径）
    day_hits: int = 0                   # 该股在区间内命中的判定日数
    src: str = "hist"                   # hist / live
    base_factor: float = 0.0

    @property
    def direction_label(self) -> str:
        return "新高" if self.direction == DIR_HIGH else "新低"


@dataclass
class ScreenProgress:
    """进度回调的载荷。分母固定是**交易日数**（取数）+ 只数（判定）。"""

    phase: str = "scan"          # scan / judge
    done: int = 0
    total: int = 0
    elapsed: float = 0.0
    rows: int = 0


@dataclass
class ScreenResult:
    hits: list[ScreenHit] = field(default_factory=list)
    cond: ScreenCondition | None = None
    meta: ScreenMeta | None = None
    elapsed: float = 0.0
    scanned_days: int = 0
    scanned_rows: int = 0
    null_rows: int = 0
    day_hits: int = 0
    small_count: int = 0
    stages: dict[str, float] = field(default_factory=dict)
    live_note: str = ""
    #: 筛选前刷新实时快照的耗时（秒，含取数 + 落库）。0 表示没走刷新。
    #: **不计入** `elapsed`（那是引擎自身的扫描 + 判定），界面分开显示，
    #: 否则「用时」会突然从 8.6s 变成 13s 而看不出是哪一段变慢。
    quote_refresh: float = 0.0
    cached: bool = False
    # 行业统计（一级 + 二级）。挂在结果上随缓存复用，**不要**在过滤时重算。
    ind_stats: IndustryStats | None = None
    # 全部命中日（不是归并后的每票一行）。只给校验脚本与「命中次数」列用：
    # 用 `hits` 做集合比对会漏掉同一只票的其他判定日，实测差 430 个。
    day_hit_set: set[tuple[str, str]] = field(default_factory=set)

    @property
    def count(self) -> int:
        return len(self.hits)


def _advance(dq: deque, val: float, di: int, high: bool) -> None:
    """维持单调性后压栈。新高要递减队列（队首是最大），新低要递增。"""
    if high:
        while dq and dq[-1][1] <= val:
            dq.pop()
    else:
        while dq and dq[-1][1] >= val:
            dq.pop()
    dq.append((di, val))


def run_screen(
    conn,
    cond: ScreenCondition,
    meta: ScreenMeta,
    live=None,
    on_progress: Callable[[ScreenProgress], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    imap=None,
    with_stats: bool = True,
) -> ScreenResult:
    """跑一次筛选。纯计算，不碰界面、不写库。

    Args:
        live: `core.screen_live.LiveContext`；`None` 或 `usable=False` 表示纯历史。
        on_progress: 进度回调（取数按交易日、判定按只数）。
        should_cancel: 返回 True 时尽快退出；已收集的部分结果不返回（抛 E04）。
        imap: 预先读好的 `IndustryMap`；不传则在本函数内按基准日读一次（约 35ms）。
        with_stats: 是否计算行业统计。离线只关心命中集合时可关掉省 35ms。
    """
    cond.check()
    t0 = time.perf_counter()
    stages: dict[str, float] = {}
    cancelled = should_cancel or (lambda: False)

    date_idx = {d: i for i, d in enumerate(meta.calendar)}
    judge_set = set(meta.judge_idx)
    n = int(cond.n_days)
    high = cond.direction == DIR_HIGH
    k = int(cond.first_break_k)
    judge_first = meta.judge_idx[0]
    pre_lo = judge_first - k if k > 0 else judge_first
    pre_set: set[int] = set()
    if k > 0:
        pre_set = set(range(max(meta.scan_from, pre_lo), judge_first))

    # ---- 1. 取数 + 装填 ---------------------------------------------------
    series: dict[str, _Acc] = {}
    scanned_rows = 0
    blocks = meta.block_ranges()
    total_blocks = len(blocks)
    for bi, (lo, hi, rows) in enumerate(iter_blocks(conn, meta), start=1):
        if cancelled():
            raise ScreenError("E04", f"已取消（取数阶段，第 {bi}/{total_blocks} 块）")
        for code, day, close, fac in rows:
            if code in meta.delisted:
                continue
            di = date_idx.get(day)
            if di is None:          # 日历外（理论上不会发生），跳过而不是崩
                continue
            acc = series.get(code)
            if acc is None:
                acc = series[code] = _Acc()
            acc.idx.append(di)
            # array('d') 不收 None：缺失一律 0.0 哨兵，判定时显式跳过
            acc.close.append(float(close) if close is not None else 0.0)
            acc.fac.append(float(fac) if fac is not None else 0.0)
            scanned_rows += 1
        if on_progress is not None:
            on_progress(ScreenProgress(
                phase="scan", done=bi, total=total_blocks,
                elapsed=time.perf_counter() - t0, rows=scanned_rows,
            ))
    stages["fetch"] = time.perf_counter() - t0

    # ---- 2. 实时 bar 注入（只在尾部追加一天，不补中间缺日）----------------
    live_bars: dict[str, object] = {}
    if live is not None and getattr(live, "usable", False) and meta.live_date:
        live_di = len(meta.calendar) - 1
        for code, bar in getattr(live, "bars", {}).items():
            if code in meta.delisted or not getattr(bar, "price", 0):
                continue
            acc = series.get(code)
            if acc is None:
                acc = series[code] = _Acc()
                base_f = 1.0
            else:
                # 库内最后一天的因子就是快照日的因子（两者之间没有除权日）
                base_f = 0.0
                for j in range(len(acc) - 1, -1, -1):
                    if acc.fac[j] > 0:
                        base_f = acc.fac[j]
                        break
                base_f = base_f or 1.0
            acc.idx.append(live_di)
            acc.close.append(float(bar.price))
            acc.fac.append(base_f)
            live_bars[code] = bar
        stages["live"] = time.perf_counter() - stages["fetch"]

    # ---- 3. 逐股判定（单遍单调队列）--------------------------------------
    t_judge = time.perf_counter()
    raw: dict[str, list[tuple[int, float, float, int]]] = {}
    null_rows = 0
    total_codes = len(series)
    for ci, (code, acc) in enumerate(series.items(), start=1):
        if ci % CHECK_EVERY == 0:
            if cancelled():
                raise ScreenError("E04", f"已取消（判定阶段，第 {ci}/{total_codes} 只）")
            if on_progress is not None:
                on_progress(ScreenProgress(
                    phase="judge", done=ci, total=total_codes,
                    elapsed=time.perf_counter() - t0, rows=scanned_rows,
                ))
        dq: deque[tuple[int, float]] = deque()
        rq: deque[int] = deque()
        hits: list[tuple[int, float, float, int]] = []
        pre_hit = False
        idxs, closes, facs = acc.idx, acc.close, acc.fac
        for j in range(len(idxs)):
            di = idxs[j]
            c = closes[j]
            f = facs[j]
            wlo = di - n
            while dq and dq[0][0] < wlo:
                dq.popleft()
            while rq and rq[0] < wlo:
                rq.popleft()
            usable = c > 0 and f > 0
            if not usable:
                null_rows += 1
            elif dq and (di in judge_set or di in pre_set):
                val = c * f
                top = dq[0][1]
                ok = val > top if high else val < top
                if ok:
                    if di in judge_set:
                        hits.append((di, val, top, len(rq)))
                    else:
                        pre_hit = True
            if usable:
                _advance(dq, c * f, di, high)
            rq.append(di)
        if hits and not pre_hit:
            raw[code] = hits
    stages["judge"] = time.perf_counter() - t_judge

    # ---- 4. 归并与筛选 ---------------------------------------------------
    t_merge = time.perf_counter()
    day_hit_set = {
        (code, meta.calendar[h[0]]) for code, hs in raw.items() for h in hs
    }
    n_min = math.ceil(n * max(0, int(cond.min_samples_pct)) / 100.0)
    picked: list[tuple[str, tuple[int, float, float, int], int, tuple[int, float, float, int]]] = []
    small_count = 0
    for code, hits in raw.items():
        first = min(hits, key=lambda h: h[0])
        if cond.agg_mode == AGG_FIRST:
            item = first
        elif cond.agg_mode == AGG_STRONG:
            item = max(hits, key=lambda h: _amp(h, high))
        else:
            item = max(hits, key=lambda h: h[0])
        small = item[3] < n_min
        if small:
            small_count += 1
            if cond.exclude_small:
                continue
        picked.append((code, item, len(hits), first))
    stages["merge"] = time.perf_counter() - t_merge

    # ---- 4.5 行业映射（基准日口径）----------------------------------------
    # 命中统计的分子与分母必须共用这一份映射，否则会算出「命中 3 / 池 2」。
    # 映射按**基准日**取，而不是突破日：表格里「一级行业」列也随之统一到基准日
    # （实测当期只差 1–2 只，全部是停牌缺行，没有一只是申万换行业）。
    if imap is None and with_stats:
        # 实时追加日在 fact_daily 里没有行，映射必须落回库内截止日，
        # 否则整张表都会变成「未分类」。
        map_date = meta.base_date if meta.base_date <= meta.data_end else meta.data_end
        if meta.pool_codes:
            t_map = time.perf_counter()
            imap = load_industry_map(conn, map_date, meta.pool_codes)
            stages["industry"] = time.perf_counter() - t_map
        else:
            log.warning("ScreenMeta 缺少 pool_codes，跳过行业统计：请改用 build_meta()")

    # ---- 5. 展示字段 ------------------------------------------------------
    need = [(code, meta.calendar[item[0]]) for code, item, _d, _f in picked]
    display = fetch_display_rows(conn, need) if need else {}
    base_idx = meta.judge_idx[-1]
    hits_out: list[ScreenHit] = []
    for code, item, days, first in picked:
        di, val, top, cnt = item
        first_di, first_val = first[0], first[1]
        acc = series[code]
        # 基准因子：优先取基准日当行；该日停牌则回退到区间内最后一个非空因子
        base_f = 0.0
        last_val = 0.0
        for j in range(len(acc) - 1, -1, -1):
            if acc.fac[j] > 0:
                if base_f <= 0:
                    base_f = acc.fac[j]
                if last_val <= 0 and acc.close[j] > 0:
                    last_val = acc.close[j] * acc.fac[j]
            if acc.idx[j] == base_idx and acc.fac[j] > 0:
                base_f = acc.fac[j]
                break
        base_f = base_f or 1.0
        price = val / base_f
        ref = top / base_f
        amp = _amp(item, high) * 100.0
        info = display.get((code, meta.calendar[di]), {})
        # 表现列**固定以「区间内首次突破日」为起点**，与归并模式无关：
        # 用代表日（默认=最近一次）作起点时，新高方向恒 ≤0（代表日后再创新高就会
        # 产生新命中，代表日也就不是它了），那一列就变成「回撤幅度」而不是涨跌。
        since_first = None
        diff_first = None
        if last_val > 0 and first_val > 0:
            since_first = (last_val / first_val - 1.0) * 100.0
            diff_first = (last_val - first_val) / base_f
        bar = live_bars.get(code)
        is_live = bar is not None and di == len(meta.calendar) - 1
        pct = info.get("pct_chg")
        vol = info.get("vol")
        amount = info.get("amount")
        if is_live:
            pct = getattr(bar, "pct", None)
            # 单位统一到历史口径：量→手（快照是股），额→千元（快照是元）。
            # 否则同一列里历史行是「手」、实时行是「股」，差 100 倍且看不出来。
            vol = (getattr(bar, "volume", 0.0) or 0.0) / 100.0
            amount = (getattr(bar, "amount", 0.0) or 0.0) / 1000.0
        l1_code = (imap.l1_of(code) if imap is not None else info.get("l1_code", "")) or ""
        l2_code = (imap.l2_of(code) if imap is not None else "") or ""
        hits_out.append(ScreenHit(
            code=code,
            name=meta.names.get(code, ""),
            price=price,
            pct=pct,
            direction=cond.direction,
            brk_date=meta.calendar[di],
            amp=amp,
            ref=ref,
            vol=vol,
            amount=amount,
            l1_code=l1_code,
            l1_name=(imap.l1_label(l1_code) if imap is not None
                     else meta.l1_names.get(l1_code, "")),
            l2_code=l2_code,
            l2_name=(imap.l2_label(l2_code) if imap is not None else ""),
            samples=cnt,
            sample_pct=(cnt / n * 100.0) if n else 0.0,
            small=cnt < n_min,
            brk_gap=base_idx - di,
            first_brk_date=meta.calendar[first_di],
            first_price=first_val / base_f,
            since_first=since_first,
            diff_first=diff_first,
            day_hits=days,
            src="live" if is_live else "hist",
            base_factor=base_f,
        ))
    hits_out.sort(key=lambda h: (h.amp if h.amp is not None else -1e9), reverse=True)

    # ---- 6. 行业统计（一级 + 二级）----------------------------------------
    # 只在结果落地时算一次（实测 ≈0.1ms），挂在结果上随缓存复用。
    ind_stats = None
    if imap is not None:
        t_agg = time.perf_counter()
        ind_stats = build_stats(hits_out, day_hit_set, imap)
        stages["agg"] = time.perf_counter() - t_agg

    total = time.perf_counter() - t0
    log.info(
        "筛选完成 · %s · 命中 %s 只（样本不足 %s）· 扫 %s 行 · 用时 %.2fs",
        cond.label(), len(hits_out), small_count, scanned_rows, total,
    )
    return ScreenResult(
        hits=hits_out,
        cond=cond,
        meta=meta,
        elapsed=total,
        scanned_days=meta.scan_to - meta.scan_from + 1,
        scanned_rows=scanned_rows,
        null_rows=null_rows,
        day_hits=len(day_hit_set),
        small_count=small_count,
        stages=stages,
        live_note=getattr(live, "note", "") if live is not None else "",
        ind_stats=ind_stats,
        day_hit_set=day_hit_set,
    )


def _amp(item: tuple[int, float, float, int], high: bool) -> float:
    """突破幅度（小数，不是百分数）。新低用 (ref-price)/ref，正数表示「跌得够深」。"""
    val, ref = item[1], item[2]
    if ref <= 0:
        return 0.0
    return (val - ref) / ref if high else (ref - val) / ref

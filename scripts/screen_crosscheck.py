"""筛选页的离线恒等式校验（不依赖界面、不写库）。

跑法：`python scripts/screen_crosscheck.py`（可用任意装了标准库的解释器）。
每条都打印 PASS/FAIL；退出码 = 失败条数。

为什么要有这个脚本而不只靠页面自检：本页最危险的错误是「口径错了但结果看起来
完全正常」（窗口含判定日、按该股前 N 行、忘了乘复权因子）。这些都不会抛异常，
只能靠**另一套完全不同的实现**去对集合。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.screen_engine import run_screen  # noqa: E402
from core.screen_live import load_live  # noqa: E402
from core.screen_query import (  # noqa: E402
    AGG_FIRST,
    AGG_STRONG,
    DIR_HIGH,
    DIR_LOW,
    MIN_POOL,
    ScreenCondition,
    build_meta,
    data_signature,
    load_base,
    open_ro,
)

FAILED = 0
PASSED = 0


def check(name: str, got, expect) -> None:
    global FAILED, PASSED
    ok = got == expect
    if ok:
        PASSED += 1
    else:
        FAILED += 1
    print(f"{'PASS' if ok else 'FAIL'}  {name}: got={got!r} expect={expect!r}")


def near(name: str, got: float, expect: float, tol: float) -> None:
    check(name, abs(got - expect) <= tol, True)


# ---- 独立实现：逐票查询 + 朴素切片 max()（与引擎路径完全不同）----------
def brute(conn, meta, cond, include_judge: bool = False, adj: bool = True):
    """返回 {(code, date)}。

    Args:
        include_judge: True 时把判定日自己放进窗口（用于证明「含判定日必 0 命中」）。
        adj: False 时不做前复权（用于证明「复权会改变命中集合」）。
    """
    cal = meta.calendar
    idx_of = {d: i for i, d in enumerate(cal)}
    n = cond.n_days
    high = cond.direction == DIR_HIGH
    judge = set(meta.judge_idx)
    out: set[tuple[str, str]] = set()
    lo_date = cal[max(0, meta.scan_from)]
    hi_date = cal[meta.scan_to]
    codes = [r[0] for r in conn.execute("SELECT DISTINCT code FROM fact_daily")]
    for code in codes:
        if code in meta.delisted:
            continue
        rows = conn.execute(
            "SELECT trade_date, close, adj_factor FROM fact_daily "
            "WHERE code = ? AND trade_date BETWEEN ? AND ? ORDER BY trade_date",
            (code, lo_date, hi_date),
        ).fetchall()
        if not rows:
            continue
        seq = [(idx_of[d], c, f) for d, c, f in rows if d in idx_of]
        for k, (di, c, f) in enumerate(seq):
            if di not in judge or not c or not f:
                continue
            lo = di - n
            win = [
                (c2 * f2 if adj else c2)
                for d2, c2, f2 in seq
                if (lo <= d2 < di) or (include_judge and d2 == di)
                if c2 and f2
            ]
            if not win:
                continue
            v = c * f if adj else c
            if (high and v > max(win)) or (not high and v < min(win)):
                out.add((code, cal[di]))
    return out


def main() -> int:
    t0 = time.perf_counter()
    db = ROOT / "data" / "rating.db"
    conn = open_ro(db)
    sig = data_signature(conn)
    base = load_base(conn, sig)
    print(f"库 · {sig} · 池 {base.pool} · 退市 {len(base.delisted)}")
    live = load_live(ROOT / "data" / "quote.db", True, base.data_end)
    print(f"实时 · {live.state} · {live.note}")

    cond = ScreenCondition(direction=DIR_HIGH, m_days=10, n_days=60)
    meta = build_meta(base, cond)
    res = run_screen(conn, cond, meta)

    # I-12 池子与分母
    codes_in_fact = {r[0] for r in conn.execute("SELECT DISTINCT code FROM fact_daily")}
    check("I-12 池子 = 库内代码 − 退市", base.pool, len(codes_in_fact - base.delisted))

    # I-13 扫描天数 = M + N
    check("I-13 扫描天数 = M+N", meta.scan_to - meta.scan_from + 1, cond.m_days + cond.n_days)

    # I-14 |判定日集合| = M
    check("I-14 判定日数 = M", len(meta.judge_idx), cond.m_days)
    check("I-14 判定日连续", meta.judge_idx[-1] - meta.judge_idx[0] + 1, cond.m_days)

    # I-15 参数域：穷举边界 M+N ≤ 500
    worst = ScreenCondition(direction=DIR_HIGH, m_days=250, n_days=250)
    check("I-15 最坏扫描天数 ≤ 500", worst.scan_days, 500)
    check("I-15 M>N 被 validate 拒绝", bool(
        ScreenCondition(m_days=60, n_days=20).validate()), True)
    check("I-15 M=0 被 validate 拒绝", bool(ScreenCondition(m_days=0, n_days=20).validate()), True)

    # I-1 单调队列 == 暴力（逐集合；用 day_hit_set 而不是归并后的 hits ——
    # 后者每票只有一行，用它比会漏掉同一只票的其他判定日）
    t = time.perf_counter()
    b = brute(conn, meta, cond)
    mine = set(res.day_hit_set)
    print(f"    暴力复算 {len(b)} 次日 / {time.perf_counter()-t:.1f}s")
    check("I-1 引擎集合 == 暴力集合", mine == b, True)
    check("I-1 双向差为空", (len(mine - b), len(b - mine)), (0, 0))

    # I-10 命中数 == 独立复算的只数
    check("I-10 命中只数 == 暴力只数", res.count, len({c for c, _ in b}))

    # I-3 含判定日 → 恒 0
    b2 = brute(conn, meta, cond, include_judge=True)
    check("I-3 窗口含判定日时命中为 0", len(b2), 0)

    # I-4 严格不等：引擎里不存在 close == ref 的行
    bad = [h for h in res.hits if h.ref is not None and abs(h.price - h.ref) < 1e-9]
    check("I-4 平前高不命中（严格不等）", len(bad), 0)

    # I-2 新低：N=20，集合对称、且与新高日级不交
    cond_low = ScreenCondition(direction=DIR_LOW, m_days=10, n_days=60)
    meta_low = build_meta(base, cond_low)
    res_low = run_screen(conn, cond_low, meta_low)
    low = set(res_low.day_hit_set)
    check("I-2 新低非空", len(low) > 0, True)
    check("I-7 日级交集为空", len(mine & low), 0)
    check("I-7 区间级（按 code）重叠非空", len({c for c, _ in mine} & {c for c, _ in low}) > 0, True)

    # I-6 N=2 不空（M ≤ N，所以 N=2 时 M 最多 2）
    c2 = ScreenCondition(direction=DIR_HIGH, m_days=2, n_days=2)
    m2 = build_meta(base, c2)
    r2 = run_screen(conn, c2, m2)
    check("I-6 N=2 命中 > 0", r2.count > 0, True)

    # I-8 复权翻转：不复权 vs 前复权的集合存在差
    b_raw = brute(conn, meta, cond, adj=False)
    diff = len(mine ^ b_raw)
    print(f"    复权集合差：{diff} 个 (code,date)；前复权 {len(mine)} / 不复权 {len(b_raw)}")
    check("I-8 复权改变命中集合", diff > 0, True)

    # I-5 样本不足：cnt < N，且比例低于阈值
    small = [h for h in res.hits if h.small]
    check("I-5 存在样本不足标记", len(small) > 0, True)
    if small:
        h = small[0]
        check("I-5 样本不足的 cnt < N", h.samples < cond.n_days, True)
        check("I-5 样本比例 < 80%", h.sample_pct < 80.0, True)

    # I-11 三种归并模式的 code 集合相同
    sets = {}
    for mode in (AGG_FIRST, AGG_STRONG):
        cx = ScreenCondition(direction=DIR_HIGH, m_days=10, n_days=60, agg_mode=mode)
        rx = run_screen(conn, cx, build_meta(base, cx))
        sets[mode] = {h.code for h in rx.hits}
    check("I-11 首次/最强/最近 的只集合相同",
          sets[AGG_FIRST] == sets[AGG_STRONG] == {h.code for h in res.hits}, True)
    multi = [h for h in res.hits if h.day_hits > 1]
    check("I-11 存在多次突破的样本", len(multi) > 0, True)

    # I-9 实时：same_day 时与不勾选完全一致；usable 时每只票只多一根 bar
    if live.state == "same_day":
        c_live = ScreenCondition(direction=DIR_HIGH, m_days=10, n_days=60, include_live=True)
        m_live = build_meta(base, c_live, live_date="")   # same_day 不追加
        r_live = run_screen(conn, c_live, m_live, live)
        a = [(h.code, h.brk_date, round(h.amp or 0, 6)) for h in r_live.hits]
        b2 = [(h.code, h.brk_date, round(h.amp or 0, 6)) for h in res.hits]
        check("I-9 同日快照被忽略（结果逐行相同）", (len(a), a == b2), (len(b2), True))
    else:
        check("I-9 实时状态可判定", live.state in ("applied", "intraday", "stale_older",
                                                "no_snapshot", "same_day"), True)

    # I-16 退市排除：结果里没有 delist_date 非空的票
    check("I-16 结果不含退市股",
          len({h.code for h in res.hits} & base.delisted), 0)

    # I-17 表现列起点固定为「首次突破日」，与归并模式无关
    first_sig = {}
    for mode in (None, AGG_FIRST, AGG_STRONG):
        cx = ScreenCondition(direction=DIR_HIGH, m_days=10, n_days=60,
                             **({} if mode is None else {"agg_mode": mode}))
        rx = run_screen(conn, cx, build_meta(base, cx))
        first_sig[mode] = {h.code: (h.first_brk_date, round(h.since_first or 0, 6),
                                    round(h.diff_first or 0, 4)) for h in rx.hits}
        if mode == AGG_FIRST:
            check("I-17 首次模式下 首次突破日 == 突破日",
                  all(h.first_brk_date == h.brk_date for h in rx.hits), True)
        if mode == AGG_FIRST:
            check("I-17 首次模式下新高仍存在正收益（符号未被锁死）",
                  any((h.since_first or 0) > 0 for h in rx.hits), True)
    check("I-17 三种归并模式的表现列逐只一致",
          first_sig[None] == first_sig[AGG_FIRST] == first_sig[AGG_STRONG], True)

    # I-18 差额与涨跌幅线性自洽：diff == since/100 × 首次突破价
    bad = [h.code for h in res.hits
           if h.since_first is not None and h.first_price is not None
           and abs(h.diff_first - h.since_first / 100.0 * h.first_price) > 1e-4]
    check("I-18 差额 == 涨跌幅 × 首次突破价（容差 1e-4）", len(bad), 0)

    # I-19 表现列与独立复算一致（抽 25 只，走另一条查询路径）
    sample = res.hits[::max(1, len(res.hits) // 25)][:25]
    mismatch = []
    for h in sample:
        r1 = conn.execute("SELECT close, adj_factor FROM fact_daily WHERE code=? AND trade_date=?",
                          (h.code, h.first_brk_date)).fetchone()
        r2 = conn.execute("SELECT trade_date, close, adj_factor FROM fact_daily WHERE code=? "
                          "ORDER BY trade_date DESC LIMIT 1", (h.code,)).fetchone()
        rb = conn.execute("SELECT adj_factor FROM fact_daily WHERE code=? AND trade_date=?",
                          (h.code, meta.base_date)).fetchone()
        bf = (rb[0] if rb and rb[0] else r2[2]) or 1.0
        p0 = r1[0] * r1[1] / bf
        p1 = r2[1] * r2[2] / bf
        if abs((p1 / p0 - 1) * 100 - (h.since_first or 0)) > 0.01:
            mismatch.append((h.code, round((p1 / p0 - 1) * 100, 2), round(h.since_first or 0, 2)))
    check("I-19 表现列独立复算一致（25 只，容差 0.01%）", mismatch, [])

    # ---- 行业统计恒等式（docs/23 §7）--------------------------------------
    for rx in (res, res_low):
        tag = "新高" if rx.cond.direction == DIR_HIGH else "新低"
        st = rx.ind_stats
        check(f"I-20 行业统计已生成（{tag}）", st is not None and st.total_hits == rx.count, True)
        if st is None:
            continue
        check(f"I-20 Σ一级命中只数 == 结果只数（{tag}）",
              sum(s.hit for s in st.l1), rx.count)
        check(f"I-21 Σ二级命中只数 == 结果只数（{tag}）",
              sum(s.hit for v in st.l2.values() for s in v), rx.count)
        over = [(s.name, s.hit, s.pool) for s in st.l1 if s.hit > s.pool]
        over += [(s.name, s.hit, s.pool) for v in st.l2.values() for s in v if s.hit > s.pool]
        check(f"I-22 每个行业 命中 ≤ 池（{tag}）", over, [])
        check(f"I-23 Σ一级命中次数 == day_hits（{tag}）",
              sum(s.times for s in st.l1), rx.day_hits)
        bad_rate = [s.name for s in st.l1
                    if s.rate is not None and abs(s.rate - s.hit / s.pool) > 1e-9]
        check(f"I-22 一级命中率 == 命中/池（{tag}）", bad_rate, [])
        bad_small = [s.name for v in st.l2.values() for s in v
                     if s.pool < MIN_POOL and s.rate is not None]
        check(f"I-22 小池二级不给命中率（{tag}）", bad_small, [])
        has_unc = any(s.uncategorized for s in st.l1)
        check(f"I-25 未分类恒在最后（{tag}）",
              (not has_unc) or st.l1[-1].uncategorized, True)
        # 一级行业的「结构占比」合计 == 100%（四舍五入误差不计，按浮点和校验）
        if st.total_hits:
            near(f"I-26 结构占比合计 == 1（{tag}）",
                 sum(s.share or 0 for s in st.l1), 1.0, 1e-9)

    # I-24 一级行业取的是**基准日**口径（抽 20 只，直接查库比对）
    st_high = res.ind_stats
    bad_l1 = []
    if st_high is not None:
        sample = res.hits[::max(1, len(res.hits) // 20)][:20]
        for h in sample:
            row = conn.execute(
                "SELECT l1_code FROM fact_daily WHERE code = ? AND trade_date = ?",
                (h.code, meta.base_date),
            ).fetchone()
            if row is None:      # 基准日停牌 → 走的是回退口径，不在这里判
                continue
            if (row[0] or "") != (h.l1_code or ""):
                bad_l1.append((h.code, row[0], h.l1_code))
    check("I-24 一级行业取基准日口径（20 只）", bad_l1, [])

    # 性能落回档位（只打印，不做硬断言 —— 同机波动 ±30%）
    print(f"    性能 · 扫 {res.scanned_days} 天 / {res.scanned_rows} 行 / {res.elapsed:.2f}s")
    print(f"    命中 {res.count} 只 · 次日 {res.day_hits} · 样本不足 {res.small_count}")

    conn.close()
    print(f"\n结果：{PASSED} 通过 / {FAILED} 失败 · 总 {time.perf_counter()-t0:.1f}s")
    return FAILED


if __name__ == "__main__":
    sys.exit(1 if main() else 0)

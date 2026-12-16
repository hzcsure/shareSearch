"""申万实时快照口径交叉校验：涨跌幅 / 停牌 / 涨跌停。

维护这个页面时最容易被改错的是"涨跌停幅度 r"这条口径 —— 它同时取决于**板块**
和**是否风险警示**，而两者的优先级一旦搞反或规则过期，家数就会静默偏移几十只
（不是抛异常，而是显示一个看起来合理的错数）。本脚本用源端数据自己证伪口径。

判据不是"价格正好等于某档限价"（低价股一分钱舍入就能撞上，噪声太大），而是
**越界**：若一只股票被判成交在涨停/跌停，它的涨跌幅必须落在 `±(r + 一分钱对应
的百分点)` 之内。越界即"标注与它自己的涨跌幅自相矛盾"，与口径谁对无关。

容差必须**与价格量级挂钩**：`tol = 100 × 0.01 / 昨收`。4.07 元的票一分钱是
0.246pp，固定 0.05pp 会把它误杀成"不是涨停"（实测有 9 只 4–6 元低价股涨停
落在 10.07%–10.09%）。

用法：
    python scripts/quote_crosscheck.py              # 联网：全市场交叉校验
    python scripts/quote_crosscheck.py --offline     # 离线：构造用例（不联网）

两处刻意的独立实现：
1. 抓取与解析**自己做**，不调 `core.quote.QuoteClient`/`parse_sina_text` —— 那是
   被测对象；同一份返回体再喂 `core.quote` 解析一次，两边逐只对拍（零价格漂移）。
2. 涨跌停判定**自己算**（`board_ratio` + `limit_ok`），只把 `core.quote` 的
   `is_limit_up/is_limit_down` 当"被测结果"引用。
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

from core import applog  # noqa: E402

applog.setup_logging(level="ERROR", log_dir="", console=True)

from core import quote as CQ  # noqa: E402
from core.swmap import get_map  # noqa: E402

SINA_URL = "https://hq.sinajs.cn/list="
SINA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Referer": "https://finance.sina.com.cn",
}
BATCH_SIZE = 500
BATCH_INTERVAL = 0.12
#: 已废弃的「名称含 ST → 5%」口径（docs/17 §3.4 旧文）。保留只为回归对照：
#: 用它可以随时复现"为什么这条口径必须删"的证据，不要再拿它做判定。
ST_RATIO = 0.05
_HQ_RE = re.compile(r'var\s+hq_str_([a-z]{2}\d{6})="([^"]*)"')
_MAIN_BOARD, _GEM, _STAR, _BSE = "主板", "创业板", "科创板", "北交所"
#: 板块 → 涨跌停幅度（与 `core.quote.BOARD_RATIOS` 同源，但独立写一份：本脚本是
#: 判据方，不能从被测对象取常量，否则口径改错了会一起改错、校验就失去意义）。
BOARD_RATIO_OF_BOARD: dict[str, float] = {
    _MAIN_BOARD: 0.10, _GEM: 0.20, _STAR: 0.20, _BSE: 0.30,
}


# ---------------------------------------------------------------- 独立实现
def _num(text: str) -> float | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def board_of(code: str) -> str:
    digits = "".join(ch for ch in str(code) if ch.isdigit())
    if digits.startswith("688"):
        return _STAR
    if digits.startswith("30"):
        return _GEM
    if digits.startswith(("8", "4", "920")):
        return _BSE
    return _MAIN_BOARD


def board_ratio(code: str) -> float:
    """只按板块取 r（不看 ST）。"""
    board = board_of(code)
    if board in (_GEM, _STAR):
        return 0.20
    if board == _BSE:
        return 0.30
    return 0.10


def is_st(name: str) -> bool:
    return "ST" in str(name or "").upper()


def tol_pct(pre_close: float | None) -> float:
    """一分钱价格变动对应多少个百分点 —— 容差必须按价位缩放。"""
    return 100.0 * 0.01 / pre_close if pre_close and pre_close > 0 else 0.0


def limit_ok(pct: float | None, ratio: float, pre_close: float | None) -> bool:
    """涨跌幅是否落在 `±(r + 一分钱容差)` 内。不满足 = 不可能处于涨跌停。"""
    if pct is None:
        return True
    return abs(pct) <= ratio * 100.0 + tol_pct(pre_close)


def my_state(payload: str) -> tuple[str, float | None, float | None, float | None]:
    """独立复刻三态判定（先无效、再停牌、剩下有效）。"""
    if not str(payload or "").strip():
        return "invalid", None, None, None
    parts = payload.split(",")
    if len(parts) < 33:
        return "invalid", None, None, None
    pre_close, price = _num(parts[2]), _num(parts[3])
    volume, status = _num(parts[8]), parts[32].strip()
    if pre_close is None or pre_close <= 0 or price is None:
        return "invalid", None, price, pre_close
    if status in ("02", "03") or price == 0 or (price == pre_close and not volume):
        return "suspended", None, price, pre_close
    return "valid", (price - pre_close) / pre_close * 100.0, price, pre_close


def fetch_all(codes: list[str]) -> dict[str, str]:
    """自己拉全市场，返回 `{6位代码: 引号内原文}`。"""
    session = requests.Session()
    raw: dict[str, str] = {}
    for start in range(0, len(codes), BATCH_SIZE):
        batch = codes[start:start + BATCH_SIZE]
        resp = session.get(
            SINA_URL + ",".join(CQ.to_symbol(code) for code in batch),
            headers=SINA_HEADERS,
            timeout=10,
        )
        resp.raise_for_status()
        resp.encoding = "gbk"
        for match in _HQ_RE.finditer(resp.text):
            raw[match.group(1)[2:]] = match.group(2)
        time.sleep(BATCH_INTERVAL)
    return raw


# ---------------------------------------------------------------- 联网校验
def run_live() -> int:
    sw = get_map()
    codes = [code for code, _name in sw.stock_options()]
    started = time.perf_counter()
    raw = fetch_all(codes)
    print(f"拉取 {len(raw)}/{len(codes)} 只 · {time.perf_counter() - started:.2f}s")

    text = "\n".join(f'var hq_str_{CQ.to_symbol(symbol)}="{payload}";'
                     for symbol, payload in raw.items())
    core_quotes = {q.code: q for q in CQ.parse_sina_text(text).values()}
    mine = {code: my_state(raw.get(code, "")) for code in codes}

    # ---- 1) 同一份字节双解析器对拍
    bad_state = [c for c in codes if (core_quotes.get(c).status if core_quotes.get(c) else None) != mine[c][0]]
    max_pct, max_pct_code = 0.0, ""
    for code in codes:
        state, pct, _price, _pre = mine[code]
        quote = core_quotes.get(code)
        if state != "valid" or quote is None or quote.pct is None:
            continue
        diff = abs((pct or 0.0) - quote.pct)
        if diff > max_pct:
            max_pct, max_pct_code = diff, code
    print(f"[对拍] 三态不一致 {len(bad_state)} 只 {bad_state[:3]} · "
          f"VALID 涨跌幅最大差 {max_pct:.12f}% @ {max_pct_code or '-'}")

    # ---- 2) 板块 × ST 分组：实测 |pct| 上界
    groups: dict[tuple[str, bool], list[float]] = {}
    for code in codes:
        state, pct, _price, _pre = mine[code]
        quote = core_quotes.get(code)
        if state != "valid" or quote is None:
            continue
        groups.setdefault((board_of(code), is_st(quote.name)), []).append(abs(pct or 0.0))
    print("\n[分组] 板块 × ST 的 |涨跌幅| 上界（上界即该组实际适用幅度的硬证据）")
    print(f"  {'板块':<6}{'ST':<4}{'只数':>6}{'最大|pct|':>10}{'仅板块口径 r':>14}")
    for key in sorted(groups, key=lambda k: (k[0], not k[1])):
        values = groups[key]
        board = key[0]
        ratio = BOARD_RATIO_OF_BOARD[board]
        print(f"  {board:<6}{'是' if key[1] else '否':<4}{len(values):>6}"
              f"{max(values):>9.2f}%{ratio:>13.0%}")

    # ---- 3) 两种口径下的涨跌停家数与"自相矛盾"只数
    print("\n[口径对比] 容差 = 一分钱对应百分点（按昨收缩放）")
    for label, use_st in (("旧口径 ST 5%（已废弃）", True), ("现行：只看板块", False)):
        up = down = bad_up = bad_down = 0
        details: list[tuple] = []
        for code in codes:
            state, pct, price, pre_close = mine[code]
            quote = core_quotes.get(code)
            if state != "valid" or quote is None or pct is None:
                continue
            ratio = ST_RATIO if (use_st and is_st(quote.name)) else board_ratio(code)
            up_hit = price >= round(pre_close * (1 + ratio), 2)
            down_hit = price <= round(pre_close * (1 - ratio), 2)
            up += up_hit
            down += down_hit
            ok = limit_ok(pct, ratio, pre_close)
            if up_hit and not ok:
                bad_up += 1
                details.append((code, quote.name, pct, ratio, pre_close))
            if down_hit and not ok:
                bad_down += 1
                details.append((code, quote.name, pct, ratio, pre_close))
        print(f"  {label:<20} 涨停 {up:>4} / 跌停 {down:>4} · "
              f"自相矛盾 {bad_up + bad_down:>3} 只（涨停 {bad_up} / 跌停 {bad_down}）")
        if details:
            for code, name, pct, ratio, pre_close in sorted(details, key=lambda d: d[2])[:10]:
                print(f"      {code} {name:<10} pct={pct:+7.2f}%  r={ratio:.0%}  "
                      f"昨收={pre_close}  一分钱容差={tol_pct(pre_close):.2f}pp  ← 越过 r {abs(pct) - ratio * 100:.1f}pp")

    # ---- 4) core 自己的口径（对照，不参与判定）
    up_pct = Counter()
    for code in codes:
        quote = core_quotes.get(code)
        if quote is None or quote.status != CQ.VALID:
            continue
        if quote.is_limit_up:
            up_pct[is_st(quote.name)] += 1
    total_up = sum(up_pct.values())
    total_down = sum(1 for q in core_quotes.values() if q.status == CQ.VALID and q.is_limit_down)
    print(f"\n[core 口径] 涨停 {total_up}（其中 ST {up_pct[True]}）/ 跌停 {total_down}")
    print(f"[停牌] {sum(1 for q in core_quotes.values() if q.status == CQ.SUSPENDED)} 只 · "
          f"[无效] {sum(1 for q in core_quotes.values() if q.status == CQ.INVALID)} 只")
    return 0


# ---------------------------------------------------------------- 离线用例
def _payload(name: str, pre_close: float, price: float, volume: int,
             status: str = "00") -> str:
    parts = [name, f"{pre_close:.2f}", f"{pre_close:.2f}", f"{price:.2f}",
             f"{max(price, pre_close):.2f}", f"{min(price, pre_close):.2f}",
             "0.00", "0.00", str(volume), "0.00"]
    parts += [""] * 20
    parts += ["2026-12-07", "13:00:00", status, ""]
    return ",".join(parts)


def run_offline() -> int:
    cases = []

    def add(label, factory, want):
        cases.append((label, factory, want))

    add("主板 昨收 10.00 → 涨/跌停价 11.00 / 9.00",
        lambda: CQ.parse_sina_payload("600000", _payload("浦发银行", 10.00, 10.50, 1000)),
        lambda q: q.up_limit == 11.00 and q.down_limit == 9.00)
    add("主板 现价 11.00 → 判涨停",
        lambda: CQ.parse_sina_payload("600000", _payload("浦发银行", 10.00, 11.00, 1000)),
        lambda q: q.is_limit_up and q.status_label == "涨停")
    add("主板 现价 10.99 → 不判涨停",
        lambda: CQ.parse_sina_payload("600000", _payload("浦发银行", 10.00, 10.99, 1000)),
        lambda q: not q.is_limit_up)
    # 低价股一分钱 = 0.246pp：|pct|=10.07% 是合法涨停，固定 0.05pp 容差会误杀
    add("低价股 昨日 4.07 / 现价 4.48（|pct|=10.07%）→ 判涨停且过自洽校验",
        lambda: CQ.parse_sina_payload("600001", _payload("低价股", 4.07, 4.48, 1000)),
        lambda q: q.is_limit_up and q.up_limit == 4.48
        and limit_ok(q.pct, q.ratio, q.pre_close))
    add("低价股 昨日 4.07 / 现价 4.48 用固定 0.05pp 容差会被误杀（反向证明）",
        lambda: CQ.parse_sina_payload("600001", _payload("低价股", 4.07, 4.48, 1000)),
        lambda q: abs(q.pct) > q.ratio * 100 + 0.05
        and abs(q.pct) <= q.ratio * 100 + tol_pct(q.pre_close))
    add("低价股 昨日 4.07 / 现价 4.47 → 不判涨停",
        lambda: CQ.parse_sina_payload("600001", _payload("低价股", 4.07, 4.47, 1000)),
        lambda q: not q.is_limit_up)
    add("低价股 昨日 4.07 / 现价 3.66 → 判跌停且过自洽校验",
        lambda: CQ.parse_sina_payload("600001", _payload("低价股", 4.07, 3.66, 1000)),
        lambda q: q.is_limit_down and limit_ok(q.pct, q.ratio, q.pre_close))
    add("创业板 昨收 10.00 → 12.00 判涨停 / 11.99 不判",
        lambda: (CQ.parse_sina_payload("300750", _payload("宁德时代", 10.00, 12.00, 1000)),
                 CQ.parse_sina_payload("300750", _payload("宁德时代", 10.00, 11.99, 1000))),
        lambda t: t[0].is_limit_up and not t[1].is_limit_up)
    add("科创板 昨收 10.00 → 12.00 判涨停",
        lambda: CQ.parse_sina_payload("688981", _payload("中芯国际", 10.00, 12.00, 1000)),
        lambda q: q.ratio == 0.20 and q.is_limit_up)
    add("北交所 昨收 10.00 → 13.00 判涨停",
        lambda: CQ.parse_sina_payload("920008", _payload("北交某股", 10.00, 13.00, 1000)),
        lambda q: q.ratio == 0.30 and q.is_limit_up)
    add("ST 不降档：*ST 科创 688496 按 20%（涨停价 0.70，不是 0.61）",
        lambda: CQ.parse_sina_payload("688496", _payload("*ST清越", 0.58, 0.70, 100000)),
        lambda q: q.ratio == 0.20 and q.up_limit == 0.70 and q.is_limit_up)
    add("ST 不降档：*ST 主板 600053 昨收 5.75 / 现价 6.33（+10.09%）→ 按 10% 判涨停",
        lambda: CQ.parse_sina_payload("600053", _payload("*ST九鼎", 5.75, 6.33, 1000)),
        lambda q: q.ratio == 0.10 and q.is_limit_up)
    add("停牌：现价==昨收 且 量 0 → pct None（不是 0.00%）",
        lambda: CQ.parse_sina_payload("688496", _payload("*ST清越", 0.58, 0.58, 0)),
        lambda q: q.status == CQ.SUSPENDED and q.pct is None)
    add("现价==昨收 但 量>0 → VALID 且 pct == 0.0",
        lambda: CQ.parse_sina_payload("688496", _payload("*ST清越", 0.58, 0.58, 1000)),
        lambda q: q.status == CQ.VALID and q.pct == 0.0)
    add("空串 → INVALID 且 pct None",
        lambda: CQ.parse_sina_payload("600000", ""),
        lambda q: q.status == CQ.INVALID and q.pct is None)
    add("昨收 0 → INVALID 且 pct None",
        lambda: CQ.parse_sina_payload("600000", _payload("浦发银行", 0.00, 10.00, 1000)),
        lambda q: q.status == CQ.INVALID and q.pct is None)

    add("平盘：现价==昨收 且 量>0 → VALID / pct 0，既不判涨停也不判跌停",
        lambda: CQ.parse_sina_payload("600000", _payload("浦发银行", 10.00, 10.00, 1000)),
        lambda q: q.status == CQ.VALID and q.pct == 0.0
        and not q.is_limit_up and not q.is_limit_down)

    # ---- 自洽兜底：价格越过按板块算出的限价、涨跌幅明显超出该档时不得判涨跌停。
    #      触发场景是**源端失真**（除权未调整 / 新股首日 / 脏数据），与口径对错无关。
    add("兜底：主板 昨收 10.00 / 现价 12.00（+20% 越过 10% 档）→ 不判涨停",
        lambda: CQ.parse_sina_payload("600000", _payload("除权失真", 10.00, 12.00, 1000)),
        lambda q: not q.is_limit_up)
    add("兜底：科创 昨收 10.00 / 现价 7.50（-25% 越过 20% 档）→ 不判跌停",
        lambda: CQ.parse_sina_payload("688981", _payload("除权失真", 10.00, 7.50, 1000)),
        lambda q: not q.is_limit_down)
    add("兜底边界：主板 昨收 2.00 / 现价 2.21（|pct|=10.50%，一分钱容差 0.50pp）→ 仍判涨停",
        lambda: CQ.parse_sina_payload("600001", _payload("低价股", 2.00, 2.21, 1000)),
        lambda q: q.is_limit_up)
    add("兜底边界：主板 昨收 2.00 / 现价 2.23（|pct|=11.50% 越过容差 1.0pp）→ 不判涨停",
        lambda: CQ.parse_sina_payload("600001", _payload("低价股", 2.00, 2.23, 1000)),
        lambda q: not q.is_limit_up)

    def report(items, tag):
        passed = 0
        for label, factory, want in items:
            try:
                got = factory()
                ok = bool(want(got))
            except Exception as exc:  # noqa: BLE001 —— 用例本身崩了也要报出来
                ok, got = False, f"EXC {exc!r}"
            passed += ok
            print(f"  {'OK  ' if ok else 'BAD '} [{tag}] {label}")
            if not ok:
                print(f"        got={got}")
        return passed

    print(f"[离线用例] 构造用例 {len(cases)} 条（不联网）")
    passed = report(cases, "用例")
    print(f"\n结果：{passed}/{len(cases)}")
    return 0 if passed == len(cases) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="申万实时快照口径交叉校验")
    parser.add_argument("--offline", action="store_true", help="只跑构造用例，不联网")
    args = parser.parse_args()
    return run_offline() if args.offline else run_live()


if __name__ == "__main__":
    sys.exit(main())

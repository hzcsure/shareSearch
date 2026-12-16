"""历史日线（Tushare `daily`）取数与加工：逐日全市场入库 + 不复权原值 + 前复权派生。

**数据来源只有一条**：按日拉全市场写进 `fact_daily`（`fetch_all()`，5 请求/日）。
页面上所有查询都读本地库，**0 请求**。单只 × 区间的联网查询（只发 1 个 `daily` 请求）
已按用户决策移除（理由见 `docs/13` §11）：一个 `daily` 请求拿不到 `adj_factor` 与 `total_mv`，
前复权收盘 / 前复权涨跌% / 复权因子 / 总市值(亿) / 规模 这 5 列恒为空 ——
与其为一条残缺路径加请求，不如只保留"入库后读库"。

**5 个请求都拿什么**（2026-11-20 从 3 个扩到 5 个，为回测补可成交性与停牌）：

| # | 接口 | 落到哪 | 干什么用 |
|---|---|---|---|
| 1 | `daily` | `fact_daily` 主体 | OHLC / 量额 / 涨跌幅 |
| 2 | `adj_factor` | `fact_daily.adj_factor` | 复权 |
| 3 | `daily_basic` | `fact_daily.total_mv` + `fact_ts_daily` | 市值分层 / 指标 |
| 4 | `stk_limit` | `fact_daily.up_limit/down_limit` | 判能否成交（封板买卖不进） |
| 5 | `suspend_d` | `fact_suspend` | 判停牌（停牌当日无行情行） |

第 4、5 个是**回测的刚需**，不是锦上添花：没有涨跌停价，回测会把"涨停买入"
当成成交，收益系统性虚高；没有停牌记录，"这天为什么没有行情"无法解释，
更分不清停牌 / 未上市 / 已退市三种完全不同的情况。

为什么单独一层而不是并进 `core/tsdaily.py`：

* **取的轴不同**。`daily_basic` 一次请求就是一张横截面（单日 × 全市场）；
  本层要的是"某个交易日的 5 件套"（5 请求/日），
  和 `tsdaily` 的单接口单日取数不是同一件事。混在一层会让人误以为能合并成一次请求
  （合并必撞 6000 封顶，见坑 1）。
* **复权只属于这一层**。`daily` 返回**未复权**价，任何跨除权日的价格比较都要先还原；
  `apply_qfq()` 是全项目唯一做价格还原的地方，单独成层便于逐条断言。

三个必须写进注释的坑（全部来自 docs/12 的实测，不要"顺手优化"掉）：

1. **6000 行封顶、静默截断**。实测 `daily` 请求两日区间也只回 6000 行，且按
   `trade_date` 降序截断（被丢的永远是**较早**的日期），不报错、无警告。
   所以：任何一次 `len(rows) >= MAX_ROWS` 都必须 `log.warning` + 置
   `truncated=True`，调用方**要把它显示出来**，不能静默入库。
2. **返回未复权价**。`open/high/low/close` 是交易所原始口径，除权日有假跳空
   （茅台 2024-06-19 表观 −2.03%，实际 +0.70%）。但 `pct_chg` **是对的**：
   它相对当日 `pre_close`（已除权调整）算，本就不用复权。
3. **停牌当日无行**（不是 `vol=0` 的行）。所以：单只时序日期不连续、单日行数
   在 5571–5573 间波动、无法用行数判断"这天入库完整了没有"（台账才判得了）；
   缺口只能拿 `daily_ingest` 台账离线算，**绝不为了算缺口去发请求**。

单位约定（换算全部集中在本层，UI 不做算术）：
`vol` 手、`amount` 千元、`total_mv` 万元 —— 全是 Tushare 原始单位，入库原样保留。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Mapping, Sequence

import requests

from core.applog import get_logger
from core.swmap import SwMap, TUSHARE_API, get_map, load_token
from core.tsdaily import (
    MAX_ROWS,
    TsDailyClient,
    TsRow,
    build_rows as build_ts_rows,
    iso_to_ts,
    size_bucket,
    today_iso,
    ts_to_iso,
)

log = get_logger("daily")

#: 各接口的单次返回封顶（Tushare 官方上限，与 `daily` 的 6000 不同）。
#: 触顶一律视为"可能残缺"：实测 6000 整是 `daily` 截断后的结果，不是"恰好 6000 行"。
STK_LIMIT_MAX = 7800   # 涨跌停价：全市场 5573 只 + B 股，尚有余量
SUSPEND_MAX = 5000     # 停复牌：单日通常只有十几条，5000 远够


class DailyError(RuntimeError):
    """日线取数/加工的可读错误。与 `TsDailyError` 同风格：消息本身就是人话。"""


class RateLimitError(DailyError):
    """被 Tushare **限流**（每分钟 / 每日调用额度），不是参数或权限问题。

    为什么必须单列一类：原先把 `code != 0` 一律当"参数/权限错误"直接抛，而
    `ui/daily_page.py` 对失败是"记 failed、继续下一天"。批量跑 243 天时一旦撞限流，
    就会**连续几十天全部落 failed**（每天都在撞同一堵墙），而界面上只看到一片红，
    看不出真实原因是"你跑太快了，等一分钟就好"。

    限流的正确语义是**等一等再重试**：`_post` 对这类错误不做常规退避，
    而是冷却到下一个分钟窗口（默认 61s）再发 —— 见 `DailyClient.rate_wait`。
    """


#: 限流类错误的 `msg` 特征。Tushare 的原文有「每分钟最多访问该接口 200 次」
#: 「超过访问频率」「接口调用太频繁」等几种说法，按关键词匹配而不是精确串。
_RATE_HINTS = ("每分钟", "超频", "频率", "最多访问", "超过访问", "太频繁",
               "rate limit", "too many")


def is_rate_limit_msg(msg: str) -> bool:
    """判断一条接口错误是否属于限流（大小写不敏感）。自检直接测这个函数。"""
    low = str(msg or "").lower()
    return any(h in low for h in _RATE_HINTS)


def backoff_seconds(attempt: int, base: float = 1.0, cap: float = 8.0,
                    jitter: float = 0.2) -> float:
    """指数退避 + ±`jitter` 抖动（第 `attempt` 次失败后等多久，`attempt` 从 0 起）。

    为什么要有抖动：原来是无抖动的线性 `0.8×(n+1)`。并发后多个线程会**同时**
    失败、**同时**重试，同一秒内再次撞上限流 —— 退避反而把流量聚成脉冲。
    抖动把重试打散到不同时刻，这是并发下的必需项，串行时无所谓。

    为什么是指数而不是线性：网络抖动通常几秒内自愈；线性 0.8/1.6 太密，
    对端真要缓一会儿也没给足时间。指数 1/2/4/8（封顶 8s）更符合"先快后慢"。
    封顶 8s 是为了不把单日失败拖成分钟级 —— 毕竟单日失败还有"下次整批再来"兜底。
    """
    import random
    raw = float(base) * (2 ** max(0, int(attempt)))
    wait = raw * (1.0 - jitter + 2.0 * jitter * random.random())
    # 封顶放在抖动**之后**：放之前会让 `cap=8` 实际等到 9.6s —— 抖动只该打散，
    # 不该把上限顶破（"最多等 8 秒"是个承诺，不是估计值）。
    return min(float(cap), wait)


# ---------------------------------------------------------------- 行
@dataclass
class DailyRow:
    """一只股票在某交易日的日线 + 复权因子 + 总市值 + 申万分类码。

    派生列（振幅 / 均价 / 前复权 / 规模档位）一律用 `property` 现算，**不入库**：
    口径改一次就要重刷全表；前复权更是如此 —— 它依赖查询区间的基准日，
    同一根 K 线在"近 1 年"和"近 3 年"视图里前复权价本来就不同，存不下来。

    空值一律返 None，**绝不用 0 冒充**：0 会让人以为"这天涨跌幅真是 0"或"真的一分钱没成交"。
    """

    code: str = ""
    trade_date: str = ""
    # 股票名称：**不入库**（库里只存 code），读库/取数后由 `annotate()` 从申万映射表
    # 反查回填。为什么不落库：名称会改（ST 摘帽、简称变更），落库就要全表刷新；
    # 而映射表 CSV 本来是本地现成的，反查一次 5579 行只花几毫秒。
    name: str = ""
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    pre_close: float | None = None
    change: float | None = None
    pct_chg: float | None = None
    vol: float | None = None            # 手
    amount: float | None = None         # 千元
    # 以下四列冗余在本行，是为了"区间视图自洽"：复权与规模都只依赖本行
    adj_factor: float | None = None     # 当日无因子（极少）留 None
    total_mv: float | None = None       # 万元，来自同日 daily_basic
    l1_code: str = ""
    l2_code: str = ""
    # 当日涨跌停价（来自 Tushare `stk_limit`）。回测判"能不能成交"必须靠它：
    # 收盘封在涨停就买不进、封在跌停就卖不出，忽略这点会系统性高估收益。
    # 缺失留 None —— 不用 ±10% 反推，北交所 30%、ST 5%、新股首日无限制，反推必错。
    up_limit: float | None = None
    down_limit: float | None = None
    # 名称不入库（库里只存码）：取数时由 swmap 回填，读库时由 dim_sw_l2 / 目录表反查
    l1_name: str = ""
    l2_name: str = ""
    # 前复权派生列，由 apply_qfq() 填；未算过就是 None
    qfq_close: float | None = None
    qfq_pct: float | None = None        # 相对上一行前复权收盘的百分比

    @property
    def amp(self) -> float | None:
        """振幅% = (最高 − 最低) / 昨收 × 100。昨收为 0/空则算不出，返 None。"""
        if self.high is None or self.low is None or not self.pre_close:
            return None
        return (self.high - self.low) / self.pre_close * 100.0

    @property
    def avg_price(self) -> float | None:
        """均价（元）= 成交额 / 成交量。

        `amount` 单位千元、`vol` 单位手（1 手 = 100 股）：
        `amount × 1000 元 ÷ (vol × 100 股)` = `amount × 10 / vol`。
        实测 000001 20261119：1879247 千元 ÷ 1555055.2 手 = 12.085 元，
        与当日收盘 12.04 同量级对得上（均价略高于收盘 = 高位成交多），公式可用。
        """
        if not self.amount or not self.vol:
            return None
        return self.amount * 10.0 / self.vol

    @property
    def amount_yi(self) -> float | None:
        """成交额（亿元）。amount 单位千元，1 亿元 = 100000 千元。"""
        return None if self.amount is None else self.amount / 100000.0

    @property
    def size(self) -> str:
        """规模档位。复用 `core.tsdaily.size_bucket()`：档位口径只允许有一份定义。"""
        return size_bucket(self.total_mv)

    @property
    def total_mv_yi(self) -> float | None:
        """总市值（亿元）。total_mv 单位万元。"""
        return None if self.total_mv is None else self.total_mv / 10000.0

    @property
    def limit_state(self) -> str:
        """收盘是否封在涨跌停价上：`'up'` / `'down'` / `''`（未封板）。

        用**收盘价**与涨跌停价比，不是用最高/最低价：盘中触板后打开照常能成交，
        只有收在板上才意味着"这一天的尾盘价买不到"。容差 0.005 元覆盖两位小数舍入。

        涨跌停价缺失（该日未取到 stk_limit）时返回空串，**不猜**：ST 股 ±5%、
        创业板科创板 ±20%、北交所 ±30%、新股上市首日不设限，靠涨跌幅反推一定错。
        """
        if self.close is None:
            return ""
        if self.up_limit is not None and abs(self.close - self.up_limit) < 0.005:
            return "up"
        if self.down_limit is not None and abs(self.close - self.down_limit) < 0.005:
            return "down"
        return ""


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- 代码
def normalize_code(value: str) -> str:
    """`'600519.SH'` / `' sh600519 '` / `'600519 贵州茅台'` → `'600519'`；认不出返空串。

    为什么要吃掉中文名：标的下拉是可编辑的 `QComboBox`，选中项时 `currentText()`
    拿到的是「600519 贵州茅台」这种带名称的串 —— 不剥掉就会拼出
    `600519 贵州茅台.SH` 这种非法 `ts_code`，接口直接报参数错误。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    digits = "".join(ch for ch in text if ch.isdigit())
    return digits if len(digits) == 6 else ""


def build_rows(raw: Sequence[dict], trade_date: str = "") -> list[DailyRow]:
    """Tushare 原始 dict → DailyRow（只转类型、去后缀，不编造值）。

    不排序：调用方必须自己决定顺序 —— 复权要升序，展示要降序，
    在这里偷偷排一次会让"谁是上一行"变得不可预测。
    """
    out: list[DailyRow] = []
    for item in raw:
        ts_code = str(item.get("ts_code") or "").strip()
        if not ts_code:
            continue
        out.append(DailyRow(
            code=ts_code.split(".")[0],
            trade_date=trade_date or ts_to_iso(str(item.get("trade_date") or "")),
            open=_num(item.get("open")),
            high=_num(item.get("high")),
            low=_num(item.get("low")),
            close=_num(item.get("close")),
            pre_close=_num(item.get("pre_close")),
            change=_num(item.get("change")),
            pct_chg=_num(item.get("pct_chg")),
            vol=_num(item.get("vol")),
            amount=_num(item.get("amount")),
        ))
    return out


def rows_from_records(records: Sequence[dict]) -> list[DailyRow]:
    """库里读回的行 → DailyRow。列名与 `fact_daily` 一一对应。"""
    return [
        DailyRow(
            code=str(r.get("code") or ""),
            trade_date=str(r.get("trade_date") or ""),
            open=r.get("open"),
            high=r.get("high"),
            low=r.get("low"),
            close=r.get("close"),
            pre_close=r.get("pre_close"),
            change=r.get("change"),
            pct_chg=r.get("pct_chg"),
            vol=r.get("vol"),
            amount=r.get("amount"),
            adj_factor=r.get("adj_factor"),
            total_mv=r.get("total_mv"),
            l1_code=str(r.get("l1_code") or ""),
            l2_code=str(r.get("l2_code") or ""),
            up_limit=r.get("up_limit"),
            down_limit=r.get("down_limit"),
        )
        for r in records
    ]


# ---------------------------------------------------------------- 复权
def apply_qfq(rows: Sequence[DailyRow], base_date: str = "") -> dict[str, Any]:
    """给升序的 `rows` 填 `qfq_close` / `qfq_pct`，返回基准信息。

    公式（docs/12 §3.2 已用茅台真实数字验证）：`qfq = close × factor / factor_base`。

    **基准取区间内最后一个有因子的行**（不是"最新一行"，也不是"今天"）：
    前复权价的定义就是"以最后一根 K 线为基准向前还原"，这样最新一行等于原值，
    历史行按因子比例缩放，整段序列在除权日连续。基准日必须回报给界面显示 ——
    同一段 K 线在不同区间里前复权价不同，用户看不到基准日就会当成 bug。

    因子缺失的行：`qfq_close` 留 None（不猜、不用前值填），并计入返回的
    `missing` 计数；同时把 `prev` 归零，让下一行的 `qfq_pct` 也留空 ——
    否则那一行显示的会是"跨 2 个交易日的涨跌幅"，看起来完全正常但含义是错的。

    Args:
        rows: 已按 `trade_date` 升序排列的行（顺序错了结果就错，本函数不重排）。
        base_date: 指定基准日（该日无因子则退回"最后一个有因子行"）。

    Returns:
        `{"base_date": str, "base_factor": float|None, "missing": int, "applied": bool}`
    """
    base_row: DailyRow | None = None
    if base_date:
        for row in rows:
            if row.trade_date == base_date and row.adj_factor:
                base_row = row
                break
    if base_row is None:
        for row in reversed(rows):
            if row.adj_factor:
                base_row = row
                break
    if base_row is None or not base_row.adj_factor:
        for row in rows:
            row.qfq_close = None
            row.qfq_pct = None
        return {"base_date": "", "base_factor": None, "missing": len(rows), "applied": False}

    factor_base = float(base_row.adj_factor)
    prev: float | None = None
    missing = 0
    for row in rows:
        if not row.adj_factor or row.close is None:
            row.qfq_close = None
            row.qfq_pct = None
            prev = None      # 不在缺口上做跨日比较
            missing += 1
            continue
        qfq = float(row.close) * float(row.adj_factor) / factor_base
        row.qfq_close = qfq
        row.qfq_pct = None if not prev else (qfq / prev - 1.0) * 100.0
        prev = qfq
    return {
        "base_date": base_row.trade_date,
        "base_factor": factor_base,
        "missing": missing,
        "applied": True,
    }


# ---------------------------------------------------------------- 装配
def apply_qfq_cross(
    rows: Sequence[DailyRow],
    base_factors: Mapping[str, float],
    base_date: str = "",
) -> dict[str, Any]:
    """横截面（同一天的全市场）按**统一基准日**折算前复权。

    与 `apply_qfq()` 的分工必须分清，两者混用会得到"数字看着正常、含义全错"的结果：

    * `apply_qfq()` 处理**一条时间序列**（同一只票），基准行从序列内部找；
    * 本函数处理**一组互不相干的票**，每行用**自己当日**的因子除以**它自己**的
      基准因子。基准来自外部字典（库里最新交易日的因子），绝不拿"最后一只票的因子"
      当所有人的基准 —— 那正是横截面套 `apply_qfq()` 会错的地方。

    公式：`qfq_close = close × factor(该日) / factor(基准日)`。

    `qfq_pct` 取当日 `pct_chg`，这是**等价换算而不是凑数**：A 股的 `pre_close`
    本身就是除权调整后的昨收，所以"复权涨跌幅"与原始涨跌幅相同（实测 600519 /
    000001 / 000002 各 242 组，最大差 3e-4 %，纯浮点舍入）。好处是不必再查上一
    交易日 —— 横截面的结果集里本来就没有"上一行"。

    缺因子（当日无 `adj_factor`，或该股不在基准日 → 长期停牌）时**两列都留 None**：
    不用 1.0 冒充，否则会显示"前复权价 = 原价"这种看着合理的假值。

    Args:
        rows: 同一交易日的全市场行（顺序无关，每行独立计算）。
        base_factors: `{code: 基准日复权因子}`，通常是库里最新交易日的全市场因子。
        base_date: 基准日（ISO），仅用于回传给界面显示。

    Returns:
        `{"base_date": str, "applied": bool, "filled": int, "missing": int}`
    """
    filled = 0
    missing = 0
    for row in rows:
        base = base_factors.get(row.code)
        if not row.adj_factor or not base or row.close is None:
            row.qfq_close = None
            row.qfq_pct = None
            missing += 1
            continue
        row.qfq_close = float(row.close) * float(row.adj_factor) / float(base)
        row.qfq_pct = row.pct_chg
        filled += 1
    return {
        "base_date": base_date,
        "applied": filled > 0,
        "filled": filled,
        "missing": missing,
    }


def annotate(rows: Sequence[DailyRow], swmap: SwMap | None = None) -> tuple[int, int]:
    """回填股票名称与申万一级/二级的**码与名**，返回 (申万命中数, 总数)。纯内存，零请求。

    三种来源分开处理：

    * 库里只存 code 与申万码，所以读库路径既要用目录表把码反查成名字，
      也要给「股票名称」列补上 `name`；
    * 取数路径连码都还没有，整条从 `swmap` 补。

    **未命中不是错误**：B 股、新上市未收录的股票在申万成分表里本来就没有，
    留空即可（界面显示 `—`）。这里绝不"猜一个行业"。

    返回值的第一个数字只统计**申万**命中（codes 被填上才算），不含"只补了名称"
    的行 —— 否则上层"申万覆盖率"的分母口径会悄悄变宽。
    """
    mp = swmap or get_map()
    hit = 0
    for row in rows:
        need_sw = not row.l1_code or not row.l2_code
        need_name = not row.name
        entry = mp.get(row.code) if (need_sw or need_name) else None
        if entry is not None:
            if need_sw:
                row.l1_code = row.l1_code or entry.l1_code
                row.l2_code = row.l2_code or entry.l2_code
                row.l1_name = row.l1_name or entry.l1_name
                row.l2_name = row.l2_name or entry.l2_name
                if row.l1_code or row.l2_code:
                    hit += 1
            if need_name:
                row.name = entry.name
        if row.l1_code and not row.l1_name:
            row.l1_name = mp.l1_name_of(row.l1_code)
        if row.l2_code and not row.l2_name:
            row.l2_name = mp.l2_name_of(row.l2_code)
    return hit, len(rows)


def patch_names(rows: Sequence[DailyRow], lookup: Mapping[str, str]) -> int:
    """给 `annotate()` 之后**仍然没有名称**的行补名，返回补上的行数。

    为什么需要这第二步：`annotate()` 只认申万映射表，而那张表是**在市快照**
    （`data/sw_l2_map.csv`，逐次手工刷新）。所以两类代码永远查不到名字：

    * **快照之后上市的新股** —— 2026-12-08 横截面实测：`301661`（C猎奇，当日上市）、
      `920319`（天广实，12-03 上市）两行名称显示 `—`，而 `dim_stock` 里两只都有名；
    * **已退市/摘牌股** —— 全库 5692 个代码有 111 个不在映射表，其中 **108 只是退市股**，
      按代码查历史日线时同样只剩 `—`。

    `dim_stock` 由 `stock_basic` 每日同步（`Store.sync_stock_basic`），是名称的权威来源，
    且与「股票筛选」页取名的口径一致（那张页读的就是它）。实测按代码查 2 只 **2.07ms**。

    **只补名称，不补行业**：申万没收录就是没收录，猜一个行业比留空更糟
    （与 `annotate()` 的"未命中不是错误"同一条原则）。
    """
    filled = 0
    for row in rows:
        if row.name:
            continue
        name = lookup.get(row.code) or ""
        if name:
            row.name = name
            filled += 1
    return filled


def suspension_gap(
    start: str, end: str, row_dates: Sequence[str], ledger_days: Sequence[str],
) -> dict[str, Any]:
    """停牌缺口 = 台账里落在区间的交易日 ∩ 该股缺的日子。

    为什么能离线算：`daily_ingest` 是一张"哪些交易日已整日入库"的台账，
    它就是离线可得的最准的"全市场应有交易日"口径 —— 不用再发一次 `trade_cal`。
    （docs/12 §3.3：停牌股当日**无行**，所以"应有天数 − 实有行数"就是停牌天数。）

    台账没覆盖该区间时返回 `gap=None` **而不是 0**：0 会被读成"没有停牌"，
    那是撒谎；None 让界面写"缺口未核"，用户知道是该区间还没批量入库。

    Args:
        start / end: 查询区间（ISO，闭区间）。
        row_dates: 该股实有行情的交易日。
        ledger_days: 台账里的交易日全集。

    Returns:
        `{"gap": int|None, "expect": int, "covered": bool, "missing": list[str]}`
    """
    lo = str(start or "")
    hi = str(end or "")
    expect = [str(d) for d in ledger_days if lo <= str(d) <= hi]
    if not expect:
        return {"gap": None, "expect": 0, "covered": False, "missing": []}
    have = {str(d) for d in row_dates}
    missing = [d for d in expect if d not in have]
    return {"gap": len(missing), "expect": len(expect), "covered": True, "missing": missing}


# ---------------------------------------------------------------- 结果结构
@dataclass
class MarketDay:
    """某个交易日的全市场 5 件套：行情 + 复权因子 + 总市值 + 涨跌停 + 停复牌。"""

    trade_date: str = ""
    rows: list[DailyRow] = field(default_factory=list)
    factors: dict[str, float] = field(default_factory=dict)
    total_mv: dict[str, float] = field(default_factory=dict)
    basic_rows: list[TsRow] = field(default_factory=list)   # 供顺手写进 fact_ts_daily
    suspended: list[dict] | None = field(default_factory=list)  # [{code, suspend_type, suspend_timing}]
    """`None` = 该日没取到停复牌表（接口失败/无权限），**不是**"没人停牌"。
    空列表才是"取到了、当天无人停牌"。这个区别直接决定台账 `has_suspend`。"""
    note: str = ""
    calls: int = 0
    cost_s: float = 0.0
    truncated: bool = False
    #: 补列接口的失败留痕（空 = 5 个都拿到了）。不阻断入库，但要显示给用户。
    warnings: list[str] = field(default_factory=list)


@dataclass
class _DayRaw:
    """`_fetch_day_raw` 的内部产物。只在 `DailyClient` 内部流转，不是对外契约。

    单独一个类而不是 7 元组：7 个位置参数里错了顺序不会报错，只会静默算错
    （比如把因子当市值）。字段名自解释，加字段也不用改所有调用点。
    """

    daily: list[dict] = field(default_factory=list)
    factors: dict[str, float] = field(default_factory=dict)
    total_mv: dict[str, float] = field(default_factory=dict)
    basic: list[dict] = field(default_factory=list)
    limits: dict[str, tuple[float, float]] = field(default_factory=dict)
    suspended: list[dict] = field(default_factory=list)
    #: `suspend_d` 是否**成功拿到**（哪怕是空列表）。
    #: 必须区分：`suspend_ok=True` + 空列表 = 当天确实没人停牌；
    #: `suspend_ok=False` = 接口失败，当天停牌情况**未知**。混为一谈会让
    #: 一次网络抖动被写成"全市场无停牌"，回测据此放行本该冻结的票。
    suspend_ok: bool = True
    truncated: bool = False
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- 客户端
class DailyClient:
    """历史日线取数（**只有一个轴**：按交易日拉全市场）。

    * 全市场单日：`fetch_all(day)` → 5 请求（daily + adj_factor + daily_basic
      + stk_limit + suspend_d）。

    另外开了一个 `fetch_api()` 裸通道给 `core/basic.py` 复用 HTTP 层（见该方法注释），
    它不改变本类"按交易日"这一条主轴的语义。

    绝不会"用一个区间请求同时拿多天全市场"：2 天区间就撞 6000 封顶并静默丢数据。
    单只 × 区间的联网查询已按用户决策移除（见模块 docstring / `docs/13` §11）——
    界面上的单只视图一律读本地库。
    """

    def __init__(self, token: str | None = None, retries: int = 2, timeout: float = 30.0) -> None:
        self._token = token or load_token()
        self._retries = max(0, retries)
        self._timeout = timeout
        self.calls = 0
        #: 撞限流后冷却多久（秒）。必须是**分钟级**：Tushare 的额度按分钟窗口重置，
        #: 等 1s 再发只会再撞一次、白烧一次重试。61 而不是 60 是给窗口边界留余量。
        self.rate_wait = 61.0
        #: 可注入的睡眠函数（自检把它换成空函数，否则一条断言等 61s）。
        self._sleep = time.sleep
        #: `calls` 的自增锁。并发后 `+=` 不再原子，不锁会丢计数，
        #: 而 `calls` 是界面上"本次花了多少请求"的唯一来源。
        self._call_lock = threading.Lock()
        #: 每线程一个 `requests.Session`。**不能共享**：Session 内部有连接池与
        #: cookie jar，都不是线程安全的；共享会出现连接串用、偶发 SSL 错误。
        #: 每线程一个只多几条 TCP 连接，换来复用（省掉每天 4 次 TCP+TLS 握手）。
        self._tls = threading.local()
        # 交易日历逻辑复用 TsDailyClient：窗口余量（count*2+10 天）是踩过春节/
        # 国庆连休才定下来的常数，抄一份等于以后改两处。
        self._cal = TsDailyClient(token=self._token, retries=retries, timeout=timeout)

    def _session(self) -> requests.Session:
        """当前线程的 Session（懒建）。见 `_tls` 上的注释。"""
        sess = getattr(self._tls, "session", None)
        if sess is None:
            sess = requests.Session()
            self._tls.session = sess
        return sess

    # ---------- HTTP ----------
    def _post(self, api_name: str, params: dict, fields: str = "") -> list[dict]:
        """与 `TsDailyClient._post` 同一套重试语义：网络类错误重试，参数/权限类直接抛。

        `fields` 留空 = 接口默认字段。`stock_basic` 的 `delist_date` / `list_status` /
        `exchange` **不在默认字段里**，必须显式点名才拿得到（漏了就永远拿不到退市日期，
        而且不报错 —— 这正是幸存者偏差最难发现的地方）。
        """
        last: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                with self._call_lock:
                    self.calls += 1
                resp = self._session().post(
                    TUSHARE_API,
                    json={"api_name": api_name, "token": self._token,
                          "params": params, "fields": fields},
                    timeout=self._timeout,
                )
                if resp.status_code == 429:
                    # HTTP 层的限流与业务层 `code != 0` 是两条路径，都要认。
                    raise RateLimitError(f"{api_name} HTTP 429 限流")
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("code") != 0:
                    msg = str(payload.get("msg") or "")
                    if is_rate_limit_msg(msg):
                        raise RateLimitError(f"{api_name} 被限流：{msg}")
                    raise DailyError(f"{api_name} 调用失败：{msg}")
                data = payload.get("data") or {}
                out_fields = data.get("fields") or []
                return [dict(zip(out_fields, item)) for item in (data.get("items") or [])]
            except RateLimitError as exc:
                # 限流走**固定冷却**而不是指数退避：限流窗口是分钟级的，等 1s 再撞
                # 一次毫无意义，还会把重试次数白白烧掉。等过一个完整窗口最省事。
                last = exc
                if attempt < self._retries:
                    log.warning("%s 被限流，冷却 %.0fs 后重试（第 %s/%s 次）· %s",
                                api_name, self.rate_wait, attempt + 1, self._retries, exc)
                    self._sleep(self.rate_wait)
                    continue
                raise
            except DailyError:
                raise
            except Exception as exc:  # noqa: BLE001 —— 网络类错误才重试
                last = exc
                log.warning("%s 第 %s 次请求失败：%s", api_name, attempt + 1, exc)
                if attempt < self._retries:
                    # 指数退避 + 抖动：并发后多线程会同时失败同时重试，
                    # 无抖动的固定间隔会把重试聚成脉冲，再次撞上限流。
                    self._sleep(backoff_seconds(attempt))
        raise DailyError(f"{api_name} 请求失败（已重试 {self._retries} 次）：{last}")

    def fetch_api(self, api_name: str, params: dict,
                  fields: Sequence[str] | str = "") -> list[dict]:
        """任意 Tushare 接口的**裸调用**：返回 `[{字段: 值}]`，不做任何业务加工。

        只给同包的类型化封装用（目前只有 `core/basic.py` 的 `stock_basic`）。
        开这个小口子的理由：`_post` 里的重试与"参数/权限错误不重试"语义是踩过坑
        才定下来的，第三个模块再抄一份，早晚会在改一处时漏掉另外两处。

        与 `fetch_all()` 的区别要分清：那边是**按交易日**拉全市场（5 请求/日，
        成本随天数增长）；这里是单次调用，成本与天数无关。
        """
        text = ",".join(fields) if not isinstance(fields, str) else fields
        return self._post(api_name, params, fields=text)

    def _guard(self, api_name: str, day: str, rows: Sequence[Any],
               limit: int = MAX_ROWS) -> bool:
        """触顶检查。返回 True 表示"可能被截断"。

        `>= limit` 一律视为可疑：实测 6000 整是截断后的结果（不是"恰好 6000 行"）。
        单日全市场目前 5573 行、`daily` 余量只剩 427 只（7.1%），1–1.5 年内就会撞线，
        所以这里必须留痕，不能等撞上了才发现。

        `limit` 可覆盖：`stk_limit` 上限 7800、`suspend_d` 上限 5000，与 `daily` 的
        6000 不同 —— 用同一个数判会误报（把 7000 行的 stk_limit 当触顶）。
        """
        if len(rows) >= limit:
            log.warning(
                "%s %s 返回 %s 行，触及单次上限 %s，结果可能被截断（丢掉的是较早日期/靠后代码）",
                api_name, day, len(rows), limit,
            )
            return True
        return False

    # ---------- 交易日 ----------
    def recent_open_days(self, count: int, end: str = "") -> list[str]:
        """截至 `end` 的最近 `count` 个开市日（ISO、旧→新）。复用 tsdaily 的实现。"""
        before = self._cal.calls
        days = self._cal.recent_open_days(count, end)
        self.calls += self._cal.calls - before
        return days

    def trade_cal_rows(self, start: str, end: str,
                       exchange: str = "SSE") -> list[dict[str, Any]]:
        """区间内的**完整**日历（含休市日），`[{cal_date, is_open}]`。1 个请求。

        为什么要含休市日：体检要区分「这天休市」与「日历没覆盖到这里」，
        只拿开市日的话，区间边界外会被误报成缺天（`docs/16` §4）。

        区间长度不受 6000 行上限约束：5 年约 1825 行，远低于上限。
        """
        s = iso_to_ts(ts_to_iso(start))
        e = iso_to_ts(ts_to_iso(end))
        if not s or not e or s > e:
            return []
        rows = self._post("trade_cal", {"exchange": exchange,
                                        "start_date": s, "end_date": e})
        out: list[dict[str, Any]] = []
        for r in rows:
            day = ts_to_iso(str(r.get("cal_date") or ""))
            if not day:
                continue
            out.append({"cal_date": day,
                        "is_open": 1 if str(r.get("is_open")) == "1" else 0})
        return sorted(out, key=lambda x: x["cal_date"])

    def open_days_between(self, start: str, end: str) -> list[str]:
        """区间内的开市日（ISO、旧→新）。「近 1 年全量」按自然年窗口取，用这个。"""
        return [r["cal_date"] for r in self.trade_cal_rows(start, end)
                if r["is_open"]]

    # ---------- 全市场单日 ----------
    def _fetch_day_raw(self, day: str) -> "_DayRaw":
        """取某日的 5 样原始数据（`daily` / `adj_factor` / `daily_basic` /
        `stk_limit` / `suspend_d`）。

        **失败语义分两级，这是刻意的不对称**：

        * 前 2 个（`daily` 主表、`adj_factor` 复权）失败 → 整天失败，异常向上抛；
        * 后 3 个（市值、涨跌停、停复牌）失败 → **不阻断**，只记 `notes` 继续。

        为什么不统一要求 5 个都成功：`stk_limit` / `suspend_d` 需要单独的接口权限，
        账号没有权限时每次调用都会被拒。若把它们当作硬依赖，一个权限缺失就会让
        整个批量入库**一天都写不进去**（而且报错还是"调用失败"，看不出是权限问题）。
        分成"- 得能跑"和"- 能跑更好"两档，缺哪个由台账 `has_limit` / `has_suspend`
        如实记下来，界面据此提示，比直接失败有用得多。

        `adj_factor` 单日比 `daily` 多十几行（停牌股有因子无行情，docs/12 §3.3），
        写库时以 `daily` 为主表左连接，多出来的因子不产生行。`stk_limit` 同理：
        它含当日全部上市股票（含停牌股），按 code 匹配时多出来的自然丢弃。
        """
        compact = iso_to_ts(ts_to_iso(day))
        out = _DayRaw()

        # ---- 5 个请求**串行**发出 ----
        # 曾经改成一池 5 线程并发，实测**更慢 1.82×**（稳态 2.91 → 5.29s/天，两轮各 6 天）。
        # 不是冷启动问题：一个 client 连续取 6 天，第 2 天起统计的稳态数字依然如此。
        # 原因是 Tushare 对**同一 token 的并发请求排队**，而且 5 条连接同时握手/慢启动
        # 的成本高于重叠收益。既然串行 + 连接复用已经 2.91s/天（20.6 天/分），
        # 并发这条路直接放弃 —— 别再加回来，除非先测出它确实更快（docs/15 §5）。
        out.daily = self._post("daily", {"trade_date": compact})
        out.truncated = self._guard("daily", day, out.daily)

        factor_raw = self._post("adj_factor", {"trade_date": compact})
        out.truncated = self._guard("adj_factor", day, factor_raw) or out.truncated
        for item in factor_raw:
            code = str(item.get("ts_code") or "").split(".")[0]
            value = _num(item.get("adj_factor"))
            if code and value is not None:
                out.factors[code] = value

        # ---- 以下三个是补列：单个接口失败不该让整天作废 ----
        try:
            basic_raw = self._post("daily_basic", {"trade_date": compact})
            out.truncated = self._guard("daily_basic", day, basic_raw) or out.truncated
            out.basic = basic_raw
            for item in basic_raw:
                code = str(item.get("ts_code") or "").split(".")[0]
                value = _num(item.get("total_mv"))
                if code and value is not None:
                    out.total_mv[code] = value
        except Exception as exc:  # noqa: BLE001 —— 补列失败只降级
            out.notes.append(f"daily_basic 失败（市值列将为空）：{exc}")
            log.warning("daily_basic %s 失败，继续入库其余部分：%s", day, exc)

        try:
            limit_raw = self._post("stk_limit", {"trade_date": compact})
            out.truncated = self._guard("stk_limit", day, limit_raw,
                                        limit=STK_LIMIT_MAX) or out.truncated
            for item in limit_raw:
                code = str(item.get("ts_code") or "").split(".")[0]
                up = _num(item.get("up_limit"))
                down = _num(item.get("down_limit"))
                if code and up is not None and down is not None:
                    out.limits[code] = (up, down)
        except Exception as exc:  # noqa: BLE001 —— 补列失败只降级
            out.notes.append(f"stk_limit 失败（涨跌停价将为空，回测无法判可成交）：{exc}")
            log.warning("stk_limit %s 失败，继续入库其余部分：%s", day, exc)

        try:
            suspend_raw = self._post("suspend_d", {"trade_date": compact})
            out.truncated = self._guard("suspend_d", day, suspend_raw,
                                        limit=SUSPEND_MAX) or out.truncated
            out.suspended = [
                {
                    "code": str(item.get("ts_code") or "").split(".")[0],
                    "suspend_type": str(item.get("suspend_type") or "").strip().upper(),
                    "suspend_timing": (str(item.get("suspend_timing") or "").strip() or None),
                }
                for item in suspend_raw
                if item.get("ts_code")
            ]
        except Exception as exc:  # noqa: BLE001 —— 补列失败只降级
            out.notes.append(f"suspend_d 失败（停牌标记将为空）：{exc}")
            out.suspend_ok = False
            log.warning("suspend_d %s 失败，继续入库其余部分：%s", day, exc)

        return out

    def fetch_market_day(
        self, day: str,
    ) -> tuple[list[DailyRow], dict[str, float], dict[str, float]]:
        """某交易日全市场：返回 `(行情行, 因子字典, 总市值字典)`。

        与 `fetch_all()` 走**同一条 `_fetch_day_raw` 路径**，区别是这里不做
        `MarketDay` 打包、不带 `basic_rows`、不做日志汇总 —— 只把三样原始产物交出去。

        为什么留着：因子与市值**已经并进 `DailyRow`**，一旦并进去就没法再单独确认
        "某个 code 的因子/市值有没有归错"，所以自检需要这两份字典做逐项断言
        （错位归集在这层才暴露）。业务代码请用 `fetch_all()`。
        """
        raw = self._fetch_day_raw(day)
        iso = ts_to_iso(day)
        rows = build_rows(raw.daily, iso)
        for row in rows:
            row.adj_factor = raw.factors.get(row.code)
            row.total_mv = raw.total_mv.get(row.code)
            limit = raw.limits.get(row.code)
            if limit:
                row.up_limit, row.down_limit = limit
        annotate(rows)
        if raw.truncated:
            log.warning("daily %s 返回触顶，本次结果可能残缺（%s 行）", iso, len(rows))
        return rows, raw.factors, raw.total_mv

    def fetch_all(self, day: str) -> MarketDay:
        """某交易日全市场 5 件套（供批量入库 worker 用）。**5 请求/日**。

        `basic_rows` 是副产品：同日的 `daily_basic` 顺手交给调用方写进既有
        `fact_ts_daily`，每日指标页立刻受益，零额外请求 —— 不写白不写。

        `suspended` 同理顺手带出：`suspend_d` 已经请求过了，把停牌记录交给
        `save_daily` 一起写进 `fact_suspend`，回测才分得清"这天为什么没行情"。
        """
        t0 = time.perf_counter()
        calls_before = self.calls
        raw = self._fetch_day_raw(day)
        iso = ts_to_iso(day)
        rows = build_rows(raw.daily, iso)
        for row in rows:
            row.adj_factor = raw.factors.get(row.code)
            row.total_mv = raw.total_mv.get(row.code)
            limit = raw.limits.get(row.code)
            if limit:
                row.up_limit, row.down_limit = limit
        annotate(rows)
        note = f"返回行数触及单次上限 {MAX_ROWS}，该日可能残缺" if raw.truncated else ""
        if raw.notes:
            note = "；".join([n for n in [note, *raw.notes] if n])
        cost = time.perf_counter() - t0
        log.info(
            "daily %s · 行情 %s 行 · 因子 %s · 市值 %s · 涨跌停 %s · 停复牌 %s · 触顶=%s · %s 次请求 · %.2fs",
            iso, len(rows), len(raw.factors), len(raw.total_mv),
            len(raw.limits), len(raw.suspended), raw.truncated,
            self.calls - calls_before, cost,
        )
        return MarketDay(
            trade_date=iso,
            rows=rows,
            factors=raw.factors,
            total_mv=raw.total_mv,
            basic_rows=build_ts_rows(raw.basic, iso),
            suspended=(raw.suspended if raw.suspend_ok else None),
            note=note,
            calls=self.calls - calls_before,
            cost_s=cost,
            truncated=raw.truncated,
            warnings=list(raw.notes),
        )

    def fetch_basic_only(self, day: str) -> list[Any]:
        """只取某日的 `daily_basic`，返回 `TsRow` 列表。**1 请求**。

        只给**半完成日**补采用（见 `store.daily_missing_basic`）：那天日线、涨跌停、
        停牌、台账都在库里且是对的，唯一缺的是 `fact_ts_daily` —— 重新走 `fetch_all()`
        要 5 个请求，其中 4 个纯浪费，而且会把已正确的日线整段重写（多担一次写库风险）。
        1 个请求、只写一张表，是能修好这个洞的最小动作。

        触顶时**返回空列表**而不是硬写：`daily_basic` 单日 5573 行、上限 6000，
        真撞上了说明该日数据残缺，宁可让调用方报 failed 让用户重来，也不要写进一份
        「看起来正常」的半截指标（与 `fetch_all` 里 `truncated` 整天不入库同一原则）。
        """
        iso = ts_to_iso(day)
        compact = iso_to_ts(iso)
        raw = self._post("daily_basic", {"trade_date": compact})
        if self._guard("daily_basic", iso, raw, limit=MAX_ROWS):
            return []
        return build_ts_rows(raw, iso)


# ---------------------------------------------------------------- 便捷入口
def years_ago(years: int, today: str = "") -> str:
    """往前 `years` 个自然年（同月同日）；2 月 29 日落到 2 月 28 日。

    不用 `365 * years`：闰年会让"5 年"少一天，起点落在 2 月底时更离谱 ——
    区间取的是**开市日**，差一天就少一根 K 线，回测窗口边界会悄悄飘。
    """
    span = max(1, int(years))
    try:
        base = datetime.strptime(iso_to_ts(ts_to_iso(today or today_iso())), "%Y%m%d").date()
    except ValueError:
        base = date.today()
    try:
        shifted = base.replace(year=base.year - span)
    except ValueError:      # 2/29 → 2/28（目标年不是闰年）
        shifted = base.replace(year=base.year - span, day=28)
    return shifted.strftime("%Y-%m-%d")


def ingest_target_days(client: DailyClient, count: int) -> list[str]:
    """批量入库的目标交易日列表（ISO、旧→新）。

    三种口径，用正负号区分（紧凑编码，不是随手取负数）：

    * `count > 0` —— 最近 N 个**交易日**；
    * `count < 0` —— 最近 N 个**自然年**（`-1` / `-3` / `-5`）；
    * `count == 0` —— 等价于 `-1`（兼容老调用与旧默认值）。

    为什么"自然年"和"交易日"必须是两个档位而不是互相换算：一年开市 243 天 ≈ 366 个
    自然日，250 个交易日 ≈ 366 天，两者差 7 天。把"一年"写成"250 个交易日"看着省事，
    但跨春节、闰年会差出好几根 K 线，回测的窗口边界就飘了 —— 而这种偏移在界面上
    完全看不出来（日期都对，只是少了几天）。
    """
    n = int(count)
    if n > 0:
        return client.recent_open_days(n)
    return client.open_days_between(years_ago(-n if n < 0 else 1), today_iso())

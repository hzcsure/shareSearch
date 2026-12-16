"""Tushare `daily_basic` 取数与加工：申万映射 + 市值规模分档。

为什么单独一层：

* `daily_basic` 只返回 `ts_code` 与数值字段，**没有股票名称、没有行业**。
  名称与申万层级全部来自本地映射表（`data/sw_l2_map.csv`），零额外请求。
* 市值分档是**派生列**，不入库。口径会随研究结论调整，存进库里就得重刷历史；
  留在这一层当常量，改一行即可全局生效。

口径选择（写在 `SIZE_BUCKETS`，左闭右开，单位亿元）：

    微盘 <30 / 小盘 30–100 / 中盘 100–300 / 大盘 300–1000 / 超大盘 ≥1000

不用分位数分档的原因：分位数每天漂移，同一个"中盘"标签今天和上个月指代的市值
区间不同，做历史对比时会自相矛盾。绝对阈值虽受市场整体涨跌影响，但标签含义稳定。

实测（2026-11-16，5572 只）：微盘 1404 / 小盘 2558 / 中盘 1046 / 大盘 411 / 超大盘 153。
金字塔结构符合 A 股实际，没有某一档被切空。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Sequence

import requests

from core.applog import get_logger
from core.swmap import SwMap, TUSHARE_API, get_map, load_token

log = get_logger("tsdaily")

# Tushare 单次响应硬上限。实测：请求两日区间只回 6000 行，且按 trade_date 降序
# 截断（丢最早的日期），不报错。单日全市场约 5572 行，安全但已接近，必须设防。
MAX_ROWS = 6000

# 非交易日回退时最多往前找几个自然日（覆盖春节/国庆长假留余量）。
LOOKBACK_DAYS = 15

# 市值分档：(标签, 下限亿元, 上限亿元)。左闭右开，最后一档无上界。
SIZE_BUCKETS: tuple[tuple[str, float, float], ...] = (
    ("微盘", 0.0, 30.0),
    ("小盘", 30.0, 100.0),
    ("中盘", 100.0, 300.0),
    ("大盘", 300.0, 1000.0),
    ("超大盘", 1000.0, float("inf")),
)

SIZE_OPTIONS: tuple[str, ...] = tuple(b[0] for b in SIZE_BUCKETS)

#: 五档配色（盘越大颜色越深）。色值放在 core 而不是各自页面里，是为了让「历史日线」
#: 页与「每日指标」页复用同一套配色 —— 同档在两页显示不同颜色，用户会以为档位不同。
#: 这里只存十六进制串、**不 import Qt**：core 层保持零框架依赖，
#: 自检可以完全脱离 Qt 直接断言这张表，UI 侧用 `QColor(hex)` 转换即可。
SIZE_COLOR_HEX: dict[str, str] = {
    "微盘": "#8a6d3b",
    "小盘": "#5f6368",
    "中盘": "#202124",
    "大盘": "#1a56b0",
    "超大盘": "#0b4a8f",
}

# daily_basic 里真正取用的字段。其余（total_share/float_share/free_share/ps/dv_ratio…）
# 要么是市值的中间量，要么空值率过高，先不取，减半写入量。
FIELDS = (
    "ts_code", "close", "turnover_rate", "turnover_rate_f", "pe", "pe_ttm",
    "pb", "total_mv", "circ_mv", "dv_ttm", "volume_ratio",
)


class TsDailyError(RuntimeError):
    pass


class TsDailyNotReady(TsDailyError):
    """目标日没有 `daily_basic` 数据：非交易日，或当日数据尚未生成。

    当日 `daily_basic` 收盘后才更新（实测 2026-12-15 09:48 取 12-15 为 0 行、
    12-14 为 5578 行）。单日拉取可回退到上一交易日；补数是逐日任务，
    必须把它与真正的失败区分开，不能用前一天顶替目标日。
    """

    def __init__(self, day: str) -> None:
        self.day = day
        super().__init__(
            f"{day} 无 daily_basic 数据（非交易日或当日数据尚未生成，通常收盘后更新）"
        )


# ---------------------------------------------------------------- 分档
def size_bucket(total_mv: float | None) -> str:
    """总市值（**万元**，Tushare 原始单位）→ 档位标签；空值返回空串。

    单独成函数而不是内联：自检要逐档验证边界，边界写错会导致整列错位一档，
    而这种错在界面上看不出来（数字对、标签错），只能靠断言兜。
    """
    if total_mv is None:
        return ""
    yi = float(total_mv) / 10000.0
    for label, lo, hi in SIZE_BUCKETS:
        if lo <= yi < hi:
            return label
    return ""  # 负市值等异常值：不硬贴标签


def bucket_range(label: str) -> tuple[float, float] | None:
    for name, lo, hi in SIZE_BUCKETS:
        if name == label:
            return lo, hi
    return None


# ---------------------------------------------------------------- 行
@dataclass
class TsRow:
    """一只股票在某交易日的指标 + 申万归属 + 规模档位。"""

    code: str
    trade_date: str = ""
    name: str = ""
    exchange: str = ""
    close: float | None = None
    turnover_rate: float | None = None
    turnover_rate_f: float | None = None
    pe: float | None = None
    pe_ttm: float | None = None
    pb: float | None = None
    total_mv: float | None = None   # 万元
    circ_mv: float | None = None    # 万元
    dv_ttm: float | None = None
    volume_ratio: float | None = None
    # 申万：来自本地映射表，未命中留空（B 股、新上市未收录）
    l1_code: str = ""
    l1_name: str = ""
    l2_code: str = ""
    l2_name: str = ""

    @property
    def size(self) -> str:
        return size_bucket(self.total_mv)

    @property
    def total_mv_yi(self) -> float | None:
        return None if self.total_mv is None else self.total_mv / 10000.0

    @property
    def circ_mv_yi(self) -> float | None:
        return None if self.circ_mv is None else self.circ_mv / 10000.0


def annotate(rows: Sequence[TsRow], swmap: SwMap | None = None) -> tuple[int, int]:
    """回填名称 / 交易所 / 申万一级二级。返回 (命中数, 总数)。

    与 `core.swmap.SwMap.annotate` 的区别：那个写的是 `RankRow`（榜单口径，
    一级行业优先用榜单原值），这里写的是 `TsRow`（指标口径，申万是唯一来源）。
    未命中不编造，留空由界面显示「—」。
    """
    mp = swmap or get_map()
    hit = 0
    for row in rows:
        entry = mp.get(row.code)
        if entry is None:
            continue
        row.name = entry.name
        row.exchange = entry.exchange
        row.l1_code = entry.l1_code
        row.l1_name = entry.l1_name
        row.l2_code = entry.l2_code
        row.l2_name = entry.l2_name
        hit += 1
    return hit, len(rows)


# ---------------------------------------------------------------- 日期
def iso_to_ts(value: str) -> str:
    """2026-11-16 → 20261116；已是紧凑格式则原样返回。"""
    text = (value or "").strip()
    if not text:
        return ""
    return text.replace("-", "")


def ts_to_iso(value: str) -> str:
    """20261116 → 2026-11-16；已是带横线格式则原样返回。"""
    text = (value or "").strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


def _shift(day: str, days: int) -> str:
    """挪 N 天。日期非法时不抛异常（上层已校验），退回今天，避免一个错字炸掉整次取数。"""
    try:
        d = datetime.strptime(iso_to_ts(day), "%Y%m%d").date()
    except ValueError:
        d = date.today()
    return (d + timedelta(days=days)).strftime("%Y%m%d")


def normalize_date(value: str) -> tuple[str, str]:
    """用户输入的日期 → ISO；返回 `(日期, 错误说明)`，二选一非空。

    接受 `2026-11-16` / `2026/11/16` / `2026.11.16` / `20261116`，空串取今天。
    非法输入**不抛异常**：返回空日期 + 一句人话，由界面写在提示行。
    早先直接把 `strptime` 的 `ValueError` 抛到界面，用户看到的是
    `time data '2026/11/16' does not match format '%Y%m%d'`。
    """
    text = (value or "").strip()
    if not text:
        return today_iso(), ""
    digits = text
    for sep in ("-", "/", ".", " ", "年", "月", "日"):
        digits = digits.replace(sep, "")
    if len(digits) != 8 or not digits.isdigit():
        return "", f"日期「{text}」看不懂 · 请写成 2026-11-16（也认 20261116）"
    try:
        day = datetime.strptime(digits, "%Y%m%d").date()
    except ValueError:
        return "", f"日期「{text}」不存在 · 请检查月份或日期是否写错"
    return day.strftime("%Y-%m-%d"), ""


# 补数档位：1 = 只补当天
BACKFILL_CHOICES: tuple[int, ...] = (1, 3, 5, 10, 20)


def missing_open_days(want: Sequence[str], have: Sequence[str]) -> list[str]:
    """`want` 里有、`have` 里没有的交易日（保持 `want` 的顺序）。

    补数的关键不是「重取 N 天」而是「只补缺的那几天」：库里已有的日子重取一遍
    既费请求又白改 `fetched_at`，还会让历史对比失去意义。
    """
    existing = {str(d) for d in have}
    return [str(d) for d in want if str(d) not in existing]


def today_iso() -> str:
    return date.today().strftime("%Y-%m-%d")


# ---------------------------------------------------------------- 客户端
@dataclass
class FetchResult:
    trade_date: str = ""      # 实际取到的交易日（ISO）
    wanted: str = ""          # 用户要求的交易日（ISO）
    rows: list[TsRow] = field(default_factory=list)
    note: str = ""            # 回退/截断等需要告知用户的一句话
    cost_s: float = 0.0
    calls: int = 0            # 实际发出的 HTTP 次数，用于成本核对


class TsDailyClient:
    """拉取某个交易日的全市场 `daily_basic`。

    不接 `ts_code` 批量：实测逗号串会**静默返回 0 行**（不报错），
    拼串省请求的代价是静默丢数据，不如老实每次取全市场。
    """

    def __init__(self, token: str | None = None, retries: int = 2, timeout: float = 30.0) -> None:
        self._token = token or load_token()
        self._retries = max(0, retries)
        self._timeout = timeout
        self.calls = 0

    # ---------- HTTP ----------
    def _post(self, api_name: str, params: dict) -> list[dict]:
        last: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                self.calls += 1
                resp = requests.post(
                    TUSHARE_API,
                    json={"api_name": api_name, "token": self._token,
                          "params": params, "fields": ""},
                    timeout=self._timeout,
                )
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("code") != 0:
                    msg = str(payload.get("msg") or "")
                    # 权限/参数类错误重试无意义，直接抛出
                    raise TsDailyError(f"{api_name} 调用失败：{msg}")
                data = payload.get("data") or {}
                fields = data.get("fields") or []
                return [dict(zip(fields, item)) for item in (data.get("items") or [])]
            except TsDailyError:
                raise
            except Exception as exc:  # noqa: BLE001 —— 网络类错误才重试
                last = exc
                log.warning("%s 第 %s 次请求失败：%s", api_name, attempt + 1, exc)
                if attempt < self._retries:
                    time.sleep(0.8 * (attempt + 1))
        raise TsDailyError(f"{api_name} 请求失败（已重试 {self._retries} 次）：{last}")

    # ---------- 交易日 ----------
    def prev_open_day(self, want: str) -> str:
        """严格早于 `want` 的最近一个开市日（紧凑格式）；查不到返回空串。

        窗口**不含 `want` 本身**。早先用「≤ want 的最近开市日」：当 `want` 是
        交易日（例如今天）但当日数据尚未生成时，返回的就是 `want` 自己，
        回退分支被 `used != want` 判掉，直接报「均无数据」——而前一交易日明明有。
        """
        start = _shift(want, -LOOKBACK_DAYS)
        end = _shift(want, -1)
        rows = self._post(
            "trade_cal",
            {"exchange": "SSE", "start_date": start, "end_date": end},
        )
        opens = sorted(
            str(r.get("cal_date") or "") for r in rows if str(r.get("is_open")) == "1"
        )
        opens = [d for d in opens if d and d < want]
        return opens[-1] if opens else ""

    def recent_open_days(self, count: int, end: str = "") -> list[str]:
        """截至 `end`（含）的最近 `count` 个开市日，ISO 格式、旧→新。

        只发一次 `trade_cal`。窗口取 `count*2+10` 天：春节/国庆连休最长 9 天，
        留出一倍余量就不会因为假期而凑不够；仍不够时按拿到几个算几个。
        """
        end_compact = iso_to_ts(ts_to_iso(end) or today_iso())
        start_compact = _shift(end_compact, -(max(1, int(count)) * 2 + 10))
        rows = self._post(
            "trade_cal",
            {"exchange": "SSE", "start_date": start_compact, "end_date": end_compact},
        )
        opens = sorted(
            str(r.get("cal_date") or "") for r in rows
            if str(r.get("is_open")) == "1" and str(r.get("cal_date") or "")
        )
        picks = opens[-max(1, int(count)):]
        return [ts_to_iso(d) for d in picks]

    def _query_day(self, day: str) -> list[dict]:
        rows = self._post("daily_basic", {"trade_date": day})
        if len(rows) >= MAX_ROWS:
            # 触顶说明数据被截断，且截掉的是排序靠后的（较早日期/代码靠后），
            # 静默用会得到一份「看起来正常」的残缺快照，必须显式告警。
            log.error("daily_basic %s 返回 %s 行，触及单次上限 %s，结果可能被截断", day, len(rows), MAX_ROWS)
        return rows

    # ---------- 主流程 ----------
    def fetch(
        self,
        want_date: str = "",
        on_progress: Callable[[str], None] | None = None,
        swmap: SwMap | None = None,
        allow_fallback: bool = True,
    ) -> FetchResult:
        """取全市场指标。

        Args:
            want_date: 期望交易日（ISO 或紧凑格式），空则取今天。
            on_progress: 进度回调，只收一句人话。
            swmap: 复用外部已加载的映射表，None 则用全局单例。
            allow_fallback: 目标日无数据时是否回退到最近一个**更早**的开市日。
                单日拉取 True（非交易日 / 当日尚未生成时回退并提示）；
                补数 False（逐日任务不能用前一天顶替目标日）。
        """
        t0 = time.perf_counter()
        calls_before = self.calls   # 计数器跨多次 fetch 累加，这里只报本次
        say = on_progress or (lambda _s: None)
        wanted = ts_to_iso(want_date) or today_iso()
        want_compact = iso_to_ts(wanted)
        note = ""

        say(f"正在拉取 {wanted} 的每日指标…")
        raw = self._query_day(want_compact)
        used = want_compact

        if not raw and allow_fallback:
            # 非交易日 / 当日数据尚未生成：退到**严格更早**的最近开市日再试
            say("该日无数据，正在查找最近交易日…")
            prev = self.prev_open_day(want_compact)
            if prev:
                used = prev
                raw = self._query_day(used)
                if raw:
                    note = f"{wanted} 无数据（非交易日或当日尚未生成），已回退到 {ts_to_iso(used)}"
                    say(note)

        if not raw:
            if allow_fallback and used != want_compact:
                raise TsDailyError(
                    f"{wanted} 及前一交易日 {ts_to_iso(used)} 均无 daily_basic 数据，请确认日期或网络"
                )
            raise TsDailyNotReady(wanted)

        rows = build_rows(raw, ts_to_iso(used))
        say("正在回填申万行业与市值分档…")
        hit, total = annotate(rows, swmap)
        log.info(
            "daily_basic %s · %s 行 · 申万命中 %s/%s · %s 次请求 · %.2fs",
            ts_to_iso(used), len(rows), hit, total,
            self.calls - calls_before, time.perf_counter() - t0,
        )
        if len(raw) >= MAX_ROWS:
            note = (note + "；" if note else "") + f"返回行数触及单次上限 {MAX_ROWS}，可能有遗漏"
        return FetchResult(
            trade_date=ts_to_iso(used),
            wanted=wanted,
            rows=rows,
            note=note,
            cost_s=time.perf_counter() - t0,
            calls=self.calls - calls_before,
        )


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def build_rows(raw: Sequence[dict], trade_date: str = "") -> list[TsRow]:
    """Tushare 原始 dict → TsRow。只做类型转换与 `ts_code` 去后缀，不编造值。"""
    out: list[TsRow] = []
    for item in raw:
        ts_code = str(item.get("ts_code") or "").strip()
        if not ts_code:
            continue
        code = ts_code.split(".")[0]
        out.append(TsRow(
            code=code,
            trade_date=trade_date or ts_to_iso(str(item.get("trade_date") or "")),
            close=_num(item.get("close")),
            turnover_rate=_num(item.get("turnover_rate")),
            turnover_rate_f=_num(item.get("turnover_rate_f")),
            pe=_num(item.get("pe")),
            pe_ttm=_num(item.get("pe_ttm")),
            pb=_num(item.get("pb")),
            total_mv=_num(item.get("total_mv")),
            circ_mv=_num(item.get("circ_mv")),
            dv_ttm=_num(item.get("dv_ttm")),
            volume_ratio=_num(item.get("volume_ratio")),
        ))
    return out


def rows_from_records(records: Sequence[dict]) -> list[TsRow]:
    """从库里读回的行 → TsRow。字段名与 `fact_ts_daily` 列一一对应。"""
    return [
        TsRow(
            code=str(r["code"]),
            trade_date=str(r.get("trade_date") or ""),
            close=r.get("close"),
            turnover_rate=r.get("turnover_rate"),
            turnover_rate_f=r.get("turnover_rate_f"),
            pe=r.get("pe"),
            pe_ttm=r.get("pe_ttm"),
            pb=r.get("pb"),
            total_mv=r.get("total_mv"),
            circ_mv=r.get("circ_mv"),
            dv_ttm=r.get("dv_ttm"),
            volume_ratio=r.get("volume_ratio"),
        )
        for r in records
    ]

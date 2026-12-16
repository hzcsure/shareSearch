"""股票主数据（Tushare `stock_basic`）：上市日 / 退市日 / 上市状态。

**这一层存在的唯一理由：消灭幸存者偏差。**

`fact_daily` 里只有"当天有成交的股票"。一只票退市之后，就再也没有行了；被吸收合并、
主动退市、面值退市的票全部如此。只用日线做回测，等于只用"活到今天还在的票"做回测：
坏结果的样本被系统性剔除，任何策略的收益率都会凭空变好看。

补上 `list_date` / `delist_date` 之后，才能回答正确的问题 ——

    错：今天还在的 5573 只票里，哪些在 2019-03-01 有行情？
    对：2019-03-01 这一天，市面上共有哪些票可以买？其中哪些后来退市了？

**3 个请求、一天最多一次**（`L` 上市 / `D` 退市 / `P` 暂停上市），与入库多少天无关。
`stock_basic` 单次上限 10000 行，A 股全量约 5700，远未触顶，但仍做触顶检查 —— 将来
并入 B 股/基金时会撞线。

`G`（过会未交易）**故意不取**：它连 `list_date` 都还没有，任何"某个交易日的股票池"
都用不到它；取回来只会让 `dim_stock` 多一批永远不可能出现在日线里的行。等它变成 `L`
时，下一次同步自然会带上。

**与 `core/daily.py` 的分工**（不要合并）：

| | daily | basic |
|---|---|---|
| 轴 | 按交易日 × 全市场 | 一次性全量 |
| 成本 | 5 请求/日，随天数线性增长 | 3 请求，与天数无关 |
| 失败后果 | 那一页直接没数据 | 回测口径不完整但能用 |
| 刷新 | 每天都要补 | 一天最多一次 |

HTTP 通道复用 `DailyClient.fetch_api()`，不另抄一份重试逻辑（理由见那里的注释）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Sequence

from core.applog import get_logger
from core.daily import DailyClient, normalize_code
from core.tsdaily import ts_to_iso

log = get_logger("basic")

#: `stock_basic` 单次返回上限（官方 10000）。当前全量约 5700，触顶即视为残缺。
STOCK_BASIC_MAX = 10000

#: 要拉的状态。顺序即请求顺序，`L` 在最先：万一中途失败，至少拿到在市的那批。
#: `G` 不在其中（理由见模块 docstring）。
STATUSES: tuple[str, ...] = ("L", "D", "P")

#: 状态码 → 人话。`G` 只用于显示历史数据里可能残留的旧值。
STATUS_LABEL: dict[str, str] = {
    "L": "上市",
    "D": "退市",
    "P": "暂停上市",
    "G": "过会未交易",
    "": "未知",
}

#: **必须显式点名**的字段：`delist_date` / `list_status` / `exchange` 都不在接口默认
#: 返回里（默认只有 ts_code/symbol/name/area/industry/cnspell/market/list_date/
#: act_name/act_ent_type）。不传 fields 就会拿到一份"看起来正常、但没有退市日期"的
#: 数据，而且不报错、不警告 —— 这正是幸存者偏差最难发现的地方。
FIELDS: tuple[str, ...] = (
    "ts_code", "name", "list_date", "delist_date", "list_status", "exchange", "market",
)

#: 交易所口径统一：Tushare 给 `SSE/SZSE/BSE`，库内 `dim_stock.exchange` 一直是
#: `SH/SZ`（来自百度榜单）。不映射的话北交所会被整体写成一列 `BSE`，
#: 与既有 5225 行口径不一致，任何按交易所分组的地方都会裂成两套。
EXCHANGE_ALIAS: dict[str, str] = {
    "SSE": "SH", "SZSE": "SZ", "BSE": "BJ",
    "SH": "SH", "SZ": "SZ", "BJ": "BJ",
    "上交所": "SH", "深交所": "SZ", "北交所": "BJ",
}


class BasicError(RuntimeError):
    """主数据取数的可读错误。与 `DailyError` 同风格：消息本身就是人话。"""


# ---------------------------------------------------------------- 行
@dataclass
class StockBasicRow:
    """一只股票的主数据。字段全部可空 —— 接口给什么就存什么，不编造。"""

    code: str = ""                  # 去后缀：600519 / 920309
    name: str = ""
    exchange: str = ""              # SH / SZ / BJ（已从 SSE/SZSE/BSE 统一）
    list_date: str = ""             # ISO；空 = 接口没给
    delist_date: str = ""           # ISO；空 = 未退市（或接口没给）
    list_status: str = ""           # L / D / P / G
    market: str = ""                # 主板 / 创业板 / 科创板 / 北交所

    @property
    def status_text(self) -> str:
        return STATUS_LABEL.get(self.list_status, self.list_status or "未知")

    @property
    def active(self) -> int:
        """是否**当前在市**（可交易）。

        `D`（已退市）与 `G`（过会未交易）为 0，其余为 1。
        `P`（暂停上市）算 1：它仍在上市名单里，只是暂时不能交易 —— 把 P 当成退市，
        会让"当年停牌后复牌"的票从历史池子里消失，又是另一种幸存者偏差。
        """
        return 0 if self.list_status in {"D", "G"} else 1


@dataclass
class StockBasicSnapshot:
    """一次全量同步的结果。`counts` 按状态分组，用于在界面上说清"拿到了什么"。"""

    rows: list[StockBasicRow] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    calls: int = 0
    cost_s: float = 0.0
    truncated: bool = False
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- 转换
def _date(value: Any) -> str:
    """`'20211115'` → `'2021-11-15'`；`None` / `''` / `'0'` / 乱码 → 空串。

    `str(None)` 会得到 `'None'`，直接喂 `ts_to_iso` 会原样返回 `'None'` 并入库 ——
    一个 `'None'` 字符串混进日期列，按日期比较时既不算空也不算有效，最难查。
    """
    text = str(value or "").strip()
    if not text or text.lower() in {"none", "nan", "null", "0"}:
        return ""
    iso = ts_to_iso(text)
    return iso if len(iso) == 10 else ""


def exchange_of(code: str, raw: Any = "") -> str:
    """交易所代码统一：`SSE/SZSE/BSE` → `SH/SZ/BJ`；认不出按代码段兜底。

    兜底那一段不是"猜"：A 股代码段是交易所分配的（60/68 沪、00/30 深、92 北），
    比接口字段更稳定 —— 老版本接口不返回 `exchange` 时靠它才不会丢一列。
    """
    key = str(raw or "").strip().upper()
    if key in EXCHANGE_ALIAS:
        return EXCHANGE_ALIAS[key]
    if code.startswith(("60", "68", "58", "51", "50", "90")):
        return "SH"
    if code.startswith(("00", "30", "20", "15", "16", "18")):
        return "SZ"
    if code.startswith(("92", "43", "83", "87", "88")):
        return "BJ"
    return ""


def build_rows(raw: Sequence[dict]) -> list[StockBasicRow]:
    """Tushare 原始 dict → `StockBasicRow`（只转类型、去后缀，不编造值）。

    按 `code` 去重（同一批内不应重复，重复时保留首次出现的那条）。
    不排序：调用方要按代码排还是按上市日排，由它自己定。
    """
    out: list[StockBasicRow] = []
    seen: set[str] = set()
    for item in raw:
        code = normalize_code(str(item.get("ts_code") or ""))
        if not code or code in seen:
            continue
        seen.add(code)
        out.append(StockBasicRow(
            code=code,
            name=str(item.get("name") or "").strip(),
            exchange=exchange_of(code, item.get("exchange")),
            list_date=_date(item.get("list_date")),
            delist_date=_date(item.get("delist_date")),
            list_status=str(item.get("list_status") or "").strip().upper(),
            market=str(item.get("market") or "").strip(),
        ))
    return out


# ---------------------------------------------------------------- 客户端
class StockBasicClient:
    """股票主数据取数：3 请求拿全量（L + D + P）。

    为什么状态必须分开请求：`stock_basic` 的 `list_status` 是**必填语义**参数，
    不传只回 `L`（在市）—— 那样拿到的就是一份"没有退市股"的主数据，
    幸存者偏差一行代码都没修，却看起来一切正常。
    """

    def __init__(self, token: str | None = None, retries: int = 2,
                 timeout: float = 30.0) -> None:
        # 复用日线客户端的 HTTP 层：重试、「参数/权限错误不重试」的语义都在那里。
        self._http = DailyClient(token=token, retries=retries, timeout=timeout)

    @property
    def calls(self) -> int:
        return self._http.calls

    def fetch_all(self) -> StockBasicSnapshot:
        t0 = time.perf_counter()
        snap = StockBasicSnapshot()
        merged: dict[str, StockBasicRow] = {}
        for status in STATUSES:
            # `fields` 走**顶层 request 字段**，不是 params：塞进 params 接口不认，
            # 会安安静静地回一份默认字段（没有 delist_date），见 FIELDS 的注释。
            raw = self._http.fetch_api("stock_basic", {"list_status": status}, FIELDS)
            if len(raw) >= STOCK_BASIC_MAX:
                snap.truncated = True
                snap.warnings.append(
                    f"{status} 返回 {len(raw)} 行触及单次上限 {STOCK_BASIC_MAX}，可能残缺")
                log.warning("stock_basic %s 返回 %s 行触顶，主数据可能残缺", status, len(raw))
            rows = build_rows(raw)
            snap.counts[status] = len(rows)
            # 理论上三种状态互斥；仍按 code 去重，避免一条脏数据把同一只票写两遍。
            for row in rows:
                merged.setdefault(row.code, row)
        snap.rows = sorted(merged.values(), key=lambda r: r.code)
        snap.calls = self.calls
        snap.cost_s = time.perf_counter() - t0
        # `L` 是硬要求：拿不到在市名单就等于什么都没拿到，绝不能让一次接口异常
        # 把「全市场都退市了」写进库里。`D`/`P` 为空则只告警（见下）。
        if not snap.counts.get("L"):
            raise BasicError("stock_basic 的上市（L）名单为空，多半是接口异常，本次不写库")
        log.info(
            "股票主数据 · 全量 %s 只 · 上市 %s / 退市 %s / 暂停 %s · %s 请求 · %.2fs",
            len(snap.rows), snap.counts.get("L", 0), snap.counts.get("D", 0),
            snap.counts.get("P", 0), snap.calls, snap.cost_s,
        )
        if not snap.counts.get("D"):
            # 不是错误，但必须留痕：退市名单为空意味着这次同步没修掉幸存者偏差。
            snap.warnings.append("退市（D）名单为空，本次同步未补到退市日期")
            log.warning("stock_basic 退市名单为空，幸存者偏差未被修复")
        return snap

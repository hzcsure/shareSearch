"""实时行情快照：新浪 `hq.sinajs.cn` 全市场抓取 → 解析 → 申万行业聚合。

为什么单开一个模块（而不是塞进 `core/daily.py`）：

1. **这条链路不碰数据库**。`core/daily.py` 的一切都围绕 `fact_daily` 的入库与读库，
   而本模块的产物只活在内存里（用户已定：实时快照不落库，避免 1.5G 的库继续膨胀）。
   混进 daily.py 会让人以为"顺手也能入库"，而那是明确不做的（docs/17 §1.3）。
2. **涨跌幅的昨收必须取源端字段**。本地库里最新只到 2026-12-04（需求日 12-07），
   且含退市/长期停牌股，拿它算 `(现价−昨收)/昨收` 会系统性出错。本模块的
   `StockQuote.pct` 只用同一个返回体里的 idx2（昨收）现算，代码层没有任何读库路径 ——
   这是 docs/17 §1.2 R1 划的评审红线。
3. **不依赖 PySide6**。`python -m core.quote` 能直接跑出 31 个行业统计，
   排查"数据对不对"不必起界面。

抓取口径（2026-12-07 实测，见 docs/17 §0）：

* 单批 500 只稳定，5581 只 = 12 批、串行 4.1 秒、批间隔 0.12s；
* 返回行 `var hq_str_sh600000="字段0,字段1,…";`，34 个字段、**GBK 编码**；
* 全市场 100% 有返回，但空串仍按 INVALID 处理（源端偶发，不能假定不会发生）。

个股三态（`VALID` / `SUSPENDED` / `INVALID`）的判定式见 `StockQuote.finalize()`：
**先判无效、再判停牌、剩下才算有效**。停牌行一律不给涨跌幅（`pct` 返回 None），
这条是本模块最重要的约束 —— 停牌股现价 0 套公式会得到 −100%，
而 `sh688496`（现价 0.580、昨收 0.580、量 0）套公式得到 0%，两者都是错的。
"""
from __future__ import annotations

import re
import statistics
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Callable, Sequence

import requests

from core.applog import get_logger
from core.daily import backoff_seconds
from core.swmap import SwMap, get_map

log = get_logger("quote")

# ---------------------------------------------------------------- 常量
SINA_URL = "https://hq.sinajs.cn/list="
#: 少了 Referer 会被新浪拒绝（实测返回空体或 403），这两个头是硬要求。
SINA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Referer": "https://finance.sina.com.cn",
}
TENCENT_URL = "https://qt.gtimg.cn/q="
TENCENT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Referer": "https://gu.qq.com",
}

#: 单批只数。实测 500 稳定；再往上 URL 变长、被截断的概率上升。
BATCH_SIZE = 500
#: 批间隔（秒）。不为"礼貌"而是防限频：12 批连着打会被新浪判成爬虫。
BATCH_INTERVAL = 0.12
#: 单批超时。docs/17 §3.5：单批 > 8s 判该批失败，继续后续批次。
REQUEST_TIMEOUT = 8.0

#: 三态。字符串而不是 Enum：要进 `Snapshot.counts()` 的字典与界面文案，
#: 用字符串一眼能读，也不会因为跨进程 pickle 出问题。
VALID = "valid"
SUSPENDED = "suspended"
INVALID = "invalid"
STATUS_LABELS = {VALID: "正常", SUSPENDED: "停牌", INVALID: "无效"}

#: 源端状态码里代表停牌的两个值（实测 `02` / `03`）。
SUSPEND_STATUS = ("02", "03")

# 新浪返回体的字段下标（34 字段，2026-12-07 实测确认）
IDX_NAME = 0
IDX_OPEN = 1
IDX_PRE_CLOSE = 2
IDX_PRICE = 3
IDX_HIGH = 4
IDX_LOW = 5
IDX_VOLUME = 8        # 成交量（股）
IDX_AMOUNT = 9        # 成交额（元）
IDX_DATE = 30         # 2026-12-07
IDX_TIME = 31         # 11:30:00
IDX_STATUS = 32       # 00 正常 / 02·03 停牌
MIN_FIELDS = 33       # 少于这么多字段 = 解析不出状态码，按无效处理

# 腾讯备用源的字段下标（`~` 分隔）。备用源只在主源整批失败时启用，
# 下标取自公开的字段布局；`T_MIN_FIELDS` 留出余量，不够长一律判无效。
T_NAME = 1
T_CODE = 2
T_PRICE = 3
T_PRE_CLOSE = 4
T_OPEN = 5
T_TIME = 30
T_HIGH = 33
T_LOW = 34
T_VOLUME_HAND = 36    # 成交量（手）
T_AMOUNT_WAN = 37     # 成交额（万元）
T_MIN_FIELDS = 38

#: 未进入申万映射的股票单列一行，不混进任何行业（正常应为 0 只）。
UNCLASSIFIED_NAME = "未分类"

#: 行业层级。顺序是展示顺序，也是面包屑由浅到深的顺序。
LEVELS: tuple[str, ...] = ("l1", "l2", "l3")
LEVEL_LABELS: dict[str, str] = {"l1": "一级", "l2": "二级", "l3": "三级"}
#: 有效成分不超过这个数，中位数几乎等于个股涨跌幅，界面在涨跌幅后加 `*`
#: （docs/20 P0-8）。取 5 是为了与实测口径对齐：三级 336 个行业里映射 ≤5 只的
#: 正好 87 个，用 `< 5` 会漏掉 15 个「刚好 5 只」的行业，标记就不可逐项核对了。
SMALL_SAMPLE = 5

_SINA_RE = re.compile(r'var\s+hq_str_([a-z]{2}\d{6})="([^"]*)"')
_TENCENT_RE = re.compile(r'v_([a-z]{2}\d{6})="([^"]*)"')


class QuoteError(RuntimeError):
    """快照抓取/解析的可读错误。消息本身就是人话，界面直接显示。"""


# ---------------------------------------------------------------- 工具
def today_iso() -> str:
    """本机今天（YYYY-MM-DD）。用来判断源端时间戳是不是当日。"""
    return date.today().strftime("%Y-%m-%d")


def _num(text: str) -> float | None:
    """字段串 → float。空串/非数字返 None，**绝不用 0 冒充**。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def to_symbol(code: str) -> str:
    """6 位代码 → 带交易所前缀的行情代码（`600000` → `sh600000`）。

    新浪/腾讯都要前缀，且**北交所用 `bj`**（实测 `bj920023` 可返回）。
    已经带前缀的原样返回，方便重试路径直接复用。
    """
    text = str(code or "").strip().lower()
    if not text:
        return ""
    if text[:2] in ("sh", "sz", "bj"):
        return text
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) != 6:
        return ""
    if digits[0] == "6":
        return "sh" + digits
    if digits[0] in ("0", "3"):
        return "sz" + digits
    if digits[0] in ("4", "8", "9"):
        return "bj" + digits
    return "sh" + digits


#: 板块 → 涨跌停幅度。**没有 ST 档**：见 `limit_ratio()` 的实测证据。
BOARD_RATIOS: dict[str, float] = {
    "科创板": 0.20,
    "创业板": 0.20,
    "北交所": 0.30,
    "主板": 0.10,
}


def board_name(code: str) -> str:
    """6 位代码 → 板块名。界面文案与 `limit_ratio()` 共用这一份前缀判据。

    前缀口径：688/689 = 科创板（689 是 CDR）、300/301 = 创业板、
    8/4/920 = 北交所、其余按主板。带 `sh/sz/bj` 前缀的代码也能认（先剥出数字）。
    """
    digits = "".join(ch for ch in str(code or "") if ch.isdigit())
    if digits.startswith(("688", "689")):
        return "科创板"
    if digits.startswith(("300", "301")):
        return "创业板"
    if digits.startswith(("8", "4", "920")):
        return "北交所"
    return "主板"


def limit_ratio(code: str, name: str) -> float:
    """涨跌停幅度 r：**只看板块，不按 ST 特判**。

    这里曾经有一条「名称含 ST → 5%」的分支（docs/17 §3.4 原文），2026-12-07 全市场
    实测把它推翻了 —— 源端数据里 ST 股并没有 5% 档：

    | 板块 | ST | 只数 | 实测最大 \\|涨跌幅\\| |
    |---|---|---|---|
    | 主板 | 是 | 139 | **10.09%** |
    | 创业板 | 是 | 41 | 15.85% |
    | 科创板 | 是 | 10 | 12.90% |

    另有两条正面证据：主板 ST 139 只中，价格正好落在 **10% 限价**的有 2 只、
    落在 5% 限价的仅 1 只（撞整数分本身就有随机性，所以主判据是"越界计数"：
    5% 假设下有 18–22 只 ST 股的涨跌幅越过了 5% 不可能成交的区间，而 10%/20%
    假设下全市场 5577 只**零越界**）；主板非 ST 落 10% 限价的有 69 只，
    说明"撞限价"这个判据本身是有效的，不是噪声。

    `name` 形参**保留不用**：签名不变，调用点不用跟着改；且若将来接入真实
    ST=5% 的数据源，只需在这里回调成「先判 ST、再判板块」，其余代码零改动。
    """
    return BOARD_RATIOS[board_name(code)]


def fmt_yi(amount_yuan: float | None) -> str:
    """成交额（元）→ 「x.xx 亿」。0/None 一律「—」，不显示 0.00 亿。"""
    if not amount_yuan:
        return "—"
    return f"{amount_yuan / 1e8:,.2f} 亿"


def fmt_total_amount(amount_yuan: float | None) -> str:
    """全市场总成交额：≥1 万亿改用「x.xx 万亿」，否则「x.xx 亿」。"""
    if not amount_yuan:
        return "—"
    if amount_yuan >= 1e12:
        return f"{amount_yuan / 1e12:,.2f} 万亿"
    return f"{amount_yuan / 1e8:,.2f} 亿"


def fmt_pct(pct: float | None) -> str:
    """涨跌幅 → `+2.35%`。None（停牌/无效）显示「—」，**绝不显示 -100%**。"""
    return "—" if pct is None else f"{pct:+.2f}%"


# ---------------------------------------------------------------- 单只
@dataclass
class StockQuote:
    """一只股票的实时快照。派生量（涨跌幅/涨跌额/涨跌停价）全部 `property` 现算。

    为什么不把 `pct` 存成字段：它依赖 `status`，而 `status` 是解析完才知道的；
    存字段就有"先算了 pct 再改成停牌"的顺序坑，`property` 则永远自洽。
    """

    code: str = ""
    name: str = ""
    open: float | None = None
    pre_close: float | None = None
    price: float | None = None
    high: float | None = None
    low: float | None = None
    volume: float | None = None       # 成交量（股）
    amount: float | None = None       # 成交额（元）
    date: str = ""                    # 源端日期 2026-12-07
    time: str = ""                    # 源端时间 11:30:00
    status_code: str = ""             # 源端状态码 00/02/03
    source: str = "sina"              # sina / tencent / none（整批失败）
    status: str = INVALID             # 由 finalize() 判定
    # 申万归属：由 attach_sw() 从本地映射表回填（零请求）
    # 二三级**必须带分类码**：只按名称相等分组，申万一旦改名或出现同名节点就会
    # 静默合并（docs/11 已经用一次「筛空」事故证明过），而按码分组是恒等的。
    l1_code: str = ""
    l1_name: str = ""
    l2_code: str = ""
    l2_name: str = ""
    l3_code: str = ""
    l3_name: str = ""

    # ---------- 判定 ----------
    def finalize(self) -> "StockQuote":
        """按优先级判定三态，**命中即止**。

        顺序是规格（docs/17 §3.4），不是风格：
        1. 昨收 ≤ 0 / 现价缺失 → INVALID（算不了涨跌幅，且不该占行业成分数）；
        2. 状态码 02/03、现价 0、或「现价==昨收 且 成交量 0」→ SUSPENDED；
        3. 其余 → VALID。

        第 2 条里「现价==昨收 且 量 0」这条专门为 `sh688496 *ST清越` 这种
        "停牌但源端给了昨收价"的票准备：光看状态码能识别，但状态码缺失
        （腾讯源没有这个字段）时就只能靠这条兜住。
        """
        if self.pre_close is None or self.pre_close <= 0 or self.price is None:
            self.status = INVALID
            return self
        if (
            str(self.status_code) in SUSPEND_STATUS
            or self.price == 0
            or (self.price == self.pre_close and not self.volume)
        ):
            self.status = SUSPENDED
            return self
        self.status = VALID
        return self

    # ---------- 三态 ----------
    @property
    def is_valid(self) -> bool:
        return self.status == VALID

    @property
    def is_suspended(self) -> bool:
        return self.status == SUSPENDED

    @property
    def is_invalid(self) -> bool:
        return self.status == INVALID

    @property
    def status_label(self) -> str:
        """状态列文案：涨停/跌停优先于「正常」（它们是有效行里最该被看见的）。"""
        if self.status != VALID:
            return STATUS_LABELS.get(self.status, STATUS_LABELS[INVALID])
        if self.is_limit_up:
            return "涨停"
        if self.is_limit_down:
            return "跌停"
        return STATUS_LABELS[VALID]

    @property
    def status_rank(self) -> int:
        """状态列的排序权重（点表头时用）。数值只是"分组顺序"，没有业务含义。"""
        label = self.status_label
        return {"涨停": 5, "正常": 4, "跌停": 3, "停牌": 2, "无效": 1}.get(label, 0)

    # ---------- 派生量 ----------
    @property
    def pct(self) -> float | None:
        """涨跌幅%。**只对 VALID 有值**：停牌/无效一律 None（界面显示「—」）。

        昨收取源端 idx2，绝不读 `fact_daily`（docs/17 R1）。
        """
        if self.status != VALID:
            return None
        if not self.pre_close or self.price is None:
            return None
        return (self.price - self.pre_close) / self.pre_close * 100.0

    @property
    def change(self) -> float | None:
        """涨跌额（元）。与 `pct` 同一套可用性判据，避免出现「有额无幅」。"""
        if self.status != VALID or self.price is None or self.pre_close is None:
            return None
        return self.price - self.pre_close

    @property
    def amount_yi(self) -> float:
        """成交额（亿元）。缺失按 0 计 —— 停牌股确实没有成交。"""
        return (self.amount or 0.0) / 1e8

    @property
    def amp(self) -> float | None:
        """振幅% =（最高 − 最低）/ 昨收 × 100。单股详情用。"""
        if self.high is None or self.low is None or not self.pre_close:
            return None
        return (self.high - self.low) / self.pre_close * 100.0

    @property
    def ratio(self) -> float:
        return limit_ratio(self.code, self.name)

    def _pct_within_band(self, r: float) -> bool:
        """自洽兜底：`|涨跌幅|` 是否还在幅度 `r` 能解释的范围内。

        为什么需要：`is_limit_up` 是「价格 ≥ 限价」的纯价比较，一旦 `r` 取错
        （或源端给了异常价），就会出现"−8% 被标成跌停"这种自证为错的标注。

        为什么容差**必须随价格放大**：最小价格变动是一分钱，它对应的百分点是
        `100 × 0.01 / 昨收` —— 4 元的票是 0.25pp，40 元的票只有 0.025pp。
        写死一个固定值（比如 0.05pp）会把低价股的**合法**涨停误杀：
        实测有 9 只涨停的涨跌幅落在 10.07%~10.09%，全部是 4–6 元的票，
        一分钱舍入就能解释。

        为什么容差取「一分钱」而不是「半分钱」—— 以及为什么这个兜底在正常数据上
        恒不触发：`up_limit = round(pre×(1+r), 2)`，`round` 最多把限价**下移半分**，
        所以 `price >= up_limit` ⟹ `pct >= r×100 − 100×0.005/pre`；而这里取
        `tol = 100×0.01/pre` 正好是 round 最大误差的**两倍**，干净数据的 pct 落在
        `[r×100 − tol/2, r×100 + tol]` 内，上界永远碰不到。
        也就是说：本方法**只**在「r 取错 / 除权未调整 / 新股首日无限制 / 源端脏价」
        这四种情况下生效，正常行情里它是一条永远走不到的安全网。
        （推论：给它写用例只能用"越档"构造，用正常限价构造永远测不出它。）
        """
        tol = 100.0 * 0.01 / self.pre_close if self.pre_close else 0.0
        return abs(self.pct or 0.0) <= r * 100.0 + tol

    @property
    def up_limit(self) -> float | None:
        """涨停价 = round(昨收 × (1 + r), 2)。精确价比较，不用 pct 容差。"""
        if not self.pre_close or self.pre_close <= 0:
            return None
        return round(self.pre_close * (1.0 + self.ratio), 2)

    @property
    def down_limit(self) -> float | None:
        if not self.pre_close or self.pre_close <= 0:
            return None
        return round(self.pre_close * (1.0 - self.ratio), 2)

    @property
    def is_limit_up(self) -> bool:
        """涨停：价格到限价 + 涨跌幅为正 + 涨跌幅没越过该档容差，三者同时成立。

        `pct > 0` 不能省：价格恰好等于限价、但昨收也等于现价（不可能，纯防御）时，
        没有符号判断就会把"平盘"标成涨停。
        """
        if self.status != VALID or self.price is None:
            return False
        limit = self.up_limit
        if limit is None or self.price < limit:
            return False
        pct = self.pct
        return pct is not None and pct > 0 and self._pct_within_band(self.ratio)

    @property
    def is_limit_down(self) -> bool:
        """跌停：价格到限价 + 涨跌幅为负 + 涨跌幅没越过该档容差。"""
        if self.status != VALID or self.price is None:
            return False
        limit = self.down_limit
        if limit is None or self.price > limit:
            return False
        pct = self.pct
        return pct is not None and pct < 0 and self._pct_within_band(self.ratio)

    @property
    def sw_label(self) -> str:
        """「一级/二级/三级」。缺级自动省略，全缺返空串（界面显示「—」）。"""
        return "/".join(part for part in (self.l1_name, self.l2_name, self.l3_name) if part)

    @property
    def stamp(self) -> str:
        return f"{self.date} {self.time}".strip()


# ---------------------------------------------------------------- 解析
def parse_sina_payload(code: str, payload: str) -> StockQuote:
    """解析 `var hq_str_xxx="..."` 引号里的内容。空串/字段不足 → INVALID 占位。

    **不抛异常**：一只解析失败只该淘汰这一只，不该让整批 500 只作废
    （docs/17 §1.2 R4）。
    """
    parts = str(payload or "").split(",")
    if len(parts) < MIN_FIELDS:
        return StockQuote(code=code, status=INVALID, source="sina")
    quote = StockQuote(
        code=code,
        name=parts[IDX_NAME].strip(),
        open=_num(parts[IDX_OPEN]),
        pre_close=_num(parts[IDX_PRE_CLOSE]),
        price=_num(parts[IDX_PRICE]),
        high=_num(parts[IDX_HIGH]),
        low=_num(parts[IDX_LOW]),
        volume=_num(parts[IDX_VOLUME]),
        amount=_num(parts[IDX_AMOUNT]),
        date=parts[IDX_DATE].strip(),
        time=parts[IDX_TIME].strip(),
        status_code=parts[IDX_STATUS].strip(),
        source="sina",
    )
    return quote.finalize()


def parse_sina_text(text: str) -> dict[str, StockQuote]:
    """整段返回体 → `{code: StockQuote}`。认不出的行直接跳过。"""
    out: dict[str, StockQuote] = {}
    for match in _SINA_RE.finditer(str(text or "")):
        symbol, payload = match.group(1), match.group(2)
        out[symbol[2:]] = parse_sina_payload(symbol[2:], payload)
    return out


def _split_tencent_stamp(raw: str) -> tuple[str, str]:
    """`20261207115911` → `("2026-12-07", "11:59:11")`。位数不够返空串。"""
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) < 14:
        return "", ""
    return (
        f"{digits[0:4]}-{digits[4:6]}-{digits[6:8]}",
        f"{digits[8:10]}:{digits[10:12]}:{digits[12:14]}",
    )


def parse_tencent_payload(code: str, payload: str) -> StockQuote:
    """解析腾讯备用源。字段布局见模块顶部 `T_*` 常量。

    腾讯源**没有停牌状态码**，所以停牌只能靠 `finalize()` 的
    「现价 0」/「现价==昨收 且 量 0」两条兜住 —— 这也正是那两条存在的理由。
    """
    parts = str(payload or "").split("~")
    if len(parts) < T_MIN_FIELDS:
        return StockQuote(code=code, status=INVALID, source="tencent")
    stamp_date, stamp_time = _split_tencent_stamp(parts[T_TIME])
    volume_hand = _num(parts[T_VOLUME_HAND])
    amount_wan = _num(parts[T_AMOUNT_WAN])
    quote = StockQuote(
        code=code,
        name=parts[T_NAME].strip(),
        open=_num(parts[T_OPEN]),
        pre_close=_num(parts[T_PRE_CLOSE]),
        price=_num(parts[T_PRICE]),
        high=_num(parts[T_HIGH]),
        low=_num(parts[T_LOW]),
        volume=None if volume_hand is None else volume_hand * 100.0,
        amount=None if amount_wan is None else amount_wan * 10000.0,
        date=stamp_date,
        time=stamp_time,
        status_code="",
        source="tencent",
    )
    return quote.finalize()


def parse_tencent_text(text: str) -> dict[str, StockQuote]:
    out: dict[str, StockQuote] = {}
    for match in _TENCENT_RE.finditer(str(text or "")):
        symbol, payload = match.group(1), match.group(2)
        out[symbol[2:]] = parse_tencent_payload(symbol[2:], payload)
    return out


# ---------------------------------------------------------------- 快照
@dataclass
class Snapshot:
    """一次全市场抓取的结果。除了行情本身，还带"这次抓得好不好"的元信息。

    元信息不是装饰：`batch_failed` 决定界面要不要提示"部分失败可重试"，
    `data_date` 决定时间戳要不要标黄（源端日期≠今天）。
    """

    quotes: list[StockQuote] = field(default_factory=list)
    batch_total: int = 0
    batch_ok: int = 0
    batch_failed: int = 0
    elapsed: float = 0.0
    errors: list[str] = field(default_factory=list)
    data_date: str = ""
    data_time: str = ""
    source: str = "sina"

    def fill_stamp(self) -> "Snapshot":
        """数据时间取**第一条带日期的返回**。全批都空则留空（界面显示「—」）。"""
        for quote in self.quotes:
            if quote.date and quote.time:
                self.data_date = quote.date
                self.data_time = quote.time
                self.source = quote.source
                break
        return self

    @property
    def stamp(self) -> str:
        return f"{self.data_date} {self.data_time}".strip()

    @property
    def is_stale(self) -> bool:
        """源端日期不是今天 → 数据可能滞后（盘前取到的是上一交易日）。"""
        return bool(self.data_date) and self.data_date != today_iso()

    @property
    def all_failed(self) -> bool:
        """整批全失败。界面据此给"重试"而不是"部分成功"。"""
        return self.batch_total > 0 and self.batch_ok == 0

    def counts(self) -> dict[str, int]:
        """三态计数。`valid` = VALID + SUSPENDED（都能算"有效返回"）。"""
        valid = suspended = invalid = 0
        for quote in self.quotes:
            if quote.status == INVALID:
                invalid += 1
            elif quote.status == SUSPENDED:
                suspended += 1
                valid += 1
            else:
                valid += 1
        return {"valid": valid, "suspended": suspended, "invalid": invalid}


@dataclass
class MarketSummary:
    """全市场概览条的口径。停牌与无效**都不计入**上涨/下跌/平盘/涨跌停。"""

    up: int = 0
    down: int = 0
    flat: int = 0
    suspended: int = 0
    invalid: int = 0
    limit_up: int = 0
    limit_down: int = 0
    amount: float = 0.0        # 元

    @property
    def valid(self) -> int:
        return self.up + self.down + self.flat + self.suspended

    @property
    def amount_text(self) -> str:
        return fmt_total_amount(self.amount)


@dataclass
class IndustryStat:
    """一个行业节点的聚合结果。字段名与行业表的列一一对应，界面不做二次加工。

    **三层复用同一个类**（docs/20 §7.2）：一级/二级/三级的统计字段完全相同，
    多建 `L2Stat`/`L3Stat` 只会多出三处格式化分支。层级差异只有两条 ——
    本层标识（`level`/`code`/`name`）与上级归属（`parent_code`/`parent_name`）。

    `l1_code`/`l1_name` 在三层行里**都填一级归属**，不是为了排序，而是为了让
    面包屑、个股过滤、「所属一级」这类跨层引用有一个稳定的落点。
    """

    l1_code: str = ""
    l1_name: str = ""
    #: 本层：l1 / l2 / l3。一级行的 code/name 与 l1_code/l1_name 相同。
    level: str = "l1"
    code: str = ""
    name: str = ""
    #: 上级：二级取一级，三级取二级；一级为空串。
    parent_code: str = ""
    parent_name: str = ""
    pct_med: float | None = None     # 该行业有效个股涨跌幅的**中位数**
    up: int = 0
    down: int = 0
    flat: int = 0
    suspended: int = 0
    limit_up: int = 0
    limit_down: int = 0
    amount: float = 0.0              # 元
    valid: int = 0                   # 有效 = VALID + SUSPENDED
    mapped: int = 0                  # 映射 = sw_l2_map.csv 该层分类码的行数
    leader_name: str = ""
    leader_pct: float | None = None
    laggard_name: str = ""
    laggard_pct: float | None = None
    _pcts: list[float] = field(default_factory=list, repr=False)

    def __post_init__(self) -> None:
        """只给 `l1_code`/`l1_name` 的老构造方式等价于一级行。

        自检与既有调用方有 `IndustryStat(l1_code="280000", l1_name="汽车")` 这种写法，
        不在这里补齐，`name` 会是空串、界面显示「—」而不是「汽车」。
        """
        if not self.code:
            self.code = self.l1_code
        if not self.name:
            self.name = self.l1_name or self.code

    def absorb(self, quote: StockQuote, limits: tuple[bool, bool] | None = None) -> None:
        """把一只股票并入本行业。无效股**直接返回**：既不占成分，也不进任何计数。

        `limits` 是 `(涨停, 跌停)` 的预算结果。三层聚合时一次遍历要往三个行业里
        各 absorb 一次，而 `is_limit_up`/`is_limit_down` 是逐股重算的属性
        （实测全市场判一遍 54ms），传进来就把三次判定压成一次：
        三层总耗时 283ms vs 405ms（docs/20 §2.3）。
        """
        if quote.status == INVALID:
            return
        self.amount += quote.amount or 0.0
        if quote.status == SUSPENDED:
            self.suspended += 1
            self.valid += 1
            return
        pct = quote.pct
        if pct is None:
            return
        self.valid += 1
        self._pcts.append(pct)
        if pct > 0:
            self.up += 1
        elif pct < 0:
            self.down += 1
        else:
            self.flat += 1
        limit_up, limit_down = limits if limits is not None else (
            quote.is_limit_up, quote.is_limit_down)
        if limit_up:
            self.limit_up += 1
        if limit_down:
            self.limit_down += 1
        if self.leader_pct is None or pct > self.leader_pct:
            self.leader_pct = pct
            self.leader_name = quote.name
        if self.laggard_pct is None or pct < self.laggard_pct:
            self.laggard_pct = pct
            self.laggard_name = quote.name

    def finalize(self) -> "IndustryStat":
        """行业涨跌幅 = 有效个股涨跌幅的**中位数**（docs/17 Q2 已拍板，不做加权）。

        为什么不是均值：银行/食品饮料里一只权重股的极端值会把整行业拉走，
        而均值对小盘噪声同样敏感；中位数抗极端值，且二级行业只有 2 只成分时仍稳健。
        """
        self.pct_med = statistics.median(self._pcts) if self._pcts else None
        return self

    @property
    def amount_yi(self) -> float:
        return self.amount / 1e8

    @property
    def level_label(self) -> str:
        """「一级」/「二级」/「三级」。导出文件名与表标题用。"""
        return LEVEL_LABELS.get(self.level, self.level)

    @property
    def small_sample(self) -> bool:
        """样本是否小到"中位数 ≈ 个股涨跌幅"。

        三级 336 个行业里有 10 个只有 1 只、87 个 ≤5 只（docs/20 §2.2）。
        不加标记时，「人力资源服务 +7.74% 领涨全市场」这种结论会被当真。
        判据用 `valid`（正常+停牌）而不是 `mapped`：停牌股不参与涨跌幅，
        一只停牌的独苗行业，中位数照样没有意义。实测两者在本快照上同集
        （映射 87 组 ≤5，有效也是 87 组），因为 4 只停牌股都在大行业里。
        """
        return 0 < self.valid <= SMALL_SAMPLE

    @property
    def coverage(self) -> str:
        """「有效/映射」。两个数必须都给：只给一个会被读成"这行业就这么多股票"。"""
        return f"{self.valid}/{self.mapped}"

    @property
    def leader_text(self) -> str:
        if self.leader_pct is None:
            return "—"
        return f"{self.leader_name} {self.leader_pct:+.2f}%"

    @property
    def laggard_text(self) -> str:
        if self.laggard_pct is None:
            return "—"
        return f"{self.laggard_name} {self.laggard_pct:+.2f}%"


# ---------------------------------------------------------------- 抓取
class QuoteClient:
    """全市场快照抓取（**只有一个动作**：给一批代码，拿回一批快照）。

    单批失败的处理是"降级"而不是"重来"：先对同一批重试（指数退避 + 抖动，
    复用 `core.daily.backoff_seconds` 的同一份定义），仍失败则整批切腾讯备用源；
    备用源也失败就把这批标 INVALID 继续下一批。全批失败由界面给"重试"提示，
    绝不在客户端里静默重跑整个市场 —— 那会把 4 秒拖成半分钟。
    """

    def __init__(
        self,
        *,
        batch_size: int = BATCH_SIZE,
        timeout: float = REQUEST_TIMEOUT,
        batch_interval: float = BATCH_INTERVAL,
        retries: int = 2,
        fallback: bool = True,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._batch_size = max(1, int(batch_size))
        self._timeout = float(timeout)
        self._batch_interval = max(0.0, float(batch_interval))
        self._retries = max(0, int(retries))
        self._fallback = bool(fallback)
        #: 可注入的睡眠函数（自检把它换成空函数，否则一次重试要等几秒）。
        self._sleep = sleep or time.sleep
        #: Session 只在 worker 线程里用，不存在跨线程共享问题；
        #: 复用连接省掉每批一次的 TCP+TLS 握手（12 批实测省 ~0.6s）。
        self._session = requests.Session()

    # ---------- 对外 ----------
    def fetch_all(
        self,
        codes: Sequence[str],
        on_progress: Callable[[int, int, float], None] | None = None,
    ) -> Snapshot:
        """串行拉全市场。`on_progress(已完成批数, 总批数, 已用秒数)` 每批回调一次。"""
        wanted = [str(code).strip() for code in codes if str(code).strip()]
        batches = [
            wanted[i:i + self._batch_size]
            for i in range(0, len(wanted), self._batch_size)
        ]
        started = time.perf_counter()
        quotes: list[StockQuote] = []
        errors: list[str] = []
        ok = 0

        for index, batch in enumerate(batches, 1):
            if on_progress is not None:
                on_progress(index, len(batches), time.perf_counter() - started)
            try:
                got = self._fetch_batch(batch)
                ok += 1
            except Exception as exc:  # noqa: BLE001 —— 单批失败不能中断整体
                log.warning("实时快照第 %s/%s 批失败（%s 只）：%s",
                            index, len(batches), len(batch), exc)
                errors.append(f"第 {index} 批（{len(batch)} 只）失败：{exc}")
                got = [StockQuote(code=code, status=INVALID, source="none") for code in batch]
            quotes.extend(got)
            if index < len(batches):
                self._sleep(self._batch_interval)

        snapshot = Snapshot(
            quotes=quotes,
            batch_total=len(batches),
            batch_ok=ok,
            batch_failed=len(batches) - ok,
            elapsed=time.perf_counter() - started,
            errors=errors,
        ).fill_stamp()
        log.info(
            "实时快照抓取完成 · %s 只 · %s/%s 批成功 · %.1fs · 数据时间 %s",
            len(quotes), ok, len(batches), snapshot.elapsed, snapshot.stamp or "-",
        )
        return snapshot

    def fetch_codes(self, codes: Sequence[str]) -> list[StockQuote]:
        """只补指定代码（界面上的"重试无效"用）。返回顺序与入参一致。"""
        wanted = [str(code).strip() for code in codes if str(code).strip()]
        if not wanted:
            return []
        return self._fetch_batch(wanted)

    # ---------- 内部 ----------
    def _fetch_batch(self, codes: Sequence[str]) -> list[StockQuote]:
        """一批 500 只。主源失败自动降级到备用源。"""
        try:
            return self._fetch_sina(codes)
        except Exception as exc:  # noqa: BLE001
            if not self._fallback:
                raise
            log.warning("新浪源失败，改用腾讯备用源（%s 只）：%s", len(codes), exc)
            try:
                return self._fetch_tencent(codes)
            except Exception as fallback_exc:  # noqa: BLE001
                raise QuoteError(
                    f"主源与备用源均失败：{exc} / {fallback_exc}"
                ) from fallback_exc

    def _fetch_sina(self, codes: Sequence[str]) -> list[StockQuote]:
        symbols = [to_symbol(code) for code in codes]
        url = SINA_URL + ",".join(symbols)
        last: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                resp = self._session.get(url, headers=SINA_HEADERS, timeout=self._timeout)
                resp.raise_for_status()
                # 强制 GBK：不设的话 requests 按 ISO-8859-1 猜，中文名全是乱码
                resp.encoding = "gbk"
                parsed = parse_sina_text(resp.text)
                if not parsed:
                    raise QuoteError("新浪返回体里没有任何 hq_str 行")
                return self._fill_missing(codes, parsed)
            except QuoteError:
                raise
            except Exception as exc:  # noqa: BLE001 —— 网络类错误才重试
                last = exc
                log.warning("新浪第 %s/%s 次请求失败：%s", attempt + 1, self._retries + 1, exc)
                if attempt < self._retries:
                    self._sleep(backoff_seconds(attempt, base=0.4, cap=2.0))
        raise QuoteError(f"新浪请求失败（已重试 {self._retries} 次）：{last}")

    def _fetch_tencent(self, codes: Sequence[str]) -> list[StockQuote]:
        symbols = [to_symbol(code) for code in codes]
        url = TENCENT_URL + ",".join(symbols)
        resp = self._session.get(url, headers=TENCENT_HEADERS, timeout=self._timeout)
        resp.raise_for_status()
        resp.encoding = "gbk"
        parsed = parse_tencent_text(resp.text)
        if not parsed:
            raise QuoteError("腾讯返回体里没有任何 v_ 行")
        return self._fill_missing(codes, parsed)

    @staticmethod
    def _fill_missing(
        codes: Sequence[str], parsed: dict[str, StockQuote]
    ) -> list[StockQuote]:
        """按入参顺序对齐；源端没给的代码补一个 INVALID 占位。

        为什么必须补齐：界面上的「有效 N / 无效 M」要能对上"请求了多少只"，
        少一行就等于悄悄少统计一只，用户拿两个数相减会得到莫名其妙的差额。
        """
        out: list[StockQuote] = []
        for code in codes:
            key = str(code).strip()
            quote = parsed.get(key)
            out.append(quote if quote is not None else StockQuote(code=key, status=INVALID, source="none"))
        return out


# ---------------------------------------------------------------- 聚合
def attach_sw(quotes: Sequence[StockQuote], swmap: SwMap | None = None) -> int:
    """从本地申万映射表回填一/二/三级行业（零请求）。返回命中只数。

    名称也顺手补：源端偶发名称为空，而映射表里本来就有 name 列。
    二级/三级的**分类码同时回填** —— 聚合按码分组，不按名（见 `StockQuote` 注释）。
    """
    sw = swmap or get_map()
    hit = 0
    for quote in quotes:
        entry = sw.get(quote.code)
        if entry is None:
            continue
        quote.l1_code = entry.l1_code
        quote.l1_name = entry.l1_name
        quote.l2_code = entry.l2_code
        quote.l2_name = entry.l2_name
        quote.l3_code = entry.l3_code
        quote.l3_name = entry.l3_name
        if not quote.name:
            quote.name = entry.name
        hit += 1
    return hit


def _seed_stat(
    groups: dict[str, IndustryStat],
    level: str,
    code: str,
    name: str,
    l1_code: str,
    l1_name: str,
    parent_code: str,
    parent_name: str,
) -> IndustryStat:
    """取或建一个行业节点。`mapped` 由调用方累加（骨架与兜底两条路径口径不同）。"""
    stat = groups.get(code)
    if stat is None:
        stat = groups[code] = IndustryStat(
            l1_code=l1_code,
            l1_name=l1_name,
            level=level,
            code=code,
            name=name or code or UNCLASSIFIED_NAME,
            parent_code=parent_code,
            parent_name=parent_name,
        )
    return stat


def build_all_level_stats(
    quotes: Sequence[StockQuote], swmap: SwMap | None = None
) -> dict[str, list[IndustryStat]]:
    """**一次遍历同时聚合三层**，返回 `{"l1": [...], "l2": [...], "l3": [...]}`。

    为什么不是三个独立函数：`is_limit_up` / `is_limit_down` 是逐股重算的属性，
    全市场判一遍 54ms。三层各算一遍等于判三遍（实测 405ms），一次遍历并把
    `(涨停, 跌停)` 传给 `absorb()` 只要 283ms（docs/20 §2.3）。

    两个口径必须分开数，否则「有效 0/0」会被读成"这行业没有成分股"：

    * **映射**（分母）来自 `sw_l2_map.csv`：遍历映射表逐层累加。某个行业本次
      一只都没返回，映射数仍是它的真实行数。
    * **有效**（分子）来自本次返回：VALID + SUSPENDED，INVALID 不占。

    维度一律按**分类码**（`l2_code`/`l3_code`）分组。按名相等在申万改名或出现
    同名节点时会静默合并，而当前 131/336 个名称与码一一对应，是按码的前提。
    """
    sw = swmap or get_map()
    groups: dict[str, dict[str, IndustryStat]] = {level: {} for level in LEVELS}

    # 1) 骨架 + 分母：遍历映射表一次，三层同时累加 mapped
    for code, _name in sw.stock_options():
        entry = sw.get(code)
        if entry is None:
            continue
        _seed_stat(groups["l1"], "l1", entry.l1_code, entry.l1_name,
                   entry.l1_code, entry.l1_name, "", "").mapped += 1
        _seed_stat(groups["l2"], "l2", entry.l2_code, entry.l2_name,
                   entry.l1_code, entry.l1_name,
                   entry.l1_code, entry.l1_name).mapped += 1
        _seed_stat(groups["l3"], "l3", entry.l3_code, entry.l3_name,
                   entry.l1_code, entry.l1_name,
                   entry.l2_code, entry.l2_name).mapped += 1

    # 2) 一次遍历吸收：涨跌停只判一次，三层共用
    for quote in quotes:
        limits = (False, False)
        if quote.status != INVALID:
            limits = (quote.is_limit_up, quote.is_limit_down)
        for level, key, name, parent_code, parent_name in (
            ("l1", quote.l1_code, quote.l1_name, "", ""),
            ("l2", quote.l2_code, quote.l2_name, quote.l1_code, quote.l1_name),
            ("l3", quote.l3_code, quote.l3_name, quote.l2_code, quote.l2_name),
        ):
            stat = groups[level].get(key)
            if stat is None:
                # 映射表里没有的股票（新股/退市残留）：现建一行，不混进任何已知行业
                stat = _seed_stat(groups[level], level, key, name,
                                  quote.l1_code, quote.l1_name, parent_code, parent_name)
            if not key:
                # 未分类：每只自己就是分母，否则会显示「1/0」
                stat.mapped += 1
            stat.absorb(quote, limits)

    out: dict[str, list[IndustryStat]] = {}
    for level in LEVELS:
        rows = list(groups[level].values())
        for stat in rows:
            stat.finalize()
        rows.sort(key=lambda item: (item.code, item.name))
        out[level] = rows
    return out


def build_industry_stats(
    quotes: Sequence[StockQuote], swmap: SwMap | None = None
) -> list[IndustryStat]:
    """按一级行业聚合（保留原签名，内部转调三层聚合的 l1 档）。

    现有调用方（`ui/swlive_page.py` 的 worker、`python -m core.quote`）零改动。
    """
    return build_all_level_stats(quotes, swmap)["l1"]


def build_summary(quotes: Sequence[StockQuote]) -> MarketSummary:
    """全市场概览条。停牌/无效**都不进**涨跌家数与涨跌停家数。"""
    summary = MarketSummary()
    for quote in quotes:
        if quote.status == INVALID:
            summary.invalid += 1
            continue
        summary.amount += quote.amount or 0.0
        if quote.status == SUSPENDED:
            summary.suspended += 1
            continue
        pct = quote.pct
        if pct is None:
            continue
        if pct > 0:
            summary.up += 1
        elif pct < 0:
            summary.down += 1
        else:
            summary.flat += 1
        if quote.is_limit_up:
            summary.limit_up += 1
        if quote.is_limit_down:
            summary.limit_down += 1
    return summary


# ---------------------------------------------------------------- 自测
def _main() -> int:
    """`python -m core.quote`：拉一次全市场并打印 31 个行业的前 5 行。

    存在的理由很实际：界面出问题时，第一个要回答的问题是"数据本身对不对"。
    有这个入口就不用起界面、不用连数据库，一条命令看到有效/无效只数与行业排行。
    """
    from core import applog

    applog.setup_logging(level="INFO", console=True)
    sw = get_map()
    codes = [code for code, _name in sw.stock_options()]
    print(f"申万映射 {sw.rows} 只 · 请求 {len(codes)} 只 · "
          f"预计 {-(-len(codes) // BATCH_SIZE)} 批")

    client = QuoteClient()

    def on_batch(done: int, total: int, elapsed: float) -> None:
        print(f"  第 {done}/{total} 批 · 已用 {elapsed:.1f}s")

    snapshot = client.fetch_all(codes, on_progress=on_batch)
    attach_sw(snapshot.quotes, sw)
    stats = build_industry_stats(snapshot.quotes, sw)
    summary = build_summary(snapshot.quotes)
    counts = snapshot.counts()

    print()
    print(f"耗时 {snapshot.elapsed:.1f}s · 批次 {snapshot.batch_ok}/{snapshot.batch_total} 成功 · "
          f"数据时间 {snapshot.stamp or '—'}{'（非当日）' if snapshot.is_stale else ''}")
    print(f"有效 {counts['valid']} / 无效 {counts['invalid']} · 停牌 {counts['suspended']} · "
          f"上涨 {summary.up} / 下跌 {summary.down} / 平盘 {summary.flat} · "
          f"涨停 {summary.limit_up} / 跌停 {summary.limit_down} · 总成交 {summary.amount_text}")
    if snapshot.errors:
        for line in snapshot.errors:
            print(f"  ! {line}")

    ranked = [stat for stat in stats if stat.pct_med is not None]
    ranked.sort(key=lambda item: item.pct_med or 0.0, reverse=True)
    print()
    print(f"行业 {len(stats)} 个 · 有涨跌幅 {len(ranked)} 个 · 前 5 行：")
    header = f"{'一级行业':<10}{'涨跌幅':>9}{'上涨':>6}{'下跌':>6}{'停牌':>6}{'成交额(亿)':>12}  {'领涨股':<16}{'有效/映射':>10}"
    print(header)
    for stat in ranked[:5]:
        pct_text = f"{stat.pct_med:+.2f}%"
        print(
            f"{stat.l1_name:<10}{pct_text:>9}{stat.up:>6}{stat.down:>6}{stat.suspended:>6}"
            f"{stat.amount_yi:>12,.2f}  {stat.leader_text:<16}{stat.coverage:>10}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())

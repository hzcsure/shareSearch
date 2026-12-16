"""股票筛选页的取数契约层：条件对象、市场日历、股票池、元数据、分块取数。

这一层只做「读库 + 校验 + 组织」，**不含任何判定逻辑**（判定在
`core/screen_engine.py`）与任何界面代码（在 `ui/screen_page.py`）。分这么细是
因为本页最容易错的三处全在边界上，而它们分别落在三个文件里，互不遮挡：

* 参数域（`1 ≤ M ≤ N ≤ 250`）—— 本文件 `ScreenCondition.validate()`；
* 日历语义（**市场交易日**，不是该股有成交的日子）—— 本文件 `load_meta()`；
* 窗口不含判定日 —— `screen_engine.py` 的「先判定、后压栈」顺序。

**判定日不需要绝对日期输入**：用户只给 `M`（观察最近多少个交易日）与 `N`
（参照窗口），判定日集合由数据截止日 `D_max` 反推。因此 `fact_daily` 的起点
是滚动窗口（`prune_daily` 会剪旧），所有日期都必须**动态读库**，不得硬编码。

只读连接用 `mode=ro` URI：本页全程不写库。也不能复用 `RatingStore._connect()`，
它会执行 `PRAGMA journal_mode=WAL`（写操作），在只读连接上会报错。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Sequence

from core.applog import get_logger

log = get_logger("screen")

# ---- 参数域 ---------------------------------------------------------------
MIN_M, MAX_M = 1, 250
MIN_N, MAX_N = 1, 250

# 每块的交易日数。20 不是随手取的：实测同一批 38.9 万行，按 20 个交易日
# `BETWEEN` 分块 1.76s，而 `WHERE trade_date>=? ORDER BY code` 是 12.71s（冷）——
# 后者让计划退化成「扫整个 idx_daily_code 再回表」。分块同时给取消提供检查点。
BLOCK_DAYS = 20

DIR_HIGH = "high"
DIR_LOW = "low"
DIRECTIONS = (DIR_HIGH, DIR_LOW)
DIR_LABEL = {DIR_HIGH: "突破 {n} 日新高", DIR_LOW: "跌破 {n} 日新低"}

# 区间内多次突破时展示哪一次。只改「展示哪一根」，不改「是否入选」。
AGG_RECENT = "recent"
AGG_FIRST = "first"
AGG_STRONG = "strong"
AGG_MODES = (AGG_RECENT, AGG_FIRST, AGG_STRONG)
AGG_LABEL = {AGG_RECENT: "最近一次", AGG_FIRST: "首次", AGG_STRONG: "最强一次"}


class ScreenError(RuntimeError):
    """带错误码的筛选异常。错误码与 `docs/22` §10 的 E01–E08 对应。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True)
class ScreenCondition:
    """一次筛选的全部输入。**没有 start/end**：判定日由 M 从数据截止日反推。

    `m_days` 观察窗口（最近多少个市场交易日）、`n_days` 参照窗口（每个判定日
    往前看多少个交易日）。`first_break_k`（P1）为 0 表示不做「首次突破」约束。
    """

    direction: str = DIR_HIGH
    m_days: int = 10
    n_days: int = 60
    include_live: bool = False
    first_break_k: int = 0
    min_samples_pct: int = 80
    exclude_small: bool = False
    agg_mode: str = AGG_RECENT

    # ---- 校验 ----
    def validate(self) -> list[str]:
        """返回人话错误列表（空 = 合法）。UI 直接显示，引擎入口再断言一次。"""
        errs: list[str] = []
        if self.direction not in DIRECTIONS:
            errs.append(f"方向只能是 {DIR_HIGH} / {DIR_LOW}")
        if self.agg_mode not in AGG_MODES:
            errs.append(f"归并模式只能是 {AGG_MODES}")
        if not (MIN_M <= int(self.m_days) <= MAX_M):
            errs.append(f"观察天数 M 需在 {MIN_M}–{MAX_M} 之间")
        if not (MIN_N <= int(self.n_days) <= MAX_N):
            errs.append(f"参照天数 N 需在 {MIN_N}–{MAX_N} 之间")
        if int(self.m_days) > int(self.n_days):
            errs.append("观察天数 M 不能大于参照天数 N（M=60、N=20 时几乎每只票都会命中）")
        if self.first_break_k < 0:
            errs.append("首次突破回看天数不能为负")
        if not (0 <= int(self.min_samples_pct) <= 100):
            errs.append("最小样本比例需在 0–100 之间")
        return errs

    def check(self) -> None:
        errs = self.validate()
        if errs:
            raise ScreenError("E01", "；".join(errs))

    # ---- 派生 ----
    @property
    def buffer_days(self) -> int:
        """最早判定日之前还要多读多少天。首次突破要求更长缓冲时取 `max`。"""
        return max(int(self.n_days), int(self.first_break_k))

    @property
    def scan_days(self) -> int:
        """扫描的交易日数 = M + max(N, K)。这是耗时的唯一自变量。"""
        return int(self.m_days) + self.buffer_days

    def fingerprint(self) -> dict:
        """条件指纹（缓存键的一半）。数据签名由 `screen_cache` 另加。"""
        return {
            "v": 1,
            "dir": self.direction,
            "m": int(self.m_days),
            "n": int(self.n_days),
            "live": bool(self.include_live),
            "k": int(self.first_break_k),
            "minpct": int(self.min_samples_pct),
            "exsmall": bool(self.exclude_small),
            "agg": self.agg_mode,
        }

    def label(self) -> str:
        head = DIR_LABEL[self.direction].format(n=int(self.n_days))
        return f"{head} · 观察最近 {int(self.m_days)} 个交易日"

    def describe(self) -> str:
        """摘要条用的一句话（含参数与缓冲），不写死任何日期。"""
        return (
            f"{self.label()} · 参照窗口不含判定日 · 扫描 {self.scan_days} 个交易日"
        )


@dataclass
class ScreenMeta:
    """一次筛选的库侧事实：日历、池子、基准日、判定日位置。

    `calendar` 是**市场交易日**序列（`DISTINCT trade_date`，升序）；勾选实时且
    快照日晚于库内截止日时，尾部追加一天。中间缺的交易日**不补**（D6）。
    """

    data_start: str = ""
    data_end: str = ""
    calendar: list[str] = field(default_factory=list)
    pool: int = 0
    pool_codes: list[str] = field(default_factory=list)
    delisted: set[str] = field(default_factory=set)
    names: dict[str, str] = field(default_factory=dict)
    l1_names: dict[str, str] = field(default_factory=dict)
    judge_idx: list[int] = field(default_factory=list)
    scan_from: int = 0
    scan_to: int = 0
    live_date: str = ""

    # ---- 查询 ----
    @property
    def day_count(self) -> int:
        return len(self.calendar)

    @property
    def base_date(self) -> str:
        """复权与展示的基准日 = 最后一个判定日（不是「今天」，也不写死）。"""
        return self.calendar[self.judge_idx[-1]] if self.judge_idx else self.data_end

    @property
    def judge_first(self) -> str:
        return self.calendar[self.judge_idx[0]] if self.judge_idx else ""

    @property
    def judge_last(self) -> str:
        return self.calendar[self.judge_idx[-1]] if self.judge_idx else ""

    def block_ranges(self, size: int = BLOCK_DAYS) -> list[tuple[int, int]]:
        out: list[tuple[int, int]] = []
        lo = self.scan_from
        while lo <= self.scan_to:
            hi = min(lo + size - 1, self.scan_to)
            out.append((lo, hi))
            lo = hi + 1
        return out


# ---- 连接 -----------------------------------------------------------------
def open_ro(path: str | Path) -> sqlite3.Connection:
    """只读打开。**不要**在这里执行任何 PRAGMA 写操作（含 journal_mode）。"""
    p = Path(path)
    if not p.exists():
        raise ScreenError("E01", f"日线库不存在：{p}")
    try:
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=15.0)
    except sqlite3.Error as exc:
        raise ScreenError("E02", f"打开日线库失败：{exc}") from exc
    # 与 RatingStore 同口径的页缓存（读侧同样受益，且只影响本连接）
    conn.execute("PRAGMA cache_size=-65536")
    return conn


def data_signature(conn: sqlite3.Connection) -> dict:
    """数据签名（缓存键的另一半）。在热缓存下约 5ms。

    **绝不能用文件 mtime**：`rating.db` 是 WAL 模式，实测主文件 mtime 停在
    2026-12-07 00:23 而库里已有 2026-12-08 的数据 —— 用 mtime 做失效键会永不失效。

    **也不要写 `SELECT MIN(trade_date), MAX(trade_date)`**：实测 2.5s，SQLite 对这个
    形式没走索引优化；而 `ORDER BY trade_date LIMIT 1` 是 0.00s。
    """
    first = conn.execute(
        "SELECT trade_date FROM fact_daily ORDER BY trade_date ASC LIMIT 1"
    ).fetchone()
    last = conn.execute(
        "SELECT trade_date FROM fact_daily ORDER BY trade_date DESC LIMIT 1"
    ).fetchone()
    if not first or not last:
        return {"start": "", "end": "", "rows": 0}
    end = last[0]
    n = conn.execute(
        "SELECT COUNT(*) FROM fact_daily WHERE trade_date = ?", (end,)
    ).fetchone()[0]
    return {"start": first[0] or "", "end": end, "rows": int(n)}


# ---- 元数据 ---------------------------------------------------------------
@dataclass
class MetaBase:
    """与条件无关的库侧事实，可跨多次查询复用（按数据签名失效）。

    单独拆出来是因为它的读取成本是秒级（`DISTINCT code` 扫索引约 1.9s），
    而用户会连续改 M/N 试多次；不缓存的话每次筛选都白等两秒。
    """

    data_start: str = ""
    data_end: str = ""
    calendar: list[str] = field(default_factory=list)
    delisted: set[str] = field(default_factory=set)
    names: dict[str, str] = field(default_factory=dict)
    codes: list[str] = field(default_factory=list)
    signature: dict = field(default_factory=dict)

    @property
    def pool(self) -> int:
        return len([c for c in self.codes if c not in self.delisted])


def load_base(conn: sqlite3.Connection, signature: dict | None = None) -> MetaBase:
    """读日历 / 股票池 / 退市集 / 名称。热缓存下约 1.8s，需由调用方缓存。

    **日历取自 `daily_ingest` 台账（726 行，6ms），不是 `DISTINCT trade_date`**：
    后者实测冷缓存 9.73s / 热 1.34s —— 它要扫全部 393 万行索引才凑出 726 个不同值。
    台账与本项目所有入库路径同源（`save_daily` 必写），行数与 `DISTINCT` 实测一致
    （726 行，首末 2023-12-08 / 2026-12-08）。台账为空时才回退慢查询。

    **不要用 `fact_daily LEFT JOIN dim_stock` 一次查完**：实测那条语句要扫 393 万行
    做 join，20.1s；拆成两次查询只要 2s 级，同一份结果差 8 倍。
    """
    dates = [
        r[0]
        for r in conn.execute(
            "SELECT trade_date FROM daily_ingest WHERE row_count > 0 ORDER BY trade_date"
        )
    ]
    if not dates:
        dates = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT trade_date FROM fact_daily ORDER BY trade_date ASC"
            )
        ]
    if not dates:
        raise ScreenError("E03", "日线库为空：请先在【历史日线】页入库")
    codes = [r[0] for r in conn.execute("SELECT DISTINCT code FROM fact_daily")]
    delisted: set[str] = set()
    names: dict[str, str] = {}
    try:
        for code, name, delist in conn.execute(
            "SELECT code, name, delist_date FROM dim_stock"
        ):
            if delist:
                delisted.add(code)
            if name:
                names[code] = name
    except sqlite3.Error as exc:
        log.warning("读取 dim_stock 失败（名称/退市集为空）：%s", exc)
    return MetaBase(
        data_start=dates[0], data_end=dates[-1], calendar=dates,
        delisted=delisted, names=names, codes=codes,
        signature=dict(signature or {}),
    )


def build_meta(
    base: MetaBase,
    cond: ScreenCondition,
    live_date: str = "",
    l1_names: dict[str, str] | None = None,
) -> ScreenMeta:
    """在 `MetaBase` 上叠加条件相关的派生量：判定日位置、扫描区间。

    Args:
        live_date: 实时快照日（未勾选时传空）。晚于库内截止日才追加到日历尾部。
        l1_names: `{l1_code: 一级行业名}`，由调用方从申万映射表取；缺失时展示为空。
    """
    cond.check()
    calendar = list(base.calendar)
    appended = ""
    if live_date and live_date > base.data_end:
        # 只在尾部追加一天；库与快照之间缺的交易日**不补假 bar**（PRD D6）
        calendar.append(live_date)
        appended = live_date

    pool_codes = [c for c in base.codes if c not in base.delisted]
    if not pool_codes:
        raise ScreenError("E03", "股票池为空（全部被判定为已退市？）")

    m = int(cond.m_days)
    if m > len(calendar):
        raise ScreenError(
            "E08", f"观察天数 M={m} 超出库内可用交易日 {len(calendar)}，请调小 M"
        )
    judge_idx = list(range(len(calendar) - m, len(calendar)))
    buf = cond.buffer_days
    scan_from = max(0, judge_idx[0] - buf)
    scan_to = judge_idx[-1]
    if judge_idx[0] < buf:
        # 不是错误：前置缓冲不足只会让最早那天的 cnt 偏小（样本不足），
        # 由界面标记而不是拒绝查询。E08 只在 M 本身放不下时触发。
        log.info("前置缓冲不足：需 %s 天，可用 %s 天", buf, judge_idx[0])

    return ScreenMeta(
        data_start=base.data_start,
        data_end=base.data_end,
        calendar=calendar,
        pool=len(pool_codes),
        delisted=set(base.delisted),
        names=dict(base.names),
        l1_names=dict(l1_names or {}),
        judge_idx=judge_idx,
        scan_from=scan_from,
        scan_to=scan_to,
        live_date=appended,
        pool_codes=pool_codes,
    )


def load_meta(
    conn: sqlite3.Connection,
    cond: ScreenCondition,
    live_date: str = "",
    l1_names: dict[str, str] | None = None,
) -> ScreenMeta:
    """一次性读库并组装（不缓存版）。页面路径应改用 `load_base` + `build_meta`。"""
    return build_meta(load_base(conn, data_signature(conn)), cond, live_date, l1_names)


def iter_blocks(
    conn: sqlite3.Connection,
    meta: ScreenMeta,
    size: int = BLOCK_DAYS,
) -> Iterator[tuple[int, int, list[tuple[str, str, float, float]]]]:
    """按交易日分块取 4 列：`code, trade_date, close, adj_factor`。

    **不要加 `ORDER BY code`**：实测同一批 38.9 万行，加了之后计划从
    `SEARCH ... autoindex (trade_date>?)` 退化为 `SCAN ... USING INDEX idx_daily_code`，
    冷缓存 12.71s vs 2.12s。按 code 归组一律在 Python 侧做。

    只取 4 列也是实测结论：4 列与 6 列只差 0.4s（3.88 vs 4.27），而为省列改表
    结构不值得；反过来，取 `read_daily()` 的 17 列（返回 dict）会让峰值内存到
    数百 MB，本页禁止走那条路。
    """
    for lo, hi in meta.block_ranges(size):
        d0 = meta.calendar[lo]
        d1 = meta.calendar[hi]
        try:
            rows = conn.execute(
                "SELECT code, trade_date, close, adj_factor FROM fact_daily "
                "WHERE trade_date BETWEEN ? AND ?",
                (d0, d1),
            ).fetchall()
        except sqlite3.Error as exc:
            raise ScreenError("E05", f"读取日线失败（{d0}~{d1}）：{exc}") from exc
        yield lo, hi, rows


# ---- 行业映射 -------------------------------------------------------------
#: 行业池小于该值时不给命中率（实测 20 个二级池 <10 只，「乘用车 8/8=100%」只是
#: 8 只票全跌，不是整个行业在动）。
MIN_POOL = 10

#: 未分类组的占位码。空串在 Counter / 字典里容易与「键不存在」混淆，统一成这个。
UNCLASSIFIED = "?"


@dataclass
class IndustryMap:
    """基准日口径的个股行业归属。**命中统计的分子与分母必须共用这一份**。

    为什么不能直接用 `fetch_display_rows()` 那一列：它取的是**突破日**的分类，
    而统计的分母是基准日的池子。混用时「分子含基准日停牌票、分母不含」，
    实测会算出 `命中 3 / 池 2 = 150%`（docs/23 §6.1）。这里覆盖的是
    `ScreenMeta.pool_codes`（全部非退市票），因此命中集合一定是它的子集。
    """

    base_date: str = ""
    l1: dict[str, str] = field(default_factory=dict)       # code -> l1_code（'' = 未分类）
    l2: dict[str, str] = field(default_factory=dict)       # code -> l2_code
    l1_names: dict[str, str] = field(default_factory=dict)
    l2_names: dict[str, str] = field(default_factory=dict)
    l2_parent: dict[str, str] = field(default_factory=dict)  # l2_code -> l1_code
    fallback: int = 0          # 基准日停牌、回退到最近一根有分类 bar 的只数
    unclassified: int = 0      # 完全没有分类的只数

    def l1_of(self, code: str) -> str:
        return self.l1.get(code, "")

    def l2_of(self, code: str) -> str:
        return self.l2.get(code, "")

    def l1_label(self, code: str) -> str:
        code = code or ""
        if not code:
            return "未分类"
        return self.l1_names.get(code, code)

    def l2_label(self, code: str) -> str:
        code = code or ""
        if not code:
            return "未分类"
        return self.l2_names.get(code, code)


def load_industry_map(
    conn: sqlite3.Connection,
    base_date: str,
    codes: Sequence[str],
) -> IndustryMap:
    """读基准日的 `l1_code / l2_code`，并给停牌票做**惰性回退**。

    成本（实测）：基准日 5579 行一次查询 33–35ms；每个停牌票的逐只回退
    0.1–0.3ms（通常 0–2 只）。**不要**改成「对全池逐只查最近分类」——
    实测 382ms，慢 11 倍且没有收益。

    参数 `codes` 传 `ScreenMeta.pool_codes`（已剔退市），返回的映射覆盖其中
    每一只；`l1[code] == ''` 表示**已确认未分类**，与「不在映射里」不同。
    """
    out = IndustryMap(base_date=base_date)
    want = set(codes)
    try:
        rows = conn.execute(
            "SELECT code, l1_code, l2_code FROM fact_daily WHERE trade_date = ?",
            (base_date,),
        ).fetchall()
    except sqlite3.Error as exc:
        raise ScreenError("E05", f"读取行业分类失败（{base_date}）：{exc}") from exc

    for code, l1c, l2c in rows:
        if code not in want:
            continue
        out.l1[code] = (l1c or "").strip()
        out.l2[code] = (l2c or "").strip()

    missing = [c for c in codes if c not in out.l1]
    if missing:
        # 基准日停牌 → 该股当日整行缺失。回退到最近一根**有分类**的 bar，
        # 避免把它错算进「未分类」池（那会让命中率虚高）。
        sql = (
            "SELECT l1_code, l2_code FROM fact_daily "
            "WHERE code = ? AND trade_date <= ? "
            "  AND l1_code IS NOT NULL AND l1_code <> '' "
            "ORDER BY trade_date DESC LIMIT 1"
        )
        for code in missing:
            row = conn.execute(sql, (code, base_date)).fetchone()
            if row is None:
                out.l1[code] = ""
                out.l2[code] = ""
                continue
            out.l1[code] = (row[0] or "").strip()
            out.l2[code] = (row[1] or "").strip()
            out.fallback += 1

    try:
        for l2c, l2n, l1c, l1n in conn.execute(
            "SELECT l2_code, l2_name, l1_code, l1_name FROM dim_sw_l2"
        ):
            out.l2_names[l2c] = l2n or ""
            out.l1_names.setdefault(l1c, l1n or "")
            out.l2_parent[l2c] = l1c
    except sqlite3.Error as exc:
        log.warning("读取 dim_sw_l2 失败（行业名将退化为分类码）：%s", exc)

    out.unclassified = sum(1 for c in codes if not out.l1.get(c))
    return out


# ---- 展示字段补查 ---------------------------------------------------------
def fetch_display_rows(
    conn: sqlite3.Connection,
    pairs: Sequence[tuple[str, str]],
) -> dict[tuple[str, str], dict]:
    """给「每只票最终展示的那一行」补 pct_chg / vol / amount / l1_code。

    为什么补查而不是主扫描一次取全：主扫描要搬 30–170 万行，多取两列会让每行
    的元组更大；而展示行只有命中数那么多（几百到几千）。逐条按主键命中走
    `sqlite_autoindex_fact_daily_1`，实测 3000 条约 0.1–0.3s。
    """
    out: dict[tuple[str, str], dict] = {}
    sql = (
        "SELECT pct_chg, vol, amount, l1_code FROM fact_daily "
        "WHERE code = ? AND trade_date = ?"
    )
    for code, day in pairs:
        row = conn.execute(sql, (code, day)).fetchone()
        if row is None:
            out[(code, day)] = {"pct_chg": None, "vol": None, "amount": None, "l1_code": ""}
            continue
        out[(code, day)] = {
            "pct_chg": row[0],
            "vol": row[1],
            "amount": row[2],
            "l1_code": row[3] or "",
        }
    return out

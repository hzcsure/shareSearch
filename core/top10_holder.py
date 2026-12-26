"""十大股东 / 十大流通股东（``top10_holders`` / ``top10_floatholders``）取数、规范化与查询。

设计见 ``docs/33``（§10 技术方案 + §11 最终口径）。

三层模型：
* ``raw_top10_holder``：一份公告 × 一行股东（原始留档；历史版本靠 ``ann_date`` 区分）；
* ``top10_board``：一股 × 一期 × 一口径一行（榜单头：选用公告、行数、版本、内容指纹）；
* ``cur_top10_holder``：当前口径 = 最新公告的整榜，一行一名次。

另含 ``top10_period_stat``（按期覆盖统计，回填包使用）、``top10_ingest_run``（批次日志）、
``top10_manual_merge``（同公告同名多行的手工合并规则，**只在读取层生效**，不删 raw、
不改 cur、不写 board）。

不 import ``core.holder_num``（保持模块独立）；只复用 ``core.report_period`` 的期次定义
与 ``core.swmap`` 的映射/接口常量。
"""
from __future__ import annotations

import hashlib
import math
import sqlite3
import threading
import time
from collections import Counter, OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

import requests

from core import report_period as rp
from core.applog import get_logger
from core.swmap import TUSHARE_API, load_token

log = get_logger("top10")

# ---------------------------------------------------------------- 常量
DATASET_FLOATHOLDERS = "floatholders"      # 十大流通股东（默认）
DATASET_HOLDERS = "holders"                # 十大股东
DATASETS = (DATASET_FLOATHOLDERS, DATASET_HOLDERS)
DATASET_LABELS = {
    DATASET_FLOATHOLDERS: "十大流通股东",
    DATASET_HOLDERS: "十大股东",
}
API_NAMES = {
    DATASET_FLOATHOLDERS: "top10_floatholders",
    DATASET_HOLDERS: "top10_holders",
}

#: 接口单页返回上限（实测 6000 封顶，调大 ``limit`` 无效）
PAGE_LIMIT = 6000
#: 按期回填最多翻页数（防死循环 / 防静默截断）
MAX_PAGES = 14
#: 单股区间拉取最多翻页数（正常 1 页；防将来长历史被截断）
STOCK_MAX_PAGES = 5
#: 按期回填页间节流（秒）
PAGE_INTERVAL = 0.3
REQUEST_TIMEOUT = 60.0

#: 单股【拉取数据】默认窗口：近 4 个季末；可选「全部历史」
STOCK_QUARTERS_DEFAULT = 4
STOCK_QUARTERS = STOCK_QUARTERS_DEFAULT
STOCK_WINDOW_RECENT = "近 4 期"
STOCK_WINDOW_ALL = "全部历史"
STOCK_WINDOW_CHOICES = (STOCK_WINDOW_RECENT, STOCK_WINDOW_ALL)
#: 「全部历史」的起始日（compact 格式 YYYYMMDD）
HISTORY_START = "19900101"

#: 一期被认定为「全市场」的最低沪深覆盖率
FULL_MARKET_RATIO = 0.80

#: 对比状态（与 UI 共用同一套常量）
STATE_NEW, STATE_ADD, STATE_CUT = "新进前十", "增持", "减持"
STATE_FLAT, STATE_EXIT, STATE_NONE = "不变", "退出前十", "未对比"
CHANGE_STATES = (STATE_NEW, STATE_ADD, STATE_CUT, STATE_FLAT, STATE_EXIT, STATE_NONE)

#: 接口固定 9 列（没有 rank 列，名次由本层派生）
TOP10_FIELDS = [
    "ts_code", "ann_date", "end_date", "holder_name",
    "hold_amount", "hold_ratio", "hold_float_ratio", "hold_change", "holder_type",
]

SCHEMA = rp.PERIOD_SCHEMA + """
-- ① 原始公告层：一份公告 × 一行股东（只增不删；同公告重复拉取只刷新 last_seen_at）
CREATE TABLE IF NOT EXISTS raw_top10_holder (
    dataset          TEXT NOT NULL,
    ts_code          TEXT NOT NULL,
    end_date         TEXT NOT NULL,
    ann_date         TEXT NOT NULL,
    seq              INTEGER NOT NULL,
    holder_name      TEXT NOT NULL,
    holder_type      TEXT NOT NULL DEFAULT '',
    hold_amount      REAL,
    hold_ratio       REAL,
    hold_float_ratio REAL,
    hold_change      REAL,
    first_seen_at    TEXT NOT NULL DEFAULT '',
    last_seen_at     TEXT NOT NULL DEFAULT '',
    run_id           INTEGER,
    PRIMARY KEY (dataset, ts_code, end_date, ann_date, seq)
);
CREATE INDEX IF NOT EXISTS idx_raw_top10_end ON raw_top10_holder(dataset, end_date);
CREATE INDEX IF NOT EXISTS idx_raw_top10_ts  ON raw_top10_holder(dataset, ts_code, end_date);

-- ② 榜单头：每股每期每口径一行
CREATE TABLE IF NOT EXISTS top10_board (
    dataset      TEXT NOT NULL,
    ts_code      TEXT NOT NULL,
    end_date     TEXT NOT NULL,
    ann_date     TEXT NOT NULL DEFAULT '',
    board_size   INTEGER NOT NULL DEFAULT 0,
    versions     INTEGER NOT NULL DEFAULT 0,
    raw_rows     INTEGER NOT NULL DEFAULT 0,
    ann_first    TEXT NOT NULL DEFAULT '',
    ann_last     TEXT NOT NULL DEFAULT '',
    dup_names    INTEGER NOT NULL DEFAULT 0,
    tie_groups   INTEGER NOT NULL DEFAULT 0,
    signature    TEXT NOT NULL DEFAULT '',
    updated_at   TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (dataset, ts_code, end_date)
);
CREATE INDEX IF NOT EXISTS idx_top10_board_end ON top10_board(dataset, end_date);

-- ③ 当前口径：最新公告的整榜，一行一名股东
CREATE TABLE IF NOT EXISTS cur_top10_holder (
    dataset          TEXT NOT NULL,
    ts_code          TEXT NOT NULL,
    end_date         TEXT NOT NULL,
    ann_date         TEXT NOT NULL DEFAULT '',
    rank_no          INTEGER NOT NULL,
    holder_name      TEXT NOT NULL,
    holder_type      TEXT NOT NULL DEFAULT '',
    hold_amount      REAL,
    hold_ratio       REAL,
    hold_float_ratio REAL,
    hold_change      REAL,
    dup_name         INTEGER NOT NULL DEFAULT 0,
    tie              INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (dataset, ts_code, end_date, rank_no)
);
CREATE INDEX IF NOT EXISTS idx_cur_top10_end   ON cur_top10_holder(dataset, end_date);
CREATE INDEX IF NOT EXISTS idx_cur_top10_named ON cur_top10_holder(holder_name, end_date);

-- ④ 期次覆盖统计（回填写；单股按需阶段可为空）
CREATE TABLE IF NOT EXISTS top10_period_stat (
    dataset         TEXT NOT NULL,
    end_date        TEXT NOT NULL,
    fetched_at      TEXT NOT NULL DEFAULT '',
    run_id          INTEGER,
    pages           INTEGER NOT NULL DEFAULT 0,
    raw_rows        INTEGER NOT NULL DEFAULT 0,
    raw_codes       INTEGER NOT NULL DEFAULT 0,
    shsz_codes      INTEGER NOT NULL DEFAULT 0,
    bj_codes        INTEGER NOT NULL DEFAULT 0,
    boards          INTEGER NOT NULL DEFAULT 0,
    multi_ann_codes INTEGER NOT NULL DEFAULT 0,
    dup_name_codes  INTEGER NOT NULL DEFAULT 0,
    max_ann_date    TEXT NOT NULL DEFAULT '',
    complete        INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (dataset, end_date)
);

-- ⑤ 批次日志
CREATE TABLE IF NOT EXISTS top10_ingest_run (
    run_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind           TEXT NOT NULL,
    dataset        TEXT NOT NULL,
    scope          TEXT NOT NULL,
    started_at     TEXT NOT NULL DEFAULT '',
    finished_at    TEXT NOT NULL DEFAULT '',
    pages          INTEGER NOT NULL DEFAULT 0,
    rows_fetched   INTEGER NOT NULL DEFAULT 0,
    rows_inserted  INTEGER NOT NULL DEFAULT 0,
    boards_changed INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'running',
    error          TEXT NOT NULL DEFAULT '',
    note           TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_top10_run_scope ON top10_ingest_run(kind, scope);

-- ⑥ 同公告同名多行的手工合并规则（只在读取层折叠展示；删规则即恢复）
CREATE TABLE IF NOT EXISTS top10_manual_merge (
    dataset     TEXT NOT NULL,
    ts_code     TEXT NOT NULL,
    end_date    TEXT NOT NULL,
    ann_date    TEXT NOT NULL,
    holder_name TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (dataset, ts_code, end_date, ann_date, holder_name)
);
CREATE INDEX IF NOT EXISTS idx_top10_merge_board
    ON top10_manual_merge(dataset, ts_code, end_date);
"""

_UPSERT_RAW = (
    "INSERT INTO raw_top10_holder (dataset, ts_code, end_date, ann_date, seq, holder_name, "
    "holder_type, hold_amount, hold_ratio, hold_float_ratio, hold_change, first_seen_at, "
    "last_seen_at, run_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
    "ON CONFLICT(dataset, ts_code, end_date, ann_date, seq) DO UPDATE SET "
    "holder_name=excluded.holder_name, holder_type=excluded.holder_type, "
    "hold_amount=excluded.hold_amount, hold_ratio=excluded.hold_ratio, "
    "hold_float_ratio=excluded.hold_float_ratio, hold_change=excluded.hold_change, "
    "last_seen_at=excluded.last_seen_at, run_id=excluded.run_id"
)


class Top10Error(RuntimeError):
    """取数或入库失败（界面用 ``friendly_error`` 翻成人话）。"""


class Top10Cancelled(Top10Error):
    """回填被用户取消（只在页间检查；不写半期数据）。"""


# ---------------------------------------------------------------- 数据对象
@dataclass(frozen=True)
class RawTop10Row:
    """fetch 输出 / 入库入参 / 纯函数输入。后三项由 ``canonical_board`` 填。"""

    dataset: str
    ts_code: str
    end_date: str
    ann_date: str
    holder_name: str
    holder_type: str = ""
    hold_amount: float | None = None
    hold_ratio: float | None = None
    hold_float_ratio: float | None = None
    hold_change: float | None = None
    seq: int = 0
    tie: bool = False
    dup_name: bool = False


@dataclass(frozen=True)
class Top10Row:
    """cur 层一行（= 榜单一员）；``merged_rows > 1`` 表示读取层手工合并出的行。"""

    rank_no: int
    holder_name: str
    holder_type: str = ""
    hold_amount: float | None = None
    hold_ratio: float | None = None
    hold_float_ratio: float | None = None
    hold_change: float | None = None
    dup_name: bool = False
    tie: bool = False
    merged_rows: int = 0


@dataclass(frozen=True, slots=True)
class PeriodHolderRow:
    """按期全市场明细一行（= 股票 × 股东；``period_holders`` 输出）。

    ``merged_rows > 1`` 表示该行是读取层手工合并（``top10_manual_merge``）折叠出的行；
    ``versions > 1`` 表示该票本期有多份公告（取最新公告的整榜）。
    """

    ts_code: str
    end_date: str
    ann_date: str
    rank_no: int
    holder_name: str
    holder_type: str = ""
    hold_amount: float | None = None
    hold_ratio: float | None = None
    hold_float_ratio: float | None = None
    hold_change: float | None = None
    dup_name: bool = False
    tie: bool = False
    merged_rows: int = 0
    versions: int = 1


@dataclass(frozen=True)
class StockBoard:
    """一股一期一口径的整榜。"""

    dataset: str
    ts_code: str
    end_date: str
    ann_date: str
    rows: tuple[Top10Row, ...] = ()
    versions: int = 1
    raw_rows: int = 0
    dup_names: int = 0
    tie_groups: int = 0
    ann_first: str = ""
    ann_last: str = ""
    signature: str = ""
    updated_at: str = ""
    size_hint: int = 0

    @property
    def board_size(self) -> int:
        return len(self.rows) if self.rows else int(self.size_hint)


@dataclass(frozen=True)
class StockCompareRow:
    """视角 A 一行（页面 / 导出）。

    ``prev_rank``：对比期同名合计后的名次（无对比期 / 上期不在榜为 None）；
    派生属性 ``rank_delta``（上期名次 − 本期名次，正=名次上升）、``rank_change``
    （↑N / ↓N / 持平 / 新进 / 退出 / —）、``change_pct``（较上期变动 ÷ 上期持股 × 100，
    仅在「两期持股数都有且上期 > 0」时计算；新进 / 退出 / 未对比为 None，不写 ±100%）。
    """

    holder_name: str
    holder_type: str = ""
    rank: int | None = None
    prev_rank: int | None = None
    cur_amount: float | None = None
    prev_amount: float | None = None
    change_amount: float | None = None
    change_state: str = STATE_NONE
    hold_ratio: float | None = None
    hold_float_ratio: float | None = None
    cur_ann_date: str = ""
    prev_ann_date: str = ""
    note: str = ""

    @property
    def rank_delta(self) -> int | None:
        """名次变化值 = 上期名次 − 本期名次（正=上升，负=下降）；缺一侧名次为 None。"""
        if self.rank is None or self.prev_rank is None:
            return None
        return self.prev_rank - self.rank

    @property
    def rank_change(self) -> str:
        """名次变化展示：``↑N`` / ``↓N`` / ``持平`` / ``新进`` / ``退出`` / ``—``。"""
        if self.rank is None and self.prev_rank is None:
            return "—"
        if self.rank is None:
            return "退出"
        if self.prev_rank is None:
            # 有本期无名次：只有「新进前十」才写新进；未对比（无对比期）显示 —
            return "新进" if self.change_state == STATE_NEW else "—"
        delta = self.prev_rank - self.rank
        if delta > 0:
            return f"↑{delta}"
        if delta < 0:
            return f"↓{-delta}"
        return "持平"

    @property
    def change_pct(self) -> float | None:
        """变动比例%（较上期变动 ÷ 上期持股 × 100）；缺失 / 上期 ≤0 返回 None。"""
        if (
            self.change_amount is None
            or self.cur_amount is None
            or self.prev_amount is None
            or self.prev_amount <= 0
        ):
            return None
        return self.change_amount / self.prev_amount * 100.0


@dataclass(frozen=True)
class HolderAggRow:
    """视角 B 一行（跨股聚合）。"""

    holder_name: str
    holder_type: str = ""
    stock_count: int = 0
    total_amount: float | None = None
    total_change: float | None = None
    new_count: int = 0
    add_count: int = 0
    cut_count: int = 0
    exit_count: int = 0
    incomparable: int = 0
    exited_only: bool = False
    note: str = ""


@dataclass
class AggResult:
    """聚合结果 + 透明化数字（#hint / #warnHint 直接用）。"""

    dataset: str
    cur_end: str
    prev_end: str
    rows: list[HolderAggRow] = field(default_factory=list)
    stocks_cur: int = 0
    stocks_prev: int = 0
    comparable_stocks: int = 0
    only_cur_stocks: int = 0
    rows_cur: int = 0
    rows_prev: int = 0
    include_exited: bool = False


@dataclass(frozen=True)
class HolderDetailRow:
    """明细弹窗一行（一只股票）。"""

    ts_code: str
    code: str
    name: str = ""
    state: str = STATE_NONE
    cur_amount: float | None = None
    prev_amount: float | None = None
    change_amount: float | None = None
    hold_ratio: float | None = None
    hold_float_ratio: float | None = None
    l1_name: str = ""
    l2_name: str = ""
    note: str = ""


@dataclass(frozen=True)
class PeriodCoverage:
    """期次下拉 / 覆盖提示。"""

    dataset: str
    end_date: str
    boards: int = 0
    shsz_stocks: int = 0
    bj_stocks: int = 0
    raw_rows: int = 0
    max_ann_date: str = ""
    complete: bool = False
    fetched_at: str = ""
    pages: int = 0
    multi_ann_codes: int = 0
    dup_name_codes: int = 0
    updated_at: str = ""

    @property
    def kind(self) -> str:
        return rp.kind_of(self.end_date)

    @property
    def kind_label(self) -> str:
        return rp.KIND_LABELS.get(self.kind, self.kind)

    def is_full_market(self, universe: int = 0) -> bool:
        """是否可宣称「全市场」：complete 且沪深覆盖 ≥ 80%（有 universe 时）。"""
        if not self.complete:
            return False
        if universe and universe > 0:
            return self.shsz_stocks >= FULL_MARKET_RATIO * universe
        return True

    def display_label(self, universe: int = 0) -> str:
        base = f"{self.end_date} · {self.kind_label}"
        if self.is_full_market(universe):
            return base + " · 全市场"
        if self.boards > 0:
            return base + f" · 样本 {self.shsz_stocks} 只"
        return base + " · 未回填"


@dataclass
class IngestResult:
    """一次拉取/入库的结果（§10.3.6）。"""

    kind: str
    dataset: str
    scope: str
    pages: int = 0
    rows_fetched: int = 0
    rows_new: int = 0
    rows_refreshed: int = 0
    boards: int = 0
    boards_changed: int = 0
    periods: list[str] = field(default_factory=list)
    ignored_non_quarter: int = 0
    complete: bool = True
    window: str = ""
    run_id: int | None = None
    elapsed_s: float = 0.0

    def summary(self) -> str:
        label = DATASET_LABELS.get(self.dataset, self.dataset)
        if self.kind == "period":
            return (
                f"{self.scope} · {label} · 回填完成 · {self.pages} 页 · "
                f"{self.rows_fetched} 行 · 新增 {self.rows_new} 行 / "
                f"变更 {self.boards_changed} 期"
            )
        bits = [self.scope, label]
        if self.window:
            bits.append(self.window)
        bits.append(f"覆盖 {len(self.periods)} 期")
        bits.append(
            f"新增 {self.rows_new} 行 / 刷新 {self.rows_refreshed} 行 / "
            f"变更 {self.boards_changed} 期"
        )
        if self.ignored_non_quarter:
            bits.append(f"忽略非季末 {self.ignored_non_quarter} 期")
        return " · ".join(bits)


@dataclass(frozen=True)
class RawFetch:
    """单次取数的原始结果（``rows`` 已过季末过滤）。"""

    rows: list[RawTop10Row] = field(default_factory=list)
    pages: int = 1
    ignored_non_quarter: int = 0
    ignored_rows: int = 0
    rows_seen: int = 0


@dataclass(frozen=True)
class RunRow:
    """``top10_ingest_run`` 一行。"""

    run_id: int
    kind: str
    dataset: str
    scope: str
    started_at: str = ""
    finished_at: str = ""
    pages: int = 0
    rows_fetched: int = 0
    rows_inserted: int = 0
    boards_changed: int = 0
    status: str = ""
    error: str = ""
    note: str = ""


@dataclass(frozen=True)
class HolderStock:
    """聚合输入：某股东在某只股票上的合计持股与类型。"""

    amount: float | None
    holder_type: str = ""


# ---------------------------------------------------------------- 基础清洗
def _now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def norm_holder_name(text: Any) -> str:
    """股东名称只做首尾空白清理（不做全半角/内部空白归一，避免误合并）。"""
    return str(text if text is not None else "").strip()


def _parse_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return None if math.isnan(f) or math.isinf(f) else f
    text = str(value).strip().replace(",", "")
    if not text or text in {"--", "-", "None", "none", "nan", "NaN", "null"}:
        return None
    try:
        f = float(text)
    except ValueError:
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def is_quarter_end(end_date: Any) -> bool:
    """是否季末报告期（非季末的 ``20251105`` 之类一律不算）。"""
    try:
        return rp.kind_of(end_date) in rp.QUARTER_KINDS
    except ValueError:
        return False


def normalize_ts_code(value: Any) -> str:
    """``600519`` / ``600519.SH`` / ``600519 贵州茅台`` → ``600519.SH``。

    ``.BJ``（或 4/8/9 开头的北交所代码）直接拒绝：十大股东页只做沪深。
    """
    raw = str(value or "").strip().upper()
    if not raw:
        raise Top10Error("请先选择股票")
    token = raw.split()[0]
    if "." in token:
        code, _, suffix = token.partition(".")
    else:
        code, suffix = token, ""
    if len(code) != 6 or not code.isdigit():
        raise Top10Error(f"股票代码格式无效：{value!r}（应为 600519 或 600519.SH）")
    if suffix == "BJ" or (not suffix and code[0] in {"4", "8", "9"}):
        raise Top10Error(f"北交所不在范围：{token}（仅支持沪深）")
    if suffix and suffix not in {"SH", "SZ"}:
        raise Top10Error(f"股票代码格式无效：{value!r}（后缀应为 .SH / .SZ）")
    if not suffix:
        if code[0] == "6":
            suffix = "SH"
        elif code[0] in {"0", "3"}:
            suffix = "SZ"
        else:
            raise Top10Error(f"股票代码格式无效：{value!r}（无法判断交易所）")
    if suffix == "SH" and code[0] != "6":
        raise Top10Error(f"股票代码格式无效：{value!r}（沪市代码应以 6 开头）")
    if suffix == "SZ" and code[0] not in {"0", "3"}:
        raise Top10Error(f"股票代码格式无效：{value!r}（深市代码应以 0 或 3 开头）")
    return f"{code}.{suffix}"


def _check_dataset(dataset: Any) -> str:
    ds = str(dataset or "").strip().lower()
    if ds not in DATASETS:
        raise Top10Error(f"未知口径：{dataset!r}（应为 {' / '.join(DATASETS)}）")
    return ds


def _sum_optional(values: Sequence[float | None]) -> float | None:
    vals = [float(v) for v in values if v is not None]
    return float(sum(vals)) if vals else None


# ---------------------------------------------------------------- 规范化纯函数
def dedupe_rows(rows: Sequence[RawTop10Row]) -> list[RawTop10Row]:
    """接口 9 字段完全相同的行只留 1 条（保持首次出现顺序）。"""
    seen: set[tuple] = set()
    out: list[RawTop10Row] = []
    for r in rows:
        key = (
            r.ts_code, r.end_date, r.ann_date, r.holder_name, r.holder_type,
            r.hold_amount, r.hold_ratio, r.hold_float_ratio, r.hold_change,
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def group_announcements(rows: Sequence[RawTop10Row]) -> dict[tuple[str, str, str], list[RawTop10Row]]:
    """按 ``(ts_code, end_date, ann_date)`` 分组（保持插入顺序）。"""
    out: dict[tuple[str, str, str], list[RawTop10Row]] = {}
    for r in rows:
        out.setdefault((r.ts_code, r.end_date, r.ann_date), []).append(r)
    return out


def _canonical_key(r: RawTop10Row) -> tuple:
    amt = r.hold_amount
    return (
        0 if amt is not None else 1,
        -(amt if amt is not None else 0.0),
        r.holder_name,
        -(r.hold_ratio if r.hold_ratio is not None else -1.0),
        -(r.hold_float_ratio if r.hold_float_ratio is not None else -1.0),
        -(r.hold_change if r.hold_change is not None else 0.0),
    )


def _row_canonical_key(r: Top10Row) -> tuple:
    amt = r.hold_amount
    return (
        0 if amt is not None else 1,
        -(amt if amt is not None else 0.0),
        r.holder_name,
        -(r.hold_ratio if r.hold_ratio is not None else -1.0),
        -(r.hold_float_ratio if r.hold_float_ratio is not None else -1.0),
        -(r.hold_change if r.hold_change is not None else 0.0),
    )


def _mark_ties(amounts: Sequence[float | None]) -> list[bool]:
    """相邻且同额（非空）的两行都标并列。"""
    n = len(amounts)
    ties = [False] * n
    for i in range(1, n):
        a, b = amounts[i - 1], amounts[i]
        if a is not None and b is not None and a == b:
            ties[i - 1] = True
            ties[i] = True
    return ties


def canonical_board(rows: Sequence[RawTop10Row]) -> list[RawTop10Row]:
    """去重 → 全序排序 → 赋 ``seq=1..N`` → 标 ``tie`` / ``dup_name``。

    排序键与输入顺序无关（因此重复拉取同一公告得到同样的 ``(ann_date, seq)``）。
    """
    uniq = dedupe_rows(rows)
    ordered = sorted(uniq, key=_canonical_key)
    ties = _mark_ties([r.hold_amount for r in ordered])
    counts = Counter(r.holder_name for r in ordered)
    return [
        replace(
            r,
            seq=i + 1,
            tie=ties[i],
            dup_name=counts[r.holder_name] > 1,
        )
        for i, r in enumerate(ordered)
    ]


def pick_latest_announcement(rows: Sequence[RawTop10Row]) -> tuple[str, list[RawTop10Row]]:
    """同一股同一期多份公告里取 ``ann_date`` 最大的整榜（返回规范榜）。"""
    if not rows:
        return "", []
    latest = max(r.ann_date for r in rows)
    return latest, canonical_board([r for r in rows if r.ann_date == latest])


def count_tie_groups(rows: Sequence[Any]) -> int:
    """相邻同额（非空）的并列组数（3 行同额算 1 组）。"""
    groups = 0
    i = 0
    n = len(rows)
    while i < n:
        amt = getattr(rows[i], "hold_amount", None)
        j = i
        while j + 1 < n:
            nxt = getattr(rows[j + 1], "hold_amount", None)
            if amt is None or nxt is None or nxt != amt:
                break
            j += 1
        if j > i:
            groups += 1
        i = j + 1
    return groups


def board_signature(rows: Sequence[Top10Row]) -> str:
    """选用榜逐行拼接后取 sha1 前 16 位（``changed`` 判定 / 幂等）。"""
    parts = []
    for r in rows:
        parts.append(
            f"{r.rank_no}|{r.holder_name}|{r.holder_type}|{r.hold_amount}|"
            f"{r.hold_ratio}|{r.hold_float_ratio}|{r.hold_change}"
        )
    return hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()[:16]


def merge_board_rows(rows: Sequence[Top10Row], names: set[str] | frozenset[str]) -> list[Top10Row]:
    """读取层手工合并：把 ``names`` 里的同名行折叠为一行并重排名次 1..N'。

    合并行：金额/比例/变动 = 各非空值之和（全空 → None），类型取首个非空；
    折叠后按同一规范排序键重排，重算 ``tie`` 与 ``dup_name``。
    """
    if not names:
        return list(rows)
    by_name: dict[str, list[Top10Row]] = {}
    others: list[Top10Row] = []
    for r in rows:
        if r.holder_name in names:
            by_name.setdefault(r.holder_name, []).append(r)
        else:
            others.append(r)
    folded: list[Top10Row] = []
    for name, group in by_name.items():
        if len(group) == 1:
            folded.append(replace(group[0], merged_rows=0))
            continue
        folded.append(
            Top10Row(
                rank_no=0,
                holder_name=name,
                holder_type=next((r.holder_type for r in group if r.holder_type), ""),
                hold_amount=_sum_optional([r.hold_amount for r in group]),
                hold_ratio=_sum_optional([r.hold_ratio for r in group]),
                hold_float_ratio=_sum_optional([r.hold_float_ratio for r in group]),
                hold_change=_sum_optional([r.hold_change for r in group]),
                dup_name=False,
                tie=False,
                merged_rows=len(group),
            )
        )
    ordered = sorted(others + folded, key=_row_canonical_key)
    ties = _mark_ties([r.hold_amount for r in ordered])
    counts = Counter(r.holder_name for r in ordered)
    return [
        replace(
            r,
            rank_no=i + 1,
            tie=ties[i],
            dup_name=(counts[r.holder_name] > 1 and r.merged_rows <= 1),
        )
        for i, r in enumerate(ordered)
    ]


# ---------------------------------------------------------------- 对比 / 聚合纯函数
@dataclass(frozen=True)
class _NameGroup:
    """一个榜单内某股东名的「同名合计」（§11.4：对比/聚合一律按合计）。"""

    amount: float | None
    ratio: float | None
    float_ratio: float | None
    change: float | None
    holder_type: str
    rank: int
    dup_count: int
    merged_rows: int
    tie: bool


def _group_board(board: StockBoard) -> dict[str, _NameGroup]:
    rows_by_name: dict[str, list[Top10Row]] = {}
    for r in board.rows:
        rows_by_name.setdefault(r.holder_name, []).append(r)
    out: dict[str, _NameGroup] = {}
    for name, group in rows_by_name.items():
        if len(group) == 1 and group[0].merged_rows > 1:
            out[name] = _NameGroup(
                amount=group[0].hold_amount,
                ratio=group[0].hold_ratio,
                float_ratio=group[0].hold_float_ratio,
                change=group[0].hold_change,
                holder_type=group[0].holder_type,
                rank=group[0].rank_no,
                dup_count=1,
                merged_rows=group[0].merged_rows,
                tie=group[0].tie,
            )
            continue
        out[name] = _NameGroup(
            amount=_sum_optional([r.hold_amount for r in group]),
            ratio=_sum_optional([r.hold_ratio for r in group]),
            float_ratio=_sum_optional([r.hold_float_ratio for r in group]),
            change=_sum_optional([r.hold_change for r in group]),
            holder_type=next((r.holder_type for r in group if r.holder_type), ""),
            rank=min(r.rank_no for r in group),
            dup_count=len(group),
            merged_rows=0,
            tie=any(r.tie for r in group),
        )
    return out


def _state_for(
    cur: _NameGroup | None, prev: _NameGroup | None, *, has_prev: bool
) -> tuple[str, float | None, float | None, float | None]:
    """返回 (state, prev_amount, change_amount, rank)。"""
    cur_amt = cur.amount if cur is not None else None
    prev_amt = prev.amount if prev is not None else None
    rank = cur.rank if cur is not None else None
    if not has_prev:
        return (STATE_NONE if cur is not None else STATE_NONE), None, None, rank
    if cur is not None and prev is None:
        return STATE_NEW, None, None, rank
    if cur is None and prev is not None:
        return STATE_EXIT, prev_amt, None, None
    if cur is None and prev is None:
        return STATE_NONE, None, None, None
    if cur_amt is None or prev_amt is None:
        return STATE_NONE, prev_amt, None, rank
    diff = cur_amt - prev_amt
    if diff > 0:
        return STATE_ADD, prev_amt, diff, rank
    if diff < 0:
        return STATE_CUT, prev_amt, diff, rank
    return STATE_FLAT, prev_amt, diff, rank


def compare_boards(
    cur: StockBoard | None,
    prev: StockBoard | None,
    *,
    check_hold_change: bool = False,
) -> list[StockCompareRow]:
    """两期整榜 → 视图 A 行（§10.4.2 + §11.4 同名合计）。

    * ``prev is None``（不对比 / 上期无该口径数据）→ 全部 ``未对比``；
    * 仅本期在榜 → 新进前十；仅上期在榜 → 退出前十；
    * 两期均在榜：同名合计后比较 → 增持 / 减持 / 不变；
    * 任一持股数缺失 → 未对比（缺失不填 0）；
    * 同公告同名多行：未合并时逐行保留（变动列/状态列显示同一份同名合计判定，
      备注「同名重复」）；手工合并后为一行（备注「手工合并（k 行）」）。
    """
    if cur is None and prev is None:
        return []
    cur_groups = _group_board(cur) if cur is not None else {}
    prev_groups = _group_board(prev) if prev is not None else {}
    has_prev = prev is not None
    cur_ann = cur.ann_date if cur is not None else ""
    prev_ann = prev.ann_date if prev is not None else ""
    names = list(cur_groups.keys()) + [n for n in prev_groups if n not in cur_groups]

    out: list[StockCompareRow] = []
    for name in names:
        cur_g = cur_groups.get(name)
        prev_g = prev_groups.get(name)
        state, prev_amt, change, rank = _state_for(cur_g, prev_g, has_prev=has_prev)
        if cur is not None and cur_g is not None:
            seen_rows = [r for r in cur.rows if r.holder_name == name]
            for row in seen_rows:
                notes: list[str] = []
                if row.tie:
                    notes.append("名次并列")
                if row.merged_rows > 1:
                    notes.append(f"手工合并（{row.merged_rows} 行）")
                elif cur_g.dup_count > 1:
                    notes.append("同名重复")
                if cur_g.ratio is None:
                    notes.append("比例缺失")
                if not (row.holder_type or cur_g.holder_type):
                    notes.append("类型缺失")
                if (
                    check_hold_change
                    and cur_g.change is not None
                    and change is not None
                    and abs(cur_g.change - change) > max(1.0, 0.01 * abs(change))
                ):
                    notes.append("接口变动不一致")
                out.append(
                    StockCompareRow(
                        holder_name=name,
                        holder_type=row.holder_type,
                        rank=row.rank_no,
                        prev_rank=prev_g.rank if prev_g is not None else None,
                        cur_amount=cur_g.amount,
                        prev_amount=prev_amt,
                        change_amount=change,
                        change_state=state,
                        hold_ratio=cur_g.ratio,
                        hold_float_ratio=cur_g.float_ratio,
                        cur_ann_date=cur_ann,
                        prev_ann_date=prev_ann,
                        note=" · ".join(notes),
                    )
                )
        elif prev_g is not None:
            notes = []
            if prev_g.dup_count > 1:
                notes.append("同名重复")
            if not prev_g.holder_type:
                notes.append("类型缺失")
            out.append(
                StockCompareRow(
                    holder_name=name,
                    holder_type=prev_g.holder_type,
                    rank=None,
                    prev_rank=prev_g.rank,
                    cur_amount=None,
                    prev_amount=prev_amt,
                    change_amount=None,
                    change_state=state,
                    hold_ratio=None,
                    hold_float_ratio=None,
                    cur_ann_date=cur_ann,
                    prev_ann_date=prev_ann,
                    note=" · ".join(notes),
                )
            )
    out.sort(
        key=lambda r: (
            1 if r.cur_amount is None else 0,
            -(r.cur_amount if r.cur_amount is not None else 0.0),
            r.holder_name,
            r.rank if r.rank is not None else 0,
        )
    )
    return out


def _as_holder_stock(value: Any) -> HolderStock:
    if isinstance(value, HolderStock):
        return value
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return HolderStock(amount=_parse_float(value[0]), holder_type=str(value[1] or ""))
    return HolderStock(amount=_parse_float(value), holder_type="")


def aggregate_holders(
    cur_by_name: Mapping[str, Mapping[str, Any]],
    prev_by_name: Mapping[str, Mapping[str, Any]],
    comparable: set[str] | frozenset[str],
    *,
    include_exited: bool = False,
) -> list[HolderAggRow]:
    """跨股聚合（§10.4.2 + §11.4 同名合计）。

    入参：``{holder_name: {ts_code: HolderStock | 金额 | (金额, 类型)}}``；
    ``comparable`` = 本期与对比期都有榜的股票集合。
    可比股票内两期均在榜才计 ``total_change``；仅本期在榜计 ``new_count``；
    仅上期在榜计 ``exit_count``；不在 ``comparable`` 的记 ``incomparable``，
    不参与四类计数。
    """
    has_prev = bool(prev_by_name)
    cur_norm = {
        name: {ts: _as_holder_stock(v) for ts, v in st.items()}
        for name, st in cur_by_name.items()
    }
    prev_norm = {
        name: {ts: _as_holder_stock(v) for ts, v in st.items()}
        for name, st in prev_by_name.items()
    }
    names: list[str] = list(cur_norm.keys())
    if include_exited:
        names.extend(n for n in prev_norm if n not in cur_norm)

    out: list[HolderAggRow] = []
    for name in names:
        cmap = cur_norm.get(name, {})
        pmap = prev_norm.get(name, {})
        if not cmap and not include_exited:
            continue
        total_amount = _sum_optional([v.amount for v in cmap.values()]) if cmap else None
        new_count = add_count = cut_count = exit_count = incomparable = 0
        change_sum: list[float] = []
        for ts in sorted(set(cmap) | set(pmap)):
            if not has_prev:
                # 无对比期：四类只数与 total_change 全为 0 / None（§10.4.2）
                continue
            in_cur = ts in cmap
            in_prev = ts in pmap
            if ts not in comparable:
                incomparable += 1
                continue
            if in_cur and in_prev:
                ca, pa = cmap[ts].amount, pmap[ts].amount
                if ca is None or pa is None:
                    continue
                d = ca - pa
                if d > 0:
                    add_count += 1
                elif d < 0:
                    cut_count += 1
                change_sum.append(d)
            elif in_cur:
                new_count += 1
            else:
                exit_count += 1
        total_change = float(sum(change_sum)) if change_sum else None
        types = []
        for src in (cmap, pmap):
            for v in src.values():
                if v.holder_type and v.holder_type not in types:
                    types.append(v.holder_type)
        if len(types) == 1:
            htype = types[0]
        elif len(types) > 1:
            htype = "多类型"
        else:
            htype = ""
        notes: list[str] = []
        if len(types) > 1:
            notes.append("同名多类型")
        if incomparable:
            notes.append(f"含不可比 {incomparable} 只")
        exited_only = not cmap
        if exited_only:
            notes.append("已退出")
        out.append(
            HolderAggRow(
                holder_name=name,
                holder_type=htype,
                stock_count=len(cmap),
                total_amount=total_amount,
                total_change=total_change,
                new_count=new_count,
                add_count=add_count,
                cut_count=cut_count,
                exit_count=exit_count,
                incomparable=incomparable,
                exited_only=exited_only,
                note=" · ".join(notes),
            )
        )
    out.sort(
        key=lambda r: (
            1 if r.total_amount is None else 0,
            -(r.total_amount if r.total_amount is not None else 0.0),
            r.holder_name,
        )
    )
    return out


# ---------------------------------------------------------------- 网络取数
def _default_poster(api_name: str, params: dict[str, Any]) -> dict[str, Any]:
    """唯一联网点：POST Tushare，超时 60 s、失败重试 3 次，错误统一转 Top10Error。"""
    token = load_token()
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            resp = requests.post(
                TUSHARE_API,
                json={"api_name": api_name, "token": token, "params": params, "fields": ""},
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            payload = resp.json()
            if payload.get("code") != 0:
                raise Top10Error(
                    f"Tushare {api_name} 返回错误：{payload.get('msg') or payload.get('code')}"
                )
            return payload
        except Top10Error:
            raise
        except Exception as exc:  # noqa: BLE001 —— 网络异常重试
            last_err = exc
            log.warning("Tushare %s 第 %s/3 次失败：%s", api_name, attempt + 1, exc)
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
    raise Top10Error(f"Tushare {api_name} 请求失败：{last_err}")


def parse_top10_items(
    items: Sequence[Any],
    fields: Sequence[str] | None = None,
    *,
    dataset: str,
    default_ts_code: str = "",
) -> list[RawTop10Row]:
    """把接口 ``data.items`` 清洗成 ``RawTop10Row``（缺关键字段的行丢弃）。"""
    ds = _check_dataset(dataset)
    cols = list(fields or TOP10_FIELDS)
    out: list[RawTop10Row] = []
    for item in items or []:
        rec = dict(item) if isinstance(item, Mapping) else dict(zip(cols, item))
        ts = str(rec.get("ts_code") or default_ts_code or "").strip().upper()
        if not ts:
            continue
        end_raw, ann_raw = rec.get("end_date"), rec.get("ann_date")
        if end_raw in (None, "") or ann_raw in (None, ""):
            continue
        try:
            end = rp.to_iso(end_raw)
            ann = rp.to_iso(ann_raw)
        except ValueError:
            continue
        name = norm_holder_name(rec.get("holder_name"))
        if not name:
            continue
        out.append(
            RawTop10Row(
                dataset=ds,
                ts_code=ts,
                end_date=end,
                ann_date=ann,
                holder_name=name,
                holder_type=str(rec.get("holder_type") or ""),
                hold_amount=_parse_float(rec.get("hold_amount")),
                hold_ratio=_parse_float(rec.get("hold_ratio")),
                hold_float_ratio=_parse_float(rec.get("hold_float_ratio")),
                hold_change=_parse_float(rec.get("hold_change")),
            )
        )
    return out


def fetch_stock_raw(
    dataset: str,
    ts_code: str,
    *,
    start: str,
    end: str,
    poster: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    max_pages: int = STOCK_MAX_PAGES,
    on_progress: Callable[[str], None] | None = None,
) -> RawFetch:
    """单股区间拉取（1 请求；必要时带 offset 续翻）。

    只保留季末报告期行，非季末行丢弃并按「期」计数（``ignored_non_quarter``）。
    """
    ds = _check_dataset(dataset)
    ts = normalize_ts_code(ts_code)
    if not start or not end:
        raise Top10Error("拉取区间不能为空")
    try:
        start_c, end_c = rp.to_compact(start), rp.to_compact(end)
    except ValueError as exc:
        raise Top10Error(str(exc)) from exc
    if start_c > end_c:
        raise Top10Error(f"拉取区间无效：{start} ~ {end}")
    post = poster or _default_poster
    api = API_NAMES[ds]
    rows: list[RawTop10Row] = []
    pages = 0
    offset = 0
    cap = max(1, int(max_pages))
    try:
        while True:
            if pages >= cap:
                raise Top10Error(f"{ts} 单股区间超过 {cap} 页仍未取完，已中止以免静默截断")
            params: dict[str, Any] = {
                "ts_code": ts, "start_date": start_c, "end_date": end_c,
            }
            if offset:
                params["offset"] = offset
            payload = post(api, params)
            pages += 1
            data = payload.get("data") or {}
            fields = data.get("fields") or TOP10_FIELDS
            items = data.get("items") or []
            rows.extend(
                parse_top10_items(items, fields, dataset=ds, default_ts_code=ts)
            )
            if on_progress is not None:
                on_progress(f"{ts} · 第 {pages} 页 · 已取 {len(rows)} 行")
            if len(items) < PAGE_LIMIT:
                break
            if data.get("has_more") is False:
                break
            offset += PAGE_LIMIT
    except Top10Error:
        raise
    except Exception as exc:  # noqa: BLE001
        raise Top10Error(f"拉取十大股东失败：{exc}") from exc
    quarters = [r for r in rows if is_quarter_end(r.end_date)]
    dropped = [r for r in rows if not is_quarter_end(r.end_date)]
    return RawFetch(
        rows=quarters,
        pages=pages,
        ignored_non_quarter=len({r.end_date for r in dropped}),
        ignored_rows=len(dropped),
        rows_seen=len(rows),
    )


def fetch_period_raw(
    dataset: str,
    end_date: str,
    *,
    poster: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    on_progress: Callable[[str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    max_pages: int = MAX_PAGES,
    page_limit: int = PAGE_LIMIT,
    sleep_fn: Callable[[float], None] | None = None,
) -> RawFetch:
    """按期（季末）全市场拉取：``period=YYYYMMDD`` + ``offset`` 续翻。

    * **不传 ``limit``**（接口 6000 封顶，传大无效）；
    * 停页判据 ``len(items) < page_limit``；``has_more is False`` 只作提前结束；
    * ``pages >= max_pages`` 仍未见末页 → 抛 ``Top10Error``（防静默截断）；
    * 取消只在**页间**检查（每页请求前），命中即抛 ``Top10Cancelled``；
    * 页间节流 ``PAGE_INTERVAL``；只返回 ``end_date == end`` 的行，其余按「期」计数。
    """
    ds = _check_dataset(dataset)
    try:
        end = rp.to_iso(end_date)
    except ValueError as exc:
        raise Top10Error(str(exc)) from exc
    if rp.kind_of(end) not in rp.QUARTER_KINDS:
        raise Top10Error(f"按期回填仅支持季末报告期：{end}")
    post = poster or _default_poster
    api = API_NAMES[ds]
    ds_label = DATASET_LABELS.get(ds, ds)
    cap = max(1, int(max_pages))
    limit = max(1, int(page_limit))
    sleeper = sleep_fn or time.sleep
    rows: list[RawTop10Row] = []
    pages = 0
    offset = 0
    stop_reason = ""
    t_all = time.perf_counter()
    log.info(
        "十大股东回填取数开始 · %s · %s(%s) · 期次=%s · 单页=%s 行 / 最多 %s 页",
        ds_label, api, ds, end, limit, cap,
    )
    try:
        while True:
            if should_cancel is not None and should_cancel():
                log.info(
                    "十大股东回填取数取消 · %s · 第 %s 页前（已取 %s 页 / %s 行）",
                    end, pages + 1, pages, len(rows),
                )
                raise Top10Cancelled(f"{end} 回填已取消")
            if pages >= cap:
                log.warning(
                    "十大股东回填取数中止 · %s · 超过 %s 页仍未取完（已取 %s 页 / %s 行）",
                    end, cap, pages, len(rows),
                )
                raise Top10Error(f"{end} 超过 {cap} 页仍未取完，已中止以免静默截断")
            params: dict[str, Any] = {"period": rp.to_compact(end)}
            if offset:
                params["offset"] = offset
            t_page = time.perf_counter()
            payload = post(api, params)
            page_s = time.perf_counter() - t_page
            pages += 1
            data = payload.get("data") or {}
            fields = data.get("fields") or TOP10_FIELDS
            items = data.get("items") or []
            rows.extend(parse_top10_items(items, fields, dataset=ds))
            log.info(
                "十大股东回填取数 · 期次=%s · 第 %s 页 · offset=%s · 返回 %s 行（累计 %s 行）"
                " · 耗时 %.2fs · has_more=%r · count=%r",
                end, pages, offset, len(items), len(rows), page_s,
                data.get("has_more"), data.get("count"),
            )
            if on_progress is not None:
                on_progress(f"{end} · 第 {pages} 页 · 已取 {len(rows)} 行")
            if len(items) < limit:
                stop_reason = f"返回 {len(items)} 行 < {limit}"
                break
            if data.get("has_more") is False:
                stop_reason = "has_more=False"
                break
            offset += limit
            sleeper(PAGE_INTERVAL)
    except Top10Error:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "十大股东回填取数失败 · %s · 已取 %s 页 / %s 行：%s",
            end, pages, len(rows), exc,
        )
        raise Top10Error(f"拉取 {end} 十大股东失败：{exc}") from exc
    matched = [r for r in rows if r.end_date == end]
    dropped = [r for r in rows if r.end_date != end]
    log.info(
        "十大股东回填取数完成 · %s · %s · 共 %s 页 · 接口 %s 行 · 保留本期 %s 行"
        " · 丢弃其他期 %s 行 · 用时 %.2fs · 结束：%s",
        end, ds_label, pages, len(rows), len(matched), len(dropped),
        time.perf_counter() - t_all, stop_reason or "—",
    )
    return RawFetch(
        rows=matched,
        pages=pages,
        ignored_non_quarter=len({r.end_date for r in dropped}),
        ignored_rows=len(dropped),
        rows_seen=len(rows),
    )


def _load_swmap():
    """名称/行业补充：映射表缺失时返回 None，不阻断数据层。"""
    try:
        from core.swmap import get_map

        return get_map()
    except Exception as exc:  # noqa: BLE001
        log.warning("读取申万映射表失败：%s", exc)
        return None


# ---------------------------------------------------------------- 存储
class Top10Store:
    """十大股东库。每次操作独立连接（线程安全），不持有共享连接。"""

    def __init__(
        self,
        path: str | Path | None = None,
        now_fn: Callable[[], str] | None = None,
    ) -> None:
        if path is None:
            from core.store import get_store

            path = get_store().path
        self.path = Path(path)
        self._now = now_fn or _now_text
        self._lock = threading.RLock()
        self._ready = False
        self._agg_cache: dict[tuple, AggResult] = {}
        #: 按期全市场明细 LRU 缓存（键 = (dataset, end_date, include_bj)；最多 2 项）
        self._period_cache: OrderedDict[tuple, list[PeriodHolderRow]] = OrderedDict()

    # ---------- 连接 ----------
    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA cache_size=-65536")
        return conn

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        with self._lock:
            if self._ready:
                return
            conn = self._connect()
            try:
                conn.executescript(SCHEMA)
            finally:
                conn.close()
            self._ready = True

    def invalidate(self) -> None:
        """清聚合缓存与按期明细缓存（每次 ingest 成功 / 手工合并变更后调用）。"""
        with self._lock:
            self._agg_cache.clear()
            self._period_cache.clear()

    # ---------- 批次日志 ----------
    def _open_run(self, kind: str, dataset: str, scope: str, started: str) -> int:
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO top10_ingest_run(kind, dataset, scope, started_at, status) "
                "VALUES(?,?,?,?, 'running')",
                (kind, dataset, scope, started),
            )
            return int(cur.lastrowid)

    def _close_run_failed(self, run_id: int, exc: BaseException) -> None:
        status = "cancelled" if isinstance(exc, Top10Cancelled) else "failed"
        try:
            with self._tx() as conn:
                conn.execute(
                    "UPDATE top10_ingest_run SET finished_at=?, status=?, error=? WHERE run_id=?",
                    (self._now(), status, str(exc)[:500], run_id),
                )
        except sqlite3.Error as e:
            log.warning("记录失败批次日志失败：%s", e)

    # ---------- 入库 ----------
    def ingest_stock(
        self,
        dataset: str,
        ts_code: str,
        *,
        end_date: str | None = None,
        quarters: int | None = STOCK_QUARTERS_DEFAULT,
        poster: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> IngestResult:
        """单股区间拉取并幂等入库（§10.3.6 / §11.2）。

        ``quarters=None`` → 全部历史（``19900101`` 至今）；整数 → 近 N 个季末，
        默认 4。异常统一为 ``Top10Error``（不写半截数据）。
        """
        ds = _check_dataset(dataset)
        ts = normalize_ts_code(ts_code)
        self.ensure_schema()
        today = self._now()[:10]
        try:
            end_iso = rp.to_iso(end_date) if end_date else today
        except ValueError as exc:
            raise Top10Error(str(exc)) from exc
        if quarters is None:
            start = HISTORY_START
            window = STOCK_WINDOW_ALL
        else:
            try:
                q = int(quarters)
            except (TypeError, ValueError) as exc:
                raise Top10Error("拉取期数必须为正整数或留空（全部历史）") from exc
            if q <= 0:
                raise Top10Error("拉取期数必须为正整数")
            ends = rp.completed_quarter_ends(today=end_iso, limit=q)
            if not ends:
                raise Top10Error(f"无法确定截至 {end_iso} 的季末窗口")
            start = ends[-1]
            window = STOCK_WINDOW_RECENT if q == STOCK_QUARTERS_DEFAULT else f"近 {q} 期"

        started = self._now()
        t0 = time.perf_counter()
        run_id = self._open_run("stock", ds, ts, started)
        try:
            raw = fetch_stock_raw(
                ds, ts, start=start, end=end_iso, poster=poster, on_progress=on_progress
            )
            groups = group_announcements(raw.rows)
            canonical_rows: list[RawTop10Row] = []
            for _key, group in groups.items():
                canonical_rows.extend(canonical_board(group))
            with self._tx() as conn:
                now = self._now()
                rows_new, rows_refreshed = self._upsert_raw(
                    conn, ds, canonical_rows, run_id, now
                )
                affected = sorted({(r.ts_code, r.end_date) for r in canonical_rows})
                boards = 0
                changed = 0
                for code, end in affected:
                    info = self._rebuild_board(conn, ds, code, end, now)
                    boards += 1
                    if info["changed"]:
                        changed += 1
                periods = sorted({e for (_c, e) in affected}, reverse=True)
                conn.execute(
                    "UPDATE top10_ingest_run SET finished_at=?, pages=?, rows_fetched=?, "
                    "rows_inserted=?, boards_changed=?, status='ok', error='' WHERE run_id=?",
                    (self._now(), raw.pages, len(raw.rows), rows_new, changed, run_id),
                )
        except Exception as exc:  # noqa: BLE001
            self._close_run_failed(run_id, exc)
            if isinstance(exc, Top10Error):
                raise
            raise Top10Error(f"入库十大股东失败：{exc}") from exc

        self.invalidate()
        res = IngestResult(
            kind="stock",
            dataset=ds,
            scope=ts,
            pages=raw.pages,
            rows_fetched=len(raw.rows),
            rows_new=rows_new,
            rows_refreshed=rows_refreshed,
            boards=boards,
            boards_changed=changed,
            periods=periods,
            ignored_non_quarter=raw.ignored_non_quarter,
            complete=True,
            window=window,
            run_id=run_id,
            elapsed_s=time.perf_counter() - t0,
        )
        log.info("十大股东入库 · %s", res.summary())
        return res

    def ingest_period(
        self,
        dataset: str,
        end_date: str,
        *,
        poster: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        on_progress: Callable[[str], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
        max_pages: int = MAX_PAGES,
        page_limit: int = PAGE_LIMIT,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> IngestResult:
        """按期（季末）全市场回填并幂等入库（§10.3.7 / §11.5）。

        顺序：**全部页取完 → 合并去重 → 按公告分组 → ``canonical_board`` → 一次事务**
        写 raw / 重建 cur·board / 写 ``top10_period_stat`` / 置 run=ok。
        取数不持事务；失败或取消 → 整期回滚（旧 raw/cur/board/stat 原样不动），
        另记 run=``failed``/``cancelled``；空结果视为异常（该期不应为空）。
        """
        ds = _check_dataset(dataset)
        try:
            end = rp.to_iso(end_date)
        except ValueError as exc:
            raise Top10Error(str(exc)) from exc
        if rp.kind_of(end) not in rp.QUARTER_KINDS:
            raise Top10Error(f"按期回填仅支持季末报告期：{end}")
        self.ensure_schema()
        ds_label = DATASET_LABELS.get(ds, ds)
        started = self._now()
        t0 = time.perf_counter()
        run_id = self._open_run("period", ds, end, started)
        log.info(
            "十大股东回填开始 · %s · %s · 期次=%s · 运行#%s · 单页=%s 行 / 最多 %s 页",
            ds_label, ds, end, run_id, max(1, int(page_limit)), max(1, int(max_pages)),
        )
        fetch_s = 0.0
        norm_s = 0.0
        write_s = 0.0
        try:
            t_fetch = time.perf_counter()
            raw = fetch_period_raw(
                ds,
                end,
                poster=poster,
                on_progress=on_progress,
                should_cancel=should_cancel,
                max_pages=max_pages,
                page_limit=page_limit,
                sleep_fn=sleep_fn,
            )
            fetch_s = time.perf_counter() - t_fetch
            if not raw.rows:
                raise Top10Error(f"{end} 未返回任何十大股东数据（该期不应为空）")
            t_norm = time.perf_counter()
            deduped = dedupe_rows(raw.rows)
            groups = group_announcements(deduped)
            canonical_rows: list[RawTop10Row] = []
            for _key, group in groups.items():
                canonical_rows.extend(canonical_board(group))
            norm_s = time.perf_counter() - t_norm
            log.info(
                "十大股东回填规范化 · %s · 接口 %s 行 → 去重 %s 行 → %s 份公告"
                " → 规范 %s 行 / %s 只股票 · 用时 %.2fs",
                end, len(raw.rows), len(deduped), len(groups), len(canonical_rows),
                len({r.ts_code for r in canonical_rows}), norm_s,
            )
            t_write = time.perf_counter()
            with self._tx() as conn:
                now = self._now()
                rows_new, rows_refreshed = self._upsert_raw(
                    conn, ds, canonical_rows, run_id, now
                )
                affected = sorted({(r.ts_code, r.end_date) for r in canonical_rows})
                boards = 0
                changed = 0
                for code, e in affected:
                    info = self._rebuild_board(conn, ds, code, e, now)
                    boards += 1
                    if info["changed"]:
                        changed += 1
                    if boards % 500 == 0:
                        log.info(
                            "十大股东回填写库进度 · %s · 已重建榜单 %s/%s 只（变更 %s 只）",
                            end, boards, len(affected), changed,
                        )
                self._write_period_stat(conn, ds, end, run_id, now, pages=raw.pages)
                conn.execute(
                    "UPDATE top10_ingest_run SET finished_at=?, pages=?, rows_fetched=?, "
                    "rows_inserted=?, boards_changed=?, status='ok', error='' WHERE run_id=?",
                    (self._now(), raw.pages, len(raw.rows), rows_new, changed, run_id),
                )
            write_s = time.perf_counter() - t_write
        except Exception as exc:  # noqa: BLE001
            self._close_run_failed(run_id, exc)
            cost = time.perf_counter() - t0
            if isinstance(exc, Top10Cancelled):
                log.info(
                    "十大股东回填已取消 · %s · 运行#%s · 未写入本期 · 已耗时 %.2fs",
                    end, run_id, cost,
                )
            else:
                log.warning(
                    "十大股东回填失败 · %s · 运行#%s · 已耗时 %.2fs · %s: %s",
                    end, run_id, cost, type(exc).__name__, exc,
                )
            if isinstance(exc, Top10Error):
                raise
            raise Top10Error(f"回填十大股东失败：{exc}") from exc

        self.invalidate()
        res = IngestResult(
            kind="period",
            dataset=ds,
            scope=end,
            pages=raw.pages,
            rows_fetched=len(raw.rows),
            rows_new=rows_new,
            rows_refreshed=rows_refreshed,
            boards=boards,
            boards_changed=changed,
            periods=[end],
            ignored_non_quarter=raw.ignored_non_quarter,
            complete=True,
            run_id=run_id,
            elapsed_s=time.perf_counter() - t0,
        )
        log.info(
            "十大股东回填完成 · %s · 取数 %.2fs（%s 页）· 规范化 %.2fs · 写库 %.2fs"
            " · 合计 %.2fs · 运行#%s",
            res.summary(), fetch_s, res.pages, norm_s, write_s, res.elapsed_s, run_id,
        )
        return res

    def _upsert_raw(
        self,
        conn: sqlite3.Connection,
        dataset: str,
        rows: Sequence[RawTop10Row],
        run_id: int,
        now: str,
    ) -> tuple[int, int]:
        """写 raw 层（幂等 upsert）；返回 ``(rows_new, rows_refreshed)``。

        小批量（单股拉取 ≤ 20 个 key）逐 key 查库；大批量（按期回填，5500+ 只）
        先把涉及的每个 ``end_date`` 的已有 ``(ts_code, ann_date, seq)`` 一次性装进
        集合，避免几千次 ``SELECT``。两种路径的 ``rows_new / rows_refreshed`` 语义一致。
        """
        if not rows:
            return 0, 0
        by_key: dict[tuple[str, str], list[RawTop10Row]] = {}
        for r in rows:
            by_key.setdefault((r.ts_code, r.end_date), []).append(r)
        existing_all: set[tuple[str, str, int]] | None = None
        if len(by_key) > 20:
            existing_all = set()
            for end_key in sorted({e for (_c, e) in by_key}):
                for er in conn.execute(
                    "SELECT ts_code, ann_date, seq FROM raw_top10_holder "
                    "WHERE dataset=? AND end_date=?",
                    (dataset, end_key),
                ):
                    existing_all.add(
                        (str(er["ts_code"]), str(er["ann_date"]), int(er["seq"]))
                    )
        rows_new = 0
        rows_refreshed = 0
        for (code, end), group in by_key.items():
            existing: set[tuple[str, int]] = set()
            if existing_all is None:
                existing = {
                    (er["ann_date"], int(er["seq"]))
                    for er in conn.execute(
                        "SELECT ann_date, seq FROM raw_top10_holder "
                        "WHERE dataset=? AND ts_code=? AND end_date=?",
                        (dataset, code, end),
                    )
                }
            payload = []
            ann_max: dict[str, int] = {}
            for r in group:
                if existing_all is not None:
                    seen_before = (code, r.ann_date, int(r.seq)) in existing_all
                else:
                    seen_before = (r.ann_date, r.seq) in existing
                if seen_before:
                    rows_refreshed += 1
                else:
                    rows_new += 1
                ann_max[r.ann_date] = max(ann_max.get(r.ann_date, 0), r.seq)
                payload.append(
                    (
                        dataset, r.ts_code, r.end_date, r.ann_date, r.seq,
                        r.holder_name, r.holder_type, r.hold_amount, r.hold_ratio,
                        r.hold_float_ratio, r.hold_change, now, now, run_id,
                    )
                )
            conn.executemany(_UPSERT_RAW, payload)
            # 同一公告若行数变少（修订后缩榜），删掉超出新榜长度的旧 seq（R13）
            for ann, mx in ann_max.items():
                conn.execute(
                    "DELETE FROM raw_top10_holder WHERE dataset=? AND ts_code=? "
                    "AND end_date=? AND ann_date=? AND seq>?",
                    (dataset, code, end, ann, mx),
                )
        return rows_new, rows_refreshed

    def _write_period_stat(
        self,
        conn: sqlite3.Connection,
        dataset: str,
        end_date: str,
        run_id: int,
        now: str,
        *,
        pages: int = 0,
    ) -> None:
        """写 ``top10_period_stat``（在写入事务末尾、从**库内**现场聚合）。

        不直接用「本次拉取计数」：按期回填可能与单股按需数据合并，且同一期会重复回填；
        从 ``top10_board`` / ``raw_top10_holder`` 聚合才能保证与库内真实值一致且幂等。
        ``complete=1``（按期回填读到末页）；``complete=1 且 shsz >= 80% × universe``
        才在界面宣称「全市场」（见 ``PeriodCoverage.is_full_market``）。
        """
        b = conn.execute(
            "SELECT COUNT(*) AS boards, "
            "COALESCE(SUM(CASE WHEN ts_code LIKE '%.BJ' THEN 1 ELSE 0 END), 0) AS bj, "
            "COALESCE(MAX(ann_date), '') AS max_ann, "
            "COALESCE(SUM(CASE WHEN versions > 1 THEN 1 ELSE 0 END), 0) AS multi_ann, "
            "COALESCE(SUM(CASE WHEN dup_names > 0 THEN 1 ELSE 0 END), 0) AS dup_names "
            "FROM top10_board WHERE dataset=? AND end_date=?",
            (dataset, end_date),
        ).fetchone()
        r = conn.execute(
            "SELECT COUNT(*) AS raw_rows, COUNT(DISTINCT ts_code) AS raw_codes "
            "FROM raw_top10_holder WHERE dataset=? AND end_date=?",
            (dataset, end_date),
        ).fetchone()
        boards = int(b["boards"] or 0) if b is not None else 0
        bj = int(b["bj"] or 0) if b is not None else 0
        max_ann = str(b["max_ann"] or "") if b is not None else ""
        multi_ann = int(b["multi_ann"] or 0) if b is not None else 0
        dup_name_codes = int(b["dup_names"] or 0) if b is not None else 0
        raw_rows = int(r["raw_rows"] or 0) if r is not None else 0
        raw_codes = int(r["raw_codes"] or 0) if r is not None else 0
        conn.execute(
            "INSERT INTO top10_period_stat (dataset, end_date, fetched_at, run_id, pages, "
            "raw_rows, raw_codes, shsz_codes, bj_codes, boards, multi_ann_codes, "
            "dup_name_codes, max_ann_date, complete, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(dataset, end_date) DO UPDATE SET "
            "fetched_at=excluded.fetched_at, run_id=excluded.run_id, "
            "pages=excluded.pages, raw_rows=excluded.raw_rows, "
            "raw_codes=excluded.raw_codes, shsz_codes=excluded.shsz_codes, "
            "bj_codes=excluded.bj_codes, boards=excluded.boards, "
            "multi_ann_codes=excluded.multi_ann_codes, "
            "dup_name_codes=excluded.dup_name_codes, max_ann_date=excluded.max_ann_date, "
            "complete=excluded.complete, updated_at=excluded.updated_at",
            (
                dataset, end_date, now, run_id, int(pages), raw_rows, raw_codes,
                max(0, boards - bj), bj, boards, multi_ann, dup_name_codes, max_ann,
                1, now,
            ),
        )

    def _rebuild_board(
        self,
        conn: sqlite3.Connection,
        dataset: str,
        ts_code: str,
        end_date: str,
        now: str,
    ) -> dict[str, Any]:
        """从 raw 重建某 (dataset, ts_code, end_date) 的 cur + board。"""
        raw_rows = [
            RawTop10Row(
                dataset=dataset,
                ts_code=ts_code,
                end_date=end_date,
                ann_date=r["ann_date"],
                holder_name=r["holder_name"],
                holder_type=r["holder_type"] or "",
                hold_amount=r["hold_amount"],
                hold_ratio=r["hold_ratio"],
                hold_float_ratio=r["hold_float_ratio"],
                hold_change=r["hold_change"],
                seq=int(r["seq"]),
            )
            for r in conn.execute(
                "SELECT ann_date, seq, holder_name, holder_type, hold_amount, hold_ratio, "
                "hold_float_ratio, hold_change FROM raw_top10_holder "
                "WHERE dataset=? AND ts_code=? AND end_date=? ORDER BY ann_date, seq",
                (dataset, ts_code, end_date),
            )
        ]
        if not raw_rows:
            conn.execute(
                "DELETE FROM cur_top10_holder WHERE dataset=? AND ts_code=? AND end_date=?",
                (dataset, ts_code, end_date),
            )
            conn.execute(
                "DELETE FROM top10_board WHERE dataset=? AND ts_code=? AND end_date=?",
                (dataset, ts_code, end_date),
            )
            return {"changed": False, "board_size": 0, "ann_date": ""}
        by_ann: dict[str, list[RawTop10Row]] = {}
        for r in raw_rows:
            by_ann.setdefault(r.ann_date, []).append(r)
        ann_dates = sorted(by_ann)
        latest = ann_dates[-1]
        canonical = canonical_board(by_ann[latest])
        top_rows = tuple(
            Top10Row(
                rank_no=r.seq,
                holder_name=r.holder_name,
                holder_type=r.holder_type,
                hold_amount=r.hold_amount,
                hold_ratio=r.hold_ratio,
                hold_float_ratio=r.hold_float_ratio,
                hold_change=r.hold_change,
                dup_name=r.dup_name,
                tie=r.tie,
            )
            for r in canonical
        )
        dup_names = sum(1 for r in canonical if r.dup_name)
        tie_groups = count_tie_groups(canonical)
        sig = board_signature(top_rows)
        old = conn.execute(
            "SELECT ann_date, board_size, signature FROM top10_board "
            "WHERE dataset=? AND ts_code=? AND end_date=?",
            (dataset, ts_code, end_date),
        ).fetchone()
        changed = (
            old is None
            or (old["signature"] or "") != sig
            or int(old["board_size"] or 0) != len(top_rows)
            or (old["ann_date"] or "") != latest
        )
        conn.execute(
            "DELETE FROM cur_top10_holder WHERE dataset=? AND ts_code=? AND end_date=?",
            (dataset, ts_code, end_date),
        )
        conn.executemany(
            "INSERT INTO cur_top10_holder (dataset, ts_code, end_date, ann_date, rank_no, "
            "holder_name, holder_type, hold_amount, hold_ratio, hold_float_ratio, hold_change, "
            "dup_name, tie) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    dataset, ts_code, end_date, latest, r.rank_no, r.holder_name,
                    r.holder_type, r.hold_amount, r.hold_ratio, r.hold_float_ratio,
                    r.hold_change, 1 if r.dup_name else 0, 1 if r.tie else 0,
                )
                for r in top_rows
            ],
        )
        conn.execute(
            "INSERT INTO top10_board (dataset, ts_code, end_date, ann_date, board_size, "
            "versions, raw_rows, ann_first, ann_last, dup_names, tie_groups, signature, "
            "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(dataset, ts_code, end_date) DO UPDATE SET "
            "ann_date=excluded.ann_date, board_size=excluded.board_size, "
            "versions=excluded.versions, raw_rows=excluded.raw_rows, "
            "ann_first=excluded.ann_first, ann_last=excluded.ann_last, "
            "dup_names=excluded.dup_names, tie_groups=excluded.tie_groups, "
            "signature=excluded.signature, updated_at=excluded.updated_at",
            (
                dataset, ts_code, end_date, latest, len(top_rows), len(ann_dates),
                len(raw_rows), ann_dates[0], ann_dates[-1], dup_names, tie_groups,
                sig, now,
            ),
        )
        return {
            "changed": changed,
            "board_size": len(top_rows),
            "ann_date": latest,
            "versions": len(ann_dates),
            "dup_names": dup_names,
            "tie_groups": tie_groups,
            "signature": sig,
        }

    def rebuild_cur(self, dataset: str | None = None) -> int:
        """从 raw 全量重算 cur + board（幂等、不联网）；返回重建的榜单数。"""
        self.ensure_schema()
        ds_list = (_check_dataset(dataset),) if dataset is not None else DATASETS
        with self._tx() as conn:
            keys: set[tuple[str, str, str]] = set()
            for ds in ds_list:
                for r in conn.execute(
                    "SELECT DISTINCT ts_code, end_date FROM raw_top10_holder WHERE dataset=?",
                    (ds,),
                ):
                    keys.add((ds, r["ts_code"], r["end_date"]))
            now = self._now()
            rebuilt = 0
            for ds, ts, end in sorted(keys):
                self._rebuild_board(conn, ds, ts, end, now)
                rebuilt += 1
            for ds in ds_list:
                in_raw = {(ts, end) for (d, ts, end) in keys if d == ds}
                existing = {
                    (r["ts_code"], r["end_date"])
                    for r in conn.execute(
                        "SELECT ts_code, end_date FROM top10_board WHERE dataset=?", (ds,)
                    )
                }
                for ts, end in existing - in_raw:
                    conn.execute(
                        "DELETE FROM cur_top10_holder WHERE dataset=? AND ts_code=? AND end_date=?",
                        (ds, ts, end),
                    )
                    conn.execute(
                        "DELETE FROM top10_board WHERE dataset=? AND ts_code=? AND end_date=?",
                        (ds, ts, end),
                    )
        self.invalidate()
        return rebuilt

    # ---------- 查询：期次 / 榜单 ----------
    def list_periods(self, dataset: str = DATASET_FLOATHOLDERS) -> list[PeriodCoverage]:
        """按 ``end_date`` 降序返回有榜的期次与覆盖统计。"""
        ds = _check_dataset(dataset)
        self.ensure_schema()
        with self._read() as conn:
            agg = conn.execute(
                "SELECT end_date, COUNT(*) AS boards, "
                "SUM(CASE WHEN ts_code LIKE '%.BJ' THEN 1 ELSE 0 END) AS bj, "
                "MAX(ann_date) AS max_ann, MAX(updated_at) AS upd "
                "FROM top10_board WHERE dataset=? GROUP BY end_date ORDER BY end_date DESC",
                (ds,),
            ).fetchall()
            if not agg:
                return []
            raw_counts = {
                r["end_date"]: int(r["n"])
                for r in conn.execute(
                    "SELECT end_date, COUNT(*) AS n FROM raw_top10_holder "
                    "WHERE dataset=? GROUP BY end_date",
                    (ds,),
                )
            }
            stats = {
                r["end_date"]: r
                for r in conn.execute(
                    "SELECT * FROM top10_period_stat WHERE dataset=?", (ds,)
                )
            }
        out: list[PeriodCoverage] = []
        for r in agg:
            end = r["end_date"]
            boards = int(r["boards"] or 0)
            bj = int(r["bj"] or 0)
            st = stats.get(end)
            raw_rows = int(st["raw_rows"] or 0) if st is not None else 0
            if raw_rows <= 0:
                raw_rows = raw_counts.get(end, 0)
            out.append(
                PeriodCoverage(
                    dataset=ds,
                    end_date=end,
                    boards=boards,
                    shsz_stocks=max(0, boards - bj),
                    bj_stocks=bj,
                    raw_rows=raw_rows,
                    max_ann_date=(r["max_ann"] or (st["max_ann_date"] if st else "") or ""),
                    complete=bool(st["complete"]) if st is not None else False,
                    fetched_at=(st["fetched_at"] or "") if st is not None else "",
                    pages=int(st["pages"] or 0) if st is not None else 0,
                    multi_ann_codes=int(st["multi_ann_codes"] or 0) if st is not None else 0,
                    dup_name_codes=int(st["dup_name_codes"] or 0) if st is not None else 0,
                    updated_at=r["upd"] or "",
                )
            )
        return out

    def period_catalog(
        self, dataset: str = DATASET_FLOATHOLDERS, *, limit: int = 8
    ) -> list[PeriodCoverage]:
        """最近 ``limit`` 个已完成季末 + 本地覆盖（降序；未回填给 ``boards=0`` 占位）。

        报告期管理对话框用：已回填的期次直接用 ``list_periods`` 的统计，未回填的补
        ``PeriodCoverage(dataset, end_date)`` 空占位（``boards=0 / complete=False``）。
        """
        ds = _check_dataset(dataset)
        self.ensure_schema()
        today = self._now()[:10]
        ends = rp.completed_quarter_ends(today=today, limit=limit)
        existing = {p.end_date: p for p in self.list_periods(ds)}
        return [existing.get(e) or PeriodCoverage(dataset=ds, end_date=e) for e in ends]

    def period_holders(
        self, dataset: str, end_date: str, *, include_bj: bool = False
    ) -> list[PeriodHolderRow]:
        """按期全市场十大股东明细（行 = 股票 × 股东，按 ``ts_code, rank_no`` 升序）。

        - ``WHERE dataset=? AND end_date=?``（走 ``idx_cur_top10_end``），**不写 ORDER BY**，
          Python 内排序（避免优化器改走主键 autoindex 全扫 + TEMP B-TREE）；
        - ``include_bj=False`` 时排除 ``.BJ``（与单股 / 跨股口径一致）；
        - 套用手工合并规则（``top10_manual_merge`` JOIN ``top10_board`` 取当前公告），
          对有规则的票调用 ``merge_board_rows`` 折叠同名并重排名次（与 ``board()`` 一致）；
        - 只读；进程内 LRU 缓存 2 项，``invalidate()`` 时清空。**相同参数再次调用返回缓存内
          同一个 list 对象（既定行为，不做拷贝）；调用方须按只读使用、不要原地修改**。
        """
        ds = _check_dataset(dataset)
        try:
            end = rp.to_iso(end_date)
        except (TypeError, ValueError):
            return []
        key = (ds, end, bool(include_bj))
        with self._lock:
            cached = self._period_cache.get(key)
            if cached is not None:
                self._period_cache.move_to_end(key)
                return cached
        self.ensure_schema()
        sql = (
            "SELECT ts_code, end_date, ann_date, rank_no, holder_name, holder_type, "
            "hold_amount, hold_ratio, hold_float_ratio, hold_change, dup_name, tie "
            "FROM cur_top10_holder WHERE dataset=? AND end_date=?"
        )
        if not include_bj:
            sql += " AND ts_code NOT LIKE '%.BJ'"
        with self._read() as conn:
            raw = conn.execute(sql, (ds, end)).fetchall()
            versions_map = {
                str(r[0]): int(r[1] or 1)
                for r in conn.execute(
                    "SELECT ts_code, versions FROM top10_board "
                    "WHERE dataset=? AND end_date=?",
                    (ds, end),
                )
            }
            merge_map: dict[str, set[str]] = {}
            for r in conn.execute(
                "SELECT m.ts_code, m.holder_name FROM top10_manual_merge m "
                "JOIN top10_board b ON b.dataset=m.dataset AND b.ts_code=m.ts_code "
                "AND b.end_date=m.end_date AND b.ann_date=m.ann_date "
                "WHERE m.dataset=? AND m.end_date=?",
                (ds, end),
            ):
                merge_map.setdefault(str(r[0]), set()).add(str(r[1]))
        out: list[PeriodHolderRow] = []
        # 有手工合并规则的票先按票聚合，整榜套 merge_board_rows 后再展开
        merged_src: dict[str, list[sqlite3.Row]] = {}
        for r in raw:
            ts = str(r[0])
            if ts in merge_map:
                merged_src.setdefault(ts, []).append(r)
                continue
            out.append(
                PeriodHolderRow(
                    ts_code=ts,
                    end_date=str(r[1] or end),
                    ann_date=str(r[2] or ""),
                    rank_no=int(r[3] or 0),
                    holder_name=str(r[4] or ""),
                    holder_type=str(r[5] or ""),
                    hold_amount=r[6],
                    hold_ratio=r[7],
                    hold_float_ratio=r[8],
                    hold_change=r[9],
                    dup_name=bool(r[10]),
                    tie=bool(r[11]),
                    merged_rows=0,
                    versions=versions_map.get(ts, 1),
                )
            )
        for ts, group in merged_src.items():
            top_rows = [
                Top10Row(
                    rank_no=int(r[3] or 0),
                    holder_name=str(r[4] or ""),
                    holder_type=str(r[5] or ""),
                    hold_amount=r[6],
                    hold_ratio=r[7],
                    hold_float_ratio=r[8],
                    hold_change=r[9],
                    dup_name=bool(r[10]),
                    tie=bool(r[11]),
                )
                for r in group
            ]
            ann = str(group[0][2] or "")
            end_d = str(group[0][1] or end)
            ver = versions_map.get(ts, 1)
            for t in merge_board_rows(top_rows, merge_map[ts]):
                out.append(
                    PeriodHolderRow(
                        ts_code=ts,
                        end_date=end_d,
                        ann_date=ann,
                        rank_no=t.rank_no,
                        holder_name=t.holder_name,
                        holder_type=t.holder_type,
                        hold_amount=t.hold_amount,
                        hold_ratio=t.hold_ratio,
                        hold_float_ratio=t.hold_float_ratio,
                        hold_change=t.hold_change,
                        dup_name=t.dup_name,
                        tie=t.tie,
                        merged_rows=t.merged_rows,
                        versions=ver,
                    )
                )
        out.sort(key=lambda x: (x.ts_code, x.rank_no))
        with self._lock:
            self._period_cache[key] = out
            while len(self._period_cache) > 2:
                self._period_cache.popitem(last=False)
        return out

    def stock_periods(self, dataset: str, ts_code: str) -> list[StockBoard]:
        """单股有榜的期次（只填头信息，``rows=()``），按 ``end_date`` 降序。"""
        ds = _check_dataset(dataset)
        ts = normalize_ts_code(ts_code)
        self.ensure_schema()
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM top10_board WHERE dataset=? AND ts_code=? "
                "ORDER BY end_date DESC",
                (ds, ts),
            ).fetchall()
        return [
            StockBoard(
                dataset=ds,
                ts_code=r["ts_code"],
                end_date=r["end_date"],
                ann_date=r["ann_date"] or "",
                rows=(),
                versions=int(r["versions"] or 0),
                raw_rows=int(r["raw_rows"] or 0),
                dup_names=int(r["dup_names"] or 0),
                tie_groups=int(r["tie_groups"] or 0),
                ann_first=r["ann_first"] or "",
                ann_last=r["ann_last"] or "",
                signature=r["signature"] or "",
                updated_at=r["updated_at"] or "",
                size_hint=int(r["board_size"] or 0),
            )
            for r in rows
        ]

    def board(
        self, dataset: str, ts_code: str, end_date: str
    ) -> StockBoard | None:
        """某股某期某口径的整榜（已应用当前公告的手工合并规则）。"""
        ds = _check_dataset(dataset)
        try:
            ts = normalize_ts_code(ts_code)
            end = rp.to_iso(end_date)
        except (Top10Error, ValueError):
            return None
        self.ensure_schema()
        with self._read() as conn:
            b = conn.execute(
                "SELECT * FROM top10_board WHERE dataset=? AND ts_code=? AND end_date=?",
                (ds, ts, end),
            ).fetchone()
            if b is None:
                return None
            ann = b["ann_date"] or ""
            rows = conn.execute(
                "SELECT rank_no, holder_name, holder_type, hold_amount, hold_ratio, "
                "hold_float_ratio, hold_change, dup_name, tie FROM cur_top10_holder "
                "WHERE dataset=? AND ts_code=? AND end_date=? ORDER BY rank_no",
                (ds, ts, end),
            ).fetchall()
            merge_names = {
                r["holder_name"]
                for r in conn.execute(
                    "SELECT holder_name FROM top10_manual_merge "
                    "WHERE dataset=? AND ts_code=? AND end_date=? AND ann_date=?",
                    (ds, ts, end, ann),
                )
            }
        top_rows = [
            Top10Row(
                rank_no=int(r["rank_no"]),
                holder_name=r["holder_name"],
                holder_type=r["holder_type"] or "",
                hold_amount=r["hold_amount"],
                hold_ratio=r["hold_ratio"],
                hold_float_ratio=r["hold_float_ratio"],
                hold_change=r["hold_change"],
                dup_name=bool(r["dup_name"]),
                tie=bool(r["tie"]),
            )
            for r in rows
        ]
        if merge_names:
            top_rows = merge_board_rows(top_rows, merge_names)
        return StockBoard(
            dataset=ds,
            ts_code=ts,
            end_date=end,
            ann_date=ann,
            rows=tuple(top_rows),
            versions=int(b["versions"] or 0),
            raw_rows=int(b["raw_rows"] or 0),
            dup_names=int(b["dup_names"] or 0),
            tie_groups=int(b["tie_groups"] or 0),
            ann_first=b["ann_first"] or "",
            ann_last=b["ann_last"] or "",
            signature=b["signature"] or "",
            updated_at=b["updated_at"] or "",
            size_hint=len(top_rows) or int(b["board_size"] or 0),
        )

    def stock_compare_rows(
        self,
        dataset: str,
        ts_code: str,
        cur_end: str,
        prev_end: str | None = None,
        *,
        check_hold_change: bool = False,
    ) -> list[StockCompareRow]:
        """单股两期对比行（= ``compare_boards(board(cur), board(prev))``）。"""
        cur = self.board(dataset, ts_code, cur_end) if cur_end else None
        prev = self.board(dataset, ts_code, prev_end) if prev_end else None
        if cur is None and prev is None:
            return []
        return compare_boards(cur, prev, check_hold_change=check_hold_change)

    # ---------- 查询：跨股聚合 ----------
    def _board_codes(
        self, conn: sqlite3.Connection, dataset: str, end: str, include_bj: bool
    ) -> set[str]:
        sql = "SELECT ts_code FROM top10_board WHERE dataset=? AND end_date=?"
        if not include_bj:
            sql += " AND ts_code NOT LIKE '%.BJ'"
        return {str(r[0]) for r in conn.execute(sql, (dataset, end))}

    def _scan_holders(
        self, conn: sqlite3.Connection, dataset: str, end: str, include_bj: bool
    ) -> tuple[dict[str, dict[str, HolderStock]], int]:
        """扫描一期 ``cur_top10_holder`` → ``{holder_name: {ts_code: 合计}}``。"""
        sql = (
            "SELECT ts_code, holder_name, holder_type, hold_amount "
            "FROM cur_top10_holder WHERE dataset=? AND end_date=?"
        )
        if not include_bj:
            sql += " AND ts_code NOT LIKE '%.BJ'"
        sql += " ORDER BY ts_code, rank_no"
        by_name: dict[str, dict[str, HolderStock]] = {}
        count = 0
        for ts_code, holder_name, holder_type, hold_amount in conn.execute(sql, (dataset, end)):
            count += 1
            per = by_name.setdefault(holder_name, {})
            prev = per.get(ts_code)
            if prev is None:
                per[ts_code] = HolderStock(amount=hold_amount, holder_type=holder_type or "")
            else:
                if prev.amount is None and hold_amount is None:
                    amount = None
                else:
                    amount = (prev.amount or 0.0) + (hold_amount or 0.0)
                per[ts_code] = HolderStock(
                    amount=amount,
                    holder_type=prev.holder_type or (holder_type or ""),
                )
        return by_name, count

    def aggregate(
        self,
        dataset: str,
        cur_end: str,
        prev_end: str | None = None,
        *,
        include_exited: bool = False,
        include_bj: bool = False,
    ) -> AggResult:
        """跨股聚合（进程内缓存 4 项；ingest / 手工合并不影响数字，但合并后仍 invalidate）。"""
        ds = _check_dataset(dataset)
        try:
            cur = rp.to_iso(cur_end) if cur_end else ""
            prev = rp.to_iso(prev_end) if prev_end else ""
        except ValueError:
            cur, prev = "", ""
        if prev == cur:
            prev = ""
        key = (ds, cur, prev, bool(include_exited), bool(include_bj))
        with self._lock:
            cached = self._agg_cache.get(key)
            if cached is not None:
                return cached
        self.ensure_schema()
        if not cur:
            res = AggResult(
                dataset=ds, cur_end="", prev_end=prev,
                include_exited=bool(include_exited),
            )
        else:
            with self._read() as conn:
                cur_set = self._board_codes(conn, ds, cur, include_bj)
                prev_set = self._board_codes(conn, ds, prev, include_bj) if prev else set()
                cur_by_name, rows_cur = self._scan_holders(conn, ds, cur, include_bj)
                if prev:
                    prev_by_name, rows_prev = self._scan_holders(conn, ds, prev, include_bj)
                else:
                    prev_by_name, rows_prev = {}, 0
            comparable = cur_set & prev_set
            rows = aggregate_holders(
                cur_by_name, prev_by_name, comparable,
                include_exited=bool(include_exited),
            )
            res = AggResult(
                dataset=ds,
                cur_end=cur,
                prev_end=prev,
                rows=rows,
                stocks_cur=len(cur_set),
                stocks_prev=len(prev_set),
                comparable_stocks=len(comparable),
                only_cur_stocks=len(cur_set - prev_set),
                rows_cur=rows_cur,
                rows_prev=rows_prev,
                include_exited=bool(include_exited),
            )
        with self._lock:
            self._agg_cache[key] = res
            while len(self._agg_cache) > 4:
                self._agg_cache.pop(next(iter(self._agg_cache)))
        return res

    # ---------- 查询：股东明细 ----------
    def holder_detail(
        self,
        dataset: str,
        holder_name: str,
        cur_end: str,
        prev_end: str | None = None,
        *,
        include_bj: bool = False,
        with_industry: bool = True,
    ) -> list[HolderDetailRow]:
        """某股东两期在榜股票明细（同名合计口径；名称/行业从 SwMap 现取）。"""
        ds = _check_dataset(dataset)
        name = norm_holder_name(holder_name)
        if not name:
            return []
        try:
            cur = rp.to_iso(cur_end) if cur_end else ""
            prev = rp.to_iso(prev_end) if prev_end else ""
        except ValueError:
            return []
        if prev == cur:
            prev = ""
        if not cur:
            return []
        self.ensure_schema()
        ends = [cur] + ([prev] if prev else [])
        with self._read() as conn:
            rows = conn.execute(
                "SELECT ts_code, end_date, holder_type, hold_amount, hold_ratio, "
                "hold_float_ratio, rank_no FROM cur_top10_holder "
                "WHERE dataset=? AND holder_name=? AND end_date IN (?,?)",
                (ds, name, ends[0], ends[1] if prev else ""),
            ).fetchall()
            cur_boards = self._board_codes(conn, ds, cur, include_bj)
            prev_boards = self._board_codes(conn, ds, prev, include_bj) if prev else set()
            merged_pairs: set[tuple[str, str]] = set()
            for r in conn.execute(
                "SELECT m.ts_code, m.end_date FROM top10_manual_merge m "
                "JOIN top10_board b ON b.dataset=m.dataset AND b.ts_code=m.ts_code "
                "AND b.end_date=m.end_date AND b.ann_date=m.ann_date "
                "WHERE m.dataset=? AND m.holder_name=? AND m.end_date IN (?,?)",
                (ds, name, ends[0], ends[1] if prev else ""),
            ):
                merged_pairs.add((str(r[0]), str(r[1])))
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            key = (r["ts_code"], r["end_date"])
            g = groups.get(key)
            if g is None:
                g = {
                    "amount": None, "ratio": None, "float_ratio": None,
                    "type": "", "rank": int(r["rank_no"]), "count": 0,
                }
                groups[key] = g
            amt = r["hold_amount"]
            if amt is not None:
                g["amount"] = amt if g["amount"] is None else g["amount"] + amt
            ratio = r["hold_ratio"]
            if ratio is not None:
                g["ratio"] = ratio if g["ratio"] is None else g["ratio"] + ratio
            float_ratio = r["hold_float_ratio"]
            if float_ratio is not None:
                g["float_ratio"] = (
                    float_ratio if g["float_ratio"] is None else g["float_ratio"] + float_ratio
                )
            if not g["type"] and r["holder_type"]:
                g["type"] = r["holder_type"]
            g["rank"] = min(g["rank"], int(r["rank_no"]))
            g["count"] += 1

        ts_all = {ts for (ts, _e) in groups}
        if not include_bj:
            ts_all = {ts for ts in ts_all if not ts.endswith(".BJ")}
        mp = _load_swmap() if with_industry else None
        out: list[HolderDetailRow] = []
        for ts in sorted(ts_all):
            c = groups.get((ts, cur))
            p = groups.get((ts, prev)) if prev else None
            cur_board = ts in cur_boards
            prev_board = ts in prev_boards
            cur_amount = c["amount"] if c else None
            prev_amount = p["amount"] if p else None
            change: float | None = None
            if not prev:
                state = STATE_NONE
            elif c is not None and not prev_board:
                state = STATE_NONE
                prev_amount = None
            elif c is not None and p is None:
                state = STATE_NEW
                prev_amount = None
            elif c is not None and p is not None:
                if cur_amount is None or prev_amount is None:
                    state = STATE_NONE
                    change = None
                else:
                    change = cur_amount - prev_amount
                    state = (
                        STATE_ADD if change > 0 else STATE_CUT if change < 0 else STATE_FLAT
                    )
            else:
                # 本期不在该股东榜内：只要存在对比期即视为退出前十
                state = STATE_EXIT if prev else STATE_NONE
                cur_amount = None
            notes: list[str] = []
            if c is not None and c["count"] > 1:
                if (ts, cur) in merged_pairs:
                    notes.append(f"已手工合并（{c['count']} 行）")
                else:
                    notes.append("同名重复·可在单股视角手工合并")
            elif p is not None and p["count"] > 1 and c is None:
                notes.append("同名重复")
            entry = mp.get(ts.split(".")[0]) if mp is not None else None
            out.append(
                HolderDetailRow(
                    ts_code=ts,
                    code=ts.split(".")[0],
                    name=(entry.name if entry is not None else ""),
                    state=state,
                    cur_amount=cur_amount,
                    prev_amount=prev_amount,
                    change_amount=change,
                    hold_ratio=(c["ratio"] if c is not None else None),
                    hold_float_ratio=(c["float_ratio"] if c is not None else None),
                    l1_name=(entry.l1_name if entry is not None else ""),
                    l2_name=(entry.l2_name if entry is not None else ""),
                    note=" · ".join(notes),
                )
            )
        out.sort(
            key=lambda r: (
                1 if r.cur_amount is None else 0,
                -(r.cur_amount if r.cur_amount is not None else 0.0),
                r.ts_code,
            )
        )
        return out

    # ---------- 查询：覆盖 / 默认期次 / 日志 ----------
    def coverage(
        self, dataset: str, end_date: str, *, include_bj: bool = False
    ) -> PeriodCoverage | None:
        """某期覆盖统计（无榜返回 None）。"""
        ds = _check_dataset(dataset)
        try:
            end = rp.to_iso(end_date)
        except ValueError:
            return None
        self.ensure_schema()
        with self._read() as conn:
            r = conn.execute(
                "SELECT COUNT(*) AS boards, "
                "SUM(CASE WHEN ts_code LIKE '%.BJ' THEN 1 ELSE 0 END) AS bj, "
                "MAX(ann_date) AS max_ann, MAX(updated_at) AS upd "
                "FROM top10_board WHERE dataset=? AND end_date=?",
                (ds, end),
            ).fetchone()
            boards = int(r["boards"] or 0) if r is not None else 0
            if boards <= 0:
                return None
            bj = int(r["bj"] or 0)
            st = conn.execute(
                "SELECT * FROM top10_period_stat WHERE dataset=? AND end_date=?",
                (ds, end),
            ).fetchone()
            raw_count = int(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM raw_top10_holder "
                    "WHERE dataset=? AND end_date=?",
                    (ds, end),
                ).fetchone()["n"]
                or 0
            )
        raw_rows = int(st["raw_rows"] or 0) if st is not None else 0
        return PeriodCoverage(
            dataset=ds,
            end_date=end,
            boards=boards,
            shsz_stocks=max(0, boards - bj),
            bj_stocks=bj,
            raw_rows=raw_rows if raw_rows > 0 else raw_count,
            max_ann_date=(r["max_ann"] or (st["max_ann_date"] if st else "") or ""),
            complete=bool(st["complete"]) if st is not None else False,
            fetched_at=(st["fetched_at"] or "") if st is not None else "",
            pages=int(st["pages"] or 0) if st is not None else 0,
            multi_ann_codes=int(st["multi_ann_codes"] or 0) if st is not None else 0,
            dup_name_codes=int(st["dup_name_codes"] or 0) if st is not None else 0,
            updated_at=r["upd"] or "",
        )

    def universe_shsz(self) -> int:
        """沪深在市股票池只数（本地映射表现取，0 请求）。"""
        try:
            mp = _load_swmap()
            return len(mp.stock_options()) if mp is not None else 0
        except Exception as exc:  # noqa: BLE001
            log.warning("读取沪深股票池失败：%s", exc)
            return 0

    def stock_context(self, ts_code: str, end_date: str) -> dict[str, Any]:
        """单股某期的跨表上下文（0 请求，只读本地）：股东户数 + 期末总市值 / 收盘价。

        * ``cur_holder_num``（同库）：``status='ok'`` 才采信 ``holder_num``；
        * ``fact_ts_daily``：``trade_date`` 必须**正好等于** ``end_date``（不取邻近交易日，
          避免跨期错配）；``code`` 用 6 位无后缀。

        缺表 / 缺行 / 非法代码 → 对应字段为 ``None``，不抛异常。
        返回 ``{"holder_num","holder_status","total_mv","close","trade_date"}``。
        """
        empty: dict[str, Any] = {
            "holder_num": None, "holder_status": "", "total_mv": None,
            "close": None, "trade_date": "",
        }
        try:
            ts = normalize_ts_code(ts_code)
            end = rp.to_iso(end_date)
        except (Top10Error, ValueError):
            return empty
        code6 = ts.split(".")[0]
        self.ensure_schema()
        try:
            with self._read() as conn:
                hn = conn.execute(
                    "SELECT holder_num, status FROM cur_holder_num "
                    "WHERE ts_code=? AND end_date=?", (ts, end),
                ).fetchone()
                q = conn.execute(
                    "SELECT trade_date, close, total_mv FROM fact_ts_daily "
                    "WHERE code=? AND trade_date=?", (code6, end),
                ).fetchone()
        except sqlite3.Error as exc:
            log.warning("读取单股上下文失败 %s %s：%s", ts, end, exc)
            return empty
        out = dict(empty)
        if hn is not None:
            status = str(hn["status"] or "")
            out["holder_status"] = status
            if status == "ok" and hn["holder_num"] is not None:
                out["holder_num"] = int(hn["holder_num"])
        if q is not None:
            out["trade_date"] = str(q["trade_date"] or "")
            out["close"] = None if q["close"] is None else float(q["close"])
            out["total_mv"] = None if q["total_mv"] is None else float(q["total_mv"])
        return out

    def latest_pair(self, dataset: str) -> tuple[str, str]:
        """默认期次对：最近两个季末期次（只有 1 期 → ``(cur, "")``；无数据 → 空）。"""
        periods = [
            p for p in self.list_periods(dataset)
            if rp.kind_of(p.end_date) in rp.QUARTER_KINDS
        ]
        if not periods:
            return "", ""
        if len(periods) == 1:
            return periods[0].end_date, ""
        return periods[0].end_date, periods[1].end_date

    def runs(self, limit: int = 20) -> list[RunRow]:
        """批次日志（新→旧）。"""
        self.ensure_schema()
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM top10_ingest_run ORDER BY run_id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [
            RunRow(
                run_id=int(r["run_id"]),
                kind=r["kind"],
                dataset=r["dataset"],
                scope=r["scope"],
                started_at=r["started_at"] or "",
                finished_at=r["finished_at"] or "",
                pages=int(r["pages"] or 0),
                rows_fetched=int(r["rows_fetched"] or 0),
                rows_inserted=int(r["rows_inserted"] or 0),
                boards_changed=int(r["boards_changed"] or 0),
                status=r["status"] or "",
                error=r["error"] or "",
                note=r["note"] or "",
            )
            for r in rows
        ]

    # ---------- 手工合并（读取层规则） ----------
    def merged_names(self, dataset: str, ts_code: str, end_date: str) -> list[str]:
        """当前公告下已手工合并的股东名（按名称排序）。"""
        ds = _check_dataset(dataset)
        try:
            ts = normalize_ts_code(ts_code)
            end = rp.to_iso(end_date)
        except (Top10Error, ValueError):
            return []
        self.ensure_schema()
        with self._read() as conn:
            b = conn.execute(
                "SELECT ann_date FROM top10_board WHERE dataset=? AND ts_code=? AND end_date=?",
                (ds, ts, end),
            ).fetchone()
            if b is None:
                return []
            return [
                r["holder_name"]
                for r in conn.execute(
                    "SELECT holder_name FROM top10_manual_merge "
                    "WHERE dataset=? AND ts_code=? AND end_date=? AND ann_date=? "
                    "ORDER BY holder_name",
                    (ds, ts, end, b["ann_date"] or ""),
                )
            ]

    def set_merge(
        self,
        dataset: str,
        ts_code: str,
        end_date: str,
        holder_name: str,
        note: str = "",
    ) -> bool:
        """登记一条手工合并规则（仅对当前公告生效）。

        只有该公告内同名行数 ≥ 2 才登记；返回是否成功。不删 raw、不改 cur/board。
        """
        ds = _check_dataset(dataset)
        ts = normalize_ts_code(ts_code)
        end = rp.to_iso(end_date)
        name = norm_holder_name(holder_name)
        if not name:
            return False
        self.ensure_schema()
        with self._tx() as conn:
            b = conn.execute(
                "SELECT ann_date FROM top10_board WHERE dataset=? AND ts_code=? AND end_date=?",
                (ds, ts, end),
            ).fetchone()
            if b is None:
                return False
            ann = b["ann_date"] or ""
            n = conn.execute(
                "SELECT COUNT(*) FROM cur_top10_holder WHERE dataset=? AND ts_code=? "
                "AND end_date=? AND ann_date=? AND holder_name=?",
                (ds, ts, end, ann, name),
            ).fetchone()[0]
            if int(n or 0) < 2:
                return False
            conn.execute(
                "INSERT INTO top10_manual_merge (dataset, ts_code, end_date, ann_date, "
                "holder_name, created_at, note) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(dataset, ts_code, end_date, ann_date, holder_name) "
                "DO UPDATE SET created_at=excluded.created_at, note=excluded.note",
                (ds, ts, end, ann, name, self._now(), note or ""),
            )
        self.invalidate()
        return True

    def clear_merge(
        self, dataset: str, ts_code: str, end_date: str, holder_name: str
    ) -> bool:
        """撤销手工合并规则（删除规则即恢复多行展示）。"""
        ds = _check_dataset(dataset)
        try:
            ts = normalize_ts_code(ts_code)
            end = rp.to_iso(end_date)
        except (Top10Error, ValueError):
            return False
        name = norm_holder_name(holder_name)
        if not name:
            return False
        self.ensure_schema()
        with self._tx() as conn:
            b = conn.execute(
                "SELECT ann_date FROM top10_board WHERE dataset=? AND ts_code=? AND end_date=?",
                (ds, ts, end),
            ).fetchone()
            if b is not None:
                cur = conn.execute(
                    "DELETE FROM top10_manual_merge WHERE dataset=? AND ts_code=? "
                    "AND end_date=? AND ann_date=? AND holder_name=?",
                    (ds, ts, end, b["ann_date"] or "", name),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM top10_manual_merge WHERE dataset=? AND ts_code=? "
                    "AND end_date=? AND holder_name=?",
                    (ds, ts, end, name),
                )
            deleted = cur.rowcount > 0
        if deleted:
            self.invalidate()
        return deleted

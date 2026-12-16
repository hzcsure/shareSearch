"""实时快照 → 一根内存临时 bar。不落历史库、不改历史。

语义要说清（PRD §5.0）：勾选后是**混合口径** —— 判定价用快照的 `price`（现价），
参照位仍然是历史 `close` 的极值。这不是妥协：快照里根本没有「今日收盘价」
（收盘价 15:00 才成立，快照可能 10:30 拍的），若为了口径纯正而在勾选时放弃
最新一天，勾选就没有任何意义。所以界面必须标「实」角标 + 「非收盘价」。

**两个入口，共用同一份状态判定（`_context_from_rows`，本文件唯一的口径）**：

| 入口 | 何时走 | 数据来源 |
|---|---|---|
| `refresh_context()` | 筛选页勾选「叠加当日实时」（主路径） | 先拉一次全市场 → 落库 → **用内存快照**构造 |
| `load_live()` | 未勾选 / 刷新失败降级 / 其他调用方 | 只读 `data/quote.db` 里已落库的那份 |

主路径**不读库**是刻意的：落库是旁路，写失败不该让一次成功的取数白费；而且
刚写完就读同一文件，WAL 下还要跨连接等一次可见性，没必要。

六种状态，只有 `applied` / `intraday` 会真正多一根 bar：

| 状态 | 触发 | 处理 |
|---|---|---|
| `disabled` | 未勾选 | 不读快照 |
| `no_snapshot` | 表空 / 文件不存在 | 退回纯历史，提示 |
| `same_day` | 快照日 == 库内截止日 | **忽略**（当天数据已入库） |
| `stale_older` | 快照日 < 库内截止日 | 忽略（库比快照新） |
| `intraday` | 快照日 > 截止日，但 `quote_time < 15:00` | 采用，标「盘中」 |
| `applied` | 快照日 > 截止日且已收盘 | 采用 |

停牌 / 无效 / 缺快照的个股一律**不生成 bar**：`price=0` 若参与判定会算出
`-100%` 的假跌破，而那是全表最刺眼的错误。

取消：刷新阶段由 `on_batch` 每批检查一次 `should_cancel`，命中即抛 `ScreenError("E04")`。
它必须**穿过** `refresh_context` 冒到 worker —— 所以那里只兜 `Exception`，
`ScreenError` 显式重抛（与引擎的取消路径同一个错误码，界面只认这一个）。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date as _date
from datetime import datetime
from pathlib import Path
from typing import Callable, Sequence

from core.applog import get_logger
from core.screen_query import ScreenError

log = get_logger("screen")

STATE_DISABLED = "disabled"
STATE_NO_SNAPSHOT = "no_snapshot"
STATE_SAME_DAY = "same_day"
STATE_STALE = "stale_older"
STATE_INTRADAY = "intraday"
STATE_APPLIED = "applied"

STATE_NOTE = {
    STATE_DISABLED: "",
    STATE_NO_SNAPSHOT: "未找到实时快照，已按纯历史计算",
    STATE_SAME_DAY: "快照日与库内截止日相同，已忽略（当天数据已入库）",
    STATE_STALE: "快照早于库内截止日，已忽略",
    STATE_INTRADAY: "快照为盘中数据（非收盘价），结果会随行情变化",
    STATE_APPLIED: "已叠加当日快照作为最新判定日",
}

#: 筛选页发起刷新时写进 `quote_refresh_log.trigger` 的取值。与手工刷新（manual）
#: 分开是为了排障时能一眼看出「这份快照是筛选顺手刷的，还是人点的」。
TRIGGER_SCREEN = "screen"

_STAMP_FMT = "%Y-%m-%d %H:%M:%S"


@dataclass
class LiveBar:
    code: str
    date: str
    price: float
    pre_close: float = 0.0
    pct: float | None = None
    volume: float = 0.0        # 股
    amount: float = 0.0        # 元
    status: str = "valid"


@dataclass
class LiveContext:
    state: str = STATE_DISABLED
    date: str = ""
    captured_at: str = ""
    quote_time: str = ""
    bars: dict[str, LiveBar] = field(default_factory=dict)
    note: str = ""
    gap_hint: str = ""
    #: 本次是否**真的发起过**取数（区别于「读了一份旧快照」）。界面据此说
    #: 「筛选前已刷新」，否则只能说「已叠加」。
    refreshed: bool = False
    #: 取数耗时（秒）。只统计网络 + 解析，不含落库与扫描。
    elapsed: float = 0.0
    #: 失败批次数。>0 表示有票是降级来的（该批整批 INVALID → 不生成 bar）。
    failed_batches: int = 0

    @property
    def usable(self) -> bool:
        return self.state in (STATE_APPLIED, STATE_INTRADAY)

    @property
    def intraday(self) -> bool:
        return self.state == STATE_INTRADAY

    def summary(self) -> str:
        if not self.usable:
            return self.note
        tag = "盘中" if self.intraday else "收盘"
        return f"含实时（{self.quote_time or self.captured_at} {tag}）"


def _pct(price: float, pre_close: float) -> float | None:
    """自算涨跌幅。`pre_close<=0` 一律 None —— 停牌股的 price 可能为 0，
    拿它做分母会得到 −100% 这种「看起来像真跌停」的假值。"""
    if price <= 0 or pre_close <= 0:
        return None
    return (price - pre_close) / pre_close * 100.0


def _weekdays_between(a: str, b: str) -> int:
    """两个 ISO 日期之间的工作日数（不含两端）。只用于「中间可能缺几天」的提示，
    不参与任何判定 —— 没有权威交易日历，任何地方都不该用它补 bar。"""
    try:
        d0 = _date.fromisoformat(a)
        d1 = _date.fromisoformat(b)
    except ValueError:
        return 0
    days = (d1 - d0).days - 1
    if days <= 0:
        return 0
    return sum(1 for i in range(1, days + 1) if (d0.toordinal() + i) % 7 not in (5, 6))


def _now_text() -> str:
    return datetime.now().strftime(_STAMP_FMT)


def _context_from_rows(rows: Sequence[tuple], data_end: str) -> LiveContext:
    """**唯一的状态判定 + bar 构造**。`rows` 与库里 `fact_quote_latest` 的列序同形：

        (code, trade_date, quote_time, price, pre_close, volume, amount, status, captured_at)

    两个入口都先归一成这个形状再进来，避免「读库一套判据、刷新另一套」——
    那种分叉在自检里对不出来，只会表现为「勾选前后同一个快照给出不同结果」。
    """
    if not rows:
        return LiveContext(state=STATE_NO_SNAPSHOT, note=STATE_NOTE[STATE_NO_SNAPSHOT])

    snap_date = max((r[1] or "") for r in rows)
    captured = max((r[8] or "") for r in rows)
    qtime = ""
    for r in rows:
        if r[2]:
            qtime = max(qtime, r[2])

    if not snap_date:
        return LiveContext(state=STATE_NO_SNAPSHOT, note=STATE_NOTE[STATE_NO_SNAPSHOT])
    if snap_date < data_end:
        return LiveContext(state=STATE_STALE, date=snap_date, captured_at=captured,
                           quote_time=qtime, note=STATE_NOTE[STATE_STALE])
    if snap_date == data_end:
        return LiveContext(state=STATE_SAME_DAY, date=snap_date, captured_at=captured,
                           quote_time=qtime, note=STATE_NOTE[STATE_SAME_DAY])

    intraday = bool(qtime) and qtime[:5] < "15:00"
    state = STATE_INTRADAY if intraday else STATE_APPLIED
    bars: dict[str, LiveBar] = {}
    for code, day, _qt, price, pre_close, volume, amount, status, _cap in rows:
        if day != snap_date:
            continue
        if (status or "") != "valid":
            continue
        try:
            px = float(price or 0.0)
        except (TypeError, ValueError):
            continue
        if px <= 0:
            continue        # 停牌/无效：不生成 bar，绝不参与判定
        bars[str(code)] = LiveBar(
            code=str(code), date=snap_date, price=px,
            pre_close=float(pre_close or 0.0),
            pct=_pct(px, float(pre_close or 0.0)),
            volume=float(volume or 0.0),
            amount=float(amount or 0.0),
            status="valid",
        )

    gap = _weekdays_between(data_end, snap_date)
    hint = ""
    if gap > 0:
        hint = f"库内截止 {data_end}，快照日 {snap_date}，其间可能有 {gap} 个交易日未入库"
    log.info("实时快照 %s · %s · %s 只可用", state, snap_date, len(bars))
    return LiveContext(
        state=state, date=snap_date, captured_at=captured, quote_time=qtime,
        bars=bars, note=STATE_NOTE[state], gap_hint=hint,
    )


def load_live(
    path: str | Path,
    enabled: bool,
    data_end: str,
) -> LiveContext:
    """读**已落库**的快照并判定状态。**永不抛异常**：任何问题都降级为「按纯历史算」。"""
    if not enabled:
        return LiveContext(state=STATE_DISABLED, note="")

    p = Path(path)
    if not p.exists():
        return LiveContext(state=STATE_NO_SNAPSHOT, note=STATE_NOTE[STATE_NO_SNAPSHOT])
    try:
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=10.0)
    except sqlite3.Error as exc:
        log.warning("打开快照库失败：%s", exc)
        return LiveContext(state=STATE_NO_SNAPSHOT, note=STATE_NOTE[STATE_NO_SNAPSHOT])

    try:
        rows = conn.execute(
            "SELECT code, trade_date, quote_time, price, pre_close, "
            "volume, amount, status, captured_at FROM fact_quote_latest"
        ).fetchall()
    except sqlite3.Error as exc:
        log.warning("读取快照失败：%s", exc)
        return LiveContext(state=STATE_NO_SNAPSHOT, note=STATE_NOTE[STATE_NO_SNAPSHOT])
    finally:
        conn.close()

    return _context_from_rows(rows, data_end)


def from_snapshot(snapshot, data_end: str, *, captured_at: str = "") -> LiveContext:
    """`core.quote.Snapshot`（内存）→ `LiveContext`。与 `load_live` 同一套判定。

    落库失败时这就是唯一的数据来源，所以这里**不做任何「先写后读」的假设**。
    """
    stamp = captured_at or _now_text()
    snap_date = getattr(snapshot, "data_date", "") or ""
    snap_time = getattr(snapshot, "data_time", "") or ""
    rows: list[tuple] = []
    for quote in getattr(snapshot, "quotes", None) or ():
        rows.append((
            str(quote.code or ""),
            quote.date or snap_date,
            quote.time or snap_time,
            quote.price,
            quote.pre_close,
            quote.volume,
            quote.amount,
            str(quote.status or ""),
            stamp,
        ))
    ctx = _context_from_rows(rows, data_end)
    ctx.refreshed = True
    return ctx


def refresh_context(
    path: str | Path,
    data_end: str,
    *,
    on_batch: Callable[[int, int, float], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    trigger: str = TRIGGER_SCREEN,
    client=None,
    store=None,
    codes: Sequence[str] | None = None,
) -> LiveContext:
    """筛选前刷新：拉一次全市场 → 落库 → 用**内存快照**构造上下文。

    失败的处理是「降级」而不是「失败」：刷新只是让结果更新一点，不该让一次筛选
    整体失败。所以下面每一条兜底路径都会退回 `load_live`（读上一份快照），
    并把原因写进 `note` 让界面显示出来 —— **不允许静默退回纯历史**。

    唯一会抛的异常是取消（`ScreenError("E04")`），它由 `on_batch` 抛出并显式重抛。

    注入点（`client` / `store` / `codes`）只为自检：离线环境不能真发 12 批请求，
    也不该读真实申万映射表。
    """
    # 延迟导入：`load_live` 是本模块的常驻路径（校验脚本、其他页面都用），
    # 不该为了一个只在勾选时才走的分支把 requests 拖进它的 import 链。
    from core.quote import QuoteClient, attach_sw
    from core.quote_store import QuoteStore
    from core.swmap import get_map

    if codes is None:
        try:
            codes = [code for code, _name in get_map().stock_options()]
        except Exception as exc:                    # noqa: BLE001 —— 映射表坏了不该让筛选失败
            log.exception("筛选前刷新：读取申万映射表失败")
            ctx = load_live(path, True, data_end)
            ctx.note = f"实时刷新未执行（申万映射表不可用：{exc}）· {ctx.note}"
            return ctx
    codes = [str(code).strip() for code in codes if str(code).strip()]
    if not codes:
        ctx = load_live(path, True, data_end)
        ctx.note = f"实时刷新未执行（股票池为空）· {ctx.note}"
        return ctx

    client = client or QuoteClient()
    store = store or QuoteStore(path)
    try:
        snapshot = client.fetch_all(codes, on_progress=on_batch)
    except ScreenError:
        raise                        # 取消：必须冒到 worker 的 E04 分支
    except Exception as exc:         # noqa: BLE001 —— 取数整体炸了也只是降级
        log.exception("筛选前刷新：取数失败")
        ctx = load_live(path, True, data_end)
        ctx.note = f"实时刷新失败（{type(exc).__name__}: {exc}）· {ctx.note}"
        return ctx

    attach_sw(snapshot.quotes)       # 本地 CSV，零请求（5581 只约 114ms）
    if snapshot.all_failed or not snapshot.quotes:
        log.warning("筛选前刷新：全部批次失败，退回已落库快照")
        ctx = load_live(path, True, data_end)
        ctx.note = f"实时刷新全部批次失败 · {ctx.note}"
        return ctx

    save = store.save_snapshot(snapshot, trigger=trigger)
    ctx = from_snapshot(snapshot, data_end)
    ctx.elapsed = float(getattr(snapshot, "elapsed", 0.0) or 0.0)
    ctx.failed_batches = int(getattr(snapshot, "batch_failed", 0) or 0)

    ctx.note = f"筛选前已刷新 · {ctx.note}"
    if ctx.failed_batches:
        ctx.note = (f"{ctx.note}（{ctx.failed_batches}/"
                    f"{getattr(snapshot, 'batch_total', 0)} 批失败已降级）")
    if not save.ok:
        # 落库失败不影响本次结果（用的就是内存快照），但下次打开行情页看不到这份，
        # 必须说出来，否则用户会以为库里有。
        ctx.note = f"{ctx.note}（落库失败：{save.error}；本次仍用内存快照）"
    return ctx

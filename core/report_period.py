"""报告期规整：期次分类、法定截止、状态机与默认对比对选取。

纯函数模块，不依赖 Qt / 网络 / sqlite。``holder_num`` 等数据集复用这里的期次定义，
保证「哪些期能上默认横截面」「什么时候算披露稳定」只有一份口径。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Iterable

# 期次类型
KIND_Q1 = "Q1"
KIND_H1 = "H1"
KIND_Q3 = "Q3"
KIND_FY = "FY"
KIND_PARTIAL = "PARTIAL"
QUARTER_KINDS = frozenset({KIND_Q1, KIND_H1, KIND_Q3, KIND_FY})
KIND_LABELS = {
    KIND_Q1: "一季报",
    KIND_H1: "半年报",
    KIND_Q3: "三季报",
    KIND_FY: "年报",
    KIND_PARTIAL: "月度/不定期",
}

# 状态机
STATE_NOT_FETCHED = "not_fetched"
STATE_COLLECTING = "collecting"
STATE_STABLE = "stable"
STATE_FROZEN = "frozen"
STATE_LABELS = {
    STATE_NOT_FETCHED: "未拉取",
    STATE_COLLECTING: "采集中",
    STATE_STABLE: "已稳定",
    STATE_FROZEN: "已封存",
}

#: 法定截止后的缓冲天数：截止后仍可能有迟到/更正公告，过缓冲才算稳定
BUFFER_DAYS = 30
#: 连续多少次刷新无新增/无修订才转 stable
STABLE_REFRESHES = 2
#: 稳定满多少天后在刷新时自动封存
AUTO_FREEZE_DAYS = 60
#: 默认对比对要求的最低覆盖率（相对沪深池或成熟期最大覆盖）
MIN_COVERAGE_RATIO = 0.80
#: 期次主数据预生成起始年
SEED_START_YEAR = 2016

#: 期次主数据表（供 holder_num 与后续 top10 数据集共用）
PERIOD_SCHEMA = """
CREATE TABLE IF NOT EXISTS dim_report_period (
    end_date   TEXT PRIMARY KEY,           -- ISO: 2026-09-30
    kind       TEXT NOT NULL,              -- Q1/H1/Q3/FY/PARTIAL
    fiscal_year INTEGER NOT NULL DEFAULT 0,
    deadline   TEXT NOT NULL DEFAULT '',   -- 法定披露截止（ISO）；PARTIAL 为空
    created_at TEXT NOT NULL DEFAULT '',
    note       TEXT NOT NULL DEFAULT ''
);
"""


def to_iso(value: Any) -> str:
    """接受 20260930 / 2026-09-30 / date → 2026-09-30；非法抛 ValueError。"""
    if value is None:
        raise ValueError("空日期")
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip().replace("/", "-")
    if not text:
        raise ValueError("空日期")
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ValueError(f"日期格式无效：{value!r}（应为 YYYYMMDD 或 YYYY-MM-DD）") from exc


def to_compact(iso_day: str) -> str:
    return to_iso(iso_day).replace("-", "")


def add_days(iso_day: str, days: int) -> str:
    return (date.fromisoformat(to_iso(iso_day)) + timedelta(days=int(days))).isoformat()


def days_between(a: str, b: str) -> int:
    """b − a 的自然日数；任一为空返回 0。"""
    if not a or not b:
        return 0
    return (date.fromisoformat(to_iso(b)) - date.fromisoformat(to_iso(a))).days


def kind_of(end_date: Any) -> str:
    iso = to_iso(end_date)
    md = iso[5:]
    return {
        "03-31": KIND_Q1,
        "06-30": KIND_H1,
        "09-30": KIND_Q3,
        "12-31": KIND_FY,
    }.get(md, KIND_PARTIAL)


def deadline_of(end_date: Any) -> str:
    iso = to_iso(end_date)
    year = int(iso[:4])
    kind = kind_of(iso)
    if kind == KIND_Q1:
        return f"{year}-04-30"
    if kind == KIND_H1:
        return f"{year}-08-31"
    if kind == KIND_Q3:
        return f"{year}-10-31"
    if kind == KIND_FY:
        return f"{year + 1}-04-30"
    return ""


def quarter_ends(start_year: int = SEED_START_YEAR, end_year: int | None = None) -> list[str]:
    """按年生成全部季末（ISO），升序。"""
    today = date.today()
    last = today.year if end_year is None else int(end_year)
    out: list[str] = []
    for year in range(int(start_year), last + 1):
        out.extend([f"{year}-03-31", f"{year}-06-30", f"{year}-09-30", f"{year}-12-31"])
    return out


def completed_quarter_ends(today: str | None = None, limit: int = 8) -> list[str]:
    """截至 today 已结束的最近 limit 个季末（降序）。"""
    today = to_iso(today) if today else date.today().isoformat()
    ends = [d for d in quarter_ends(SEED_START_YEAR, int(today[:4])) if d <= today]
    return sorted(ends, reverse=True)[: int(limit)]


@dataclass(frozen=True)
class StateDecision:
    state: str
    no_change_streak: int
    stable_since: str

    @property
    def label(self) -> str:
        return STATE_LABELS.get(self.state, self.state)


def transition_state(
    prev_state: str,
    *,
    changed: bool,
    streak: int,
    today: str,
    deadline: str,
    stable_since: str = "",
    has_rows: bool = True,
) -> StateDecision:
    """刷新后的期次状态。

    规则（与 docs/32 §3.3 一致）：

    * 已封存：保持 ``frozen``（新修订由调用方另记 ``new_after_freeze``）。
    * 非季末（无 deadline）：始终 ``collecting``，不进入默认榜单。
    * 历史期首次拉取（today 已过 deadline+BUFFER_DAYS）：直接 ``stable``，
      避免补历史数据要手动刷新两遍；之后若再有修订会退回 ``collecting``。
    * 变更/修订会清零无变化计数；未过缓冲期不转稳定。
    * 连续 ``STABLE_REFRESHES`` 次无变化且已过缓冲期 → ``stable``；
      ``stable_since`` 满 ``AUTO_FREEZE_DAYS`` 后再刷新即自动封存。
    """
    prev_state = prev_state or STATE_NOT_FETCHED
    if prev_state == STATE_FROZEN:
        return StateDecision(STATE_FROZEN, streak, stable_since)
    if not deadline:
        return StateDecision(STATE_COLLECTING, 0 if changed else streak, "")

    today_iso = to_iso(today)
    late = date.fromisoformat(today_iso) > date.fromisoformat(add_days(deadline, BUFFER_DAYS))
    new_streak = 0 if changed else int(streak) + 1

    if not has_rows:
        # 空期（例如尚未开始披露）：不当作稳定，更不覆盖已有稳定状态
        if prev_state in (STATE_STABLE, STATE_COLLECTING):
            return StateDecision(prev_state, streak, stable_since)
        return StateDecision(STATE_NOT_FETCHED, 0, "")

    if prev_state == STATE_NOT_FETCHED and changed and late:
        return StateDecision(STATE_STABLE, 1, stable_since or today_iso)

    if changed:
        return StateDecision(STATE_COLLECTING, 0, "")

    if late and (prev_state == STATE_STABLE or new_streak >= STABLE_REFRESHES):
        since = stable_since or today_iso
        if (
            prev_state == STATE_STABLE
            and new_streak >= STABLE_REFRESHES
            and stable_since
            and days_between(stable_since, today_iso) >= AUTO_FREEZE_DAYS
        ):
            return StateDecision(STATE_FROZEN, new_streak, since)
        return StateDecision(STATE_STABLE, new_streak, since)

    return StateDecision(STATE_COLLECTING, new_streak, "")


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def default_pair(periods: Iterable[Any], universe_shsz: int = 0) -> tuple[str, str]:
    """从期次列表选默认「本期、对比期」。

    条件：季末类型 · ``stable/frozen`` · 沪深有效覆盖 ≥ 80%（有 universe 用它，
    否则用候选中的最大覆盖做基准）。返回 ``(cur_end, prev_end)``，不足则空串。
    """
    mature: list[Any] = []
    for p in periods:
        kind = _get(p, "kind", "")
        state = _get(p, "state", "")
        valid = int(_get(p, "valid_shsz", 0) or 0)
        if kind in QUARTER_KINDS and state in (STATE_STABLE, STATE_FROZEN) and valid > 0:
            mature.append(p)
    if not mature:
        return "", ""
    max_valid = max(int(_get(p, "valid_shsz", 0) or 0) for p in mature)
    base = int(universe_shsz) if universe_shsz and universe_shsz > 0 else max_valid
    eligible = [
        p for p in mature
        if int(_get(p, "valid_shsz", 0) or 0) >= MIN_COVERAGE_RATIO * base
    ]
    eligible.sort(key=lambda p: str(_get(p, "end_date", "")), reverse=True)
    cur = str(_get(eligible[0], "end_date", "")) if eligible else ""
    prev = str(_get(eligible[1], "end_date", "")) if len(eligible) > 1 else ""
    return cur, prev

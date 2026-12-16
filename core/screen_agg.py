"""行业命中统计：把「每票一行」的结果折成一级/二级两级行业口径的数字。

四条硬约束（每条都对应一个实测踩过的坑，改代码前先看完）：

1. **分子与分母同源**。命中只数取自归并后的 `hits`，行业池取自**同一份**
   `IndustryMap`（覆盖全部非退市票）。若分母改用「基准日快照行数」而分子含停牌票，
   会安静地印出 `3 / 2 = 150%`（docs/23 §6.1）。本模块对每个行业断言 `hit ≤ pool`。
2. **只算一次**。统计挂在 `ScreenResult.ind_stats` 上随结果缓存，绝不能在
   `_apply_memory_filters()` 里重算——那个函数每敲一个字符都会触发。
3. **「未分类」不参与排名**：`uncategorized=True` 的组永远置最后，`rate=None`
   （界面显示 `—`），且不参与「前 N 行业集中度」这类叙述。
4. **池小于 `MIN_POOL` 不给命中率**：实测 20 个二级池 <10 只，
   「乘用车 8/8 = 100%」只是 8 只票一起跌，不是行业在动。

「次数」与「只数」的区别：`hit` 是去重后的票数（与表格行数一一对应），
`times` 是 `(代码, 判定日)` 对数（同一只票在 M 天内突破 3 次就计 3）。
实测 M=10/N=60 新高 370 只 / 800 次，平均 2.2 次/只。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable, Sequence

from core.applog import get_logger
from core.screen_query import MIN_POOL, UNCLASSIFIED, IndustryMap

log = get_logger("screen")

LEVEL_L1 = 1
LEVEL_L2 = 2


@dataclass
class IndStat:
    """一行行业统计。一级与二级共用这个结构，靠 `level` 区分。"""

    level: int = LEVEL_L1
    code: str = ""                 # '' 表示未分类
    name: str = ""                 # 界面显示名（已含「未分类」兜底）
    parent: str = ""               # 二级行的所属一级码
    hit: int = 0                   # 命中只数（去重）
    pool: int = 0                  # 行业池只数（同一份映射）
    times: int = 0                 # 命中次数（(代码, 判定日) 对数）
    rate: float | None = None      # hit/pool，池 < MIN_POOL 或未分类时为 None
    share: float | None = None     # hit / 总命中只数
    uncategorized: bool = False

    @property
    def is_l1(self) -> bool:
        return self.level == LEVEL_L1

    @property
    def label(self) -> str:
        """二级行在抽屉里要缩进：用文本前缀而不是 QTreeView（见 docs/23 §5.2）。"""
        return self.name if self.is_l1 else f"　└ {self.name}"

    def rate_text(self) -> str:
        return "—" if self.rate is None else f"{self.rate * 100:.1f}%"


@dataclass
class IndustryStats:
    """两级统计的全部产出。`l2` 以一级码为键，保持「一级 → 其二级」的父子关系。"""

    base_date: str = ""
    total_hits: int = 0
    total_times: int = 0
    total_pool: int = 0
    l1: list[IndStat] = field(default_factory=list)
    l2: dict[str, list[IndStat]] = field(default_factory=dict)
    fallback: int = 0
    unclassified_hit: int = 0

    def children(self, l1_code: str) -> list[IndStat]:
        return self.l2.get(l1_code, [])

    def top_l1(self, n: int = 3) -> list[IndStat]:
        """前 N 个**已分类**一级行业（未分类不参与集中度叙述）。"""
        picked = [s for s in self.l1 if not s.uncategorized][:n]
        return picked

    def top3_share(self) -> float | None:
        if not self.total_hits:
            return None
        return sum(s.hit for s in self.top_l1(3)) / self.total_hits

    def find_l1(self, code: str) -> IndStat | None:
        for item in self.l1:
            if item.code == code:
                return item
        return None


def _rate(hit: int, pool: int, uncategorized: bool) -> float | None:
    if uncategorized or pool < MIN_POOL or pool <= 0:
        return None
    return hit / pool


def build_stats(
    hits: Sequence,
    day_hit_set: Iterable[tuple[str, str]],
    imap: IndustryMap,
) -> IndustryStats:
    """把命中结果折成两级行业统计。

    Args:
        hits: `ScreenHit` 序列（每票一行，已按归并模式挑好代表日）。
        day_hit_set: 全部 `(code, trade_date)` 命中对。用于「次数」。
        imap: `load_industry_map()` 的结果，**必须覆盖 `hits` 里的每一只票**。
    """
    codes = {h.code for h in hits}
    pool_l1: Counter[str] = Counter()
    pool_l2: Counter[tuple[str, str]] = Counter()
    for code, l1c in imap.l1.items():
        l1c = l1c or UNCLASSIFIED
        pool_l1[l1c] += 1
        pool_l2[(l1c, (imap.l2.get(code, "") or UNCLASSIFIED))] += 1

    hit_l1: Counter[str] = Counter()
    hit_l2: Counter[tuple[str, str]] = Counter()
    for h in hits:
        l1c = imap.l1.get(h.code, "") or UNCLASSIFIED
        l2c = imap.l2.get(h.code, "") or UNCLASSIFIED
        hit_l1[l1c] += 1
        hit_l2[(l1c, l2c)] += 1

    # 次数只统计「真正进了结果表」的票：剔除样本不足的票不该在行业区留下次数，
    # 否则会出现「命中 0 只 / 5 次」这种自相矛盾的行。
    times_l1: Counter[str] = Counter()
    times_l2: Counter[tuple[str, str]] = Counter()
    for code, _day in day_hit_set:
        if code not in codes:
            continue
        l1c = imap.l1.get(code, "") or UNCLASSIFIED
        l2c = imap.l2.get(code, "") or UNCLASSIFIED
        times_l1[l1c] += 1
        times_l2[(l1c, l2c)] += 1

    total_hits = len(hits)
    total_times = sum(times_l1.values())

    def make(level: int, code: str, pool: int, hit: int, times: int,
             parent: str = "") -> IndStat:
        unc = code == UNCLASSIFIED
        name = "未分类" if unc else (
            imap.l2_label(code) if level == LEVEL_L2 else imap.l1_label(code)
        )
        share = (hit / total_hits) if total_hits else None
        return IndStat(
            level=level, code=code, name=name, parent=parent,
            hit=hit, pool=pool, times=times,
            rate=_rate(hit, pool, unc), share=share, uncategorized=unc,
        )

    l1_rows: list[IndStat] = []
    l2_map: dict[str, list[IndStat]] = {}
    for code, pool in pool_l1.items():
        hit = hit_l1.get(code, 0)
        if hit > pool:
            # 只可能发生在映射与池子不同源时。不抛异常（会让整页失败），
            # 但必须留痕：交叉校验有专门一条恒等式抓它。
            log.warning("行业命中数超过池：l1=%r hit=%s pool=%s", code, hit, pool)
            pool = hit
        l1_rows.append(make(LEVEL_L1, code, pool, hit, times_l1.get(code, 0)))

    for (l1c, l2c), pool in pool_l2.items():
        hit = hit_l2.get((l1c, l2c), 0)
        if hit > pool:
            log.warning("行业命中数超过池：l1=%r l2=%r hit=%s pool=%s", l1c, l2c, hit, pool)
            pool = hit
        if not hit and not pool:
            continue
        l2_map.setdefault(l1c, []).append(
            make(LEVEL_L2, l2c, pool, hit, times_l2.get((l1c, l2c), 0), parent=l1c)
        )

    l1_rows.sort(key=_l1_sort_key)
    for rows in l2_map.values():
        rows.sort(key=lambda s: (-s.hit, s.pool, s.name))

    return IndustryStats(
        base_date=imap.base_date,
        total_hits=total_hits,
        total_times=total_times,
        total_pool=sum(pool_l1.values()),
        l1=l1_rows,
        l2=l2_map,
        fallback=imap.fallback,
        unclassified_hit=hit_l1.get(UNCLASSIFIED, 0),
    )


def _l1_sort_key(s: IndStat) -> tuple:
    """未分类恒置底；其余按命中只数降序、池子降序、名称升序。"""
    return (1 if s.uncategorized else 0, -s.hit, -s.pool, s.name)


def _sort_value(s: IndStat, key: str) -> tuple:
    """抽屉排序键。`rate` 为 None（池太小/未分类）恒置底，不参与比较。"""
    if key == "rate":
        return (1, 0.0) if s.rate is None else (0, s.rate)
    if key == "name":
        return (0, s.name)
    return (0, float(s.hit))


def order_l1(items: Sequence[IndStat], key: str = "hit", desc: bool = True) -> list[IndStat]:
    """一级排序：未分类永远在最后，不受升降序影响。"""
    normal = [s for s in items if not s.uncategorized]
    tail = [s for s in items if s.uncategorized]
    if key == "name":
        normal.sort(key=lambda s: s.name, reverse=desc)
    else:
        normal.sort(key=lambda s: (_sort_value(s, key), s.pool), reverse=desc)
    return normal + tail


def order_l2(items: Sequence[IndStat], key: str = "hit", desc: bool = True) -> list[IndStat]:
    if key == "name":
        return sorted(items, key=lambda s: s.name, reverse=desc)
    return sorted(items, key=lambda s: (_sort_value(s, key), s.pool), reverse=desc)


def flat_rows(
    stats: IndustryStats,
    expanded: Iterable[str] = (),
    show_zero: bool = False,
    sort_key: str = "hit",
    desc: bool = True,
) -> list[IndStat]:
    """抽屉当前要显示的行（一级 + 已展开的二级），不含 0 命中组时按开关过滤。"""
    keep = set(expanded)
    out: list[IndStat] = []
    for l1 in order_l1(stats.l1, sort_key, desc):
        if not show_zero and l1.hit == 0:
            continue
        out.append(l1)
        if l1.code in keep:
            for l2 in order_l2(stats.children(l1.code), sort_key, desc):
                if not show_zero and l2.hit == 0:
                    continue
                out.append(l2)
    return out


def stats_csv_rows(stats: IndustryStats) -> list[list[str]]:
    """导出用：一级 + 其全部二级（含 0 命中），便于复盘「哪些行业完全没动」。"""
    rows: list[list[str]] = []
    for l1 in order_l1(stats.l1, "hit", True):
        rows.append([
            "一级", l1.name, "", str(l1.hit), str(l1.pool), l1.rate_text(),
            str(l1.times), _pct_text(l1.share),
        ])
        for l2 in order_l2(stats.children(l1.code), "hit", True):
            rows.append([
                "二级", l1.name, l2.name, str(l2.hit), str(l2.pool), l2.rate_text(),
                str(l2.times), _pct_text(l2.share),
            ])
    return rows


CSV_HEADERS = ["层级", "一级行业", "二级行业", "命中只数", "行业池", "命中率", "命中次数", "结构占比"]


def _pct_text(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


def stats_note(stats: IndustryStats) -> str:
    """抽屉顶部那行小字：命中只数 + 次数（池与基准日放 tooltip 与导出头）。

    抽屉内宽 280px，右侧还要并「0 命中」复选框，实测再塞「池 5583」就会被裁成
    「池 558:」——所以这里只留两个数，池子作为每行「命中/池」的分母呈现。
    """
    text = f"{stats.total_hits} 只 / {stats.total_times} 次"
    if stats.unclassified_hit:
        text += f" · 未分类 {stats.unclassified_hit}"
    return text


def stats_tip(stats: IndustryStats) -> str:
    """抽屉顶部小字的 tooltip：写清口径与基准日。"""
    lines = [
        f"基准日 {stats.base_date}（行业归属按此日，停牌票回退到最近一根有分类的 bar）",
        f"命中只数 {stats.total_hits}（去重个股，与左侧表格行数一致）",
        f"命中次数 {stats.total_times}（(代码, 判定日) 对数）",
        f"行业池 {stats.total_pool} 只（已剔退市）",
    ]
    if stats.fallback:
        lines.append(f"其中 {stats.fallback} 只按回退日分类（基准日停牌）")
    if stats.unclassified_hit:
        lines.append(f"未分类命中 {stats.unclassified_hit} 只（不参与命中率排名）")
    return "\n".join(lines)

"""十大股东 · 报告期状态纯函数与列常量（原「报告期管理」对话框的残留 helper）。

历史：本模块原为 ``Top10PeriodDialog``（期次表 + 按期回填/刷新）。C 组 C3（docs/46）
把【报告期管理】入口统一改跳到报告期管理页后，对话框类 ``Top10PeriodDialog`` /
``Top10PeriodModel`` 已退场，**文件名与 import 路径保留**，只留被页面与自检复用的
纯函数 / 常量：

* ``PERIOD_COLUMNS`` / ``PERIOD_KEYS``：期次表 9 列（键、标题、宽度）；
* ``STATE_FULL / STATE_SAMPLE / STATE_NONE / STATE_RUNNING`` 与 ``STATE_COLORS``：四态文案与着色；
* ``period_state(cov, universe, running_end)`` / ``period_cell(...)`` / ``period_tooltip(...)``。

本模块不读写数据库、不联网、不 import 任何页面或对话框（纯函数 + 常量）。
"""
from __future__ import annotations

from PySide6.QtGui import QColor

from core import report_period as rp
from core.top10_holder import PeriodCoverage

#: 期次表列：(键, 标题, 宽度)。合计 814px（原对话框 1040px 内无横向滚动）。
PERIOD_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("end_date", "报告期", 92),
    ("kind", "类型", 78),
    ("deadline", "法定截止", 88),
    ("state", "回填状态", 112),
    ("coverage", "沪深覆盖", 92),
    ("raw_rows", "原始行数", 88),
    ("multi", "多公告", 68),
    ("max_ann", "最晚公告", 88),
    ("fetched_at", "最近回填", 108),
)
PERIOD_KEYS = [c[0] for c in PERIOD_COLUMNS]

# 状态与着色：全市场绿 / 样本（或警示）琥珀 / 未回填灰 / 回填中蓝
STATE_FULL = "全市场"
STATE_SAMPLE = "样本"
STATE_NONE = "未回填"
STATE_RUNNING = "回填中"

STATE_COLORS = {
    STATE_FULL: QColor("#188038"),
    STATE_SAMPLE: QColor("#b06000"),
    STATE_NONE: QColor("#9aa0a6"),
    STATE_RUNNING: QColor("#1a73e8"),
}


def period_state(cov: PeriodCoverage, universe: int, running_end: str = "") -> str:
    """一期的回填状态：回填中 / 未回填 / 全市场 / 样本（顺序敏感）。"""
    if running_end and cov.end_date == running_end:
        return STATE_RUNNING
    if cov.boards <= 0:
        return STATE_NONE
    if cov.is_full_market(universe):
        return STATE_FULL
    return STATE_SAMPLE


def _kind_label(end_date: str) -> str:
    kind = rp.kind_of(end_date)
    return rp.KIND_LABELS.get(kind, kind)


def period_cell(cov: PeriodCoverage, key: str, universe: int, running_end: str = "") -> str:
    """期次表一格显示文案（缺失统一 ``—``；未回填的数值列也显示 ``—``）。"""
    if key == "end_date":
        return cov.end_date
    if key == "kind":
        return _kind_label(cov.end_date)
    if key == "deadline":
        return rp.deadline_of(cov.end_date) or "—"
    if key == "state":
        return period_state(cov, universe, running_end)
    if key == "coverage":
        return f"{cov.shsz_stocks} 只" if cov.boards > 0 else "—"
    if key == "raw_rows":
        return str(cov.raw_rows) if cov.raw_rows > 0 else "—"
    if key == "multi":
        return str(cov.multi_ann_codes) if cov.raw_rows > 0 else "—"
    if key == "max_ann":
        return cov.max_ann_date or "—"
    if key == "fetched_at":
        return cov.fetched_at or "—"
    return ""


def period_tooltip(cov: PeriodCoverage, universe: int, running_end: str = "") -> str:
    """期次行 tooltip：覆盖 / 原始行数 / 多公告 / 同名重复 / 页数 / 最晚公告 / 状态。"""
    state = period_state(cov, universe, running_end)
    return (
        f"{cov.end_date} · {_kind_label(cov.end_date)}\n"
        f"覆盖 {cov.shsz_stocks} 只（北交所 {cov.bj_stocks} 只）· 原始 {cov.raw_rows} 行\n"
        f"多公告 {cov.multi_ann_codes} 只 · 同名重复 {cov.dup_name_codes} 只 · "
        f"页数 {cov.pages}\n"
        f"最晚公告 {cov.max_ann_date or '—'} · 最近回填 {cov.fetched_at or '—'}\n"
        f"状态 {state}"
    )

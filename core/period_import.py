"""报告期档案 · 结构化信息导入（Tushare Pro）与批量建档。

本模块只做**纯逻辑**（抓取 / 解析 / 排版 / CSV 解析 / 批量落库编排），不依赖 Qt，
便于离线自检注入假 ``poster``：

* ``fetch_period_info(ts_code, end_date, poster=...)``：按「股票 × 报告期」调用一组
  结构化接口（披露日程 / 财务指标 / 三张表 / 分红 / 盈利预测 / 公告 / 研报 / 调研 /
  股东户数 / 十大股东），逐个来源记录状态（成功 / 无数据 / 无权限 / 失败），
  **任一来源无权限或失败只降级为提示，不抛出**；只有用户取消才抛
  ``PeriodImportCancelled``；
* ``render_bundle(bundle)``：把结果排成可直接展示的多行文本（预览区用）；
* ``parse_code_csv(text)``：批量建档清单解析（首列股票代码，逗号分隔，容忍 BOM /
  表头 / 全角逗号 / 带后缀或不带后缀）；
* ``batch_create_archives(...)``：按清单逐只建档（已有档案跳过；默认自动导入并写入
  备注 / 研报要点 / 链接；导入为空时不建空档案），逐条返回状态与原因。

口径说明：
* 「链接」只来自 ``anns_d``（公告）与 ``research_report``（研报），均只存 URL，不访问；
* 备注 = 财务与披露类摘要（≤ ``MAX_MEMO``），研报要点 = 机构预测 + 研报清单（≤
  ``MAX_THESIS``），超长截断并附「…（已截断）」；
* 本模块不发任何静默请求：只在页面/弹窗显式触发「自动导入 / 批量建档」时调用。
"""
from __future__ import annotations

import csv
import io
import re
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable, Iterable

import requests

from core import report_period as rp
from core.applog import get_logger
from core.period_archive import (
    MAX_MEMO,
    MAX_THESIS,
    CONCLUSION_UNCHECKED,
    PeriodArchiveError,
    is_valid_url,
)
from core.swmap import TUSHARE_API, load_token

log = get_logger("period_import")

REQUEST_TIMEOUT = 30.0
RETRIES = 2
#: 单个来源最多写入的链接数（公告 / 研报各自）
MAX_LINKS_PER_SOURCE = 20
#: 时间窗口：报告期结束前 15 天 ~ 结束后 180 天（且不超过今天）
WINDOW_BEFORE_DAYS = 15
WINDOW_AFTER_DAYS = 180

Poster = Callable[[str, dict[str, Any]], list[dict[str, Any]]]


class PeriodImportError(RuntimeError):
    """结构化导入错误基类。"""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = str(code or "")


class TushareDenied(PeriodImportError):
    """接口无权限（40203 / 文案含「权限」）。"""


class PeriodImportCancelled(PeriodImportError):
    """用户取消。"""


# ---------------------------------------------------------------- 默认网络请求
def default_poster(api_name: str, params: dict[str, Any], fields: str = "") -> list[dict[str, Any]]:
    """POST Tushare 并返回 ``list[dict]``；无权限立即抛 ``TushareDenied``，网络错误重试 1 次。

    ``fields`` 为空 = Tushare 默认列（不一定含全部字段）；需要完整字段时显式传入
    逗号分隔字段名（docs/48 §7 实测：``fields=""`` 会漏 ``oth_income``、``base_share``
    等非默认列）。
    """
    try:
        token = load_token()
    except Exception as exc:  # noqa: BLE001 —— token 缺失属于导入失败，降级为提示
        raise PeriodImportError(f"未配置 Tushare token：{exc}") from exc
    last_err: Exception | None = None
    for attempt in range(RETRIES):
        try:
            resp = requests.post(
                TUSHARE_API,
                json={"api_name": api_name, "token": token, "params": params, "fields": fields},
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001 —— 网络异常重试
            last_err = exc
            if attempt + 1 < RETRIES:
                time.sleep(0.8 * (attempt + 1))
            continue
        code = payload.get("code")
        if code != 0:
            msg = str(payload.get("msg") or "").strip()
            if str(code) == "40203" or "权限" in msg:
                raise TushareDenied(msg or "没有接口访问权限", code=str(code or ""))
            raise PeriodImportError(msg or f"Tushare 返回错误码 {code}", code=str(code or ""))
        data = payload.get("data") or {}
        fields = data.get("fields") or []
        return [dict(zip(fields, item)) for item in (data.get("items") or [])]
    raise PeriodImportError(f"网络请求失败：{last_err}")


# ---------------------------------------------------------------- 数据模型
@dataclass(frozen=True)
class SourceResult:
    """单个结构化来源的结果（``status``: ok / empty / denied / error）。"""

    api: str
    label: str
    status: str
    rows: int = 0
    lines: tuple[str, ...] = ()
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "empty")

    @property
    def status_text(self) -> str:
        return {
            "ok": "成功",
            "empty": "无数据",
            "denied": "无权限",
            "error": "失败",
        }.get(self.status, self.status)


@dataclass(frozen=True)
class ImportLink:
    """可写入档案的一条链接（公告 / 研报）。"""

    url: str
    title: str
    link_type: str = "other"
    pub_date: str = ""
    note: str = ""


@dataclass
class ImportBundle:
    """一次结构化导入的完整结果（供弹窗展示 / 批量落库复用）。"""

    ts_code: str
    end_date: str
    fetched_at: str = ""
    results: list[SourceResult] = field(default_factory=list)
    links: list[ImportLink] = field(default_factory=list)
    memo: str = ""
    thesis: str = ""

    def count(self, status: str) -> int:
        return sum(1 for r in self.results if r.status == status)

    @property
    def ok_count(self) -> int:
        return sum(1 for r in self.results if r.status == "ok")

    @property
    def empty_count(self) -> int:
        return self.count("empty")

    @property
    def denied_count(self) -> int:
        return self.count("denied")

    @property
    def error_count(self) -> int:
        return self.count("error")

    @property
    def has_content(self) -> bool:
        return bool(self.memo or self.thesis or self.links)

    def summary_text(self) -> str:
        return (
            f"成功 {self.ok_count} · 无数据 {self.empty_count} · 无权限 {self.denied_count} · "
            f"失败 {self.error_count} · 链接 {len(self.links)} 条"
        )

    def render(self) -> str:
        return render_bundle(self)


# ---------------------------------------------------------------- 格式化小工具
def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if out != out:  # NaN
        return None
    return out


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _fmt_date(value: Any) -> str:
    """``20261031`` / ``2026-10-31`` / ``2026-10-31 00:00:00`` → ``2026-10-31``。"""
    text = _text(value)
    if not text:
        return ""
    digits = re.sub(r"\D", "", text)
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return text


def _safe_compact(value: Any) -> str:
    try:
        return rp.to_compact(_fmt_date(value))
    except ValueError:
        return ""


def _fmt_num(value: Any, digits: int = 2) -> str:
    num = _num(value)
    if num is None:
        return "—"
    return f"{num:,.{digits}f}"


def _fmt_pct(value: Any, digits: int = 2) -> str:
    num = _num(value)
    if num is None:
        return "—"
    return f"{num:.{digits}f}%"


def _fmt_yi(value: Any, digits: int = 2) -> str:
    """元 → 亿元。"""
    num = _num(value)
    if num is None:
        return "—"
    return f"{num / 1e8:,.{digits}f} 亿"


def _clip_text(text: str, limit: int) -> str:
    text = str(text or "").strip()
    if len(text) <= limit:
        return text
    tail = "…（已截断）"
    return text[: max(1, limit - len(tail))].rstrip() + tail


#: 供 UI 复用的截断文案（超长时追加「…（已截断）」）
clip_text = _clip_text


def _window(end_date: str, today: date | None = None) -> tuple[str, str]:
    """时间窗口（YYYYMMDD）：报告期结束前 15 天 ~ 结束后 180 天（不超过今天）。"""
    end_d = date.fromisoformat(rp.to_iso(end_date))
    today_d = today or date.today()
    start = end_d - timedelta(days=WINDOW_BEFORE_DAYS)
    stop = min(today_d, end_d + timedelta(days=WINDOW_AFTER_DAYS))
    if stop < end_d:
        stop = end_d
    return start.strftime("%Y%m%d"), stop.strftime("%Y%m%d")


def _latest(rows: list[dict[str, Any]], keys: tuple[str, ...]) -> dict[str, Any] | None:
    """按给定字段（优先靠前的）取最新一行。"""
    valid = [r for r in rows if isinstance(r, dict)]
    if not valid:
        return None

    def sort_key(row: dict[str, Any]) -> str:
        return "|".join(_text(row.get(k)) for k in keys)

    return sorted(valid, key=sort_key)[-1]


def _period_rows(rows: list[dict[str, Any]], compact: str) -> list[dict[str, Any]]:
    """只留报告期（``end_date``）匹配的行；无匹配返回全部（兼容旧假数据/缺字段）。

    三张表与财务指标的取数已改为 ``period=compact``，正常只会返回目标期；这里再
    本地过滤一次是防御：若上游将来忽略 ``period``（旧实现用 ``end_date`` 时就是
    这样，语义是公告日上限 → 最新行会落到上一期），也不会把错期数值当本期。
    """
    valid = [r for r in rows if isinstance(r, dict)]
    if not valid:
        return []
    matched = [r for r in valid if _safe_compact(r.get("end_date")) == compact]
    return matched or valid


def _lines_from_pairs(pairs: Iterable[tuple[str, str]]) -> list[str]:
    """把 ``(标签, 值)`` 拼成每行若干项（跳过值为 — 的项）。"""
    items = [f"{label} {value}" for label, value in pairs if value and value != "—"]
    if not items:
        return []
    return [" · ".join(items)]


# ---------------------------------------------------------------- 各来源解析
def _parse_disclosure(rows: list[dict[str, Any]], ctx: dict[str, Any]) -> _Parsed:
    compact = rp.to_compact(ctx["end"])
    matched = [r for r in rows if _safe_compact(r.get("end_date")) == compact]
    row = _latest(matched or rows, ("ann_date",))
    if row is None:
        return _Parsed()
    pairs = [
        ("预约披露", _fmt_date(row.get("pre_date"))),
        ("实际披露", _fmt_date(row.get("actual_date"))),
        ("公告日", _fmt_date(row.get("ann_date"))),
        ("变更日", _fmt_date(row.get("modify_date"))),
    ]
    return _Parsed(lines=tuple(_lines_from_pairs(pairs)), rows=len(rows))


def _pick_pairs(row: dict[str, Any], spec: tuple[tuple[str, str, str], ...]) -> list[tuple[str, str]]:
    """按 ``(字段, 标签, 格式)`` 取展示对；格式 ∈ num / pct / yi / text。"""
    out: list[tuple[str, str]] = []
    for key, label, kind in spec:
        raw = row.get(key)
        if raw is None or raw == "":
            continue
        if kind == "pct":
            val = _fmt_pct(raw)
        elif kind == "yi":
            val = _fmt_yi(raw)
        elif kind == "num":
            val = _fmt_num(raw)
        else:
            val = _text(raw)
        if val and val != "—":
            out.append((label, val))
    return out


_FINA_SPEC = (
    ("eps", "EPS(元)", "num"),
    ("roe", "ROE(%)", "pct"),
    ("grossprofit_margin", "毛利率(%)", "pct"),
    ("netprofit_margin", "净利率(%)", "pct"),
    ("or_yoy", "营收同比(%)", "pct"),
    ("netprofit_yoy", "净利同比(%)", "pct"),
    ("debt_to_assets", "资产负债率(%)", "pct"),
    ("ocfps", "每股经营现金流(元)", "num"),
)


def _parse_fina(rows: list[dict[str, Any]], ctx: dict[str, Any]) -> _Parsed:
    compact = rp.to_compact(ctx["end"])
    row = _latest(_period_rows(rows, compact), ("ann_date", "end_date"))
    if row is None:
        return _Parsed()
    pairs = _pick_pairs(row, _FINA_SPEC)
    lines: list[str] = []
    if pairs:
        half = (len(pairs) + 1) // 2
        lines.extend(_lines_from_pairs(pairs[:half]))
        lines.extend(_lines_from_pairs(pairs[half:]))
    ann = _fmt_date(row.get("ann_date"))
    if ann:
        lines.append(f"公告日 {ann}")
    return _Parsed(lines=tuple(lines), rows=len(rows))


_INCOME_SPEC = (
    ("total_revenue", "营业总收入", "yi"),
    ("revenue", "营业收入", "yi"),
    ("operate_profit", "营业利润", "yi"),
    ("total_profit", "利润总额", "yi"),
    ("n_income_attr_p", "归母净利润", "yi"),
    ("n_income", "净利润", "yi"),
    ("rd_exp", "研发费用", "yi"),
    ("sell_exp", "销售费用", "yi"),
    ("admin_exp", "管理费用", "yi"),
)


def _parse_fin_table(spec: tuple[tuple[str, str, str], ...]) -> Callable[[list[dict[str, Any]], dict[str, Any]], _Parsed]:
    def _parse(rows: list[dict[str, Any]], ctx: dict[str, Any]) -> _Parsed:
        compact = rp.to_compact(ctx["end"])
        row = _latest(_period_rows(rows, compact), ("ann_date", "end_date"))
        if row is None:
            return _Parsed()
        pairs = _pick_pairs(row, spec)
        lines: list[str] = []
        if pairs:
            half = (len(pairs) + 1) // 2
            lines.extend(_lines_from_pairs(pairs[:half]))
            lines.extend(_lines_from_pairs(pairs[half:]))
        return _Parsed(lines=tuple(lines), rows=len(rows))

    return _parse


_BALANCE_SPEC = (
    ("total_assets", "总资产", "yi"),
    ("total_liab", "总负债", "yi"),
    ("total_hldr_eqy_exc_min_int", "归母权益", "yi"),
    ("money_cap", "货币资金", "yi"),
    ("accounts_receiv", "应收账款", "yi"),
    ("inventories", "存货", "yi"),
    ("fixed_assets", "固定资产", "yi"),
)

_CASHFLOW_SPEC = (
    ("n_cashflow_act", "经营现金流净额", "yi"),
    ("n_cashflow_inv_act", "投资现金流净额", "yi"),
    ("n_cash_flows_fnc_act", "筹资现金流净额", "yi"),
    ("c_fr_sale_sg", "销售商品收到现金", "yi"),
    ("free_cashflow", "自由现金流", "yi"),
)


def _parse_dividend(rows: list[dict[str, Any]], ctx: dict[str, Any]) -> _Parsed:
    valid = [r for r in rows if isinstance(r, dict)]
    if not valid:
        return _Parsed()
    # 优先取报告期匹配的分红记录；没有再退回全部
    compact = rp.to_compact(ctx["end"])
    matched = [r for r in valid if _safe_compact(r.get("end_date")) == compact]
    pool = matched or valid
    pool = sorted(pool, key=lambda r: (_text(r.get("ann_date")), _text(r.get("end_date"))), reverse=True)
    lines: list[str] = []
    for row in pool[:3]:
        parts: list[str] = []
        ann = _fmt_date(row.get("ann_date"))
        if ann:
            parts.append(f"公告 {ann}")
        proc = _text(row.get("div_proc"))
        if proc:
            parts.append(proc)
        if _num(row.get("cash_div_tax")) is not None:
            parts.append(f"现金分红(税前) {_fmt_num(row.get('cash_div_tax'), 4)}")
        elif _num(row.get("cash_div")) is not None:
            parts.append(f"现金分红(税后) {_fmt_num(row.get('cash_div'), 4)}")
        if _num(row.get("stk_div")) is not None:
            parts.append(f"送转 {_fmt_num(row.get('stk_div'), 4)}")
        exd = _fmt_date(row.get("ex_date"))
        if exd:
            parts.append(f"除权除息 {exd}")
        if parts:
            lines.append(" · ".join(parts))
    return _Parsed(lines=tuple(lines[:3]), rows=len(valid))


def _parse_report_rc(rows: list[dict[str, Any]], ctx: dict[str, Any]) -> _Parsed:
    valid = [r for r in rows if isinstance(r, dict)]
    if not valid:
        return _Parsed()
    pool = sorted(valid, key=lambda r: (_text(r.get("report_date")), _text(r.get("create_time"))), reverse=True)
    lines: list[str] = []
    for row in pool[:5]:
        parts: list[str] = []
        d = _fmt_date(row.get("report_date"))
        if d:
            parts.append(d)
        org = _text(row.get("org_name")) or _text(row.get("inst_csname"))
        if org:
            parts.append(org)
        rating = _text(row.get("rating"))
        if rating:
            parts.append(f"评级 {rating}")
        if _num(row.get("tp")) is not None:
            parts.append(f"目标价 {_fmt_num(row.get('tp'))}")
        if _num(row.get("eps")) is not None:
            parts.append(f"EPS {_fmt_num(row.get('eps'))}")
        if _num(row.get("pe")) is not None:
            parts.append(f"PE {_fmt_num(row.get('pe'))}")
        if _num(row.get("np")) is not None:
            parts.append(f"净利 {_fmt_yi(row.get('np'))}")
        title = _text(row.get("report_title"))
        if title:
            parts.append(f"《{title}》")
        if parts:
            lines.append(" · ".join(parts))
    return _Parsed(lines=tuple(lines[:5]), rows=len(valid))


def _link_from_row(
    row: dict[str, Any], *, link_type: str, note: str = ""
) -> ImportLink | None:
    url = _text(row.get("url"))
    if not url or not is_valid_url(url):
        return None
    title = _text(row.get("title")) or _text(row.get("name")) or url
    pub = _fmt_date(row.get("ann_date") or row.get("rec_time") or row.get("trade_date"))
    return ImportLink(
        url=url,
        title=title[:120],
        link_type=link_type,
        pub_date=pub,
        note=note[:200],
    )


def _parse_anns(rows: list[dict[str, Any]], ctx: dict[str, Any]) -> _Parsed:
    valid = [r for r in rows if isinstance(r, dict)]
    if not valid:
        return _Parsed()
    pool = sorted(valid, key=lambda r: (_text(r.get("ann_date")), _text(r.get("rec_time"))), reverse=True)
    links: list[ImportLink] = []
    seen: set[str] = set()
    for row in pool:
        link = _link_from_row(row, link_type="announcement")
        if link is None or link.url in seen:
            continue
        seen.add(link.url)
        links.append(link)
        if len(links) >= MAX_LINKS_PER_SOURCE:
            break
    lines = [f"公告 {len(valid)} 条" + (f"（取最近 {len(links)} 条链接）" if links else "（无可存链接）")]
    for row in pool[:5]:
        d = _fmt_date(row.get("ann_date"))
        title = _text(row.get("title")) or _text(row.get("name"))
        if title:
            lines.append(f"{d} {title}"[:80])
    return _Parsed(lines=tuple(lines), rows=len(valid), links=tuple(links))


def _parse_research(rows: list[dict[str, Any]], ctx: dict[str, Any]) -> _Parsed:
    valid = [r for r in rows if isinstance(r, dict)]
    if not valid:
        return _Parsed()
    pool = sorted(valid, key=lambda r: _text(r.get("trade_date")), reverse=True)
    links: list[ImportLink] = []
    seen: set[str] = set()
    for row in pool:
        note_parts = [p for p in (_text(row.get("report_type")), _text(row.get("author"))) if p]
        link = _link_from_row(row, link_type="research", note="研报" + ((" · " + " · ".join(note_parts)) if note_parts else ""))
        if link is None or link.url in seen:
            continue
        seen.add(link.url)
        links.append(link)
        if len(links) >= MAX_LINKS_PER_SOURCE:
            break
    lines = [f"研报 {len(valid)} 篇" + (f"（取最近 {len(links)} 条链接）" if links else "（无可存链接）")]
    for row in pool[:5]:
        d = _fmt_date(row.get("trade_date"))
        inst = _text(row.get("inst_csname"))
        title = _text(row.get("title"))
        if title:
            lines.append((f"{d} {inst} 《{title}》").strip()[:90])
    return _Parsed(lines=tuple(lines), rows=len(valid), links=tuple(links))


def _parse_survey(rows: list[dict[str, Any]], ctx: dict[str, Any]) -> _Parsed:
    valid = [r for r in rows if isinstance(r, dict)]
    if not valid:
        return _Parsed()
    pool = sorted(valid, key=lambda r: _text(r.get("surv_date")), reverse=True)
    lines = [f"机构调研 {len(valid)} 次"]
    for row in pool[:3]:
        d = _fmt_date(row.get("surv_date"))
        parts = [p for p in (d, _text(row.get("rece_mode")), _text(row.get("rece_org"))) if p]
        if parts:
            lines.append(" · ".join(parts)[:90])
    return _Parsed(lines=tuple(lines[:4]), rows=len(valid))


def _parse_holder_number(rows: list[dict[str, Any]], ctx: dict[str, Any]) -> _Parsed:
    valid = [r for r in rows if isinstance(r, dict)]
    if not valid:
        return _Parsed()
    pool = sorted(valid, key=lambda r: _text(r.get("end_date")), reverse=True)
    lines: list[str] = []
    for row in pool[:2]:
        d = _fmt_date(row.get("end_date"))
        num = _num(row.get("holder_num"))
        if num is not None:
            lines.append(f"{d} 股东户数 {int(num):,}")
    return _Parsed(lines=tuple(lines), rows=len(valid))


def _parse_top10(rows: list[dict[str, Any]], ctx: dict[str, Any]) -> _Parsed:
    valid = [r for r in rows if isinstance(r, dict)]
    if not valid:
        return _Parsed()
    # 只取最新报告期那一批
    latest_period = max((_text(r.get("end_date")) for r in valid), default="")
    pool = [r for r in valid if _text(r.get("end_date")) == latest_period] if latest_period else valid
    pool = sorted(pool, key=lambda r: _num(r.get("hold_ratio")) or 0.0, reverse=True)
    ratios = [_num(r.get("hold_ratio")) for r in pool]
    ratios = [v for v in ratios if v is not None]
    parts: list[str] = []
    if ratios:
        parts.append(f"前十合计 {sum(ratios):.2f}%")
    lines: list[str] = [" · ".join(parts)] if parts else []
    items: list[str] = []
    for row in pool[:5]:
        name = _text(row.get("holder_name"))
        ratio = _num(row.get("hold_ratio"))
        if not name:
            continue
        items.append(f"{name} {ratio:.2f}%" if ratio is not None else name)
    if items:
        lines.append("；".join(items))
    return _Parsed(lines=tuple(lines[:2]), rows=len(valid))


@dataclass(frozen=True)
class _Parsed:
    lines: tuple[str, ...] = ()
    rows: int = 0
    links: tuple[ImportLink, ...] = ()


#: 来源定义：(api, 中文名, 是否带日期窗口)
_SOURCES: tuple[tuple[str, str, Callable[[list[dict[str, Any]], dict[str, Any]], _Parsed]], ...] = (
    ("disclosure_date", "披露日程", _parse_disclosure),
    ("fina_indicator", "财务指标", _parse_fina),
    ("income", "利润表", _parse_fin_table(_INCOME_SPEC)),
    ("balancesheet", "资产负债表", _parse_fin_table(_BALANCE_SPEC)),
    ("cashflow", "现金流量表", _parse_fin_table(_CASHFLOW_SPEC)),
    ("dividend", "分红送配", _parse_dividend),
    ("report_rc", "盈利预测（券商）", _parse_report_rc),
    ("anns_d", "公告", _parse_anns),
    ("research_report", "研报", _parse_research),
    ("stk_surv", "机构调研", _parse_survey),
    ("stk_holdernumber", "股东户数", _parse_holder_number),
    ("top10_holders", "十大股东", _parse_top10),
    ("top10_floatholders", "十大流通股东", _parse_top10),
)

#: 需要日期窗口的来源
_WINDOWED_APIS = {
    "report_rc",
    "anns_d",
    "research_report",
    "stk_surv",
    "stk_holdernumber",
}

#: 备注 / 研报要点的分节顺序（api → 小节标题）
_MEMO_ORDER: tuple[str, ...] = (
    "disclosure_date",
    "fina_indicator",
    "income",
    "balancesheet",
    "cashflow",
    "dividend",
    "stk_holdernumber",
    "top10_holders",
    "top10_floatholders",
    "stk_surv",
    "anns_d",
)
_THESIS_ORDER: tuple[str, ...] = ("report_rc", "research_report")


def _build_params(api: str, code: str, end: str, compact: str, start: str, stop: str) -> dict[str, Any]:
    """按来源构造请求参数。

    口径（docs/48 §7 实测，2026-12-22）：三张表与 ``fina_indicator`` 必须传
    ``period=YYYYMMDD``；``income/balancesheet/cashflow`` 的 ``end_date`` 语义是
    **公告日上限**（年报披露日晚于期末就会被整体滤掉，``_latest`` 会落到上一期），
    且默认已只返回 ``report_type='1'``（合并报表）——仍显式传 ``report_type='1'`` 固化。
    ``dividend`` 的 ``end_date`` 实测就是报告期过滤，保持不动。
    """
    if api == "disclosure_date":
        return {"ts_code": code, "end_date": compact}
    if api == "fina_indicator":
        return {"ts_code": code, "period": compact}
    if api in ("income", "balancesheet", "cashflow"):
        return {"ts_code": code, "period": compact, "report_type": "1"}
    if api == "dividend":
        return {"ts_code": code, "end_date": compact}
    if api in ("report_rc", "anns_d", "research_report"):
        return {"ts_code": code, "start_date": start, "end_date": stop}
    if api == "stk_surv":
        return {"ts_code": code, "start_date": start, "end_date": stop}
    if api == "stk_holdernumber":
        return {"ts_code": code, "start_date": start, "end_date": stop}
    if api in ("top10_holders", "top10_floatholders"):
        return {"ts_code": code, "period": compact}
    return {"ts_code": code}


def _compose_sections(results: list[SourceResult], order: tuple[str, ...]) -> str:
    by_api = {r.api: r for r in results}
    blocks: list[str] = []
    for api in order:
        r = by_api.get(api)
        if r is None or r.status != "ok" or not r.lines:
            continue
        blocks.append(f"【{r.label}】\n" + "\n".join(r.lines))
    return "\n".join(blocks)


def fetch_period_info(
    ts_code: str,
    end_date: str,
    *,
    poster: Poster | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    today: date | None = None,
) -> ImportBundle:
    """抓取「股票 × 报告期」的全部结构化信息（逐源降级，不因单源失败而中断）。

    ``ts_code`` 接受档案口径（``600519``）或 Tushare 口径（``600519.SH``）；对外请求
    统一转成带交易所后缀的 Tushare 代码，``bundle.ts_code`` 保留档案口径的 6 位代码。
    """
    code = normalize_ts_code(ts_code) or str(ts_code or "").strip()
    api_code = to_tushare_code(code)
    end = rp.to_iso(end_date)
    compact = rp.to_compact(end)
    p = poster or default_poster
    start, stop = _window(end, today)
    ctx = {"code": code, "api_code": api_code, "end": end, "compact": compact, "start": start, "stop": stop}
    bundle = ImportBundle(
        ts_code=code,
        end_date=end,
        fetched_at=time.strftime("%Y-%m-%d %H:%M:%S"),
    )
    total = len(_SOURCES)
    all_links: list[ImportLink] = []
    for idx, (api, label, parser) in enumerate(_SOURCES, 1):
        if should_cancel is not None and should_cancel():
            raise PeriodImportCancelled(f"已取消导入（已完成 {idx - 1}/{total} 项）")
        if progress is not None:
            try:
                progress(
                    {
                        "done": idx - 1,
                        "total": total,
                        "api": api,
                        "label": label,
                        "text": f"正在导入 {idx}/{total}：{label}（{api}）…",
                    }
                )
            except Exception:  # noqa: BLE001 —— 进度回调异常不影响导入
                pass
        params = _build_params(api, api_code, end, compact, start, stop)
        try:
            rows = p(api, params)
            parsed = parser(rows or [], ctx)
            if parsed.lines or parsed.links:
                result = SourceResult(
                    api=api,
                    label=label,
                    status="ok",
                    rows=parsed.rows or len(rows or []),
                    lines=parsed.lines,
                )
            else:
                result = SourceResult(
                    api=api,
                    label=label,
                    status="empty",
                    rows=parsed.rows or len(rows or []),
                    message="接口返回 0 行或无可用字段",
                )
            all_links.extend(parsed.links)
        except TushareDenied as exc:
            result = SourceResult(
                api=api,
                label=label,
                status="denied",
                message=f"无权限（{exc}）",
            )
        except PeriodImportCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 —— 单源失败降级
            log.warning("结构化导入来源失败 %s %s %s：%s", code, end, api, exc)
            result = SourceResult(
                api=api,
                label=label,
                status="error",
                message=str(exc)[:160] or "请求失败",
            )
        bundle.results.append(result)
    if progress is not None:
        try:
            progress({"done": total, "total": total, "api": "", "label": "", "text": "正在整理导入结果…"})
        except Exception:  # noqa: BLE001
            pass
    # 链接去重（保序）
    seen_urls: set[str] = set()
    for link in all_links:
        if link.url in seen_urls:
            continue
        seen_urls.add(link.url)
        bundle.links.append(link)
    bundle.memo = _clip_text(_compose_sections(bundle.results, _MEMO_ORDER), MAX_MEMO)
    bundle.thesis = _clip_text(_compose_sections(bundle.results, _THESIS_ORDER), MAX_THESIS)
    return bundle


def render_bundle(bundle: ImportBundle) -> str:
    """把导入结果排成预览文本（每源一段：状态 + 数据行）。"""
    lines: list[str] = [
        f"结构化导入 · {bundle.ts_code} · {bundle.end_date} · {bundle.fetched_at}",
        bundle.summary_text(),
        "",
    ]
    for r in bundle.results:
        head = f"【{r.label}｜{r.api}】{r.status_text}"
        if r.rows and r.status in ("ok", "empty"):
            head += f"（{r.rows} 行）"
        lines.append(head)
        if r.message and r.status in ("denied", "error"):
            lines.append(f"    ⚠ {r.message}")
        for ln in r.lines:
            lines.append(f"    {ln}")
        lines.append("")
    if bundle.links:
        lines.append(f"可写入链接：{len(bundle.links)} 条（公告 / 研报）")
        for link in bundle.links[:5]:
            lines.append(f"    · {link.title[:60]}（{link.pub_date or '—'}）")
        if len(bundle.links) > 5:
            lines.append(f"    … 其余 {len(bundle.links) - 5} 条")
    else:
        lines.append("可写入链接：0 条（公告 / 研报接口可能无权限或无数据）")
    return "\n".join(lines).rstrip()


def bundle_to_link_dicts(bundle: ImportBundle) -> list[dict[str, str]]:
    """``ImportLink`` → ``save_archive(links=...)`` 接受的 dict 列表。"""
    return [
        {
            "url": link.url,
            "title": link.title,
            "link_type": link.link_type,
            "pub_date": link.pub_date,
            "note": link.note,
        }
        for link in bundle.links
    ]


# ---------------------------------------------------------------- 批量建档清单（CSV）
_CODE_RE = re.compile(r"^(?:(?P<pre>SH|SZ|BJ))?(?P<num>\d{6})(?:\.(?P<suf>SH|SZ|BJ|SS))?$", re.IGNORECASE)
_HEADER_WORDS = {"代码", "股票代码", "证券代码", "ts_code", "code", "symbol", "ticker"}


@dataclass(frozen=True)
class CsvCode:
    line_no: int
    raw: str
    ts_code: str = ""
    error: str = ""


@dataclass
class CsvParseResult:
    entries: list[CsvCode] = field(default_factory=list)
    errors: list[CsvCode] = field(default_factory=list)
    duplicates: int = 0
    total_rows: int = 0
    header_skipped: bool = False

    @property
    def ok(self) -> list[CsvCode]:
        return self.entries


def _infer_exchange(num: str) -> str:
    """6 位代码 → 交易所后缀（6→SH，0/3→SZ，4/8/92→BJ）；未知返回空串。"""
    if num.startswith("6"):
        return "SH"
    if num.startswith(("0", "3")):
        return "SZ"
    if num.startswith(("4", "8", "92")):
        return "BJ"
    return ""


def normalize_ts_code(raw: Any) -> str:
    """``600519`` / ``600519.SH`` / ``sh600519`` → 档案口径 6 位代码 ``600519``。

    无法识别、无交易所推断、或前后缀冲突（如 ``SH600519.SZ``、``600519.SZ``）返回 ``""``。
    """
    text = str(raw or "").strip().replace("．", ".").replace(" ", "")
    if not text:
        return ""
    m = _CODE_RE.match(text)
    if not m:
        return ""
    num = m.group("num")
    suffix = (m.group("suf") or "").upper()
    prefix = (m.group("pre") or "").upper()
    if suffix == "SS":
        suffix = "SH"
    if suffix and prefix and suffix != prefix:
        return ""
    explicit = suffix or prefix
    inferred = _infer_exchange(num)
    if explicit:
        if not inferred or explicit != inferred:
            return ""
        return num
    return num if inferred else ""


def to_tushare_code(code: Any) -> str:
    """档案口径 6 位代码 → Tushare 代码（``600519`` → ``600519.SH``）；已带后缀原样归一。"""
    text = str(code or "").strip().replace("．", ".").replace(" ", "")
    if not text:
        return ""
    m = _CODE_RE.match(text)
    if not m:
        return text
    num = m.group("num")
    suffix = (m.group("suf") or m.group("pre") or "").upper()
    if suffix == "SS":
        suffix = "SH"
    exchange = suffix or _infer_exchange(num)
    return f"{num}.{exchange}" if exchange else num


def decode_csv_bytes(raw: bytes) -> str:
    """CSV 字节解码：优先 UTF-8（含 BOM），失败退 GB18030（中文 Excel 常见）。"""
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise PeriodImportError("清单文件编码无法识别（请另存为 UTF-8 或 GBK 的 CSV）")


def parse_code_csv(text: str) -> CsvParseResult:
    """解析批量建档清单：首列为股票代码，逗号分隔；空行忽略；表头自动跳过。"""
    result = CsvParseResult()
    content = str(text or "").lstrip("\ufeff").replace("，", ",")
    if not content.strip():
        return result
    reader = csv.reader(io.StringIO(content))
    seen: dict[str, int] = {}
    first_row = True
    for row in reader:
        if not row or not any(str(c).strip() for c in row):
            continue
        raw_first = str(row[0]).strip()
        line_no = getattr(reader, "line_num", 0) or 0
        if first_row:
            first_row = False
            if raw_first.lower() in _HEADER_WORDS or raw_first in _HEADER_WORDS:
                result.header_skipped = True
                continue
        result.total_rows += 1
        code = normalize_ts_code(raw_first)
        if not code:
            result.errors.append(
                CsvCode(line_no=line_no, raw=raw_first, error="无法识别为 A 股代码")
            )
            continue
        if code in seen:
            result.duplicates += 1
            continue
        seen[code] = line_no
        result.entries.append(CsvCode(line_no=line_no, raw=raw_first, ts_code=code))
    return result


# ---------------------------------------------------------------- 批量建档执行
@dataclass
class BatchEntry:
    ts_code: str
    name: str = ""
    #: created / skipped（已有档案）/ failed / empty（无结构化数据未建档）/ cancelled
    status: str = "pending"
    message: str = ""
    links: int = 0
    memo_len: int = 0
    thesis_len: int = 0

    @property
    def status_text(self) -> str:
        return {
            "created": "已建档",
            "skipped": "跳过",
            "failed": "失败",
            "empty": "无数据",
            "cancelled": "已取消",
            "pending": "待处理",
        }.get(self.status, self.status)

    @property
    def ok(self) -> bool:
        return self.status == "created"


@dataclass
class BatchResult:
    end_date: str
    auto_import: bool = True
    entries: list[BatchEntry] = field(default_factory=list)
    cancelled: bool = False
    elapsed_s: float = 0.0

    def count(self, status: str) -> int:
        return sum(1 for e in self.entries if e.status == status)

    @property
    def created(self) -> int:
        return self.count("created")

    @property
    def skipped(self) -> int:
        return self.count("skipped")

    @property
    def failed(self) -> int:
        return self.count("failed")

    @property
    def empty(self) -> int:
        return self.count("empty")

    def summary_text(self) -> str:
        parts = [f"批量建档 {self.end_date}：已建档 {self.created}"]
        if self.skipped:
            parts.append(f"跳过 {self.skipped}")
        if self.empty:
            parts.append(f"无数据 {self.empty}")
        if self.failed:
            parts.append(f"失败 {self.failed}")
        if self.cancelled:
            parts.append("已取消")
        return " · ".join(parts)

    def detail_text(self) -> str:
        """多行明细（结果框展示，含每条原因）。"""
        lines = [self.summary_text(), ""]
        for e in self.entries:
            name = f" {e.name}" if e.name else ""
            extra = ""
            if e.status == "created":
                bits = []
                if e.links:
                    bits.append(f"链接 {e.links}")
                if e.memo_len:
                    bits.append(f"备注 {e.memo_len} 字")
                if e.thesis_len:
                    bits.append(f"要点 {e.thesis_len} 字")
                extra = f"（{' · '.join(bits)}）" if bits else ""
            elif e.message:
                extra = f"：{e.message}"
            lines.append(f"{e.ts_code}{name} · {e.status_text}{extra}")
        return "\n".join(lines).rstrip()


def batch_create_archives(
    store: Any,
    end_date: str,
    codes: Iterable[str],
    *,
    auto_import: bool = True,
    poster: Poster | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    today: date | None = None,
) -> BatchResult:
    """按代码清单逐只建档（单事务/只）；已有档案跳过；默认自动导入并落库。"""
    end = rp.to_iso(end_date)
    stock_map: dict[str, str] = {}
    try:
        stock_map = {s.code: s.name for s in store.stocks()}
    except Exception:  # noqa: BLE001 —— 名称仅用于展示
        stock_map = {}
    raw_codes = [str(c or "").strip() for c in codes if str(c or "").strip()]
    code_list: list[str] = []
    seen_codes: set[str] = set()
    for raw in raw_codes:
        code = normalize_ts_code(raw) or raw
        if code in seen_codes:
            continue
        seen_codes.add(code)
        code_list.append(code)
    result = BatchResult(end_date=end, auto_import=bool(auto_import))
    t0 = time.perf_counter()
    total = len(code_list)
    for idx, code in enumerate(code_list, 1):
        entry = BatchEntry(ts_code=code, name=stock_map.get(code, ""))
        result.entries.append(entry)
        if should_cancel is not None and should_cancel():
            entry.status = "cancelled"
            entry.message = "用户取消"
            result.cancelled = True
            for rest in code_list[idx:]:
                result.entries.append(
                    BatchEntry(
                        ts_code=rest,
                        name=stock_map.get(rest, ""),
                        status="cancelled",
                        message="未执行（已取消）",
                    )
                )
            break
        if progress is not None:
            try:
                progress(
                    {
                        "done": idx - 1,
                        "total": total,
                        "code": code,
                        "text": f"正在批量建档 {idx}/{total}：{code}…",
                    }
                )
            except Exception:  # noqa: BLE001
                pass
        if stock_map and code not in stock_map:
            entry.status = "failed"
            entry.message = "不在 dim_stock 在册列表"
            continue
        try:
            existing = store.archive(code, end)
        except Exception as exc:  # noqa: BLE001
            existing = None
            log.warning("批量建档检查已有档案失败 %s %s：%s", code, end, exc)
        if existing is not None:
            entry.status = "skipped"
            entry.message = "该期已有档案"
            continue
        memo = ""
        thesis = ""
        link_dicts: list[dict[str, str]] = []
        tags: list[str] = []
        if auto_import:
            def _sub_progress(payload: dict[str, Any], _code: str = code, _idx: int = idx) -> None:
                if progress is None:
                    return
                try:
                    src = str(payload.get("label") or payload.get("text") or "")
                    progress(
                        {
                            "done": _idx - 1,
                            "total": total,
                            "code": _code,
                            "text": f"正在批量建档 {_idx}/{total}：{_code} · {src}",
                        }
                    )
                except Exception:  # noqa: BLE001
                    pass

            try:
                bundle = fetch_period_info(
                    code,
                    end,
                    poster=poster,
                    progress=_sub_progress,
                    should_cancel=should_cancel,
                    today=today,
                )
            except PeriodImportCancelled:
                entry.status = "cancelled"
                entry.message = "用户取消（未建档）"
                result.cancelled = True
                for rest in code_list[idx:]:
                    result.entries.append(
                        BatchEntry(
                            ts_code=rest,
                            name=stock_map.get(rest, ""),
                            status="cancelled",
                            message="未执行（已取消）",
                        )
                    )
                break
            except Exception as exc:  # noqa: BLE001
                entry.status = "failed"
                entry.message = f"导入失败：{str(exc)[:80]}"
                continue
            if not bundle.has_content:
                entry.status = "empty"
                entry.message = "无可导入的结构化数据（未建档）"
                continue
            memo = bundle.memo
            thesis = bundle.thesis
            link_dicts = bundle_to_link_dicts(bundle)
            entry.links = len(link_dicts)
            entry.memo_len = len(memo)
            entry.thesis_len = len(thesis)
        else:
            # 不自动导入时给一个最小非空标签，避免「空档案不保存」
            tags = ["待读"]
        try:
            store.save_archive(
                code,
                end,
                conclusion=CONCLUSION_UNCHECKED,
                tags=tags,
                memo=memo,
                thesis=thesis,
                files=[],
                links=link_dicts,
            )
            entry.status = "created"
            if not entry.message:
                entry.message = ""
        except PeriodArchiveError as exc:
            entry.status = "failed"
            entry.message = str(exc)[:100]
        except Exception as exc:  # noqa: BLE001
            log.warning("批量建档保存失败 %s %s：%s", code, end, exc)
            entry.status = "failed"
            entry.message = f"保存失败：{str(exc)[:80]}"
    result.elapsed_s = round(time.perf_counter() - t0, 2)
    if progress is not None and not result.cancelled:
        try:
            progress({"done": total, "total": total, "code": "", "text": result.summary_text()})
        except Exception:  # noqa: BLE001
            pass
    log.info("批量建档完成 · %s", result.summary_text())
    return result

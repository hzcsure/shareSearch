"""策略评估·阶段二（docs/48 §2.3 / §3 / §7）：结构化财务取数 + 22 项数值评估。

本模块纯逻辑（不依赖 Qt），沿用 ``period_import`` 的注入式 ``poster``，离线可测：

* ``fetch_fina_period(ts_code, end_dates, poster=...)``：按「股票 × 3 个年报期」拉
  ``income / balancesheet / cashflow / fina_indicator / fina_mainbz(type=D) / dividend``，
  逐源降级（无权限 / 失败只记 ``errors``，不抛）；转成 ``fact_fina_period`` 长表事实；
* ``save_facts`` / ``load_facts``：事实入库（按 ``ts_code × end_date × api`` 整组覆盖）；
* ``ensure_ind_median``：行业负债率 median **按需物化**（方案①：只对有档案股票所在
  申万二级行业补齐；二级样本 ``n<10`` 退一级；命中已物化结果直接复用，零请求）；
* ``evaluate_from_facts``：纯函数，按 ``docs/48 §2.4`` 算 22 项 → ``period_eval_item``；
  阈值红旗只到 ``pending``，自动路径**永不产出 veto**（``can_veto=0``）；
* ``evaluate_stock``：编排（取数 → 落事实 → median → 评估 → 落项 → 可选回写档案）。

实测口径（docs/48 §7，2026-12-22）：
* 三表与 ``fina_indicator`` 必须传 ``period=YYYYMMDD``；三表显式 ``report_type='1'``；
* ``fina_mainbz`` 字段是 ``bz_sales/bz_profit/bz_cost/curr_type``（无 ``bz_src``），单位元；
* ``cashflow.free_cashflow`` ≠ ``OCF − 购建长期资产`` → 判定一律用 ``OCF − capex``；
* ``dividend.cash_div_tax`` 元/股（税前）、``base_share`` 万股 → 现金分红总额（元）=
  ``cash_div_tax × base_share × 10000``；同期末多条取 ``div_proc='实施'`` 的最新公告。
"""
from __future__ import annotations

import json
import math
import statistics
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from core import report_period as rp
from core.applog import get_logger
from core.period_archive import PeriodArchiveError, PeriodArchiveStore
import core.period_strategy as ps
from core.period_import import (
    PeriodImportCancelled,
    PeriodImportError,
    TushareDenied,
    default_poster,
    normalize_ts_code,
    to_tushare_code,
)

log = get_logger("period_eval")

EVAL_VERSION = "v1"
RESULTS: tuple[str, ...] = ("pass", "fail", "pending", "na", "veto")
RESULT_LABELS: dict[str, str] = {
    "pass": "通过",
    "fail": "未过",
    "pending": "待核",
    "na": "不适用",
    "veto": "否决",
}
PRIORITY_LABELS: dict[str, str] = {"P0": "P0 否决候选", "P1": "P1 硬门槛", "P2": "P2 观察"}
MAX_REASON = 200
MAX_NOTE = 500
MAX_VALUE_TEXT = 500

#: 评估覆盖的年报期数（FY、FY-1、FY-2）
YEARS = 3
#: 海外收入占比分母 / 连续两年阈值（0.40 为原文唯一数值阈值）
OS_THRESHOLD = 0.40
#: 行业 median 的最小样本数（二级 n<10 退一级；一级仍 <10 → 不适用）
MEDIAN_MIN_N = 10
#: 行业 median 固定样本规则（写入 params_key）
MEDIAN_RULES = "ex_fin=1|ex_st=1|rng=0_100"
MEDIAN_FIELD = "debt_to_assets"

#: 三张表 + 指标 + 分部 + 分红：本次评估需要的字段（已实测全部有效，2026-12-22）
FETCH_FIELDS: dict[str, tuple[str, ...]] = {
    "income": (
        "total_revenue", "revenue", "operate_profit", "ebit", "fin_exp_int_exp",
        "oth_income", "n_income", "n_income_attr_p",
    ),
    "balancesheet": (
        "total_assets", "total_liab", "total_hldr_eqy_exc_min_int",
        "total_hldr_eqy_inc_min_int", "minority_int", "money_cap", "goodwill",
        "intan_assets", "cip", "fix_assets", "use_right_assets", "inventories",
        "accounts_receiv", "notes_receiv", "oth_receiv", "contract_liab",
        "acct_payable", "notes_payable", "adv_receipts", "st_borr", "lt_borr",
        "bond_payable", "st_bonds_payable", "non_cur_liab_due_1y", "lease_liab",
    ),
    "cashflow": (
        "n_cashflow_act", "free_cashflow", "c_pay_acq_const_fiolta", "c_fr_sale_sg",
        "c_recp_borrow", "c_prepay_amt_borr", "c_pay_dist_dpcp_int_exp",
        "decr_inventories", "incr_oper_payable", "decr_oper_payable",
    ),
    "fina_indicator": (
        "debt_to_assets", "ocf_to_or", "ocf_to_opincome", "profit_dedt",
        "interestdebt", "netdebt", "ocf_to_shortdebt", "ocf_to_debt", "ebit_to_interest",
    ),
    "fina_mainbz": ("bz_sales", "bz_profit", "bz_cost"),
    "dividend": ("cash_div_tax", "cash_div", "base_share"),
}
_STATEMENT_APIS = ("income", "balancesheet", "cashflow")
#: 每个年报期都要取的接口（fina_mainbz 只需最近两年 → 取数阶段单独控制）
_PER_PERIOD_APIS = ("income", "balancesheet", "cashflow", "fina_indicator", "dividend")
#: 主表 API 的 ``bz_type`` / ``report_type``
MAINBZ_TYPE = "D"

#: 境外分部项关键词与排除词（docs/48 §7 实测：各家命名不统一）
OS_KEYWORDS: tuple[str, ...] = ("境外", "国外", "海外", "外销", "出口", "国际")
_OS_EXCLUDE: tuple[str, ...] = ("合计", "总计", "小计", "调整", "抵消", "抵销", "分部间", "其他")
#: 境内分部项关键词（算 GM_dom 用）
DOM_KEYWORDS: tuple[str, ...] = ("境内", "国内", "内销")


# ---------------------------------------------------------------- 数据模型
@dataclass(frozen=True)
class ItemSpec:
    """一项评估项的静态元数据（docs/48 §2.1，24 字段里的固定部分）。"""

    code: str
    name: str
    dimension: str
    priority: str
    auto_level: str
    can_veto: int = 0
    unit: str = ""
    threshold: str = ""
    period_basis: str = "FY"
    formula_or_rule: str = ""
    data_source: str = ""
    scope: str = "ALL"


ITEM_SPECS: tuple[ItemSpec, ...] = (
    # ---- P0 否决候选（自动路径一律不 veto；只有证据确证才由人工落 veto）
    ItemSpec(
        "T01_TRUTH", "真实性·证据等级", "truth", "P0", "L3", 0, "", "≥3/5 类证据且无矛盾【建议】",
        "as_of=评估日", "枚举 cross_verified/pending/contradicted；覆盖度=有件类别/5",
        "TXT+MAN", "ALL",
    ),
    ItemSpec(
        "T02_SELFLOOP", "真实性·自循环红旗", "truth", "P0", "L2+L3", 0, "条", "SL≥2→红旗待核；SL=1→待核；SL=0→不构成反证【建议】",
        "FY", "SL=Σ1[R1..R8]；R8 主体错配须人工；红旗只到 pending",
        "NEW:balancesheet+cashflow+income+fina_mainbz", "ALL",
    ),
    ItemSpec(
        "T03_ATTR", "受益权·利润归属", "truth", "P0", "L2", 0, "ratio", "profit_attr<0.70 或 minority_share>0.30→红旗待核【建议】",
        "FY", "profit_attr=n_income_attr_p÷n_income（n_income>0）；minority_share=minority_int÷(归母权益+少数股东权益)",
        "NEW:income+balancesheet", "ALL",
    ),
    ItemSpec(
        "T04_FLOW", "受益权·现金回流分层", "cashflow_in", "P0", "L4", 0, "", "FLOW_LEVEL 四档【原文】",
        "as_of=评估日", "枚举 disposable/conditional/pending/doubtful；分红代理见 O01",
        "TXT+MAN", "ALL",
    ),
    ItemSpec(
        "T05_FINRISK", "融资风险·偿债与再融资", "leverage", "P0", "L2", 0, "倍", "CASH_ST<0.5 / IntCover<3 / BorrowRoll>0.5 / 融资依赖>0.8→红旗待核【建议】",
        "FY", "CASH_ST=money_cap÷ST_IB；IntCover=ebit÷fin_exp_int_exp；BorrowRoll=c_prepay_amt_borr÷c_recp_borrow；融资依赖=ΔIB÷capex",
        "NEW:balancesheet+cashflow+income+fina_indicator", "ALL",
    ),
    # ---- P1 核心硬门槛
    ItemSpec(
        "F01_OS40", "海外营收·连续两年>40%", "persist", "P1", "L2", 0, "ratio", ">0.40 ×2FY【原文】",
        "FY+FY-1", "os_ratio=Σ_境外 bz_sales÷os_den（默认 total_revenue）；两年均 >0.40；含并表年不计连续性【建议】",
        "NEW:fina_mainbz(D).bz_sales+income.total_revenue", "EXPORT",
    ),
    ItemSpec(
        "F02_OSPROFIT", "海外利润占比 / 境内外毛利差", "profit_pool", "P1", "L2", 0, "ratio", "GM_os≥GM_dom 且 PROFIT_GAP≥0【建议】",
        "FY", "GM_os=Σ_os(bz_sales−bz_cost)÷Σ_os bz_sales；os_gp_ratio=os_gp÷all_gp；PROFIT_GAP=os_gp_ratio−os_ratio",
        "NEW:fina_mainbz(D).bz_sales/bz_cost/bz_profit", "EXPORT",
    ),
    ItemSpec(
        "F03_ASSETEVID", "产能/配额/长协证据等级", "persist", "P1", "L4", 0, "", "五条件全 pass ∨ 配额 strong/medium 且剩余≥36月 ∨ 长协 binding【原文】",
        "as_of=评估日", "CAP_OK∨QUOTA_OK∨CONTRACT_GRADE=binding；代理 CAPEX_INT/FA_RATIO 只提示不得 pass",
        "TXT+MAN", "EXPORT",
    ),
    ItemSpec(
        "Q01_LEV_IND", "负债率 vs 行业中位数", "leverage", "P1", "L2", 0, "ratio", "lev_mode 甲 <中位数（默认）/ 乙 ≤0.5× / 丙 ≤中位数−0.50【原文列三口径】",
        "FY", "LEV=debt_to_assets÷100；|LEV−total_liab÷total_assets|≤0.5pp 才采信；MEDIAN_LEV(行业,同FY,剔金融/ST)",
        "NEW:fina_indicator.debt_to_assets+stat_ind_median", "ALL",
    ),
    ItemSpec(
        "Q02_IB_STRUCT", "有息负债结构与短债占比", "leverage", "P1", "L2", 0, "ratio", "ST_share>70% 记短债依赖·红旗待核【建议】",
        "FY", "IB=st_borr+lt_borr+bond_payable+st_bonds_payable+non_cur_liab_due_1y(+lease_liab)；ST_share=ST_IB÷IB；与 interestdebt 差≤5%",
        "NEW:balancesheet+fina_indicator.interestdebt", "ALL",
    ),
    ItemSpec(
        "Q03_INT_COVER", "利息保障", "leverage", "P1", "L2", 0, "倍", "≥3【建议】",
        "FY", "IntCover=ebit÷fin_exp_int_exp（备选 operate_profit）；无利息支出→na",
        "NEW:income.ebit/fin_exp_int_exp", "ALL",
    ),
    ItemSpec(
        "Q04_OCF_POS3", "OCF 三年连续为正", "cashflow_in", "P1", "L2", 0, "元", "连续 3 个 FY >0【原文】",
        "FY..FY-2", "∀k∈{0,1,2}: n_cashflow_act(FY−k)>0",
        "NEW:cashflow.n_cashflow_act×3FY", "ALL",
    ),
    ItemSpec(
        "Q05_OCF_COVER", "OCF 覆盖净利润", "cashflow_in", "P1", "L2", 0, "ratio", "COVER≥1.00（逐年默认 / 三年累计可切）",
        "FY..FY-2", "COVER=n_cashflow_act÷n_income（合并）；净利≤0 的年份只判 OCF>0；另算 COVER_3y 与 OCF_adj/WC_share",
        "NEW:cashflow+balancesheet+income", "ALL",
    ),
    ItemSpec(
        "Q06_FCF3", "自由现金流", "cashflow_in", "P1", "L2", 0, "元", "Σ3 FY FCF≥0【建议】",
        "FY..FY-2", "FCF=OCF−c_pay_acq_const_fiolta（A9）；FCF_conv=ΣFCF÷Σ归母净利（分母≤0→na）",
        "NEW:cashflow.n_cashflow_act/c_pay_acq_const_fiolta", "ALL",
    ),
    ItemSpec(
        "Q07_GATE", "五者闭环闸门结果", "gate", "P1", "L1", 0, "", "CLOSED⇔F01∧F02∧F03∧(CR≥0.85 且 NCR≥1)【原文布尔合取】",
        "FY", "布尔合取不加权；输出 gate_fail_at / gate_pending_at",
        "上游各项聚合", "ALL",
    ),
    # ---- P2 观察项
    ItemSpec(
        "O01_DIV", "分红连续性与支付率", "cashflow_in", "P2", "L2", 0, "ratio", "连续≥3年 且 payout≥30%【建议】",
        "FY..FY-2", "连续分红年数（cash_div_tax>0）；payout=cash_div_tax×base_share×10000÷n_income_attr_p",
        "NEW:dividend+income", "ALL",
    ),
    ItemSpec(
        "O02_CONC", "地区集中度", "model", "P2", "L2", 0, "ratio", "单地区>50% 旗标【建议】",
        "FY", "GeoHHI=Σ(bz_sales_r÷Σ)²；客户集中度无字段不可造",
        "NEW:fina_mainbz(D)", "ALL",
    ),
    ItemSpec(
        "O03_PQ", "利润质量（扣非/其他收益）", "profit_pool", "P2", "L2", 0, "ratio", "扣非占比≥0.80【建议】",
        "FY", "扣非占比=profit_dedt÷n_income_attr_p；补贴依赖=oth_income÷operate_profit",
        "NEW:fina_indicator.profit_dedt+income.oth_income", "ALL",
    ),
    ItemSpec(
        "O04_ORGANIC", "内生 vs 并购", "model", "P2", "L2", 0, "ratio", "Δgoodwill÷total_assets>5% 或 Δgoodwill÷Δos_revenue>50%【建议】",
        "FY vs FY-1", "商誉增量占比；并表年不计入 F01 连续性",
        "NEW:balancesheet.goodwill+fina_mainbz", "ALL",
    ),
    ItemSpec(
        "O05_MODE", "商业模式判定", "model", "P2", "L4", 0, "", "—",
        "as_of=评估日", "人工枚举 EXPORT/LOCAL_CAP/QUOTA/HYBRID；候选标签只提示",
        "TXT+MAN", "HYBRID",
    ),
    ItemSpec(
        "O06_STRESS", "压力情景（假设情景）", "degrade", "P2", "L2", 0, "倍", "Cover_scen≥1【建议·非原文要求】",
        "FY", "Rev_scen=OS_rev(1−p_os)+Dom_rev(1−p_dom)；OCF_scen=OCF×Rev_scen÷Rev；Cover_scen=(money_cap+OCF_scen)÷ST_IB",
        "NEW:各表+分部", "ALL",
    ),
    ItemSpec(
        "O07_DEGRADE", "降级触发与时效", "degrade", "P2", "L1+L3", 0, "", "评估日−evidence_at>12 月→pending(stale)【建议】",
        "as_of=评估日", "事件型 6 条人工 + 时效型自动（12 月）；只允许新期重算 + 人工事件驱动",
        "LDB+PIMP+MAN", "ALL",
    ),
)
ITEM_BY_CODE: dict[str, ItemSpec] = {s.code: s for s in ITEM_SPECS}
P0_CODES: tuple[str, ...] = tuple(s.code for s in ITEM_SPECS if s.priority == "P0")
P1_CODES: tuple[str, ...] = tuple(s.code for s in ITEM_SPECS if s.priority == "P1")
P2_CODES: tuple[str, ...] = tuple(s.code for s in ITEM_SPECS if s.priority == "P2")
ITEM_ORDER: tuple[str, ...] = tuple(s.code for s in ITEM_SPECS)
#: P0 五项 → 阶段一策略块代码（T01..T05）
P0_BLOCK_CODES: dict[str, str] = {
    "T01_TRUTH": "T01", "T02_SELFLOOP": "T02", "T03_ATTR": "T03",
    "T04_FLOW": "T04", "T05_FINRISK": "T05",
}
#: P0 item_code → T 编号（反向）
T_TO_ITEM: dict[str, str] = {v: k for k, v in P0_BLOCK_CODES.items()}
#: G1 闸门顺序（用于 gate_fail_at / gate_pending_at）
GATE_ORDER: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Gate1 真实性", ("T01_TRUTH", "T02_SELFLOOP")),
    ("Gate2 持续性", ("F01_OS40", "F03_ASSETEVID")),
    ("Gate3 兑现", ("F02_OSPROFIT",)),
    ("Gate4 现金回流", ("T04_FLOW",)),
    ("Gate5 抗风险", ("Q01_LEV_IND", "Q02_IB_STRUCT", "Q03_INT_COVER",
                   "Q04_OCF_POS3", "Q05_OCF_COVER", "Q06_FCF3")),
)
POOL_LABELS: dict[str, str] = {
    "core": "核心池", "watch": "观察池", "excluded": "剔除池", "insufficient": "待核池",
}


class PeriodEvalError(PeriodArchiveError):
    """策略评估错误（参数 / 校验 / 写入失败，文案可直接展示）。"""


# ---------------------------------------------------------------- 小工具
def _now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _num(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if out != out or math.isinf(out):
        return None
    return out


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _cut(text: Any, limit: int) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…" if limit > 1 else value[:limit]


def _fmt(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"{value:,.{digits}f}"


def _fmt_pct(value: float | None, digits: int = 1) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.{digits}f}%"


def _div(a: float | None, b: float | None) -> float | None:
    if a is None or b is None or b == 0:
        return None
    return a / b


def _json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def _year_iso(end_iso: str, back: int) -> str:
    return f"{int(end_iso[:4]) - back}{end_iso[4:]}"


def is_fy(end_iso: str) -> bool:
    """是否年报期（``YYYY-12-31``；A10 只用年报）。"""
    return bool(end_iso) and end_iso.endswith("-12-31")


def eval_periods(end_iso: str, years: int = YEARS) -> tuple[str, ...]:
    """评估覆盖的年报期：``(FY, FY-1, …, )``。"""
    return tuple(_year_iso(end_iso, k) for k in range(years))


def params_key_of(params: Any) -> str:
    """评估口径键（与 ``period_strategy`` 的 6 项口径 + formula_version 对齐）。"""
    clean = ps.normalize_params(params)
    return "|".join(f"{k}={clean[k]}" for k in (
        "lev_mode", "ind_level", "os_den", "ocf_cover", "ocf_profit", "fcf_def"
    )) + f"|fv={EVAL_VERSION}"


def median_params_key(params: Any) -> str:
    """行业 median 的样本口径键（固定样本规则 + 行业层级）。"""
    clean = ps.normalize_params(params)
    return f"{MEDIAN_RULES}|ind={clean['ind_level']}"


def field_unit(api: str, field_name: str) -> str:
    if api == "fina_indicator":
        if field_name == "debt_to_assets":
            return "pct"
        if field_name.startswith(("ocf_to", "ebit_to")):
            return "倍"
        return "元"
    if api == "fina_mainbz":
        return "元" if field_name in ("bz_sales", "bz_profit", "bz_cost") else ""
    if api == "dividend":
        return {"cash_div_tax": "元/股", "cash_div": "元/股", "base_share": "万股"}.get(field_name, "")
    return "元"


# ---------------------------------------------------------------- 取数
@dataclass
class EvalFetchResult:
    ts_code: str
    end_dates: tuple[str, ...]
    facts: list[dict[str, Any]] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    fetched_groups: tuple[tuple[str, str], ...] = ()
    fetched_at: str = ""
    src_batch: str = ""
    requests: int = 0

    @property
    def ok_groups(self) -> int:
        return len(self.fetched_groups)

    @property
    def error_text(self) -> str:
        return "；".join(f"{k}: {v}" for k, v in sorted(self.errors.items()))


def _pick_statement_row(rows: list[dict[str, Any]], compact: str) -> dict[str, Any] | None:
    """从返回行里挑目标报告期、合并报表（report_type=1）、最新公告日的一行。"""
    cands = [r for r in rows if isinstance(r, dict) and _safe_compact(r.get("end_date")) == compact]
    if not cands:
        return None
    merged = [r for r in cands if _text(r.get("report_type")) in ("1", "")]
    pool = merged or cands
    return sorted(pool, key=lambda r: (_text(r.get("ann_date")), _text(r.get("end_date"))))[-1]


def _safe_compact(value: Any) -> str:
    text = _text(value)
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 8:
        return digits[:8]
    return ""


def _facts_from_row(
    api: str, ts_code: str, end_iso: str, row: Mapping[str, Any], *,
    bz_item: str = "", report_type: str = "1",
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    ann = _text(row.get("ann_date"))
    for fname in FETCH_FIELDS.get(api, ()):
        if api == "fina_mainbz":
            raw = row.get(fname)
        else:
            raw = row.get(fname)
        if raw is None or raw == "":
            continue
        num = _num(raw)
        out.append({
            "ts_code": ts_code,
            "end_date": end_iso,
            "api": api,
            "field": fname,
            "bz_type": MAINBZ_TYPE if api == "fina_mainbz" else "",
            "bz_item": bz_item,
            "report_type": report_type or "1",
            "value": num,
            "value_text": "" if num is not None else _text(raw)[:200],
            "unit": field_unit(api, fname),
            "ann_date": ann,
        })
    return out


def _pick_dividend_row(rows: list[dict[str, Any]], compact: str) -> dict[str, Any] | None:
    """同期末多条分红：优先 ``div_proc='实施'``，取最新 ``ann_date``；退回现金分红最大行。"""
    cands = [
        r for r in rows
        if isinstance(r, dict) and _safe_compact(r.get("end_date")) == compact
        and _num(r.get("cash_div_tax")) is not None
    ]
    if not cands:
        return None
    done = [r for r in cands if _text(r.get("div_proc")) == "实施"]
    pool = done or cands
    # 优先有 base_share 的行（算 payout 要用），再按公告日 / 每股派息取最新
    return sorted(
        pool,
        key=lambda r: (
            _num(r.get("base_share")) is not None,
            _text(r.get("ann_date")),
            _num(r.get("cash_div_tax")) or 0.0,
        ),
    )[-1]


def convert_fetch_rows(
    ts_code: str, end_iso: str, api: str, rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool]:
    """把某接口某期的原始行 → fact 行；返回 ``(facts, 是否非空)``。"""
    compact = rp.to_compact(end_iso)
    out: list[dict[str, Any]] = []
    if api == "fina_mainbz":
        for row in rows:
            if not isinstance(row, dict):
                continue
            if _safe_compact(row.get("end_date")) != compact:
                continue
            item = _text(row.get("bz_item"))
            if not item:
                continue
            out.extend(_facts_from_row(api, ts_code, end_iso, row, bz_item=item))
        return out, bool(out)
    if api == "dividend":
        row = _pick_dividend_row(rows, compact)
        if row is None:
            return [], False
        out.extend(_facts_from_row(api, ts_code, end_iso, row))
        # 现金流量表口径的「分红」：把 div_proc 存为文本便于追溯
        out.append({
            "ts_code": ts_code, "end_date": end_iso, "api": api, "field": "div_proc",
            "bz_type": "", "bz_item": "", "report_type": "1",
            "value": None, "value_text": _text(row.get("div_proc"))[:32], "unit": "",
            "ann_date": _text(row.get("ann_date")),
        })
        return out, True
    row = _pick_statement_row(rows, compact)
    if row is None:
        return [], False
    report_type = _text(row.get("report_type")) or "1"
    out.extend(_facts_from_row(api, ts_code, end_iso, row, report_type=report_type))
    return out, bool(out)


def _poster_accepts_fields(poster: Callable[..., list[dict]]) -> bool:
    """判断 poster 是否接受 ``fields=`` 关键字（内置 default_poster 支持；旧假 poster 只收 2 参）。"""
    import inspect

    try:
        sig = inspect.signature(poster)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if p.name == "fields" and p.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY
        ):
            return True
    return False


def _fields_for(api: str) -> str:
    """该接口本次要拉的全部字段（显式传，避免 Tushare 默认列漏字段）。"""
    base = ["ts_code", "end_date"]
    if api in _STATEMENT_APIS:
        base += ["ann_date", "report_type"]
    elif api == "fina_indicator":
        base += ["ann_date"]
    elif api == "fina_mainbz":
        base += ["bz_item"]
    elif api == "dividend":
        base += ["ann_date", "div_proc"]
    for f in FETCH_FIELDS.get(api, ()):
        if f not in base:
            base.append(f)
    return ",".join(base)


def _call_poster(
    poster: Callable[..., list[dict]], api: str, params: dict, fields: str = "",
) -> list[dict]:
    rows = poster(api, params, fields=fields) if fields and _poster_accepts_fields(poster) else poster(api, params)
    return [r for r in (rows or []) if isinstance(r, dict)]


def fetch_fina_period(
    ts_code: str,
    end_dates: Iterable[str],
    *,
    poster: Callable[[str, dict], list[dict]] | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    now_fn: Callable[[], str] | None = None,
) -> EvalFetchResult:
    """取「股票 × 年报期」的结构化财务事实（逐源降级；取消抛 ``PeriodImportCancelled``）。

    ``end_dates`` 传 ISO 或紧凑日期均可；返回的 ``facts`` 尚未落库（用 ``save_facts``）。
    """
    poster = poster or default_poster
    code6 = normalize_ts_code(ts_code) or str(ts_code or "").strip()
    if not code6:
        raise PeriodEvalError("请先选择股票")
    api_code = to_tushare_code(code6)
    periods = []
    for d in end_dates:
        try:
            iso = rp.to_iso(str(d))
        except ValueError as exc:
            raise PeriodEvalError(f"报告期格式无效：{d!r}") from exc
        if iso not in periods:
            periods.append(iso)
    if not periods:
        raise PeriodEvalError("报告期为空")
    fetched_at = (now_fn or _now_text)()
    result = EvalFetchResult(
        ts_code=code6, end_dates=tuple(periods), fetched_at=fetched_at,
        src_batch=f"{code6}|{','.join(p.replace('-', '') for p in periods)}|{fetched_at}",
    )
    # 任务表：每个年报期 5 个接口；fina_mainbz 只取最近两年（F01 连续两年）
    tasks: list[tuple[str, str]] = []
    bz_periods = set(periods[:2])
    for iso in periods:
        for api in _PER_PERIOD_APIS:
            tasks.append((iso, api))
        if iso in bz_periods:
            tasks.append((iso, "fina_mainbz"))
    total = len(tasks)
    for idx, (iso, api) in enumerate(tasks):
        if should_cancel is not None and should_cancel():
            raise PeriodImportCancelled("已取消数值评估")
        if progress is not None:
            progress({"phase": "fetch", "done": idx, "total": total, "api": api, "end_date": iso})
        compact = rp.to_compact(iso)
        params: dict[str, Any] = {"ts_code": api_code, "period": compact}
        if api in _STATEMENT_APIS:
            params["report_type"] = "1"
        elif api == "fina_mainbz":
            params["type"] = MAINBZ_TYPE
        elif api == "dividend":
            params = {"ts_code": api_code, "end_date": compact}
        result.requests += 1
        try:
            rows = _call_poster(poster, api, params, fields=_fields_for(api))
        except PeriodImportCancelled:
            raise
        except TushareDenied as exc:
            result.errors[f"{api}@{iso}"] = f"denied: {exc}"
            continue
        except PeriodImportError as exc:
            result.errors[f"{api}@{iso}"] = f"error: {exc}"
            continue
        except Exception as exc:  # noqa: BLE001 —— 单源异常降级，不中断整只评估
            log.warning("数值评估取数异常 %s %s %s · %s", code6, api, iso, exc)
            result.errors[f"{api}@{iso}"] = f"error: {exc}"
            continue
        facts, ok = convert_fetch_rows(code6, iso, api, rows)
        result.fetched_groups = result.fetched_groups + ((iso, api),)
        if ok:
            result.facts.extend(facts)
        else:
            result.errors[f"{api}@{iso}"] = "empty"
    if progress is not None:
        progress({"phase": "fetch", "done": total, "total": total, "api": "", "end_date": ""})
    return result


def save_facts(store: PeriodArchiveStore, result: EvalFetchResult) -> int:
    """把取数结果写入 ``fact_fina_period``（按 ``(ts_code,end_date,api)`` 整组覆盖）。"""
    store.ensure_schema()
    rows = result.facts
    for row in rows:
        row.setdefault("fetched_at", result.fetched_at)
        row.setdefault("src_batch", result.src_batch)
    with store._tx() as conn:
        for end_iso, api in result.fetched_groups:
            conn.execute(
                "DELETE FROM fact_fina_period WHERE ts_code=? AND end_date=? AND api=?",
                (result.ts_code, end_iso, api),
            )
        if rows:
            cols = ("ts_code", "end_date", "api", "field", "bz_type", "bz_item",
                    "report_type", "value", "value_text", "unit", "ann_date",
                    "fetched_at", "src_batch")
            conn.executemany(
                "INSERT OR REPLACE INTO fact_fina_period(" + ",".join(cols) + ") "
                "VALUES (" + ",".join("?" for _ in cols) + ")",
                [tuple(r.get(c) for c in cols) for r in rows],
            )
    return len(rows)


def load_facts(store: PeriodArchiveStore, ts_code: str, end_dates: Iterable[str]) -> dict[str, dict[str, Any]]:
    """读 ``fact_fina_period`` → ``{end_date: {api: {...}}}``。

    普通接口：``book[end][api][field] = value``（数值 float 或文本 str，含 ``_ann_date``）；
    ``fina_mainbz``：``book[end]["fina_mainbz"] = [{"bz_item":…, "bz_sales":…, …}, …]``。
    """
    store.ensure_schema()
    code = normalize_ts_code(ts_code) or str(ts_code or "").strip()
    periods: list[str] = []
    for d in end_dates:
        try:
            iso = rp.to_iso(str(d))
        except ValueError:
            continue
        if iso not in periods:
            periods.append(iso)
    book: dict[str, dict[str, Any]] = {p: {} for p in periods}
    if not periods:
        return book
    marks = ",".join("?" for _ in periods)
    with store._read() as conn:
        rows = conn.execute(
            "SELECT end_date, api, field, bz_item, value, value_text, ann_date "
            f"FROM fact_fina_period WHERE ts_code=? AND end_date IN ({marks})",
            (code, *periods),
        ).fetchall()
    for row in rows:
        end = row["end_date"]
        api = row["api"]
        if api == "fina_mainbz":
            lst = book[end].setdefault("fina_mainbz", [])
            item = row["bz_item"]
            target = next((x for x in lst if x["bz_item"] == item), None)
            if target is None:
                target = {"bz_item": item}
                lst.append(target)
            target[row["field"]] = row["value"] if row["value"] is not None else row["value_text"]
            continue
        bucket = book[end].setdefault(api, {})
        bucket[row["field"]] = row["value"] if row["value"] is not None else row["value_text"]
        if row["ann_date"]:
            bucket["_ann_date"] = row["ann_date"]
    return book


# ---------------------------------------------------------------- 行业 median（按需物化）
def _percentile(sorted_values: list[float], q: float) -> float | None:
    n = len(sorted_values)
    if n == 0:
        return None
    if n == 1:
        return sorted_values[0]
    pos = (n - 1) * q
    lo = int(math.floor(pos))
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac


def compute_median_stats(values: Iterable[float]) -> dict[str, Any]:
    """一列值 → ``median/p25/p75/n``（空 → 全 None / n=0）。"""
    vals = sorted(v for v in values if v == v)
    if not vals:
        return {"median": None, "p25": None, "p75": None, "n": 0}
    return {
        "median": statistics.median(vals),
        "p25": _percentile(vals, 0.25),
        "p75": _percentile(vals, 0.75),
        "n": len(vals),
    }


def get_ind_median(
    store: PeriodArchiveStore, ind_level: str, ind_code: str, end_date: str,
    field_name: str = MEDIAN_FIELD, params_key: str = "",
) -> dict[str, Any] | None:
    """读已物化的行业分位；没有返回 ``None``。"""
    store.ensure_schema()
    try:
        end_iso = rp.to_iso(end_date)
    except ValueError:
        return None
    with store._read() as conn:
        row = conn.execute(
            "SELECT ind_level, ind_code, end_date, field, params_key, median, p25, p75, n, updated_at "
            "FROM stat_ind_median WHERE ind_level=? AND ind_code=? AND end_date=? AND field=? AND params_key=?",
            (ind_level, ind_code, end_iso, field_name, params_key),
        ).fetchone()
    return dict(row) if row is not None else None


def _save_ind_median(
    store: PeriodArchiveStore, ind_level: str, ind_code: str, end_date: str,
    field_name: str, params_key: str, stats: Mapping[str, Any], now: str,
) -> None:
    store.ensure_schema()
    with store._tx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO stat_ind_median"
            "(ind_level, ind_code, end_date, field, params_key, median, p25, p75, n, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ind_level, ind_code, end_date, field_name, params_key,
             stats.get("median"), stats.get("p25"), stats.get("p75"),
             int(stats.get("n") or 0), now),
        )


def _stock_names(store: PeriodArchiveStore) -> dict[str, str]:
    """``dim_stock`` 的 code→name（表缺失返回 {}）；只用于剔除 ST。"""
    try:
        with store._read() as conn:
            rows = conn.execute("SELECT code, name FROM dim_stock").fetchall()
        return {str(r["code"]): str(r["name"] or "") for r in rows}
    except Exception:  # noqa: BLE001 —— 旧库/测试库可能没有 dim_stock
        return {}


def ensure_ind_median(
    store: PeriodArchiveStore,
    ts_code: str,
    end_date: str,
    params: Any = None,
    *,
    poster: Callable[[str, dict], list[dict]] | None = None,
    swmap: Any = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    force: bool = False,
    now_fn: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """按需物化「该股票所属申万行业」的负债率分位（方案①，docs/48 §7.3）。

    * 已有同 ``params_key`` 且 ``n>=MEDIAN_MIN_N`` 的物化结果 → 直接复用（零请求）；
    * 申万二级样本 ``n<10`` → 退申万一级重算；一级仍 ``<10`` → ``ok=False``（Q01 走 na）；
    * 样本剔除：金融（一级=银行/非银金融）、ST（``dim_stock.name`` 含 ST）、值域 ``0<x<100``。

    返回 ``{"ok": bool, "ind_level","ind_code","ind_name","median","p25","p75","n",
    "requests","cached","fallback_from","error"}``。
    """
    poster = poster or default_poster
    clean = ps.normalize_params(params)
    level_pref = clean["ind_level"]
    try:
        end_iso = rp.to_iso(end_date)
    except ValueError as exc:
        raise PeriodEvalError(f"报告期格式无效：{end_date!r}") from exc
    if not is_fy(end_iso):
        return {"ok": False, "requested": 0, "requests": 0, "cached": False, "n": 0,
                "error": "非年报期不计算行业中位数"}
    code6 = normalize_ts_code(ts_code) or str(ts_code or "").strip()
    if swmap is None:
        from core.swmap import get_map

        swmap = get_map()
    entry = swmap.get(code6) if swmap is not None else None
    if entry is None:
        return {"ok": False, "requests": 0, "cached": False, "n": 0,
                "error": "本地申万映射表无该股票"}
    compact = rp.to_compact(end_iso)
    pkey = median_params_key(clean)
    names = _stock_names(store)
    now = (now_fn or _now_text)()
    reqs = 0

    attempts: list[tuple[str, str, str]] = []
    if level_pref == "sw_l1":
        if entry.l1_code:
            attempts.append(("sw_l1", entry.l1_code, entry.l1_name))
    else:
        if entry.l2_code:
            attempts.append(("sw_l2", entry.l2_code, entry.l2_name))
        if entry.l1_code:
            attempts.append(("sw_l1", entry.l1_code, entry.l1_name))

    last: dict[str, Any] = {"ok": False, "requests": 0, "cached": False, "n": 0,
                            "error": "行业层级信息缺失"}
    for attempt_idx, (level, ind_code, ind_name) in enumerate(attempts):
        if not force:
            cached = get_ind_median(store, level, ind_code, end_iso, MEDIAN_FIELD, pkey)
            if cached is not None and int(cached.get("n") or 0) >= MEDIAN_MIN_N:
                return {
                    "ok": True, "ind_level": level, "ind_code": ind_code,
                    "ind_name": ind_name, "median": cached.get("median"),
                    "p25": cached.get("p25"), "p75": cached.get("p75"),
                    "n": int(cached.get("n") or 0), "requests": reqs, "cached": True,
                    "fallback_from": "sw_l2" if (level == "sw_l1" and attempt_idx > 0) else "",
                    "error": "",
                }
        if level == "sw_l2":
            members = swmap.members_of(l2_code=ind_code)
        else:
            members = swmap.members_of(l1_code=ind_code)
        vals: list[float] = []
        for m in members:
            if should_cancel is not None and should_cancel():
                raise PeriodImportCancelled("已取消行业分位补齐")
            ent = swmap.get(m)
            if ent is None:
                continue
            if "ST" in (names.get(m, "") + " " + (ent.name or "")).upper():
                continue
            if (ent.l1_name or "") in ("银行", "非银金融"):
                continue
            if progress is not None:
                progress({"phase": "median", "done": reqs, "total": max(len(members), 1),
                          "api": "fina_indicator", "end_date": end_iso, "member": m})
            reqs += 1
            try:
                rows = _call_poster(
                    poster, "fina_indicator", {"ts_code": to_tushare_code(m), "period": compact},
                    fields="ts_code,ann_date,end_date,debt_to_assets",
                )
            except PeriodImportCancelled:
                raise
            except (TushareDenied, PeriodImportError, Exception):  # noqa: BLE001 —— 单只失败跳过
                continue
            row = _pick_statement_row(rows, compact)
            if row is None:
                continue
            val = _num(row.get("debt_to_assets"))
            if val is not None and 0.0 < val < 100.0:
                vals.append(val)
        stats = compute_median_stats(vals)
        last = {
            "ok": False, "ind_level": level, "ind_code": ind_code, "ind_name": ind_name,
            "median": stats["median"], "p25": stats["p25"], "p75": stats["p75"],
            "n": stats["n"], "requests": reqs, "cached": False, "fallback_from": "",
            "error": f"样本不足 n={stats['n']}<{MEDIAN_MIN_N}",
        }
        if stats["n"] >= MEDIAN_MIN_N:
            _save_ind_median(store, level, ind_code, end_iso, MEDIAN_FIELD, pkey, stats, now)
            last.update({"ok": True, "error": ""})
            if level == "sw_l1" and attempt_idx > 0:
                last["fallback_from"] = "sw_l2"
            return last
    return last


# ---------------------------------------------------------------- 评估（纯函数）
def _mainbz_rows(book: Mapping[str, Any], period: str) -> list[dict[str, Any]]:
    return list(book.get(period, {}).get("fina_mainbz") or [])


def _is_total_item(item: str) -> bool:
    text = item.strip()
    if not text:
        return True
    return any(tok in text for tok in ("合计", "总计", "小计", "调整", "抵消", "抵销", "分部间", "地区"))


def overseas_breakdown(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """分地区行 → 境外销售额 / 合计行 / 集中度（docs/48 §7：bz_item 命名不统一）。

    规则：排除合计/总计/地区/调整/其他等非明细行；境外 = 项名含
    ``境外/国外/海外/外销/出口/国际`` 且不含排除词；境内 = ``境内/国内/内销``。
    """
    os_items: list[str] = []
    dom_items: list[str] = []
    os_sales = 0.0
    os_cost = 0.0
    os_cost_n = 0
    os_profit = 0.0
    os_profit_n = 0
    dom_sales = 0.0
    dom_cost = 0.0
    dom_cost_n = 0
    detail: list[dict[str, Any]] = []
    total_row: dict[str, Any] | None = None
    all_gp = 0.0
    all_gp_n = 0
    for row in rows:
        item = _text(row.get("bz_item"))
        sales = _num(row.get("bz_sales"))
        cost = _num(row.get("bz_cost"))
        profit = _num(row.get("bz_profit"))
        if not item:
            continue
        if item == "地区" or (any(tok in item for tok in ("合计", "总计")) and "调整" not in item):
            if total_row is None and sales is not None:
                total_row = {**dict(row), "bz_item": item}
            continue
        if _is_total_item(item) or any(tok in item for tok in ("其他", "特别调整")):
            continue
        if sales is None:
            continue
        detail.append({"bz_item": item, "bz_sales": sales, "bz_cost": cost, "bz_profit": profit})
        if sales is not None and cost is not None:
            all_gp += sales - cost
            all_gp_n += 1
        elif profit is not None:
            all_gp += profit
            all_gp_n += 1
        hit_os = any(k in item for k in OS_KEYWORDS) and not any(k in item for k in _OS_EXCLUDE)
        hit_dom = any(k in item for k in DOM_KEYWORDS) and not hit_os
        if hit_os:
            os_items.append(item)
            os_sales += sales
            if cost is not None:
                os_cost += cost
                os_cost_n += 1
            if profit is not None:
                os_profit += profit
                os_profit_n += 1
        elif hit_dom:
            dom_items.append(item)
            dom_sales += sales
            if cost is not None:
                dom_cost += cost
                dom_cost_n += 1
    all_sales = sum(d["bz_sales"] for d in detail)
    return {
        "os_items": os_items,
        "dom_items": dom_items,
        "os_sales": os_sales if os_items else None,
        "os_cost": os_cost if os_items and os_cost_n == len(os_items) else None,
        "os_profit": os_profit if os_items and os_profit_n == len(os_items) else None,
        "dom_sales": dom_sales if dom_items else None,
        "dom_cost": dom_cost if dom_items and dom_cost_n == len(dom_items) else None,
        "region_total": _num(total_row.get("bz_sales")) if total_row else None,
        "region_total_item": total_row.get("bz_item") if total_row else "",
        "detail": detail,
        "all_sales": all_sales,
        "all_gp": all_gp if all_gp_n else None,
        "geo_hhi": (
            sum((d["bz_sales"] / all_sales) ** 2 for d in detail) if all_sales > 0 else None
        ),
        "top_share": (
            max(d["bz_sales"] for d in detail) / all_sales if all_sales > 0 else None
        ),
        "top_item": (
            max(detail, key=lambda d: d["bz_sales"])["bz_item"] if detail and all_sales > 0 else ""
        ),
    }


def _fact(book: Mapping[str, Any], period: str, api: str, field_name: str) -> float | None:
    bucket = book.get(period, {}).get(api)
    if not isinstance(bucket, Mapping):
        return None
    return _num(bucket.get(field_name))


def _os_ratio_for(book: Mapping[str, Any], period: str, den_field: str) -> dict[str, Any]:
    """某期海外占比与对账信息。"""
    rows = _mainbz_rows(book, period)
    bd = overseas_breakdown(rows)
    den = _fact(book, period, "income", den_field)
    if den is None and den_field != "total_revenue":
        den = _fact(book, period, "income", "total_revenue")
    ratio = _div(bd["os_sales"], den) if (bd["os_sales"] is not None and den) else None
    recon = None
    if bd["region_total"] is not None and den:
        recon = abs(bd["region_total"] - den) / den
    return {**bd, "den": den, "os_ratio": ratio, "recon_gap": recon}


def _dso(book: Mapping[str, Any], period: str) -> float | None:
    rec = _fact(book, period, "balancesheet", "accounts_receiv")
    notes = _fact(book, period, "balancesheet", "notes_receiv")
    rev = _fact(book, period, "income", "revenue")
    if rec is None or rev is None or rev <= 0:
        return None
    return (rec + (notes or 0.0)) * 365.0 / rev


def _cash_ratio(book: Mapping[str, Any], period: str) -> float | None:
    cash = _fact(book, period, "cashflow", "c_fr_sale_sg")
    rev = _fact(book, period, "income", "revenue")
    return _div(cash, rev)


def _ib_breakdown(book: Mapping[str, Any], period: str) -> dict[str, Any]:
    def g(name: str) -> float | None:
        return _fact(book, period, "balancesheet", name)

    st_borr = g("st_borr") or 0.0
    lt_borr = g("lt_borr") or 0.0
    bond = g("bond_payable") or 0.0
    st_bond = g("st_bonds_payable") or 0.0
    due1y = g("non_cur_liab_due_1y") or 0.0
    lease = g("lease_liab") or 0.0
    present = any(g(n) is not None for n in (
        "st_borr", "lt_borr", "bond_payable", "st_bonds_payable", "non_cur_liab_due_1y", "lease_liab"
    ))
    ib = st_borr + lt_borr + bond + st_bond + due1y + lease
    st_ib = st_borr + st_bond + due1y
    return {
        "present": present, "ib": ib if present else None, "st_ib": st_ib,
        "st_borr": st_borr, "lt_borr": lt_borr, "bond_payable": bond,
        "st_bonds_payable": st_bond, "non_cur_liab_due_1y": due1y,
        "lease_liab": lease, "ib_ex_lease": (ib - lease) if present else None,
    }


def _consolidation_suspect(book: Mapping[str, Any], period: str, prev: str) -> dict[str, Any]:
    """商誉增量判「含并表」（A11/O04 的代理）：Δgw/总资产>5% 或 Δgw/Δos_revenue>50%。"""
    gw0 = _fact(book, period, "balancesheet", "goodwill")
    gw1 = _fact(book, prev, "balancesheet", "goodwill")
    ta0 = _fact(book, period, "balancesheet", "total_assets")
    if gw0 is None or gw1 is None or not ta0:
        return {"known": False, "suspect": False}
    dgw = gw0 - gw1
    r1 = dgw / ta0 if dgw > 0 else 0.0
    os0 = overseas_breakdown(_mainbz_rows(book, period))["os_sales"]
    os1 = overseas_breakdown(_mainbz_rows(book, prev))["os_sales"]
    r2 = None
    if dgw > 0 and os0 is not None and os1 is not None and (os0 - os1) > 0:
        r2 = dgw / (os0 - os1)
    suspect = r1 > 0.05 or (r2 is not None and r2 > 0.50)
    return {"known": True, "suspect": suspect, "dgw": dgw, "r_assets": r1, "r_os": r2}


@dataclass
class EvalOutcome:
    ts_code: str
    end_date: str
    params: dict[str, str]
    params_key: str
    evaluated_at: str
    items: list[dict[str, Any]]
    pool: str = ""
    gate: dict[str, Any] = field(default_factory=dict)
    notes: tuple[str, ...] = ()

    def results(self) -> dict[str, str]:
        return {r["item_code"]: r["result"] for r in self.items}

    def by_code(self) -> dict[str, dict[str, Any]]:
        return {r["item_code"]: r for r in self.items}

    @property
    def pool_label(self) -> str:
        return POOL_LABELS.get(self.pool, "未定")


def derive_pool(results: Mapping[str, str]) -> tuple[str, dict[str, Any]]:
    """G1 规则式分池（不加权）：``(池别 key, 闸门信息)``。

    * 任一 P0 为 ``veto`` → ``excluded``（自动路径不会产生，留给人工证据确证）；
    * 任一 P1 为 ``fail`` → ``watch``；
    * 任一 P0/P1 为 ``pending`` / ``na`` / 缺失 → ``insufficient``；
    * 全 pass → ``core``。
    """
    if any(results.get(c) == "veto" for c in P0_CODES):
        gate = {"closed": False, "gate_fail_at": "P0 否决", "gate_pending_at": ""}
        return "excluded", gate
    p1_fail = [c for c in P1_CODES if results.get(c) == "fail"]
    if p1_fail:
        gate = {"closed": False, "gate_fail_at": GATE_ORDER_CODE.get(p1_fail[0], p1_fail[0]),
                "gate_pending_at": ""}
        return "watch", gate
    pending: list[str] = []
    for c in P0_CODES + P1_CODES:
        if c == "Q07_GATE":
            continue
        if results.get(c) not in ("pass",):
            pending.append(c)
    if pending:
        gate = {"closed": False, "gate_fail_at": "",
                "gate_pending_at": GATE_ORDER_CODE.get(pending[0], pending[0])}
        return "insufficient", gate
    return "core", {"closed": True, "gate_fail_at": "", "gate_pending_at": ""}


GATE_ORDER_CODE: dict[str, str] = {
    code: gate for gate, codes in GATE_ORDER for code in codes
}


def _base_reason(*parts: str) -> str:
    return _cut("；".join(p for p in parts if p), MAX_REASON)


def evaluate_from_facts(
    ts_code: str,
    end_date: str,
    book: Mapping[str, Any],
    *,
    params: Any = None,
    median: Mapping[str, Any] | None = None,
    evaluated_at: str = "",
    evidence_count: int = 0,
) -> EvalOutcome:
    """纯函数：给定事实表 (+ 行业 median) → 22 项评估结果与池别。

    ``book`` 为 ``load_facts`` 的返回（``{period: {"income": {...}, ...}}``）；
    ``median`` 为 ``ensure_ind_median`` 的返回（``median/n/ind_level/ind_code/...``）。
    非年报期 → 全部 ``na``（A10）。任何 ``veto`` 都不会在自动路径产生。
    """
    code6 = normalize_ts_code(ts_code) or str(ts_code or "").strip()
    try:
        end_iso = rp.to_iso(end_date)
    except ValueError as exc:
        raise PeriodEvalError(f"报告期格式无效：{end_date!r}") from exc
    clean = ps.normalize_params(params)
    pkey = params_key_of(clean)
    stamp = evaluated_at or _now_text()
    periods = eval_periods(end_iso)
    fy0, fy1, fy2 = periods[0], periods[1], periods[2]

    def blank(spec: ItemSpec, reason: str, **kw: Any) -> dict[str, Any]:
        return _make_item(spec, "na", reason, ts_code=code6, end_date=end_iso,
                          params_key=pkey, evaluated_at=stamp, **kw)

    if not is_fy(end_iso):
        items = [
            blank(s, f"非年报期（{end_iso}）：阶段二只评估年报（A10 只用年报）")
            for s in ITEM_SPECS
        ]
        return EvalOutcome(ts_code=code6, end_date=end_iso, params=clean, params_key=pkey,
                           evaluated_at=stamp, items=items, pool="",
                           gate={"closed": False, "gate_fail_at": "", "gate_pending_at": ""},
                           notes=("非年报期，未产生评估结论",))

    built: dict[str, dict[str, Any]] = {}

    def add(spec: ItemSpec, result: str, reason: str, **kw: Any) -> dict[str, Any]:
        item = _make_item(spec, result, reason, ts_code=code6, end_date=end_iso,
                          params_key=pkey, evaluated_at=stamp, **kw)
        built[spec.code] = item
        return item

    has0 = bool(book.get(fy0))

    # ---------- T01 真实性·证据等级（L3，永远 pending）
    ev = max(0, int(evidence_count or 0))
    add(ITEM_BY_CODE["T01_TRUTH"], "pending",
        f"证据覆盖 {ev}/5 类，证据等级须人工核对（L3）；pending 不得升 pass",
        value_num=float(ev), value_json={"evidence_count": ev, "of": 5})

    # ---------- T02 自循环红旗 R1..R7（R8 人工）
    os0 = _os_ratio_for(book, fy0, clean["os_den"])
    os1 = _os_ratio_for(book, fy1, clean["os_den"])
    rules: dict[str, dict[str, Any]] = {}

    def rule(name: str, hit: bool | None, value: Any, note: str = "") -> None:
        rules[name] = {"hit": hit, "value": value, **({"note": note} if note else {})}

    if has0:
        dso0, dso1 = _dso(book, fy0), _dso(book, fy1)
        rule("R1_DSO", (dso0 is not None and dso1 is not None and dso0 > 120 and (dso0 - dso1) >= 30),
             {"FY": dso0, "FY1": dso1}, "DSO>120 且同比+30 天")
        cr0, cr1 = _cash_ratio(book, fy0), _cash_ratio(book, fy1)
        rule("R2_CR", (cr0 is not None and cr1 is not None and cr0 < 0.85 and cr1 < 0.85),
             {"FY": cr0, "FY1": cr1}, "收现比<0.85 连续两年")
        d_os = (os0["os_ratio"] - os1["os_ratio"]) if (os0["os_ratio"] is not None and os1["os_ratio"] is not None) else None
        gw0 = _fact(book, fy0, "balancesheet", "goodwill")
        gw1 = _fact(book, fy1, "balancesheet", "goodwill")
        d_gw = (gw0 - gw1) if (gw0 is not None and gw1 is not None) else None
        rule("R3_OSJUMP", (d_os is not None and d_os > 0.15 and d_gw is not None and d_gw > 0),
             {"d_os_ratio": _round(d_os), "d_goodwill": d_gw}, "海外占比跃升>15pp 且商誉增加")
        gm_os = _div(os0["os_sales"] - os0["os_cost"], os0["os_sales"]) if (os0["os_sales"] and os0["os_cost"] is not None) else None
        gm_dom = _div(os0["dom_sales"] - os0["dom_cost"], os0["dom_sales"]) if (os0["dom_sales"] and os0["dom_cost"] is not None) else None
        rule("R4_GMGAP", (gm_os is not None and gm_dom is not None and (gm_os - gm_dom) > 0.20),
             {"gm_os": _round(gm_os), "gm_dom": _round(gm_dom)}, "海外毛利率高 20pp")
        oth0, oth1 = _fact(book, fy0, "balancesheet", "oth_receiv"), _fact(book, fy1, "balancesheet", "oth_receiv")
        ta0 = _fact(book, fy0, "balancesheet", "total_assets")
        g_oth = (oth0 / oth1 - 1) if (oth0 is not None and oth1 and oth1 > 0) else None
        ratio_oth = _div(oth0, ta0)
        rule("R5_OTHREC", (g_oth is not None and ratio_oth is not None and g_oth > 0.50 and ratio_oth > 0.02),
             {"g": _round(g_oth), "ratio": _round(ratio_oth)}, "其他应收增>50% 且/总资产>2%")
        ni0 = _fact(book, fy0, "income", "n_income")
        ni_attr0 = _fact(book, fy0, "income", "n_income_attr_p")
        pa = _div(ni_attr0, ni0) if (ni0 is not None and ni0 > 0) else None
        mi0 = _fact(book, fy0, "balancesheet", "minority_int")
        eq_p = _fact(book, fy0, "balancesheet", "total_hldr_eqy_exc_min_int")
        ms = _div(mi0, (eq_p + mi0)) if (mi0 is not None and eq_p is not None and (eq_p + mi0) > 0) else None
        rule("R6_ATTR", ((pa is not None and pa < 0.70) or (ms is not None and ms > 0.30)),
             {"profit_attr": _round(pa), "minority_share": _round(ms)}, "归母<70% 或 少数股东>30%")
        ib0 = _ib_breakdown(book, fy0)
        ib1 = _ib_breakdown(book, fy1)
        div0 = _fact(book, fy0, "dividend", "cash_div_tax")
        d_ib = (ib0["ib"] - ib1["ib"]) if (ib0["ib"] is not None and ib1["ib"] is not None) else None
        ib_ratio = _div(ib0["ib"], ta0)
        rule("R7_DEBTDIV", (d_ib is not None and d_ib > 0 and ib_ratio is not None and ib_ratio > 0.30
                            and div0 is not None and div0 > 0),
             {"d_ib": d_ib, "ib_ratio": _round(ib_ratio), "cash_div_tax": div0}, "有息负债增且高分红")
    else:
        for name in ("R1_DSO", "R2_CR", "R3_OSJUMP", "R4_GMGAP", "R5_OTHREC", "R6_ATTR", "R7_DEBTDIV"):
            rule(name, None, None, "未取数")
    hits = [k for k, v in rules.items() if v.get("hit") is True]
    unknown = [k for k, v in rules.items() if v.get("hit") is None]
    if not has0:
        add(ITEM_BY_CODE["T02_SELFLOOP"], "pending",
            "未取数：财务事实缺失，无法计算红旗（先运行数值评估取数）",
            value_json={"rules": rules})
    else:
        reason = (f"红旗 {len(hits)} 条：{'、'.join(h.split('_')[0] for h in hits)}（须人工确认）"
                  if hits else "未命中红旗（不构成反证，不给 pass）")
        if unknown:
            reason += f"；{len(unknown)} 条缺字段未判"
        reason += "；R8 主体错配须人工"
        add(ITEM_BY_CODE["T02_SELFLOOP"], "pending", reason, value_num=float(len(hits)),
            value_json={"rules": rules, "SL": len(hits), "unknown": unknown})

    # ---------- T03 受益权·利润归属
    ni0 = _fact(book, fy0, "income", "n_income")
    ni_attr0 = _fact(book, fy0, "income", "n_income_attr_p")
    mi0 = _fact(book, fy0, "balancesheet", "minority_int")
    eq_p = _fact(book, fy0, "balancesheet", "total_hldr_eqy_exc_min_int")
    if ni0 is None and ni_attr0 is None:
        add(ITEM_BY_CODE["T03_ATTR"], "pending", "缺利润表字段（未取数）")
    elif ni0 is not None and ni0 <= 0:
        add(ITEM_BY_CODE["T03_ATTR"], "na", "亏损年：profit_attr 不适用（A18）",
            value_json={"n_income": ni0, "n_income_attr_p": ni_attr0,
                        "minority_share": _round(_div(mi0, (eq_p + mi0)) if (mi0 is not None and eq_p is not None and (eq_p + mi0) > 0) else None)})
    else:
        pa = _div(ni_attr0, ni0)
        ms = _div(mi0, (eq_p + mi0)) if (mi0 is not None and eq_p is not None and (eq_p + mi0) > 0) else None
        red = (pa is not None and pa < 0.70) or (ms is not None and ms > 0.30)
        reason = (f"归母占净利 {_fmt_pct(pa)}；少数股东权益占比 {_fmt_pct(ms)}；"
                  + ("红旗：须人工确认受益权" if red else "未见红旗（证据仍需人工）"))
        add(ITEM_BY_CODE["T03_ATTR"], "pending" if red else "pass", reason,
            value_num=_round(pa), value_json={"profit_attr": _round(pa), "minority_share": _round(ms),
                                              "red_flag": red})

    # ---------- T04 现金回流分层（L4，永远 pending）
    add(ITEM_BY_CODE["T04_FLOW"], "pending",
        "现金回流分层须人工（L4）；分红代理见 O01；母公司报表 report_type=6 可查（未纳入自动判定）")

    # ---------- T05 融资风险
    if has0:
        ta0 = _fact(book, fy0, "balancesheet", "total_assets")
        money0 = _fact(book, fy0, "balancesheet", "money_cap")
        ib0 = _ib_breakdown(book, fy0)
        ib1 = _ib_breakdown(book, fy1)
        st_ib = ib0["st_ib"]
        cash_st = _div(money0, st_ib) if st_ib > 0 else None
        ebit0 = _fact(book, fy0, "income", "ebit")
        int_exp = _fact(book, fy0, "income", "fin_exp_int_exp")
        int_cover = _div(ebit0, int_exp) if (int_exp is not None and int_exp > 0) else None
        borrow_in = _fact(book, fy0, "cashflow", "c_recp_borrow")
        borrow_out = _fact(book, fy0, "cashflow", "c_prepay_amt_borr")
        borrow_roll = _div(borrow_out, borrow_in) if (borrow_in is not None and borrow_in > 0) else None
        capex0 = _fact(book, fy0, "cashflow", "c_pay_acq_const_fiolta")
        d_ib = (ib0["ib"] - ib1["ib"]) if (ib0["ib"] is not None and ib1["ib"] is not None) else None
        fin_dep = _div(d_ib, capex0) if (d_ib is not None and d_ib > 0 and capex0 and capex0 > 0) else None
        flags: list[str] = []
        if cash_st is not None and cash_st < 0.5:
            flags.append(f"CASH_ST={cash_st:.2f}<0.5")
        if int_cover is not None and int_cover < 3:
            flags.append(f"IntCover={int_cover:.2f}<3")
        if borrow_roll is not None and borrow_roll > 0.5:
            flags.append(f"BorrowRoll={borrow_roll:.2f}>0.5")
        if fin_dep is not None and d_ib and d_ib > 0 and fin_dep > 0.8:
            flags.append(f"融资依赖={fin_dep:.2f}>0.8")
        known_any = any(v is not None for v in (cash_st, int_cover, borrow_roll, fin_dep))
        reason = (("红旗：" + "、".join(flags) + "（须人工确认）") if flags else
                  ("未见红旗：" if known_any else "缺有息负债/利息字段（未取数或字段为空）：") +
                  f"CASH_ST={_fmt(cash_st)} IntCover={_fmt(int_cover)} BorrowRoll={_fmt(borrow_roll)}")
        add(ITEM_BY_CODE["T05_FINRISK"], "pending" if (flags or not known_any) else "pass",
            reason, value_json={
                "CASH_ST": _round(cash_st), "IntCover": _round(int_cover),
                "BorrowRoll": _round(borrow_roll), "fin_dep": _round(fin_dep),
                "d_ib": d_ib, "st_ib": st_ib, "money_cap": money0, "flags": flags,
            })
    else:
        add(ITEM_BY_CODE["T05_FINRISK"], "pending", "未取数：缺财务事实")

    # ---------- F01 海外营收·连续两年>40%
    if not has0:
        f01 = add(ITEM_BY_CODE["F01_OS40"], "pending", "未取数：缺财务事实")
    else:
        r0, r1 = os0["os_ratio"], os1["os_ratio"]
        missing = []
        if r0 is None:
            missing.append("FY")
        if r1 is None:
            missing.append("FY-1")
        cons0 = _consolidation_suspect(book, fy0, fy1)
        cons1 = _consolidation_suspect(book, fy1, fy2)
        reasons = []
        susp = any(c.get("suspect") for c in (cons0, cons1))
        recon_bad = any(x.get("recon_gap") is not None and x["recon_gap"] > 0.05 for x in (os0, os1))
        if missing:
            res, reason = "pending", f"分部数据缺失：{'、'.join(missing)}（A4 缺失不判）"
        elif recon_bad:
            res, reason = "pending", (f"对账差异>5%：FY {_fmt_pct(os0['recon_gap'])} / "
                                      f"FY-1 {_fmt_pct(os1['recon_gap'])}")
        elif susp:
            res, reason = "pending", "含并表年（商誉增量代理，A11）不计连续性，须人工核对"
        else:
            ok = r0 > OS_THRESHOLD and r1 > OS_THRESHOLD
            res = "pass" if ok else "fail"
            reason = f"海外占比 FY {_fmt_pct(r0)} / FY-1 {_fmt_pct(r1)}（阈值>40%）"
        f01 = add(ITEM_BY_CODE["F01_OS40"], res, reason, value_num=_round(r0), value_json={
            "os_ratio_FY": _round(r0), "os_ratio_FY1": _round(r1),
            "den_field": clean["os_den"], "den_FY": os0["den"], "den_FY1": os1["den"],
            "os_sales_FY": os0["os_sales"], "os_sales_FY1": os1["os_sales"],
            "os_items_FY": os0["os_items"], "region_total_FY": os0["region_total"],
            "recon_gap_FY": _round(os0["recon_gap"]), "recon_gap_FY1": _round(os1["recon_gap"]),
            "consolidation_suspect": susp,
        }, inputs=[
            {"api": "fina_mainbz", "field": "bz_sales", "end_date": fy0, "bz_type": MAINBZ_TYPE, "unit": "元"},
            {"api": "fina_mainbz", "field": "bz_sales", "end_date": fy1, "bz_type": MAINBZ_TYPE, "unit": "元"},
            {"api": "income", "field": clean["os_den"], "end_date": fy0, "report_type": "1", "unit": "元"},
        ])

    # ---------- F02 海外利润占比 / 毛利差
    if not has0:
        add(ITEM_BY_CODE["F02_OSPROFIT"], "pending", "未取数：缺财务事实")
    else:
        bd = os0
        if bd["os_sales"] is None or bd["os_cost"] is None:
            add(ITEM_BY_CODE["F02_OSPROFIT"], "pending",
                "bz_cost 缺失或分部无境外项（低覆盖，不判）",
                value_json={"os_items": bd["os_items"]})
        elif bd["dom_sales"] is None or bd["dom_cost"] is None:
            add(ITEM_BY_CODE["F02_OSPROFIT"], "pending",
                "境内分部/成本缺失，无法比较 GM_os 与 GM_dom",
                value_json={"os_items": bd["os_items"], "dom_items": bd["dom_items"]})
        elif bd["all_gp"] in (None, 0):
            add(ITEM_BY_CODE["F02_OSPROFIT"], "pending", "全部分部毛利合计为 0，无法算占比")
        else:
            gm_os = (bd["os_sales"] - bd["os_cost"]) / bd["os_sales"] if bd["os_sales"] else None
            gm_dom = (bd["dom_sales"] - bd["dom_cost"]) / bd["dom_sales"] if bd["dom_sales"] else None
            os_gp = bd["os_sales"] - bd["os_cost"]
            os_gp_ratio = os_gp / bd["all_gp"]
            os_ratio0 = os0["os_ratio"]
            gap = (os_gp_ratio - os_ratio0) if os_ratio0 is not None else None
            ok = (gm_os is not None and gm_dom is not None and gap is not None
                  and gm_os >= gm_dom and gap >= 0)
            reason = (f"GM_os {_fmt_pct(gm_os)} vs GM_dom {_fmt_pct(gm_dom)}；"
                      f"海外毛利占比 {_fmt_pct(os_gp_ratio)} vs 海外收入占比 {_fmt_pct(os_ratio0)}")
            add(ITEM_BY_CODE["F02_OSPROFIT"], "pass" if ok else "fail", reason,
                value_num=_round(os_gp_ratio), value_json={
                    "gm_os": _round(gm_os), "gm_dom": _round(gm_dom),
                    "os_gp_ratio": _round(os_gp_ratio), "os_ratio": _round(os_ratio0),
                    "profit_gap": _round(gap), "os_gp": os_gp, "all_gp": bd["all_gp"],
                    "items": bd["detail"],
                })

    # ---------- F03 产能/配额/长协证据等级（L4 + 代理展示）
    proxy: dict[str, Any] = {}
    if has0:
        rev0 = _fact(book, fy0, "income", "revenue")
        ta0 = _fact(book, fy0, "balancesheet", "total_assets")
        capex0 = _fact(book, fy0, "cashflow", "c_pay_acq_const_fiolta")
        fix0 = _fact(book, fy0, "balancesheet", "fix_assets")
        cip0 = _fact(book, fy0, "balancesheet", "cip")
        intan0 = _fact(book, fy0, "balancesheet", "intan_assets")
        fix3 = _fact(book, fy2, "balancesheet", "fix_assets")
        proxy = {
            "capex_int": _round(_div(capex0, rev0)),
            "fa_ratio": _round(_div((fix0 or 0) + (cip0 or 0), ta0) if (fix0 is not None and ta0) else None),
            "fa_g_3y": _round((fix0 / fix3 - 1) if (fix0 is not None and fix3 and fix3 > 0) else None),
            "intan_ratio": _round(_div(intan0, ta0)),
        }
    add(ITEM_BY_CODE["F03_ASSETEVID"], "pending",
        "产能/配额/长协证据等级须人工（L4）；代理指标只提示不得 pass",
        value_json=proxy)

    # ---------- Q01 负债率 vs 行业中位数
    ta0 = _fact(book, fy0, "balancesheet", "total_assets")
    tl0 = _fact(book, fy0, "balancesheet", "total_liab")
    dta = _fact(book, fy0, "fina_indicator", "debt_to_assets")
    lev = dta / 100.0 if dta is not None else None
    lev_alt = _div(tl0, ta0)
    if lev is None and lev_alt is None:
        add(ITEM_BY_CODE["Q01_LEV_IND"], "pending", "缺负债率字段（未取数）")
    elif lev is not None and lev_alt is not None and abs(lev - lev_alt) > 0.005:
        add(ITEM_BY_CODE["Q01_LEV_IND"], "pending",
            f"口径校验差 {abs(lev - lev_alt) * 100:.2f}pp（>0.5pp）不采信",
            value_json={"lev": _round(lev), "lev_alt": _round(lev_alt)})
    elif median is None or not median.get("ok") or median.get("median") is None:
        err = (median or {}).get("error") or "未物化"
        add(ITEM_BY_CODE["Q01_LEV_IND"], "pending",
            f"行业 median 不可用（{err}）：按需补齐行业分位后重评",
            value_num=_round(lev if lev is not None else lev_alt),
            value_json={"lev": _round(lev if lev is not None else lev_alt)})
    else:
        levv = lev if lev is not None else lev_alt
        # stat_ind_median 存的是 fina_indicator.debt_to_assets 原值（百分数数值）→ 统一成 ratio
        med_raw = float(median["median"])
        med = med_raw / 100.0 if med_raw > 1.0 else med_raw
        mode = clean["lev_mode"]
        if mode == "half_median":
            ok, rule_txt = levv <= 0.5 * med, "≤0.5×中位数"
        elif mode == "minus_50pp":
            ok, rule_txt = levv <= med - 0.50, "≤中位数−0.50"
        else:
            ok, rule_txt = levv < med, "<中位数"
        reason = (f"LEV {_fmt_pct(levv)} vs 行业中位 {_fmt_pct(med)}"
                  f"（n={median.get('n')}，{median.get('ind_level')}，口径 {rule_txt}）")
        add(ITEM_BY_CODE["Q01_LEV_IND"], "pass" if ok else "fail", reason,
            value_num=_round(levv), value_json={
                "lev": _round(levv), "lev_alt": _round(lev_alt), "median": _round(med),
                "n": median.get("n"), "ind_level": median.get("ind_level"),
                "ind_code": median.get("ind_code"), "lev_mode": mode,
                "p25": _round(median.get("p25")), "p75": _round(median.get("p75")),
            }, inputs=[{"api": "fina_indicator", "field": "debt_to_assets", "end_date": fy0},
                       {"api": "stat_ind_median", "field": MEDIAN_FIELD, "end_date": fy0,
                        "params_key": median_params_key(clean)}])

    # ---------- Q02 有息负债结构
    if not has0 or not _ib_breakdown(book, fy0)["present"]:
        add(ITEM_BY_CODE["Q02_IB_STRUCT"], "pending", "缺有息负债字段（未取数）")
    else:
        ibd = _ib_breakdown(book, fy0)
        ib, st_ib = ibd["ib"], ibd["st_ib"]
        st_share = _div(st_ib, ib)
        interestdebt = _fact(book, fy0, "fina_indicator", "interestdebt")
        diff = None
        diff_ex_lease = None
        if interestdebt is not None and interestdebt > 0 and ib is not None:
            diff = abs(ib - interestdebt) / interestdebt
            if ibd.get("ib_ex_lease") is not None:
                diff_ex_lease = abs(ibd["ib_ex_lease"] - interestdebt) / interestdebt
        ta0 = _fact(book, fy0, "balancesheet", "total_assets")
        tl0 = _fact(book, fy0, "balancesheet", "total_liab")
        # 含/不含租赁双列：任一 ↔ interestdebt 差 ≤5% 即视为通过互校（docs/48「租赁含/不含双列」）
        cross_bad = diff is not None and diff > 0.05 and not (diff_ex_lease is not None and diff_ex_lease <= 0.05)
        flag = st_share is not None and st_share > 0.70
        if cross_bad:
            res, reason = "pending", f"IB 与 interestdebt 差 {diff * 100:.1f}%（>5%）不采信"
        elif st_share is None:
            res, reason = "pending", "IB=0 或无有息负债，ST_share 不适用"
        else:
            res = "pending" if flag else "pass"
            reason = f"ST_share {_fmt_pct(st_share)}，IB {_fmt(ib / 1e8)} 亿，IB/总资产 {_fmt_pct(_div(ib, ta0))}"
            if flag:
                reason += "（>70% 短债依赖，红旗待核）"
        add(ITEM_BY_CODE["Q02_IB_STRUCT"], res, reason, value_num=_round(st_share),
            value_json={
                "st_share": _round(st_share), "ib": ib, "st_ib": st_ib,
                "ib_ex_lease": ibd["ib_ex_lease"], "lease_liab": ibd["lease_liab"],
                "ib_to_assets": _round(_div(ib, ta0)),
                "op_debt": (tl0 - ib) if (tl0 is not None and ib is not None) else None,
                "interestdebt": interestdebt, "diff_to_interestdebt": _round(diff),
                "diff_ex_lease": _round(diff_ex_lease),
                "flag_short_debt": flag, **{k: ibd[k] for k in (
                    "st_borr", "lt_borr", "bond_payable", "st_bonds_payable", "non_cur_liab_due_1y")},
            })

    # ---------- Q03 利息保障
    ebit0 = _fact(book, fy0, "income", "ebit")
    int_exp0 = _fact(book, fy0, "income", "fin_exp_int_exp")
    if int_exp0 is None or int_exp0 <= 0:
        add(ITEM_BY_CODE["Q03_INT_COVER"], "na", "无利息支出或字段缺失，不适用",
            value_json={"fin_exp_int_exp": int_exp0})
    else:
        base = ebit0
        basis = "ebit"
        if base is None:
            base = _fact(book, fy0, "income", "operate_profit")
            basis = "operate_profit"
        cover = _div(base, int_exp0)
        if cover is None:
            add(ITEM_BY_CODE["Q03_INT_COVER"], "pending", "缺 ebit/operate_profit，无法计算")
        else:
            reason = f"IntCover {_fmt(cover)}（{basis}÷利息费用，阈值≥3）"
            add(ITEM_BY_CODE["Q03_INT_COVER"], "pass" if cover >= 3 else "fail", reason,
                value_num=_round(cover), value_json={
                    "int_cover": _round(cover), "basis": basis,
                    "ebit": ebit0, "operate_profit": _fact(book, fy0, "income", "operate_profit"),
                    "fin_exp_int_exp": int_exp0,
                    "fina_ebit_to_interest": _fact(book, fy0, "fina_indicator", "ebit_to_interest"),
                })

    # ---------- Q04 OCF 三年连续为正
    ocfs = {p: _fact(book, p, "cashflow", "n_cashflow_act") for p in periods}
    missing_ocf = [p for p in periods if ocfs[p] is None]
    if missing_ocf:
        add(ITEM_BY_CODE["Q04_OCF_POS3"], "pending",
            f"缺 {len(missing_ocf)}/3 年 OCF（未取数或为空）",
            value_json={p: ocfs[p] for p in periods})
    else:
        all_pos = all((ocfs[p] or 0.0) > 0 for p in periods)
        reason = "三年 OCF：" + " / ".join(f"{p[:4]} {_fmt(ocfs[p] / 1e8)} 亿" for p in periods)
        add(ITEM_BY_CODE["Q04_OCF_POS3"], "pass" if all_pos else "fail", reason,
            value_num=min((ocfs[p] or 0.0) for p in periods),
            value_json={p: ocfs[p] for p in periods})

    # ---------- Q05 OCF 覆盖净利润
    cover_by_year: dict[str, Any] = {}
    ocf_adj_by_year: dict[str, Any] = {}
    missing_q05 = False
    for p in periods:
        ocf = ocfs[p]
        net = _fact(book, p, "income", clean["ocf_profit"])
        if net is None and clean["ocf_profit"] != "n_income":
            net = _fact(book, p, "income", "n_income")
        if ocf is None or net is None:
            missing_q05 = True
            cover_by_year[p] = None
            continue
        if net <= 0:
            cover_by_year[p] = {"cover": None, "ocf_pos": ocf > 0, "net": net}
        else:
            cover_by_year[p] = {"cover": _round(ocf / net), "ocf_pos": ocf > 0, "net": net}
        # OCF_adj：扣营运资本增量（取 incr_oper_payable 与 Δcontract_liab 较大者，避免重复扣）
        decr_inv = _fact(book, p, "cashflow", "decr_inventories")
        incr_pay = _fact(book, p, "cashflow", "incr_oper_payable")
        decr_pay = _fact(book, p, "cashflow", "decr_oper_payable")
        cl_p = _fact(book, p, "balancesheet", "contract_liab")
        idx = periods.index(p)
        cl_prev = _fact(book, periods[idx + 1], "balancesheet", "contract_liab") if idx + 1 < len(periods) else None
        d_cl = (cl_p - cl_prev) if (cl_p is not None and cl_prev is not None) else None
        if None not in (decr_inv, incr_pay, decr_pay) and ocf > 0:
            pay_add = max(incr_pay, d_cl if d_cl is not None else incr_pay)
            wc = decr_inv + pay_add - decr_pay
            ocf_adj = ocf - wc
            ocf_adj_by_year[p] = {"ocf_adj": ocf_adj, "wc_share": _round(wc / abs(ocf))}
        else:
            ocf_adj_by_year[p] = None
    if missing_q05:
        add(ITEM_BY_CODE["Q05_OCF_COVER"], "pending",
            "缺 OCF 或净利润年度数据（未取数）",
            value_json={"cover": cover_by_year})
    else:
        if clean["ocf_cover"] == "cumulative":
            tot_ocf = sum(ocfs[p] or 0.0 for p in periods)
            tot_net = sum((cover_by_year[p]["net"] or 0.0) for p in periods)
            ok = tot_net > 0 and tot_ocf / tot_net >= 1.0
            reason = (f"三年累计 COVER {_fmt(_div(tot_ocf, tot_net))}（"
                      f"{_fmt(tot_ocf / 1e8)} 亿÷{_fmt(tot_net / 1e8)} 亿）")
            primary = _round(_div(tot_ocf, tot_net))
        else:
            fails: list[str] = []
            for p in periods:
                info = cover_by_year[p]
                if info["net"] <= 0:
                    if not info["ocf_pos"]:
                        fails.append(f"{p[:4]} 亏损且 OCF≤0")
                elif info["cover"] is None or info["cover"] < 1.0:
                    fails.append(f"{p[:4]} COVER={_fmt(info['cover'])}")
            ok = not fails
            reason = ("逐年 COVER：" + " / ".join(
                f"{p[:4]} {('净利≤0→OCF' + ('+' if cover_by_year[p]['ocf_pos'] else '-')) if cover_by_year[p]['net'] <= 0 else _fmt(cover_by_year[p]['cover'])}"
                for p in periods
            ) + ("；未过：" + "、".join(fails) if fails else ""))
            primary = cover_by_year[fy0]["cover"] if isinstance(cover_by_year[fy0], dict) else None
        tot_ocf = sum(ocfs[p] or 0.0 for p in periods)
        nets = [_fact(book, p, "income", clean["ocf_profit"]) or _fact(book, p, "income", "n_income") or 0.0 for p in periods]
        tot_net = sum(nets)
        add(ITEM_BY_CODE["Q05_OCF_COVER"], "pass" if ok else "fail", reason,
            value_num=primary, value_json={
                "cover": {p: (cover_by_year[p] or {}).get("cover") for p in periods},
                "cover_3y": _round(_div(tot_ocf, tot_net)) if tot_net > 0 else None,
                "ocf_adj": {p: (ocf_adj_by_year[p] or {}) for p in periods},
                "ocf_cover_mode": clean["ocf_cover"], "ocf_profit": clean["ocf_profit"],
            })

    # ---------- Q06 FCF 三年
    fcf_by_year: dict[str, Any] = {}
    missing_fcf = False
    for p in periods:
        ocf = ocfs[p]
        capex = _fact(book, p, "cashflow", "c_pay_acq_const_fiolta")
        if ocf is None or capex is None:
            missing_fcf = True
            fcf_by_year[p] = None
            continue
        fcf_by_year[p] = {
            "fcf": ocf - capex,
            "free_cashflow_field": _fact(book, p, "cashflow", "free_cashflow"),
        }
    if missing_fcf:
        add(ITEM_BY_CODE["Q06_FCF3"], "pending", "缺 OCF 或购建长期资产字段（未取数）",
            value_json={"fcf": fcf_by_year})
    else:
        sum_fcf = sum(v["fcf"] for v in fcf_by_year.values() if v)
        sum_attr = sum((_fact(book, p, "income", "n_income_attr_p") or 0.0) for p in periods)
        conv = _div(sum_fcf, sum_attr) if sum_attr > 0 else None
        ok = sum_fcf >= 0
        reason = ("三年 FCF 合计 " + _fmt(sum_fcf / 1e8) + " 亿（"
                  + " / ".join(f"{p[:4]} {_fmt((fcf_by_year[p]['fcf']) / 1e8)}" for p in periods)
                  + f"）；FCF_conv {_fmt(conv)}")
        add(ITEM_BY_CODE["Q06_FCF3"], "pass" if ok else "fail", reason,
            value_num=sum_fcf, value_json={
                "sum_fcf": sum_fcf, "fcf_conv": _round(conv),
                "fcf": {p: (fcf_by_year[p] or {}) for p in periods},
                "fcf_def": "ocf_minus_capex",
            })

    # ---------- O01 分红连续性与支付率
    div_years: list[dict[str, Any]] = []
    for p in periods:
        cd = _fact(book, p, "dividend", "cash_div_tax")
        bs = _fact(book, p, "dividend", "base_share")
        div_years.append({"end_date": p, "cash_div_tax": cd, "base_share": bs})
    known_div = [d for d in div_years if d["cash_div_tax"] is not None]
    if not known_div:
        add(ITEM_BY_CODE["O01_DIV"], "pending", "未取到分红数据（未取数）")
    else:
        streak = 0
        for d in div_years:
            if d["cash_div_tax"] is not None and d["cash_div_tax"] > 0:
                streak += 1
            else:
                break
        d0 = div_years[0]
        total_div = None
        if d0["cash_div_tax"] is not None and d0["base_share"] is not None:
            total_div = d0["cash_div_tax"] * d0["base_share"] * 10000.0
        attr0 = _fact(book, fy0, "income", "n_income_attr_p")
        payout = _div(total_div, attr0) if (total_div is not None and attr0 and attr0 > 0) else None
        ok = streak >= 3 and payout is not None and payout >= 0.30
        reason = (f"连续分红 {streak} 年；payout {_fmt_pct(payout)}（cash_div_tax {_fmt(d0['cash_div_tax'], 4)} 元/股"
                  f" × base_share {_fmt(d0['base_share'])} 万股）；仅证明母公司有钱")
        add(ITEM_BY_CODE["O01_DIV"], "pass" if ok else "fail", reason,
            value_num=_round(payout), value_json={
                "streak": streak, "payout": _round(payout), "total_div": total_div,
                "years": div_years, "div_proc": _fact(book, fy0, "dividend", "div_proc"),
            })

    # ---------- O02 地区集中度
    if not has0:
        add(ITEM_BY_CODE["O02_CONC"], "pending", "未取数：缺财务事实")
    else:
        bd = os0
        if bd["geo_hhi"] is None or len(bd["detail"]) < 2:
            add(ITEM_BY_CODE["O02_CONC"], "pending",
                "地区分部不足 2 项，无法算集中度（客户集中度无字段不可造）",
                value_json={"detail": bd["detail"]})
        else:
            flag = bd["top_share"] is not None and bd["top_share"] > 0.50
            reason = (f"GeoHHI {_fmt(bd['geo_hhi'], 3)}；最大地区「{bd['top_item']}」"
                      f"占 {_fmt_pct(bd['top_share'])}" + ("（>50% 旗标，观察）" if flag else ""))
            add(ITEM_BY_CODE["O02_CONC"], "pending" if flag else "pass", reason,
                value_num=_round(bd["geo_hhi"]), value_json={
                    "geo_hhi": _round(bd["geo_hhi"], 4), "top_item": bd["top_item"],
                    "top_share": _round(bd["top_share"]), "flag": flag, "detail": bd["detail"],
                })

    # ---------- O03 利润质量
    dedt = _fact(book, fy0, "fina_indicator", "profit_dedt")
    attr0 = _fact(book, fy0, "income", "n_income_attr_p")
    if dedt is None or attr0 is None or attr0 <= 0:
        add(ITEM_BY_CODE["O03_PQ"], "pending",
            "缺 profit_dedt 或归母净利≤0，不适用",
            value_json={"profit_dedt": dedt, "n_income_attr_p": attr0})
    else:
        dedt_ratio = dedt / attr0
        oth = _fact(book, fy0, "income", "oth_income")
        op = _fact(book, fy0, "income", "operate_profit")
        subsidy = _div(oth, op) if (oth is not None and op and op > 0) else None
        ok = dedt_ratio >= 0.80
        reason = f"扣非占比 {_fmt_pct(dedt_ratio)}（≥80%）；补贴依赖 {_fmt_pct(subsidy)}"
        add(ITEM_BY_CODE["O03_PQ"], "pass" if ok else "fail", reason,
            value_num=_round(dedt_ratio), value_json={
                "dedt_ratio": _round(dedt_ratio), "profit_dedt": dedt,
                "subsidy_ratio": _round(subsidy),
            })

    # ---------- O04 内生 vs 并购
    if not has0:
        add(ITEM_BY_CODE["O04_ORGANIC"], "pending", "未取数：缺财务事实")
    else:
        gw0, gw1 = _fact(book, fy0, "balancesheet", "goodwill"), _fact(book, fy1, "balancesheet", "goodwill")
        ta0 = _fact(book, fy0, "balancesheet", "total_assets")
        if ta0 is None or (gw0 is None) != (gw1 is None):
            add(ITEM_BY_CODE["O04_ORGANIC"], "pending", "缺商誉或总资产字段，无法判断")
        else:
            gw0 = gw0 or 0.0
            gw1 = gw1 or 0.0
            dgw = gw0 - gw1
            r_assets = dgw / ta0 if dgw > 0 else 0.0
            os0_s, os1_s = os0["os_sales"], os1["os_sales"]
            r_os = (dgw / (os0_s - os1_s)) if (dgw > 0 and os0_s is not None and os1_s is not None and (os0_s - os1_s) > 0) else None
            suspect = r_assets > 0.05 or (r_os is not None and r_os > 0.50)
            reason = (f"Δ商誉 {_fmt(dgw / 1e8)} 亿；/总资产 {_fmt_pct(r_assets)}；"
                      f"/Δ海外收入 {_fmt_pct(r_os)}" + ("（并表嫌疑）" if suspect else ""))
            add(ITEM_BY_CODE["O04_ORGANIC"], "fail" if suspect else "pass", reason,
                value_num=_round(r_assets), value_json={
                    "goodwill_FY": gw0, "goodwill_FY1": gw1, "delta_goodwill": dgw,
                    "r_assets": _round(r_assets), "r_os": _round(r_os), "suspect": suspect,
                })

    # ---------- O05 商业模式（L4）
    mode_hint: dict[str, Any] = {}
    if has0:
        osr = os0["os_ratio"]
        capex_i = proxy.get("capex_int")
        fa_g = proxy.get("fa_g_3y")
        intan_r = proxy.get("intan_ratio")
        cands: list[str] = []
        if osr is not None and osr >= OS_THRESHOLD:
            if capex_i is not None and capex_i < 0.08 and fa_g is not None and fa_g < 0.20:
                cands.append("EXPORT_cand")
            if (capex_i is not None and capex_i >= 0.15) or (fa_g is not None and fa_g >= 0.50):
                cands.append("LOCAL_CAP_cand")
        if intan_r is not None and intan_r >= 0.10:
            cands.append("QUOTA_cand")
        mode_hint = {"os_ratio": _round(osr), "capex_int": capex_i, "fa_g_3y": fa_g,
                     "intan_ratio": intan_r, "candidates": cands}
    add(ITEM_BY_CODE["O05_MODE"], "pending",
        "商业模式须人工判定（L4）；候选标签只提示：" + ("、".join(mode_hint.get("candidates") or []) or "无"),
        value_json=mode_hint)

    # ---------- O06 压力情景（假设情景，只展示）
    if not has0:
        add(ITEM_BY_CODE["O06_STRESS"], "pending", "未取数：缺财务事实")
    else:
        bd0 = os0
        rev = _fact(book, fy0, "income", "revenue")
        ocf0 = ocfs[fy0]
        money0 = _fact(book, fy0, "balancesheet", "money_cap")
        st_ib = _ib_breakdown(book, fy0)["st_ib"]
        os_rev = bd0["os_sales"]
        dom_rev = bd0["dom_sales"]
        if None in (rev, ocf0, money0, os_rev, dom_rev) or not rev or st_ib <= 0 or os_rev is None or dom_rev is None:
            add(ITEM_BY_CODE["O06_STRESS"], "na",
                "缺分部收入 / OCF / 货币资金 / 短期有息负债，情景不适用",
                value_json={"os_rev": os_rev, "dom_rev": dom_rev, "st_ib": st_ib})
        else:
            scen = {}
            for label, p_dom, p_os in (("mild", 0.20, 0.10), ("severe", 0.30, 0.20)):
                rev_scen = os_rev * (1 - p_os) + dom_rev * (1 - p_dom)
                ocf_scen = ocf0 * rev_scen / rev
                cover = (money0 + ocf_scen) / st_ib
                scen[label] = {
                    "p_dom": p_dom, "p_os": p_os, "rev_scen": rev_scen,
                    "ocf_scen": ocf_scen, "cover_scen": _round(cover),
                }
            worst = min(v["cover_scen"] for v in scen.values())
            ok = worst >= 1.0
            add(ITEM_BY_CODE["O06_STRESS"], "pass" if ok else "fail",
                f"假设情景（非原文）：温和 Cover_scen={scen['mild']['cover_scen']}；"
                f"严峻 {scen['severe']['cover_scen']}（阈值≥1；h_os 未计入）",
                value_num=_round(worst), value_json=scen,
                note="参数 p_dom/p_os 为【建议·未回测】假设，不入池判定以外用途，UI 须标「假设」")

    # ---------- O07 降级触发与时效
    trig: dict[str, Any] = {}
    if has0:
        covers = [_div(ocfs[p], _fact(book, p, "income", "n_income")) for p in periods]
        nn = [x for x in covers if x is not None]
        if len(nn) >= 2:
            trig["OCF_below_net_2y"] = all(x < 1 for x in nn[:2])
        cr_list = [_cash_ratio(book, p) for p in periods]
        trig["CR_below_085"] = cr_list[0] is not None and cr_list[0] < 0.85
    add(ITEM_BY_CODE["O07_DEGRADE"], "pending",
        "事件型降级须人工；时效型（证据超 12 月 stale）待证据日期落档后启用（L3）",
        value_json=trig)

    # ---------- Q07 五者闭环闸门（依赖上游 F01/F02/F03 + CR/NCR）
    f01_res = built["F01_OS40"]["result"]
    f02_res = built["F02_OSPROFIT"]["result"]
    f03_res = built["F03_ASSETEVID"]["result"]
    cr_val = _cash_ratio(book, fy0) if has0 else None
    ncr_val = _div(ocfs[fy0], _fact(book, fy0, "income", clean["ocf_profit"])) if has0 else None
    parts: dict[str, bool | None] = {
        "F01": True if f01_res == "pass" else (False if f01_res == "fail" else None),
        "F02": True if f02_res == "pass" else (False if f02_res == "fail" else None),
        "F03": True if f03_res == "pass" else (False if f03_res == "fail" else None),
        "CR": (cr_val >= 0.85) if cr_val is not None else None,
        "NCR": (ncr_val >= 1.0) if (ncr_val is not None and _fact(book, fy0, "income", clean["ocf_profit"]) is not None and (_fact(book, fy0, "income", clean["ocf_profit"]) or 0) > 0) else (False if (ncr_val is not None) else None),
    }
    false_parts = [k for k, v in parts.items() if v is False]
    none_parts = [k for k, v in parts.items() if v is None]
    if false_parts:
        q07_res = "fail"
        q07_reason = f"闭环未通过：{'、'.join(false_parts)}=False" + (f"；待核 {'、'.join(none_parts)}" if none_parts else "")
    elif none_parts:
        q07_res = "pending"
        q07_reason = f"闭环待核：{'、'.join(none_parts)} 无结论"
    else:
        q07_res = "pass"
        q07_reason = "五者闭环：F01∧F02∧F03∧CR≥0.85∧NCR≥1 全成立"
    add(ITEM_BY_CODE["Q07_GATE"], q07_res, q07_reason,
        value_json={"parts": parts, "CR": _round(cr_val), "NCR": _round(ncr_val),
                    "F01": f01_res, "F02": f02_res, "F03": f03_res})

    # 按 ITEM_SPECS 顺序输出，并算池 / 闸门
    items = [built[s.code] for s in ITEM_SPECS]
    results = {it["item_code"]: it["result"] for it in items}
    pool, gate = derive_pool(results)
    return EvalOutcome(ts_code=code6, end_date=end_iso, params=clean, params_key=pkey,
                       evaluated_at=stamp, items=items, pool=pool, gate=gate)


def _round(value: Any, digits: int = 4) -> float | None:
    num = _num(value)
    if num is None:
        return None
    return round(num, digits)


def _make_item(
    spec: ItemSpec, result: str, reason: str, *, ts_code: str, end_date: str,
    params_key: str, evaluated_at: str, **kw: Any,
) -> dict[str, Any]:
    """组装 ``period_eval_item`` 一行的 28 字段（``value_json`` 接受 dict/list）。"""
    if result not in RESULTS:
        raise PeriodEvalError(f"非法 result：{result!r}")
    if result == "veto" and not spec.can_veto:
        raise PeriodEvalError(f"{spec.code} 不允许自动 veto（can_veto=0）")
    value_json = kw.get("value_json", {})
    value_text = kw.get("value_text", "")
    vj_text = value_json if isinstance(value_json, str) else json.dumps(value_json or {}, ensure_ascii=False)
    vt_text = value_text if isinstance(value_text, str) else json.dumps(value_text, ensure_ascii=False)
    return {
        "ts_code": ts_code,
        "end_date": end_date,
        "item_code": spec.code,
        "item_name": spec.name,
        "dimension": spec.dimension,
        "result": result,
        "result_reason": _cut(reason, MAX_REASON),
        "formula_or_rule": spec.formula_or_rule,
        "threshold": spec.threshold,
        "unit": spec.unit,
        "period_basis": spec.period_basis,
        "inputs_json": json.dumps(kw.get("inputs") or [], ensure_ascii=False),
        "value_num": kw.get("value_num"),
        "value_json": vj_text,
        "value_text": _cut(vt_text, MAX_VALUE_TEXT),
        "data_source": spec.data_source,
        "priority": spec.priority,
        "auto_level": spec.auto_level,
        "can_veto": int(spec.can_veto),
        "estimated": int(kw.get("estimated") or 0),
        "formula_version": EVAL_VERSION,
        "params_key": params_key,
        "scope": spec.scope,
        "evidence_json": "[]",
        "evidence_at": kw.get("evidence_at", ""),
        "evaluated_at": evaluated_at,
        "evaluator": "auto",
        "note": _cut(kw.get("note", ""), MAX_NOTE),
        "updated_at": evaluated_at,
    }


# ---------------------------------------------------------------- 落库 / 读取 / 格式化
_EVAL_COLS: tuple[str, ...] = (
    "ts_code", "end_date", "item_code", "item_name", "dimension", "result",
    "result_reason", "formula_or_rule", "threshold", "unit", "period_basis",
    "inputs_json", "value_num", "value_json", "value_text", "data_source",
    "priority", "auto_level", "can_veto", "estimated", "formula_version",
    "params_key", "scope", "evidence_json", "evidence_at", "evaluated_at",
    "evaluator", "note", "updated_at",
)


def validate_item_row(row: Mapping[str, Any]) -> None:
    """落库前校验（docs/48 §2.1）：result 五值、veto 须 can_veto=1、reason≤200、note≤500。"""
    if row.get("result") not in RESULTS:
        raise PeriodEvalError(f"非法 result：{row.get('result')!r}")
    if row.get("result") == "veto" and not int(row.get("can_veto") or 0):
        raise PeriodEvalError(f"{row.get('item_code')} 不允许自动 veto（can_veto=0）")
    if len(str(row.get("result_reason") or "")) > MAX_REASON:
        raise PeriodEvalError("result_reason 超 200 字")
    if len(str(row.get("note") or "")) > MAX_NOTE:
        raise PeriodEvalError("note 超 500 字")


def save_eval_items(store: PeriodArchiveStore, outcome: EvalOutcome, *, log_event: bool = True) -> int:
    """整组覆盖写入 ``period_eval_item``（同一股票 × 期），并旁路记 1 条 ``eval`` 留痕。"""
    store.ensure_schema()
    if not outcome.items:
        return 0
    code = normalize_ts_code(outcome.ts_code) or outcome.ts_code
    rows = []
    for row in outcome.items:
        validate_item_row(row)
        r = dict(row)
        r["ts_code"] = code
        r["end_date"] = outcome.end_date
        rows.append(r)
    now = outcome.evaluated_at or _now_text()
    with store._tx() as conn:
        existed = conn.execute(
            "SELECT COUNT(*) FROM period_eval_item WHERE ts_code=? AND end_date=?",
            (code, outcome.end_date),
        ).fetchone()[0]
        conn.execute(
            "DELETE FROM period_eval_item WHERE ts_code=? AND end_date=?",
            (code, outcome.end_date),
        )
        conn.executemany(
            "INSERT OR REPLACE INTO period_eval_item(" + ",".join(_EVAL_COLS) + ") "
            "VALUES (" + ",".join("?" for _ in _EVAL_COLS) + ")",
            [tuple(r.get(c) for c in _EVAL_COLS) for r in rows],
        )
    if log_event:
        try:
            action = "update" if existed else "create"
            label = POOL_LABELS.get(outcome.pool, "未定")
            n_pass = sum(1 for r in rows if r["result"] == "pass")
            n_fail = sum(1 for r in rows if r["result"] == "fail")
            n_pending = sum(1 for r in rows if r["result"] == "pending")
            n_na = sum(1 for r in rows if r["result"] == "na")
            with store._tx() as conn:
                conn.execute(
                    "INSERT INTO period_item_log(at, ts_code, end_date, entity, action, target, "
                    "field, old_value, new_value, summary) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (now, code, outcome.end_date, "eval", action, "策略评估", "items", "",
                     f"{len(rows)} 项；池={label}",
                     f"{'重算' if existed else '写入'}策略评估 {len(rows)} 项（池={label}；"
                     f"通过 {n_pass} / 未过 {n_fail} / 待核 {n_pending} / 不适用 {n_na}）"),
                )
        except Exception:  # noqa: BLE001 —— 旁路审计失败只记日志，不回滚评估
            log.warning("写入策略评估留痕失败 · %s %s", code, outcome.end_date, exc_info=True)
    return len(rows)


def load_eval_items(store: PeriodArchiveStore, ts_code: str, end_date: str) -> list[dict[str, Any]]:
    """读某股票某期的评估项（按 ``ITEM_ORDER`` 排序；没有返回 ``[]``）。"""
    store.ensure_schema()
    code = normalize_ts_code(ts_code) or str(ts_code or "").strip()
    try:
        end_iso = rp.to_iso(end_date)
    except ValueError:
        return []
    with store._read() as conn:
        rows = conn.execute(
            "SELECT " + ",".join(_EVAL_COLS) + " FROM period_eval_item "
            "WHERE ts_code=? AND end_date=?", (code, end_iso),
        ).fetchall()
    out = [dict(r) for r in rows]
    order = {c: i for i, c in enumerate(ITEM_ORDER)}
    out.sort(key=lambda r: (order.get(r.get("item_code"), 999), r.get("item_code") or ""))
    return out


def format_eval_summary(items: Iterable[Mapping[str, Any]], *, title: str = "") -> str:
    """22 项 → 人读摘要（评估面板 / 提示用；纯文本）。"""
    rows = list(items)
    if not rows:
        return ""
    counts = {k: 0 for k in RESULTS}
    for r in rows:
        res = str(r.get("result") or "")
        if res in counts:
            counts[res] += 1
    head = title or "数值评估"
    head += (f" · {len(rows)} 项：通过 {counts['pass']} / 未过 {counts['fail']} / "
             f"待核 {counts['pending']} / 不适用 {counts['na']}"
             + (f" / 否决 {counts['veto']}" if counts["veto"] else ""))
    lines = [head]
    for pri in ("P0", "P1", "P2"):
        group = [r for r in rows if str(r.get("priority") or "") == pri]
        if not group:
            continue
        lines.append(f"—— {PRIORITY_LABELS.get(pri, pri)} ——")
        for r in group:
            lab = RESULT_LABELS.get(str(r.get("result") or ""), str(r.get("result") or ""))
            reason = _cut(r.get("result_reason") or "", 90)
            lines.append(f"[{r.get('item_code')}] {lab} | {reason}")
    return "\n".join(lines)


def apply_outcome_to_archive(
    store: PeriodArchiveStore, outcome: EvalOutcome, *, params: Any = None,
    write_memo_block: bool = True,
) -> dict[str, Any]:
    """把评估结果回写档案（可选）：池别 + P0 五项 → 备注头部块 + 策略标签 + 期级口径。

    只改 ``period_note`` 的 memo/tags（经 ``save_archive``，保留原结论/要点/文件/链接）
    与 ``period_memo`` 的口径行；档案不存在返回 ``{"applied": False, "reason": ...}``。
    """
    detail = store.archive(outcome.ts_code, outcome.end_date)
    if detail is None:
        return {"applied": False, "reason": "档案不存在（先建档再回写）"}
    clean = ps.normalize_params(params if params is not None else outcome.params)
    by_code = outcome.by_code()
    p0_items: dict[str, dict[str, str]] = {}
    for t_code, item_code in T_TO_ITEM.items():
        row = by_code.get(item_code)
        if row is None:
            continue
        res = str(row.get("result") or "")
        status = {"pass": "pass", "pending": "pending", "na": "na", "fail": "pending",
                  "veto": "veto"}.get(res, "")
        if not status:
            continue
        p0_items[t_code] = {"status": status, "note": str(row.get("result_reason") or "")[:ps.MAX_ITEM_NOTE]}
    block = ps.build_strategy_block(outcome.end_date, outcome.pool, p0_items) if write_memo_block else ""
    new_memo, lost = ps.merge_memo_strategy_block(detail.memo, block)
    try:
        new_tags = ps.sync_strategy_tags(detail.tags, outcome.pool, p0_items)
    except PeriodArchiveError as exc:
        return {"applied": False, "reason": str(exc)}
    store.save_archive(
        outcome.ts_code, outcome.end_date,
        conclusion=detail.conclusion, tags=new_tags, memo=new_memo,
        thesis=detail.thesis, files=list(detail.files), links=list(detail.links),
    )
    params_line = ps.build_params_line(clean)
    pm_result: dict[str, Any] = {"written": False}
    try:
        existing = store.memo_of(outcome.end_date)
        merged, pm_lost = ps.merge_period_params(existing, params_line)
        if pm_lost <= 0:
            store.set_memo(outcome.end_date, merged)
            pm_result = {"written": True, "memo_len": len(merged)}
        else:
            pm_result = {"written": False, "lost": pm_lost, "reason": "期级备注超 500 字"}
    except Exception:  # noqa: BLE001 —— 期级口径失败不影响档案回写
        log.warning("回写期级口径失败 %s %s", outcome.ts_code, outcome.end_date, exc_info=True)
    return {"applied": True, "lost": lost, "tags": new_tags, "memo_len": len(new_memo),
            "period_params": pm_result}


def evaluate_stock(
    store: PeriodArchiveStore,
    ts_code: str,
    end_date: str,
    *,
    poster: Callable[[str, dict], list[dict]] | None = None,
    params: Any = None,
    fetch_result: EvalFetchResult | None = None,
    median_info: Mapping[str, Any] | None = None,
    swmap: Any = None,
    write_archive: bool = False,
    progress: Callable[[dict[str, Any]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    now_fn: Callable[[], str] | None = None,
    ensure_median: bool = True,
) -> dict[str, Any]:
    """编排一次完整数值评估（取数 → 落事实 → median 按需物化 → 22 项 → 落项 → 可选回写）。

    返回 dict：``{"ok", "ts_code", "end_date", "pool", "gate", "items", "summary",
    "requests", "median", "errors", "evaluated_at", "fetch", "writeback"}``。
    """
    poster = poster or default_poster
    clean = ps.normalize_params(params)
    stamp = (now_fn or _now_text)()
    code6 = normalize_ts_code(ts_code) or str(ts_code or "").strip()
    if not code6:
        raise PeriodEvalError("请先选择股票")
    try:
        end_iso = rp.to_iso(end_date)
    except ValueError as exc:
        raise PeriodEvalError(f"报告期格式无效：{end_date!r}") from exc
    periods = eval_periods(end_iso)
    requests = 0
    errors: dict[str, str] = {}
    fetch = fetch_result
    if is_fy(end_iso):
        if fetch is None:
            fetch = fetch_fina_period(
                code6, periods, poster=poster, progress=progress,
                should_cancel=should_cancel, now_fn=lambda: stamp,
            )
        requests += fetch.requests
        errors.update(fetch.errors)
        save_facts(store, fetch)
        book = load_facts(store, code6, periods)
    else:
        book = {p: {} for p in periods}
        load_facts(store, code6, periods)
    # 行业 median（按需物化；非年报 / 取数缺失时跳过）
    median = dict(median_info) if median_info is not None else None
    if median is None and is_fy(end_iso) and ensure_median and book.get(periods[0]):
        try:
            median = ensure_ind_median(
                store, code6, end_iso, clean, poster=poster, swmap=swmap,
                progress=progress, should_cancel=should_cancel, now_fn=lambda: stamp,
            )
            requests += int(median.get("requests") or 0)
        except PeriodImportCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 —— median 失败只降级 Q01
            log.warning("行业 median 按需补齐失败 %s %s · %s", code6, end_iso, exc)
            median = {"ok": False, "error": f"median 失败：{_cut(exc, 60)}", "requests": 0, "n": 0,
                      "cached": False}
    elif median is None and is_fy(end_iso):
        median = {"ok": False, "error": "未取数", "requests": 0, "n": 0, "cached": False}
    outcome = evaluate_from_facts(
        code6, end_iso, book, params=clean, median=median, evaluated_at=stamp,
    )
    saved = save_eval_items(store, outcome)
    writeback: dict[str, Any] = {}
    if write_archive and is_fy(end_iso) and outcome.pool:
        try:
            writeback = apply_outcome_to_archive(store, outcome, params=clean)
        except Exception as exc:  # noqa: BLE001
            log.warning("评估结果回写档案失败 %s %s", code6, end_iso, exc_info=True)
            writeback = {"applied": False, "reason": str(exc)}
    summary = format_eval_summary(
        outcome.items,
        title=f"数值评估 · {code6} · {end_iso} · 池={outcome.pool_label}",
    )
    return {
        "ok": True, "ts_code": code6, "end_date": end_iso,
        "pool": outcome.pool, "pool_label": outcome.pool_label,
        "gate": dict(outcome.gate), "items": outcome.items, "saved": saved,
        "summary": summary, "requests": requests, "median": median or {},
        "errors": errors, "evaluated_at": stamp, "params": clean,
        "params_key": outcome.params_key, "fetch": fetch, "writeback": writeback,
        "outcome": outcome,
    }


__all__ = [
    "EVAL_VERSION", "RESULTS", "RESULT_LABELS", "PRIORITY_LABELS", "POOL_LABELS",
    "ITEM_SPECS", "ITEM_BY_CODE", "P0_CODES", "P1_CODES", "P2_CODES", "ITEM_ORDER",
    "P0_BLOCK_CODES", "T_TO_ITEM", "GATE_ORDER", "FETCH_FIELDS", "OS_THRESHOLD",
    "MEDIAN_MIN_N", "MEDIAN_FIELD", "MEDIAN_RULES", "OS_KEYWORDS",
    "ItemSpec", "EvalFetchResult", "EvalOutcome", "PeriodEvalError",
    "is_fy", "eval_periods", "params_key_of", "median_params_key", "field_unit",
    "convert_fetch_rows", "fetch_fina_period", "save_facts", "load_facts",
    "_percentile", "compute_median_stats", "get_ind_median", "ensure_ind_median",
    "overseas_breakdown", "derive_pool", "evaluate_from_facts",
    "validate_item_row", "save_eval_items", "load_eval_items",
    "format_eval_summary", "apply_outcome_to_archive", "evaluate_stock",
]

"""策略评估「阶段一」纯函数（docs/48 §3）：只生成 / 合并人读结论，不改库结构。

本模块不依赖 Qt、不读写数据库，只做：

* 把「池别 + P0 五项结论」排版成标准策略块（≤``MEMO_BLOCK_MAX`` 字），
  写入 / 合并到档案备注（``period_note.memo``）**头部**（避开 13 源自动导入的文本）；
* 同步 ``period_note.tags``：池别（``策略:核心池`` 等）+ P0 旗标（``V-真实性`` 等），
  严格满足 ``MAX_TAG_LEN`` / ``MAX_TAGS``（超限抛 ``PeriodArchiveError``，不静默丢标签）；
* 期级口径参数（``lev_mode`` 等）生成一行文本，合并到 ``period_memo``（≤500 字）。

设计约束（docs/48 §2.1）：不设 score / weight；P0 只是否决**候选**，阈值红旗只到
``pending``，只有证据确证才 ``veto``。阶段一不抓数、不算数值——数值评估见阶段二。
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

from core.period_archive import (
    MAX_MEMO,
    MAX_PERIOD_MEMO,
    MAX_TAG_LEN,
    MAX_TAGS,
    PeriodArchiveError,
    normalize_tags,
)

# ---------------------------------------------------------------- 常量
STRATEGY_VERSION = "v1"
#: 档案备注头部策略块的字数上限（避开自动导入文本，超长先截断再返回）
MEMO_BLOCK_MAX = 400
#: 单个 P0 项一句话依据的最大字数
MAX_ITEM_NOTE = 40
STRATEGY_TAG_PREFIX = "策略:"
FLAG_TAG_PREFIX = "V-"
PARAMS_LINE_PREFIX = "【策略评估口径"

#: 池别（四选一；原文：核心池 / 观察池 / 剔除池；「待核池」为数据不足的拆分池）
POOL_OPTIONS: tuple[tuple[str, str], ...] = (
    ("", "未设置"),
    ("core", "核心池"),
    ("watch", "观察池"),
    ("excluded", "剔除池"),
    ("insufficient", "待核池"),
)
POOL_LABELS: dict[str, str] = {k: v for k, v in POOL_OPTIONS if k}

#: P0 五项（对应 docs/48 §2.4 的 P0 否决候选；flag 为标签旗标）
P0_ITEMS: tuple[tuple[str, str], ...] = (
    ("T01", "真实性"),
    ("T02", "自循环"),
    ("T03", "受益权"),
    ("T04", "现金回流"),
    ("T05", "融资风险"),
)
P0_LABELS: dict[str, str] = dict(P0_ITEMS)
P0_FLAG_TAGS: dict[str, str] = {
    "T01": "V-真实性",
    "T02": "V-自循环",
    "T03": "V-受益权",
    "T04": "V-现金回流",
    "T05": "V-融资风险",
}

#: 单项结论（未评 / 待核 / 通过 / 否决 / 不适用）；否决 = 证据确证后的 veto 候选
STATUS_OPTIONS: tuple[tuple[str, str], ...] = (
    ("", "未评"),
    ("pending", "待核"),
    ("pass", "通过"),
    ("veto", "否决"),
    ("na", "不适用"),
)
STATUS_LABELS: dict[str, str] = {k: v for k, v in STATUS_OPTIONS if k}
_STATUS_BY_LABEL: dict[str, str] = {v: k for k, v in STATUS_LABELS.items()}

#: 期级口径参数：(key, 中文标签, 选项, 默认值)
PARAM_SPECS: tuple[tuple[str, str, tuple[tuple[str, str], ...], str], ...] = (
    (
        "lev_mode",
        "负债率口径",
        (
            ("below_median", "甲 <中位数"),
            ("half_median", "乙 ≤0.5×中位数"),
            ("minus_50pp", "丙 ≤中位数−50pp"),
        ),
        "below_median",
    ),
    (
        "ind_level",
        "行业层级",
        (("sw_l2", "申万二级"), ("sw_l1", "申万一级")),
        "sw_l2",
    ),
    (
        "os_den",
        "海外占比分母",
        (("total_revenue", "营业总收入"), ("revenue", "营业收入")),
        "total_revenue",
    ),
    (
        "ocf_cover",
        "OCF覆盖口径",
        (("yearly", "逐年≥1"), ("cumulative", "三年累计≥1")),
        "yearly",
    ),
    (
        "ocf_profit",
        "OCF净利口径",
        (("n_income", "合并净利润"), ("n_income_attr_p", "归母净利润")),
        "n_income",
    ),
    (
        "fcf_def",
        "FCF定义",
        (
            ("ocf_minus_capex", "OCF−购建长期资产"),
            ("free_cashflow", "free_cashflow字段"),
        ),
        "ocf_minus_capex",
    ),
)
DEFAULT_PARAMS: dict[str, str] = {key: default for key, _l, _o, default in PARAM_SPECS}
_VALID_PARAMS: dict[str, set[str]] = {
    key: {v for v, _ in opts} for key, _l, opts, _d in PARAM_SPECS
}

_BLOCK_HEADER = "#策略评估"
_ITEM_LINE_RE = re.compile(r"^\[(T\d{2})\]\s*(.*)$")
_POOL_RE = re.compile(r"池=([^｜|\n]+)")
_PAIR_RE = re.compile(r"([A-Za-z_]+)\s*=\s*([A-Za-z0-9_]+)")


# ---------------------------------------------------------------- 基础
def pool_label(pool: Any) -> str:
    """池别 key → 中文标签；未设置 / 非法返回 ``""``。"""
    return POOL_LABELS.get(str(pool or "").strip(), "")


def pool_tag(pool: Any) -> str:
    """池别 key → 标签文本（``策略:核心池`` 等）；未设置返回 ``""``。"""
    label = pool_label(pool)
    return f"{STRATEGY_TAG_PREFIX}{label}" if label else ""


def pool_from_tags(tags: Iterable[Any]) -> str:
    """从标签列表反推池别 key（只看 ``策略:`` 前缀且能匹配的标签）。"""
    for raw in tags or ():
        text = str(raw or "").strip()
        if not text.startswith(STRATEGY_TAG_PREFIX):
            continue
        label = text[len(STRATEGY_TAG_PREFIX):].strip()
        for key, lab in POOL_LABELS.items():
            if lab == label:
                return key
    return ""


def _clip_note(text: Any, limit: int = MAX_ITEM_NOTE) -> str:
    """把一句话依据压成单行并截断（超长以 ``…`` 结尾）。"""
    value = " ".join(str(text or "").split())
    if limit <= 0:
        return ""
    if len(value) > limit:
        return value[: limit - 1] + "…" if limit > 1 else "…"
    return value


def _clean_items(items: Any) -> dict[str, dict[str, str]]:
    """规整 items → ``{code: {"status": key, "note": str}}``，仅保留合法状态。"""
    out: dict[str, dict[str, str]] = {}
    if not isinstance(items, Mapping):
        return out
    for code, _label in P0_ITEMS:
        raw = items.get(code)
        if isinstance(raw, Mapping):
            status = str(raw.get("status") or "").strip()
            note = str(raw.get("note") or "")
        else:
            status, note = "", ""
        if status not in STATUS_LABELS:
            continue
        out[code] = {"status": status, "note": _clip_note(note)}
    return out


def strategy_enabled(pool: Any, items: Any) -> bool:
    """策略评估是否已启用（设置了池别，或至少一项 P0 有结论）。"""
    return bool(pool_label(pool) or _clean_items(items))


# ---------------------------------------------------------------- 策略块（memo 头部）
def build_strategy_block(
    end_date: str,
    pool: Any,
    items: Any,
    *,
    version: str = STRATEGY_VERSION,
    max_len: int = MEMO_BLOCK_MAX,
) -> str:
    """生成策略块（人读文本，≤``max_len`` 字）；未启用返回 ``""``。

    格式::

        #策略评估 v1｜期=2026-12-31｜池=观察池
        [T01] 待核 | 客户级证据 0/5 类
        [T02] 通过 | 红旗 0
        ...

    只输出已给出结论（状态非「未评」）的 P0 项；note 压成单行（≤40 字）。
    """
    clean = _clean_items(items)
    p_label = pool_label(pool)
    if not p_label and not clean:
        return ""
    header = f"{_BLOCK_HEADER} {version}｜期={str(end_date or '').strip()}｜池={p_label or '未设置'}"
    lines = [header]
    for code, _label in P0_ITEMS:
        entry = clean.get(code)
        if not entry:
            continue
        status_label = STATUS_LABELS[entry["status"]]
        note = entry.get("note") or ""
        lines.append(f"[{code}] {status_label}" + (f" | {note}" if note else ""))
    block = "\n".join(lines)
    if len(block) <= max_len:
        return block
    # 超长：逐级压缩 note，最后兜底整体截断（保证永不超限）
    for limit in (24, 12, 0):
        lines = [header]
        for code, _label in P0_ITEMS:
            entry = clean.get(code)
            if not entry:
                continue
            note = _clip_note(entry.get("note") or "", limit)
            status_label = STATUS_LABELS[entry["status"]]
            lines.append(f"[{code}] {status_label}" + (f" | {note}" if note else ""))
        block = "\n".join(lines)
        if len(block) <= max_len:
            return block
    if max_len <= 1:
        return "…"[:max_len]
    return block[: max_len - 1] + "…"


def strip_strategy_block(text: str) -> tuple[str, str]:
    """拆出备注头部的策略块 → ``(block, rest)``；无块返回 ``("", 原文去首尾空行)``。"""
    source = str(text or "")
    if _BLOCK_HEADER not in source:
        return "", source.strip("\n")
    lines = source.split("\n")
    out: list[str] = []
    block_lines: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith(_BLOCK_HEADER):
            block_lines.append(line)
            i += 1
            while i < len(lines) and _ITEM_LINE_RE.match(lines[i]):
                block_lines.append(lines[i])
                i += 1
            while i < len(lines) and not lines[i].strip():
                i += 1
            continue
        out.append(line)
        i += 1
    return "\n".join(block_lines), "\n".join(out).strip("\n")


def merge_memo_strategy_block(
    memo: str,
    block: str,
    *,
    limit: int = MAX_MEMO,
) -> tuple[str, int]:
    """把策略块放到备注头部（先移除旧块）；返回 ``(新备注, 尾部被截断字数)``。

    * ``block`` 为空 = 清除旧策略块；
    * 总长超 ``limit`` 时**只裁掉余下正文的尾部**，保证策略块完整。
    """
    _old, rest = strip_strategy_block(memo)
    block = str(block or "").strip("\n")
    if not block:
        return rest, 0
    if len(block) > limit:
        lost = len(block) - limit
        return block[: max(0, limit - 1)] + ("…" if limit > 0 else ""), lost
    if not rest:
        return block, 0
    prefix = block + "\n\n"
    allowed = limit - len(prefix)
    if allowed <= 0:
        return block, len(rest)
    if len(rest) > allowed:
        kept = rest[:allowed].rstrip()
        return prefix + kept, len(rest) - len(kept)
    return prefix + rest, 0


def parse_strategy_block(memo: str) -> dict[str, Any]:
    """从备注解析策略块 → ``{"pool": key|"", "items": {code: {"status","note"}}}``。"""
    state: dict[str, Any] = {"pool": "", "items": {}}
    block, _rest = strip_strategy_block(memo)
    if not block:
        return state
    lines = block.split("\n")
    m = _POOL_RE.search(lines[0])
    if m:
        label = m.group(1).strip()
        for key, lab in POOL_LABELS.items():
            if lab == label:
                state["pool"] = key
                break
    for line in lines[1:]:
        m2 = _ITEM_LINE_RE.match(line.strip())
        if not m2:
            continue
        code, payload = m2.group(1), m2.group(2).strip()
        if payload.count("|"):
            head, note = payload.split("|", 1)
            status_label = head.strip()
            note = note.strip()
        elif payload.count("｜"):
            head, note = payload.split("｜", 1)
            status_label = head.strip()
            note = note.strip()
        else:
            status_label, note = payload.strip(), ""
        status = _STATUS_BY_LABEL.get(status_label, "")
        if status:
            state["items"][code] = {"status": status, "note": note}
    return state


# ---------------------------------------------------------------- 标签
def sync_strategy_tags(tags: Iterable[Any], pool: Any, items: Any) -> list[str]:
    """同步策略相关标签：保留用户标签 + 池别标签 + P0 旗标（待核 / 否决）。

    会移除旧的 ``策略:*`` 与 ``V-*`` 标签；结果超限（单标签 ≤12 字 / 最多 20 个）
    抛 ``PeriodArchiveError``（不静默丢弃用户标签）。
    """
    base: list[str] = []
    for raw in tags or ():
        text = str(raw or "").strip()
        if not text:
            continue
        if text.startswith(STRATEGY_TAG_PREFIX) or text.startswith(FLAG_TAG_PREFIX):
            continue
        if text not in base:
            base.append(text)
    extra: list[str] = []
    p_tag = pool_tag(pool)
    if p_tag:
        extra.append(p_tag)
    clean = _clean_items(items)
    for code, _label in P0_ITEMS:
        entry = clean.get(code)
        if entry and entry["status"] in ("pending", "veto"):
            flag = P0_FLAG_TAGS[code]
            if flag not in extra:
                extra.append(flag)
    merged = base + [t for t in extra if t not in base]
    return normalize_tags(merged)


# ---------------------------------------------------------------- 期级口径（period_memo）
def normalize_params(params: Any) -> dict[str, str]:
    """规整口径参数：非法 / 缺失用默认值。"""
    out = dict(DEFAULT_PARAMS)
    if isinstance(params, Mapping):
        for key, valid in _VALID_PARAMS.items():
            value = str(params.get(key) or "").strip()
            if value in valid:
                out[key] = value
    return out


def build_params_line(params: Any) -> str:
    """生成期级口径行（单行，≤500 字；不依赖库内其它备注）。"""
    clean = normalize_params(params)
    pairs = "；".join(f"{key}={clean[key]}" for key, _l, _o, _d in PARAM_SPECS)
    return f"{PARAMS_LINE_PREFIX} {STRATEGY_VERSION}】{pairs}"


def parse_params_text(text: str) -> dict[str, str]:
    """从 ``period_memo`` 读取口径行 → 参数字典（无行 / 非法项用默认值）。"""
    out = dict(DEFAULT_PARAMS)
    for line in str(text or "").split("\n"):
        if not line.strip().startswith(PARAMS_LINE_PREFIX):
            continue
        for key, value in _PAIR_RE.findall(line):
            if key in _VALID_PARAMS and value in _VALID_PARAMS[key]:
                out[key] = value
    return out


def strip_params_line(text: str) -> tuple[str, str]:
    """拆出期级口径行 → ``(line, rest)``；无行返回 ``("", 原文去首尾空行)``。"""
    source = str(text or "")
    lines = source.split("\n")
    out: list[str] = []
    found: list[str] = []
    for line in lines:
        if line.strip().startswith(PARAMS_LINE_PREFIX):
            if not found:
                found.append(line.strip())
            continue
        out.append(line)
    return (found[0] if found else ""), "\n".join(out).strip("\n")


def merge_period_params(
    memo: str,
    params_line: str,
    *,
    limit: int = MAX_PERIOD_MEMO,
) -> tuple[str, int]:
    """把期级口径行放到 ``period_memo`` 头部（先移除旧口径行）。

    返回 ``(新期级备注, 尾部被截断字数)``；超长只裁掉原有备注尾部。
    """
    _old, rest = strip_params_line(memo)
    line = str(params_line or "").strip()
    if not line:
        return rest, 0
    if len(line) > limit:
        lost = len(line) - limit
        return line[: max(0, limit - 1)] + ("…" if limit > 0 else ""), lost
    if not rest:
        return line, 0
    full = line + "\n" + rest
    if len(full) <= limit:
        return full, 0
    allowed = limit - len(line) - 1
    if allowed <= 0:
        return line, len(rest)
    kept = rest[:allowed].rstrip()
    return line + "\n" + kept, len(rest) - len(kept)


__all__ = [
    "STRATEGY_VERSION",
    "MEMO_BLOCK_MAX",
    "MAX_ITEM_NOTE",
    "STRATEGY_TAG_PREFIX",
    "FLAG_TAG_PREFIX",
    "PARAMS_LINE_PREFIX",
    "POOL_OPTIONS",
    "POOL_LABELS",
    "P0_ITEMS",
    "P0_LABELS",
    "P0_FLAG_TAGS",
    "STATUS_OPTIONS",
    "STATUS_LABELS",
    "PARAM_SPECS",
    "DEFAULT_PARAMS",
    "pool_label",
    "pool_tag",
    "pool_from_tags",
    "strategy_enabled",
    "build_strategy_block",
    "strip_strategy_block",
    "merge_memo_strategy_block",
    "parse_strategy_block",
    "sync_strategy_tags",
    "normalize_params",
    "build_params_line",
    "parse_params_text",
    "strip_params_line",
    "merge_period_params",
]

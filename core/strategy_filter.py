"""策略筛选引擎（纯逻辑，不依赖 Qt）：CSV 名单驱动的后置筛选。

口径见 ``docs/29-评估-策略筛选.md``：

- 结果恒等于「快照 × 面板条件 × 策略链」；链步骤为「保留命中（交集）/ 排除」。
- CSV 任意一列映射到输出列表的列（字段集合 = 列表的全部列；数值列同样可选）：
  - 字段值按「列表导出 CSV 的单元格文本」取字符串（适配器提供 ``getter``）；
  - 代码列走 ``normalize_code``（去市场前后缀/分隔符、1–5 位补零到 6 位）；
  - 其余列（含数值列）统一 NFKC → 去首尾空白 → 压缩连续空白后**精确相等**（大小写敏感）。
- 文件级默认属性（编码/分隔符/含标题行）在导入时一次确定。
- 保存步骤时把所选作用列的原始去重值抽取为步骤专属的「列快照」；
  求值只读快照，与公共库 CSV 文件解耦（文件删除/替换不影响已保存步骤）；
  快照缺失/损坏时该步失效并跳过，其余步骤继续，界面层必须明示。
- 在「交集 / 排除」语义下，步骤顺序不改变最终结果，只影响每步中间计数。

本模块只管解析与求值；文件托管与持久化在 ``core/strategy_store.py``。
"""
from __future__ import annotations

import csv
import io
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

MAX_CSV_BYTES = 20 * 1024 * 1024
MAX_CSV_ROWS = 200_000

ENCODINGS: tuple[str, ...] = ("utf-8-sig", "utf-8", "gb18030")
DELIMITER_CANDIDATES: tuple[str, ...] = (",", ";", "\t", "|")
DELIMITER_LABELS: dict[str, str] = {",": ",", ";": ";", "|": "|", "\t": "Tab"}


class CsvError(ValueError):
    """CSV 无法读取 / 解码 / 解析，或超过体积/行数上限。"""


class StepInvalid(ValueError):
    """步骤当前无法求值（CSV 删除、文件丢失、列失效、解析失败）。"""


# ---------------------------------------------------------------- 归一化
def normalize_code(value: Any) -> str | None:
    """把代码类文本归一化为 6 位数字代码；无法识别返回 ``None``。

    兼容：``600519`` / ``600519.SH`` / ``sh600519`` / ``SH.600519`` /
    ``600519-SH`` / ``SH_600519`` 等市场标识前后置与分隔符组合；
    1–5 位纯数字左补零（``1`` → ``000001``，修复 Excel 丢前导零）。
    """
    if value is None:
        return None
    s = unicodedata.normalize("NFKC", str(value)).strip().strip('"').strip("'").strip()
    if not s:
        return None
    s = s.upper()
    digits: str | None = None
    if re.fullmatch(r"\d{1,6}", s):
        digits = s
    else:
        m = re.fullmatch(r"(?:SH|SZ|BJ|SS)[._\-:\s]*(\d{1,6})", s)
        if m:
            digits = m.group(1)
        else:
            m = re.fullmatch(r"(\d{1,6})[._\-:\s]*(?:SH|SZ|BJ|SS)", s)
            if m:
                digits = m.group(1)
    if not digits:
        return None
    return digits.zfill(6)


def normalize_text(value: Any) -> str:
    """文本字段归一化：NFKC → 去首尾空白 → 压缩内部连续空白；大小写敏感。"""
    if value is None:
        return ""
    s = unicodedata.normalize("NFKC", str(value))
    return re.sub(r"\s+", " ", s.strip())


def normalize_value(value: Any, kind: str) -> str:
    """按字段类型归一化单值；无法识别/为空返回空串（视为不在集合内）。"""
    if kind == "code":
        return normalize_code(value) or ""
    return normalize_text(value)


# ---------------------------------------------------------------- CSV 解析
def detect_encoding(raw: bytes) -> str:
    """按 utf-8-sig（有 BOM）→ utf-8 → gb18030 探测编码。"""
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            raw.decode("utf-8-sig")
            return "utf-8-sig"
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8", "gb18030"):
        try:
            raw.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return "gb18030"


def decode_csv_bytes(raw: bytes, encoding: str | None = None) -> tuple[str, str]:
    """解码字节；返回 ``(text, 实际编码)``。去掉开头的 BOM 字符。"""
    enc = (encoding or "").strip() or detect_encoding(raw)
    try:
        text = raw.decode(enc)
    except (UnicodeDecodeError, LookupError) as exc:
        raise CsvError(f"无法按编码 {enc} 解码 CSV（{exc}）") from exc
    if text.startswith("\ufeff"):
        text = text[1:]
    return text, enc


def detect_delimiter(text: str) -> str:
    """在前若干非空行上试 ``， ; Tab |``，取列数最一致且最大的分隔符。"""
    sample = [ln for ln in text.splitlines() if ln.strip()][:20]
    if not sample:
        return ","
    joined = "\n".join(sample)
    best_d, best_score = ",", (0, 0, 1)
    for delim in DELIMITER_CANDIDATES:
        try:
            widths = [len(r) for r in csv.reader(io.StringIO(joined), delimiter=delim)]
        except csv.Error:
            continue
        if not widths:
            continue
        width, count = Counter(widths).most_common(1)[0]
        score = (1 if width > 1 else 0, count, width)
        if score > best_score:
            best_d, best_score = delim, score
    return best_d


@dataclass
class CsvTable:
    """解析后的 CSV 表：``rows`` 为数据行（不含表头/空行），按列宽补齐。"""

    encoding: str
    delimiter: str
    has_header: bool
    header: list[str]
    rows: list[list[str]]
    columns: list[str]
    empty_lines: int = 0
    total_lines: int = 0
    comment_lines: int = 0

    @property
    def column_count(self) -> int:
        return len(self.columns)

    def column_label(self, index: int) -> str:
        """列的可读名；重名表头带列序号消歧。"""
        if index < 0 or index >= len(self.columns):
            return ""
        name = self.columns[index]
        if self.has_header and self.columns.count(name) > 1:
            return f"{name}（第 {index + 1} 列）"
        return name

    def column_options(self) -> list[tuple[int, str]]:
        """供下拉选择的列选项 ``[(列序号, 显示名)]``。"""
        return [(i, self.column_label(i)) for i in range(self.column_count)]

    def sample_value(self, index: int, limit: int = 12) -> str:
        """该列第一个非空样本值，用于无表头时帮助辨认列。"""
        for row in self.rows:
            if index < len(row):
                val = str(row[index]).strip()
                if val:
                    return val if len(val) <= limit else val[: limit - 1] + "…"
        return ""


def parse_csv(
    raw: bytes,
    *,
    encoding: str | None = None,
    delimiter: str | None = None,
    has_header: bool = True,
) -> CsvTable:
    """解析 CSV 字节。行/列处理规则见 docs/29 §3。

    表头/数据之前以 ``#`` 开头的注释行会被跳过（见 ``comment_lines``），
    因此带口径注释首行的导出文件可直接再次导入。
    """
    if len(raw) > MAX_CSV_BYTES:
        raise CsvError(
            f"CSV 文件 {len(raw) / 1024 / 1024:.1f}MB 超过上限 "
            f"{MAX_CSV_BYTES // 1024 // 1024}MB"
        )
    text, enc = decode_csv_bytes(raw, encoding)
    if delimiter is None or delimiter == "":
        # 探测分隔符时忽略开头注释行，避免注释里的标点干扰判断
        lines = text.splitlines()
        start = 0
        while start < len(lines) and (
            not lines[start].strip() or lines[start].lstrip().startswith("#")
        ):
            start += 1
        delim = detect_delimiter("\n".join(lines[start:]))
    else:
        delim = delimiter
        if not isinstance(delim, str) or len(delim) != 1 or delim in "\r\n":
            raise CsvError("分隔符必须是单个字符")
    try:
        raw_rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    except csv.Error as exc:
        raise CsvError(f"CSV 解析失败：{exc}") from exc

    cleaned: list[list[str]] = []
    empty_lines = 0
    for row in raw_rows:
        if not row or all(not str(c).strip() for c in row):
            empty_lines += 1
            continue
        cleaned.append([str(c) for c in row])

    comment_lines = 0
    while cleaned and str(cleaned[0][0]).lstrip().startswith("#"):
        cleaned.pop(0)
        comment_lines += 1
    total_lines = len(cleaned)
    if has_header and cleaned:
        header_raw = cleaned[0]
        data = cleaned[1:]
        header = [str(c).strip() for c in header_raw]
    else:
        header = []
        data = cleaned
    if len(data) > MAX_CSV_ROWS:
        raise CsvError(f"CSV 数据行 {len(data)} 超过上限 {MAX_CSV_ROWS} 行")

    width = max(
        [len(r) for r in cleaned] + [len(header), 1]
    )
    if has_header:
        if len(header) < width:
            header += [f"第 {i + 1} 列" for i in range(len(header), width)]
        columns = list(header[:width])
    else:
        columns = [f"第 {i + 1} 列" for i in range(width)]

    rows: list[list[str]] = []
    for row in data:
        if len(row) < width:
            row = row + [""] * (width - len(row))
        elif len(row) > width:
            row = row[:width]
        rows.append(row)
    return CsvTable(
        encoding=enc,
        delimiter=delim,
        has_header=bool(has_header),
        header=header,
        rows=rows,
        columns=columns,
        empty_lines=empty_lines,
        total_lines=total_lines,
        comment_lines=comment_lines,
    )


def resolve_column(
    table: CsvTable,
    column_index: int | None,
    column_name: str = "",
) -> int:
    """把步骤保存的列引用解析成当前表的列序号；失效时抛 :class:`StepInvalid`。"""
    if table.has_header:
        want = normalize_text(column_name)
        if want:
            names = [normalize_text(c) for c in table.header]
            matches = [i for i, n in enumerate(names) if n == want]
            if not matches:
                raise StepInvalid(f"列「{column_name}」不存在（文件结构可能已变）")
            if len(matches) == 1:
                return matches[0]
            if column_index is not None and column_index in matches:
                return int(column_index)
            raise StepInvalid(f"列名「{column_name}」重复，无法确定列（请重新选择）")
        if column_index is not None and 0 <= int(column_index) < table.column_count:
            return int(column_index)
        raise StepInvalid("未选定有效列")
    if column_index is None:
        raise StepInvalid("未选定列序号")
    idx = int(column_index)
    if 0 <= idx < table.column_count:
        return idx
    raise StepInvalid(f"第 {idx + 1} 列不存在（文件只有 {table.column_count} 列）")


@dataclass(frozen=True)
class ColumnStats:
    """一列名字经归一化后的集合与脏数据统计。"""

    values: frozenset[str]
    total_rows: int
    empty: int
    unrecognized: int
    samples: tuple[str, ...] = ()

    @property
    def distinct(self) -> int:
        return len(self.values)


def scan_column(table: CsvTable, index: int, kind: str = "text") -> ColumnStats:
    """扫描一列：归一化去重成集合，并统计空值 / 未识别行数。"""
    values: set[str] = set()
    empty = 0
    unrecognized = 0
    samples: list[str] = []
    for row in table.rows:
        raw = row[index] if index < len(row) else ""
        if kind == "code":
            if not str(raw).strip():
                empty += 1
                continue
            norm = normalize_code(raw)
            if norm is None:
                unrecognized += 1
                if len(samples) < 3:
                    s = str(raw).strip()
                    samples.append(s if len(s) <= 20 else s[:19] + "…")
            else:
                values.add(norm)
        else:
            norm = normalize_text(raw)
            if not norm:
                empty += 1
                continue
            values.add(norm)
    return ColumnStats(
        values=frozenset(values),
        total_rows=len(table.rows),
        empty=empty,
        unrecognized=unrecognized,
        samples=tuple(samples),
    )


def extract_column_payload(table: CsvTable, index: int) -> dict[str, Any]:
    """提取某列的原始去重值（非空），供保存步骤时生成独立列快照。

    只做去首尾空白与去重，不按字段类型归一化——归一化在求值时按所选
    匹配字段类型进行，因此快照可脱离来源 CSV 文件独立存在。
    """
    if index < 0 or index >= table.column_count:
        raise StepInvalid(f"第 {index + 1} 列不存在（文件只有 {table.column_count} 列）")
    values: list[str] = []
    seen: set[str] = set()
    empty = 0
    for row in table.rows:
        raw = row[index] if index < len(row) else ""
        s = str(raw).strip()
        if not s:
            empty += 1
            continue
        if s not in seen:
            seen.add(s)
            values.append(s)
    return {
        "values": values,
        "total_rows": len(table.rows),
        "empty": empty,
        "source": {
            "column_name": (
                str(table.columns[index])
                if table.has_header and index < len(table.columns) else ""
            ),
            "column_index": index,
            "column_label": table.column_label(index),
            "encoding": table.encoding,
            "delimiter": table.delimiter,
            "has_header": bool(table.has_header),
        },
    }


# ---------------------------------------------------------------- 目标列表适配器
@dataclass(frozen=True)
class AdapterField:
    """输出列表上的一个可匹配列（字段与列表列一一对应，按字符串匹配）。

    - ``key``：步骤里持久化的字段键（新页面与列键一致；历史字段键保持稳定）；
    - ``label``：与列表列标题 / 导出 CSV 表头一致；
    - ``kind``：``code``（代码列保留去前后缀/补零归一化）或 ``text``（精确字符串）；
    - ``getter``：按列表导出文本取该行字符串（数值列也按显示的字符串）；
      为空时退回 ``getattr(row, attr or key)``。
    """

    key: str
    label: str
    kind: str = "text"   # "code" | "text"
    attr: str = ""       # 行对象上的属性名；空则用 key（无 getter 时生效）
    getter: Callable[[Any], str] | None = None

    def value_of(self, row: Any) -> Any:
        if self.getter is not None:
            return self.getter(row)
        return getattr(row, self.attr or self.key, None)


@dataclass(frozen=True)
class TargetAdapter:
    """页面提供的可匹配字段清单；引擎只依赖它，不认识具体页面。"""

    key: str
    label: str
    fields: tuple[AdapterField, ...] = ()

    def field(self, key: str) -> AdapterField | None:
        for f in self.fields:
            if f.key == key:
                return f
        return None

    def field_label(self, key: str) -> str:
        f = self.field(key)
        return f.label if f else key


@dataclass(frozen=True)
class StepSource:
    """解析好的一步数据源（CSV 列集合 + 统计 + 生效配置）。"""

    values: frozenset[str]
    csv_name: str
    column_index: int
    column_label: str
    stats: ColumnStats
    effective: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------- 链求值
@dataclass
class StepOutcome:
    """一步的执行结果（供界面显示「哪一步命中/剔除/失效」）。"""

    step_id: str
    index: int           # 1-based
    op: str              # include | exclude
    field: str
    csv_id: str
    status: str = "ok"   # ok | disabled | invalid
    reason: str = ""
    before: int = 0
    after: int = 0
    matched: int = 0     # 命中 CSV 集合的行数（保留命中=保留数；排除=剔除数）
    removed: int = 0     # 本步从当前集合移除的行数
    csv_name: str = ""
    column_label: str = ""
    field_label: str = ""
    stats: ColumnStats | None = None
    effective: dict[str, Any] | None = None


@dataclass
class ChainResult:
    """整条链求值结果 + 状态。"""

    state: str = "off"       # off | empty | active | degraded | all_invalid
    master_enabled: bool = False
    input: int = 0
    kept: int = 0
    rows: list[Any] = field(default_factory=list)
    steps: list[StepOutcome] = field(default_factory=list)
    executed: int = 0
    invalid: int = 0
    disabled: int = 0

    @property
    def active(self) -> bool:
        return self.state in ("active", "degraded")

    def state_label(self) -> str:
        if self.state == "off":
            return "未启用"
        if self.state == "empty":
            return "无启用步骤"
        if self.state == "all_invalid":
            return f"已失效（{self.invalid} 步失效）"
        if self.state == "degraded":
            return f"生效 {self.executed} 步（{self.invalid} 步失效已跳过）"
        return f"生效 {self.executed} 步"

    def chain_text(self) -> str:
        """如 ``策略筛选 3 步（312 → 265 → 89）``；无有效步骤时给状态文案。"""
        if self.state not in ("active", "degraded"):
            return f"策略筛选{self.state_label()}"
        parts = [str(self.input)]
        for oc in self.steps:
            if oc.status == "ok":
                parts.append(str(oc.after))
        return f"策略筛选 {self.executed} 步（{' → '.join(parts)}）"


Resolver = Callable[[Mapping[str, Any], TargetAdapter], StepSource]


def run_chain(
    rows: Iterable[Any],
    chain: Mapping[str, Any] | None,
    adapter: TargetAdapter,
    resolver: Resolver,
) -> ChainResult:
    """按顺序求值策略链。

    - 总开关关闭时仍解析步骤用于界面展示失效状态，但**不改变**输出行（state=off）。
    - 用完即抛的失效步骤自动跳过并记入 ``steps``（不阻断其他步骤）；
      全部启用步骤都失效时 state=all_invalid，输出回到链前集合。
    """
    input_rows = list(rows)
    chain = chain if isinstance(chain, dict) else {}
    master_enabled = bool(chain.get("enabled"))
    raw_steps = chain.get("steps")
    steps_in = list(raw_steps) if isinstance(raw_steps, list) else []

    cur: list[Any] = list(input_rows)
    outcomes: list[StepOutcome] = []

    for idx, step in enumerate(steps_in, 1):
        step = step if isinstance(step, dict) else {}
        step_id = str(step.get("id") or "")
        op = str(step.get("op") or "include")
        field_key = str(step.get("field") or "")
        csv_id = str(step.get("csv_id") or "")
        fspec = adapter.field(field_key)
        oc = StepOutcome(
            step_id=step_id,
            index=idx,
            op=op,
            field=field_key,
            csv_id=csv_id,
            field_label=fspec.label if fspec else (field_key or "未选字段"),
        )
        if not bool(step.get("enabled", True)):
            oc.status = "disabled"
            oc.reason = "已停用"
            oc.before = oc.after = len(cur)
            outcomes.append(oc)
            continue

        # 先做结构校验，再交给存储/解析层解析源
        try:
            if fspec is None:
                raise StepInvalid(f"匹配字段「{field_key or '空'}」无效")
            if op not in ("include", "exclude"):
                raise StepInvalid(f"未知规则「{op}」")
            src = resolver(step, adapter)
        except StepInvalid as exc:
            oc.status = "invalid"
            oc.reason = str(exc)
            oc.before = oc.after = len(cur)
            outcomes.append(oc)
            continue
        except Exception as exc:  # noqa: BLE001 —— 单步坏数据不能把整页打崩
            oc.status = "invalid"
            oc.reason = f"解析失败：{exc}"
            oc.before = oc.after = len(cur)
            outcomes.append(oc)
            continue

        oc.csv_name = src.csv_name
        oc.column_label = src.column_label
        oc.stats = src.stats
        oc.effective = src.effective
        kind = fspec.kind
        values = src.values
        before_n = len(cur)
        matched = 0
        remain: list[Any] = []
        if op == "include":
            for row in cur:
                nv = normalize_value(fspec.value_of(row), kind)
                if nv and nv in values:
                    matched += 1
                    remain.append(row)
        else:
            for row in cur:
                nv = normalize_value(fspec.value_of(row), kind)
                if nv and nv in values:
                    matched += 1
                else:
                    remain.append(row)
        oc.before = before_n
        oc.after = len(remain)
        oc.matched = matched
        oc.removed = before_n - oc.after
        oc.status = "ok"
        cur = remain
        outcomes.append(oc)

    executed = sum(1 for o in outcomes if o.status == "ok")
    invalid = sum(1 for o in outcomes if o.status == "invalid")
    disabled = sum(1 for o in outcomes if o.status == "disabled")

    if not master_enabled:
        state = "off"
    elif executed == 0 and invalid > 0:
        state = "all_invalid"
    elif executed == 0:
        state = "empty"
    elif invalid > 0:
        state = "degraded"
    else:
        state = "active"

    out_rows = cur if master_enabled and executed > 0 else list(input_rows)
    if not master_enabled:
        out_rows = list(input_rows)
    return ChainResult(
        state=state,
        master_enabled=master_enabled,
        input=len(input_rows),
        kept=len(out_rows),
        rows=out_rows,
        steps=outcomes,
        executed=executed,
        invalid=invalid,
        disabled=disabled,
    )

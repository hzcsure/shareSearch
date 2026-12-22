"""报告期档案（股票 × 报告期 的文件 / 链接 / 备注）存储与校验（docs/42 P0）。

设计要点（与 docs/42 定稿一致）：

* 只在 ``data/rating.db`` 内**新建 3 张表**（``period_note`` / ``period_file`` /
  ``period_link``），对既有表（``dim_report_period`` / ``holder_*`` / ``top10_*`` /
  ``dim_stock``）**只读**；不改 ``dim_report_period.note``；
* B 组 B3（docs/45 P1-6）再追加 **第 4 张表** ``period_item_log``（操作留痕，只追加、
  只读展示；不建外键、无 actor、不自动清理），对旧表仍是零改动；
* C 组 C3（docs/46 A2）再追加 **第 5 张表** ``period_memo``（期级备注：整期说明，
  独立成表；不动 ``dim_report_period.note`` 与任何旧表）；
* 不建物理外键（全仓惯例），靠 UI 限选 + 校验 + 自检守门；
* 文件默认**只登记本地绝对路径**（不复制、不搬运、不删磁盘文件）；``storage`` /
  ``hosted_rel`` / ``sha256`` 为 P1「纳入托管」预留，P0 恒为 ``linked``；
* 链接只存不访问：只校验 scheme 白名单（http/https）、长度与去重，**不联网**；
* 一只股票 × 一期 = 一份档案（``period_note`` 主键 ``(ts_code, end_date)``），
  文件/链接作为条目挂在其下；保存时按「删除并重写」条目行（保留同 path/url 的
  ``added_at``），简单可靠；
* 连接方式照 ``core/holder_num.py``：每操作独立连接、WAL、``timeout=15.0``。

A 组（docs/44，P1-1 托管 / P1-2 只读体检扫描 / P1-3/P1-4 期次推断与内容去重）：

* 托管副本只落在库同级的 ``data/report_files/``（``hosted_root``，可注入）；
  用户原文件**永不删、不改名、不改 mtime**；副本先写同目录临时文件再原子替换；
* 副本回收只在 DB 事务**提交之后**进行，且仅当 ``hosted_ref_count(rel) == 0``；
  清理失败只 ``log.warning``，永不抛；
* 体检只读（``fetch_check_targets(conn)`` + ``classify_check_target``）：只 ``stat``，
  不读文件内容、不写库。
"""
from __future__ import annotations

import errno
import hashlib
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import unquote, urlsplit

from core import report_period as rp
from core.applog import get_logger

log = get_logger("period_archive")

# ---------------------------------------------------------------- 常量
#: 核对结论（少而稳；默认未核）
CONCLUSION_UNCHECKED = "unchecked"
CONCLUSIONS: tuple[tuple[str, str], ...] = (
    (CONCLUSION_UNCHECKED, "未核"),
    ("ok", "一致"),
    ("revised", "有修订"),
    ("doubt", "存疑"),
)
CONCLUSION_LABELS: dict[str, str] = dict(CONCLUSIONS)

#: 文件类别
DOC_TYPES: tuple[tuple[str, str], ...] = (
    ("annual", "年报"),
    ("semi", "半年报"),
    ("q1", "一季报"),
    ("q3", "三季报"),
    ("announcement", "公告"),
    ("correction", "更正公告"),
    ("research", "研报"),
    ("note", "笔记"),
    ("other", "其他"),
)
DOC_TYPE_TEXT: dict[str, str] = dict(DOC_TYPES)

#: 链接类型
LINK_TYPES: tuple[tuple[str, str], ...] = (
    ("announcement", "公告原文"),
    ("exchange", "交易所"),
    ("cninfo", "巨潮"),
    ("research", "券商研报"),
    ("official", "公司官网"),
    ("internal", "内部笔记"),
    ("other", "其他"),
)
LINK_TYPE_TEXT: dict[str, str] = dict(LINK_TYPES)

#: 预置标签（chip 可点增删；自定义标签另存同一串）
PRESET_TAGS: tuple[str, ...] = ("已读", "待读", "有更正", "关键期")

#: 允许的扩展名（小写、不含点）；其余统一归 ``other``
ALLOWED_EXTS: frozenset[str] = frozenset({
    "pdf", "doc", "docx", "xls", "xlsx", "csv", "html", "htm", "txt", "md",
    "png", "jpg", "jpeg",
})

STORAGE_LINKED = "linked"
STORAGE_HOSTED = "hosted"
STORAGES = (STORAGE_LINKED, STORAGE_HOSTED)
SOURCE_MANUAL, SOURCE_IMPORT = "manual", "import"
SOURCES: tuple[str, ...] = (SOURCE_MANUAL, SOURCE_IMPORT)

#: 来源 / 存储方式的中文口径（导出、提示统一用）
STORAGE_TEXT: dict[str, str] = {STORAGE_LINKED: "链接", STORAGE_HOSTED: "托管"}

#: 托管副本根目录名（与库文件同级）与 tooltip 前缀 ``data/report_files``
HOSTED_DIR_NAME = "report_files"
HOSTED_TIP_PREFIX = f"data/{HOSTED_DIR_NAME}"
#: linked 条目在保存/登记时同步计算 sha256 的大小上限（同原 ``MAX_CSV_BYTES`` 量级）
HASH_SYNC_MAX_BYTES = 20 * 1024 * 1024
#: 超过此大小的源文件在弹窗【纳入托管…】前先弹确认（非硬上限）
HOSTED_CONFIRM_BYTES = 100 * 1024 * 1024
#: 托管文件名标题段：最大字符数与托管绝对路径长度上限
HOSTED_STEM_MAX = 60
HOSTED_PATH_LIMIT = 240
#: 流式复制 / 计算哈希的分块字节数
COPY_CHUNK_SIZE = 1024 * 1024

#: 体检状态码 / 中文标签（页面明细与导出统一口径）
CHECK_OK = "ok"
CHECK_MISSING = "missing"
CHECK_CHANGED = "changed"
CHECK_COPY_MISSING = "copy_missing"
CHECK_LABELS: dict[str, str] = {
    CHECK_OK: "正常",
    CHECK_MISSING: "缺失",
    CHECK_CHANGED: "已变更",
    CHECK_COPY_MISSING: "副本缺失",
}
CHECK_BAD: frozenset[str] = frozenset({CHECK_MISSING, CHECK_CHANGED, CHECK_COPY_MISSING})
#: 弹窗「状态」列口径（``ok`` 对 linked 文件叫「正常」；hosted 文件由 ``entry_status`` 给「正常」）
OPEN_STATE_LABELS: dict[str, str] = {
    "ok": "正常",
    "copy_missing": "副本缺失",
    "missing": "缺失",
}
#: 体检单项耗时阈值（秒）：超过即标 ``slow`` 并在报告里列出
CHECK_SLOW_S = 1.0

MAX_MEMO = 2000
#: 研报要点上限（docs/45 P1-9：单列 ``period_note.thesis``，可空）
MAX_THESIS = 1000
#: 期级备注上限（docs/46 A2：整期说明，独立新表 ``period_memo``，不动 ``dim_report_period.note``）
MAX_PERIOD_MEMO = 500
MAX_TITLE = 120
MAX_NOTE = 200
MAX_TAG_LEN = 12
MAX_TAGS = 20
MAX_URL = 2048

#: 操作留痕（docs/45 P1-6）：值 / 摘要的截断上限与一次读取的最大条数
MAX_LOG_VALUE = 200
MAX_LOG_SUMMARY = 200
LOG_LIMIT = 200

#: 留痕实体白名单（C1/docs/46 P1-7：追加 ``'period'`` = 期次写操作：封存/重开/拉取/回填；
#: docs/48 阶段二追加 ``'eval'`` = 策略数值评估写入 / 重算）
LOG_ENTITIES: tuple[str, ...] = ("archive", "file", "link", "period", "eval")
#: 留痕动作白名单（C1 追加 freeze/reopen/fetch/backfill 4 个期次写操作）
LOG_ACTIONS: tuple[str, ...] = (
    "create", "delete", "add", "remove", "update", "host", "unhost",
    "freeze", "reopen", "fetch", "backfill",
)
#: 动作中文（页面「动作」列与 tooltip 统一口径）
LOG_ACTION_LABELS: dict[str, str] = {
    "create": "新建",
    "delete": "删除",
    "add": "添加",
    "remove": "移除",
    "update": "修改",
    "host": "纳入托管",
    "unhost": "取消托管",
    "freeze": "封存",
    "reopen": "重开",
    "fetch": "拉取",
    "backfill": "回填",
}
#: 被改字段的中文（``summary`` 里的「修改{字段中文}」与自检共用）
LOG_FIELD_LABELS: dict[str, str] = {
    "conclusion": "结论",
    "tags": "标签",
    "memo": "备注",
    "thesis": "研报要点",
    "title": "标题",
    "doc_type": "类别",
    "pub_date": "发布日期",
    "note": "说明",
    "link_type": "链接类型",
    "storage": "存储方式",
}

#: 十大股东只回填最近 N 个已完成季末（与 core/top10_holder.py 窗口口径一致）
TOP10_WINDOW = 8
FULL_MARKET_RATIO = 0.80
DATASET_FLOATHOLDERS = "floatholders"
DATASET_HOLDERS = "holders"

#: 5 张新表（只建新表；无物理外键）
#: ``period_note.thesis``（docs/45 P1-9）：新库直接带列；旧库由
#: ``ensure_schema()`` → ``_migrate_columns()`` 以幂等 ``ALTER TABLE`` 补列。
#: B3 再追加第 4 张表 ``period_item_log``（+2 索引，随 ``executescript`` 自动建）。
#: C3（docs/46 A2）再追加第 5 张表 ``period_memo``（0 显式索引；PK 自带 autoindex）。
SCHEMA = """
CREATE TABLE IF NOT EXISTS period_note (
    ts_code    TEXT NOT NULL,
    end_date   TEXT NOT NULL,
    conclusion TEXT NOT NULL DEFAULT 'unchecked',
    tags       TEXT NOT NULL DEFAULT '',
    memo       TEXT NOT NULL DEFAULT '',
    thesis     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (ts_code, end_date)
);

CREATE TABLE IF NOT EXISTS period_file (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_code    TEXT NOT NULL,
    end_date   TEXT NOT NULL,
    doc_type   TEXT NOT NULL DEFAULT 'other',
    title      TEXT NOT NULL DEFAULT '',
    path       TEXT NOT NULL,
    ext        TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    mtime      TEXT NOT NULL DEFAULT '',
    storage    TEXT NOT NULL DEFAULT 'linked',
    hosted_rel TEXT NOT NULL DEFAULT '',
    sha256     TEXT NOT NULL DEFAULT '',
    pub_date   TEXT NOT NULL DEFAULT '',
    source     TEXT NOT NULL DEFAULT 'manual',
    added_at   TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    note       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_period_file_archive ON period_file(ts_code, end_date);
CREATE UNIQUE INDEX IF NOT EXISTS uq_period_file_path ON period_file(ts_code, end_date, path);
CREATE INDEX IF NOT EXISTS idx_period_file_sha ON period_file(sha256);

CREATE TABLE IF NOT EXISTS period_link (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_code    TEXT NOT NULL,
    end_date   TEXT NOT NULL,
    link_type  TEXT NOT NULL DEFAULT 'other',
    title      TEXT NOT NULL DEFAULT '',
    url        TEXT NOT NULL,
    pub_date   TEXT NOT NULL DEFAULT '',
    added_at   TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    note       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_period_link_archive ON period_link(ts_code, end_date);
CREATE UNIQUE INDEX IF NOT EXISTS uq_period_link_url ON period_link(ts_code, end_date, url);

-- B3（docs/45 P1-6）：操作留痕表。只新建、只追加；无外键、无 actor、不自动清理。
CREATE TABLE IF NOT EXISTS period_item_log (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL DEFAULT '',
    ts_code    TEXT NOT NULL,
    end_date   TEXT NOT NULL,
    entity     TEXT NOT NULL,
    action     TEXT NOT NULL,
    target     TEXT NOT NULL DEFAULT '',
    field      TEXT NOT NULL DEFAULT '',
    old_value  TEXT NOT NULL DEFAULT '',
    new_value  TEXT NOT NULL DEFAULT '',
    summary    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_period_log_end ON period_item_log(end_date, seq);
CREATE INDEX IF NOT EXISTS idx_period_log_code ON period_item_log(ts_code, end_date);

-- C3（docs/46 A2）：期级备注表（整期说明；只新建、只追加；不碰 dim_report_period.note）。
-- end_date 唯一主键 → SQLite 自动建 sqlite_autoindex_period_memo_1（不计入显式索引数）。
CREATE TABLE IF NOT EXISTS period_memo (
    end_date   TEXT PRIMARY KEY,
    memo       TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

-- docs/48 §2.3（阶段二）：策略评估项（一股票 × 一期 × 一项 一行；只新建、不改旧表）。
CREATE TABLE IF NOT EXISTS period_eval_item (
    ts_code        TEXT    NOT NULL,
    end_date       TEXT    NOT NULL,
    item_code      TEXT    NOT NULL,
    item_name      TEXT    NOT NULL DEFAULT '',
    dimension      TEXT    NOT NULL DEFAULT '',
    result         TEXT    NOT NULL DEFAULT 'pending',
    result_reason  TEXT    NOT NULL DEFAULT '',
    formula_or_rule TEXT   NOT NULL DEFAULT '',
    threshold      TEXT    NOT NULL DEFAULT '',
    unit           TEXT    NOT NULL DEFAULT '',
    period_basis   TEXT    NOT NULL DEFAULT '',
    inputs_json    TEXT    NOT NULL DEFAULT '[]',
    value_num      REAL,
    value_json     TEXT    NOT NULL DEFAULT '{}',
    value_text     TEXT    NOT NULL DEFAULT '',
    data_source    TEXT    NOT NULL DEFAULT '',
    priority       TEXT    NOT NULL DEFAULT 'P1',
    auto_level     TEXT    NOT NULL DEFAULT 'L4',
    can_veto       INTEGER NOT NULL DEFAULT 0,
    estimated      INTEGER NOT NULL DEFAULT 0,
    formula_version TEXT   NOT NULL DEFAULT 'v1',
    params_key     TEXT    NOT NULL DEFAULT '',
    scope          TEXT    NOT NULL DEFAULT 'ALL',
    evidence_json  TEXT    NOT NULL DEFAULT '[]',
    evidence_at    TEXT    NOT NULL DEFAULT '',
    evaluated_at   TEXT    NOT NULL DEFAULT '',
    evaluator      TEXT    NOT NULL DEFAULT '',
    note           TEXT    NOT NULL DEFAULT '',
    updated_at     TEXT    NOT NULL DEFAULT '',
    PRIMARY KEY (ts_code, end_date, item_code)
);
CREATE INDEX IF NOT EXISTS idx_eval_item_pool  ON period_eval_item(end_date, item_code, result);
CREATE INDEX IF NOT EXISTS idx_eval_item_stock ON period_eval_item(ts_code, item_code, end_date);
CREATE INDEX IF NOT EXISTS idx_eval_item_veto  ON period_eval_item(can_veto, result);

-- docs/48 §2.3（阶段二）：结构化财务数值长表（field 即 Tushare 字段名；按批次整批覆盖）。
CREATE TABLE IF NOT EXISTS fact_fina_period (
    ts_code     TEXT NOT NULL,
    end_date    TEXT NOT NULL,
    api         TEXT NOT NULL,
    field       TEXT NOT NULL,
    bz_type     TEXT NOT NULL DEFAULT '',
    bz_item     TEXT NOT NULL DEFAULT '',
    report_type TEXT NOT NULL DEFAULT '1',
    value       REAL,
    value_text  TEXT NOT NULL DEFAULT '',
    unit        TEXT NOT NULL DEFAULT '',
    ann_date    TEXT NOT NULL DEFAULT '',
    fetched_at  TEXT NOT NULL DEFAULT '',
    src_batch   TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (ts_code, end_date, api, field, bz_type, bz_item, report_type)
);
CREATE INDEX IF NOT EXISTS idx_fina_field ON fact_fina_period(api, field, end_date);

-- docs/48 §2.3（阶段二）：行业分位物化（按需补齐：有档案股票所在申万行业那次评估时生成）。
CREATE TABLE IF NOT EXISTS stat_ind_median (
    ind_level   TEXT NOT NULL,
    ind_code    TEXT NOT NULL,
    end_date    TEXT NOT NULL,
    field       TEXT NOT NULL,
    params_key  TEXT NOT NULL,
    median      REAL,
    p25         REAL,
    p75         REAL,
    n           INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (ind_level, ind_code, end_date, field, params_key)
);
"""


class PeriodArchiveError(ValueError):
    """档案校验/业务错误（界面直接展示人话）。"""


def _now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 数据对象
@dataclass(frozen=True)
class StockOption:
    code: str
    name: str = ""


@dataclass
class HolderStat:
    """``holder_period_stat`` 一行（只读）。"""

    end_date: str
    fetched_at: str = ""
    run_id: int | None = None
    pages: int = 0
    raw_rows: int = 0
    raw_codes: int = 0
    valid_codes: int = 0
    valid_shsz: int = 0
    bj_codes: int = 0
    null_codes: int = 0
    multi_codes: int = 0
    revised_codes: int = 0
    max_ann_date: str = ""
    state: str = rp.STATE_NOT_FETCHED
    no_change_streak: int = 0
    stable_since: str = ""
    frozen: int = 0
    new_after_freeze: int = 0
    updated_at: str = ""

    @property
    def has_rows(self) -> bool:
        return self.raw_rows > 0

    @property
    def state_label(self) -> str:
        if self.state == rp.STATE_FROZEN and self.new_after_freeze:
            return "已封存·有修订"
        return rp.STATE_LABELS.get(self.state, self.state)

    @property
    def short_state(self) -> str:
        if self.raw_rows <= 0 or self.state == rp.STATE_NOT_FETCHED:
            return "未拉取"
        if self.state == rp.STATE_FROZEN:
            return "封存"
        if self.state == rp.STATE_STABLE:
            return "稳定"
        if self.state == rp.STATE_COLLECTING:
            return "采集"
        return rp.STATE_LABELS.get(self.state, self.state)


@dataclass
class Top10Stat:
    """``top10_period_stat`` 一行（只读）。"""

    dataset: str
    end_date: str
    fetched_at: str = ""
    run_id: int | None = None
    pages: int = 0
    raw_rows: int = 0
    raw_codes: int = 0
    shsz_stocks: int = 0
    bj_stocks: int = 0
    boards: int = 0
    multi_ann_codes: int = 0
    dup_name_codes: int = 0
    max_ann_date: str = ""
    complete: bool = False
    updated_at: str = ""

    @property
    def has_rows(self) -> bool:
        return self.boards > 0

    def is_full_market(self, universe: int = 0) -> bool:
        if not self.complete:
            return False
        if universe and universe > 0:
            return self.shsz_stocks >= FULL_MARKET_RATIO * universe
        return True


@dataclass
class PeriodOverview:
    """期次总览一行：报告期主数据 + 三数据集覆盖 + 附件计数（只读派生）。"""

    end_date: str
    kind: str = rp.KIND_PARTIAL
    kind_label: str = ""
    fiscal_year: int = 0
    deadline: str = ""
    created_at: str = ""
    holder: HolderStat | None = None
    float_stat: Top10Stat | None = None
    holders_stat: Top10Stat | None = None
    today: str = ""
    top10_window: tuple[str, ...] = ()
    universe: int = 0
    file_count: int = 0
    link_count: int = 0
    has_note: bool = False
    counts_scope: str = ""

    @property
    def in_top10_window(self) -> bool:
        return self.end_date in self.top10_window

    @property
    def due(self) -> bool:
        return bool(self.today) and self.end_date <= self.today

    @property
    def holder_text(self) -> str:
        if self.holder is None:
            return "未拉取"
        return self.holder.short_state

    def _top_text(self, stat: Top10Stat | None) -> str:
        if stat is not None and stat.boards > 0:
            return "全市场" if stat.is_full_market(self.universe) else "样本"
        if not self.in_top10_window:
            return "未到期" if not self.due else "窗口外"
        return "未填"

    @property
    def float_text(self) -> str:
        return self._top_text(self.float_stat)

    @property
    def holders_text(self) -> str:
        return self._top_text(self.holders_stat)

    @property
    def holder_gap(self) -> bool:
        return self.due and (self.holder is None or self.holder.raw_rows <= 0)

    def _top_gap(self, stat: Top10Stat | None) -> bool:
        return self.in_top10_window and (stat is None or stat.boards <= 0)

    @property
    def gap_labels(self) -> list[str]:
        out: list[str] = []
        if self.holder_gap:
            out.append("股东户数未拉取")
        if self._top_gap(self.float_stat):
            out.append("十大流通未回填")
        if self._top_gap(self.holders_stat):
            out.append("十大股东未回填")
        return out

    @property
    def has_gap(self) -> bool:
        return bool(self.gap_labels)

    @property
    def is_complete(self) -> bool:
        return (
            self.holder is not None
            and self.holder.raw_rows > 0
            and self.float_stat is not None
            and self.float_stat.boards > 0
            and self.holders_stat is not None
            and self.holders_stat.boards > 0
        )

    @property
    def has_archive(self) -> bool:
        return self.has_note or self.file_count > 0 or self.link_count > 0

    @property
    def attachment_text(self) -> str:
        if self.file_count and self.link_count:
            return f"{self.file_count}+{self.link_count}"
        if self.file_count:
            return str(self.file_count)
        if self.link_count:
            return str(self.link_count)
        if self.has_note:
            return "注"
        return "—"


@dataclass
class ArchiveRow:
    """档案表一行（一只股票 × 一期）。"""

    ts_code: str
    end_date: str = ""
    name: str = ""
    conclusion: str = CONCLUSION_UNCHECKED
    tags: str = ""
    memo: str = ""
    #: 研报要点（docs/45 P1-9：单列 ≤1000 字，可空）
    thesis: str = ""
    updated_at: str = ""
    file_count: int = 0
    link_count: int = 0

    @property
    def conclusion_label(self) -> str:
        return CONCLUSION_LABELS.get(self.conclusion, self.conclusion)

    @property
    def tags_list(self) -> list[str]:
        return [t for t in self.tags.split(",") if t]

    @property
    def memo_flat(self) -> str:
        return " ".join(self.memo.split())

    @property
    def summary_flat(self) -> str:
        """档案表「备注摘要」列显示文本：备注优先，空则回退「要点：…」（≤60 字）。

        ``memo_flat`` 非空 → 等于它；否则若 ``thesis`` 去空白非空 →
        ``"要点：" + 单行 thesis``（超过 60 字截断补 ``…``）；否则 ``""``。
        """
        if self.memo_flat:
            return self.memo_flat
        flat = " ".join(str(self.thesis or "").split())
        if not flat:
            return ""
        if len(flat) > 60:
            return "要点：" + flat[:60] + "…"
        return "要点：" + flat


@dataclass
class PeriodFile:
    """文件登记（也是弹窗待保存条目：id=0 表示尚未落库）。"""

    path: str
    title: str = ""
    doc_type: str = "other"
    ext: str = ""
    size_bytes: int = 0
    mtime: str = ""
    pub_date: str = ""
    note: str = ""
    storage: str = STORAGE_LINKED
    hosted_rel: str = ""
    sha256: str = ""
    source: str = "manual"
    added_at: str = ""
    updated_at: str = ""
    id: int = 0
    ts_code: str = ""
    end_date: str = ""
    exists: bool = True
    #: 打开目标可用性（运行时派生，不落库）：``""`` 未算；``ok`` / ``copy_missing`` / ``missing``
    open_state: str = ""

    @property
    def doc_type_label(self) -> str:
        return DOC_TYPE_TEXT.get(self.doc_type, self.doc_type)


@dataclass
class PeriodLink:
    """链接登记（也是弹窗待保存条目：id=0 表示尚未落库）。"""

    url: str
    title: str = ""
    link_type: str = "other"
    pub_date: str = ""
    note: str = ""
    added_at: str = ""
    updated_at: str = ""
    id: int = 0
    ts_code: str = ""
    end_date: str = ""

    @property
    def link_type_label(self) -> str:
        return LINK_TYPE_TEXT.get(self.link_type, self.link_type)


@dataclass
class ArchiveDetail:
    ts_code: str
    end_date: str
    name: str = ""
    conclusion: str = CONCLUSION_UNCHECKED
    tags: list[str] = field(default_factory=list)
    memo: str = ""
    #: 研报要点（docs/45 P1-9；旧库缺列由 ``_migrate_columns`` 补列后回读为 ``""``）
    thesis: str = ""
    created_at: str = ""
    updated_at: str = ""
    files: list[PeriodFile] = field(default_factory=list)
    links: list[PeriodLink] = field(default_factory=list)


@dataclass
class SaveResult:
    ts_code: str
    end_date: str
    files: int = 0
    links: int = 0
    created: bool = True
    skipped_files: int = 0
    skipped_links: int = 0
    #: 本次保存重写后回收掉的托管副本数（引用计数为 0 才删；0 表示没有）
    hosted_removed: int = 0
    #: 本次保存写入 ``period_item_log`` 的留痕行数（docs/45 P1-6；追加在末尾带默认值）
    logged: int = 0

    @property
    def summary(self) -> str:
        return f"{self.ts_code} · {self.end_date}：文件 {self.files} · 链接 {self.links}"


@dataclass
class DeleteResult:
    note: int = 0
    files: int = 0
    links: int = 0
    #: 本次删除后回收掉的托管副本数（``total`` 仍 = note + files + links）
    hosted: int = 0
    #: 本次删除写入 ``period_item_log`` 的留痕行数（docs/45 P1-6；追加在末尾带默认值）
    logged: int = 0
    #: 本次删除从磁盘删掉的登记原文件数（含托管条目的原始 path）
    originals_removed: int = 0
    #: 登记原文件已不存在（无需删除）的数量
    originals_missing: int = 0
    #: 登记原文件仍被其它档案登记引用而保留的数量（跨档共享同一路径）
    originals_shared: int = 0
    #: 登记原文件删除失败的数量（只记日志，不回滚登记删除）
    originals_failed: int = 0

    @property
    def total(self) -> int:
        return self.note + self.files + self.links

    @property
    def disk_removed(self) -> int:
        """本次从磁盘实际删除的文件总数（托管副本 + 登记原文件）。"""
        return self.hosted + self.originals_removed


@dataclass(frozen=True)
class HostedCopy:
    """``PeriodArchiveStore.host_file`` 的结果：副本落盘信息（不写库）。"""

    hosted_rel: str
    sha256: str
    size_bytes: int = 0
    mtime: str = ""
    ext: str = "other"


@dataclass(frozen=True)
class DuplicateHit:
    """内容相同的一条已有登记（``scope``: ``same`` 同档 / ``other`` 跨档）。"""

    ts_code: str
    end_date: str
    title: str
    path: str
    scope: str = "same"


@dataclass(frozen=True)
class CheckTarget:
    """体检输入：``period_file`` 一行（只读）。"""

    id: int
    ts_code: str = ""
    end_date: str = ""
    title: str = ""
    path: str = ""
    storage: str = STORAGE_LINKED
    hosted_rel: str = ""
    sha256: str = ""
    size_bytes: int = 0
    mtime: str = ""


@dataclass
class CheckItem:
    """体检单项结果（``state`` ∈ ``CHECK_*``）。"""

    file_id: int
    ts_code: str = ""
    end_date: str = ""
    state: str = CHECK_OK
    actual_size: int = 0
    actual_mtime: str = ""
    slow: bool = False


@dataclass
class CheckReport:
    """一次体检的聚合结果（只存页面内存，不落库）。"""

    scope: str = "period"
    end_date: str = ""
    checked_at: str = ""
    total: int = 0
    ok: int = 0
    missing: int = 0
    changed: int = 0
    copy_missing: int = 0
    periods: int = 0
    items: dict[int, CheckItem] = field(default_factory=dict)
    slow: list[str] = field(default_factory=list)
    elapsed_s: float = 0.0
    cancelled: bool = False

    @property
    def bad(self) -> int:
        return self.missing + self.changed + self.copy_missing

    def counts_text(self) -> str:
        """如 ``正常 46 · 缺失 1 · 已变更 1``（正常恒列，异常项仅非零才列）。"""
        parts: list[str] = [f"{CHECK_LABELS[CHECK_OK]} {self.ok}"]
        if self.missing:
            parts.append(f"{CHECK_LABELS[CHECK_MISSING]} {self.missing}")
        if self.changed:
            parts.append(f"{CHECK_LABELS[CHECK_CHANGED]} {self.changed}")
        if self.copy_missing:
            parts.append(f"{CHECK_LABELS[CHECK_COPY_MISSING]} {self.copy_missing}")
        return " · ".join(parts)


@dataclass
class ImportSuggestion:
    """批量导入对话框的一行预判结果。"""

    path: str
    exists: bool = False
    entry: PeriodFile | None = None
    guessed_end: str = ""
    other_period: bool = False


@dataclass
class PeriodRevision:
    """``holder_num_revision`` 一行（只读，字段与 core.holder_num.RevisionRow 对齐）。"""

    seq: int
    ts_code: str
    end_date: str
    old_ann_date: str
    old_num: int | None
    new_ann_date: str
    new_num: int | None
    kind: str
    detected_at: str

    @property
    def kind_label(self) -> str:
        return {"fill_null": "空值补数", "revise": "数值修订", "conflict": "同日冲突"}.get(
            self.kind, self.kind
        )


@dataclass(frozen=True)
class TagStat:
    """标签统计一行（docs/45 P1-9：``PeriodArchiveStore.tag_stats()`` 派生，不落库）。"""

    tag: str
    #: 档案数（全量或指定期次）
    count: int
    #: 含该标签的期次（去重、降序）
    periods: tuple[str, ...] = ()
    #: 最近使用时间（``max(updated_at)``）
    last_at: str = ""


@dataclass(frozen=True)
class TodoRow:
    """某一期次的三类待办计数（docs/45 P1-5：纯派生，不落库）。

    * ``fill_items``：待回填逐项（``PeriodOverview.gap_labels`` + 采集中追加）；
    * ``no_file``：有档案但未挂任何文件的只数；
    * ``unchecked``：核对结论 = 未核 的只数。
    """

    end_date: str
    fill_items: tuple[str, ...] = ()
    no_file: int = 0
    unchecked: int = 0

    @property
    def total(self) -> int:
        """待办合计 = 问题条数（不是「几类问题」）。"""
        return len(self.fill_items) + int(self.no_file) + int(self.unchecked)

    @property
    def has_todo(self) -> bool:
        return self.total > 0

    def parts_text(self) -> str:
        """如 ``待回填 2 · 待补附件 1 · 待核对 0``。"""
        return (
            f"待回填 {len(self.fill_items)} · 待补附件 {int(self.no_file)}"
            f" · 待核对 {int(self.unchecked)}"
        )


@dataclass(frozen=True)
class LogEntry:
    """``period_item_log`` 一行（docs/45 P1-6：操作留痕，只读展示 / 纯函数 diff 产物）。

    字段顺序与 docs/45 §3.2 一致；``at`` 追加在末尾（带默认值，页面「时间」列与
    tooltip 用它，``logs()`` 从库里带出记录时间）。
    """

    ts_code: str
    end_date: str
    entity: str
    action: str
    target: str = ""
    field: str = ""
    old_value: str = ""
    new_value: str = ""
    summary: str = ""
    #: 记录时间（本地 ``"YYYY-MM-DD HH:MM:SS"``；内存构造的 diff 产物为空，由 store 落库时填）
    at: str = ""


# ---------------------------------------------------------------- 纯函数：校验/派生
def normalize_tags(value: Any) -> list[str]:
    """标签入参（str 或 list）→ 去重有序列表；单个 ≤12 字、最多 20 个。"""
    if value is None:
        return []
    parts: list[str] = []
    if isinstance(value, str):
        parts = re.split(r"[,，]", value)
    else:
        for item in value:
            parts.extend(re.split(r"[,，]", str(item)))
    out: list[str] = []
    for raw in parts:
        tag = raw.strip()
        if not tag:
            continue
        if len(tag) > MAX_TAG_LEN:
            raise PeriodArchiveError(f"标签过长（单标签 ≤{MAX_TAG_LEN} 字）：{tag[: MAX_TAG_LEN + 2]}…")
        if tag not in out:
            out.append(tag)
    if len(out) > MAX_TAGS:
        raise PeriodArchiveError(f"标签最多 {MAX_TAGS} 个")
    return out


def tags_text(tags: Any) -> str:
    return ",".join(normalize_tags(tags))


def clean_title(text: Any, *, field_label: str = "标题", default: str = "") -> str:
    value = str(text or "").strip() or default
    if len(value) > MAX_TITLE:
        raise PeriodArchiveError(f"{field_label}过长（≤{MAX_TITLE} 字）")
    return value


def clean_note(text: Any) -> str:
    value = str(text or "").strip()
    if len(value) > MAX_NOTE:
        raise PeriodArchiveError(f"条目说明过长（≤{MAX_NOTE} 字）")
    return value


def clean_thesis(text: Any) -> str:
    """研报要点：去首尾空白，≤``MAX_THESIS`` 字（docs/45 P1-9）。"""
    value = str(text or "").strip()
    if len(value) > MAX_THESIS:
        raise PeriodArchiveError(f"研报要点过长（≤{MAX_THESIS} 字）")
    return value


def clean_period_memo(text: Any) -> str:
    """期级备注：去首尾空白，≤``MAX_PERIOD_MEMO`` 字（docs/46 A2；保留内部换行）。"""
    value = str(text or "").strip()
    if len(value) > MAX_PERIOD_MEMO:
        raise PeriodArchiveError(f"期级备注过长（≤{MAX_PERIOD_MEMO} 字）")
    return value


def todo_of(ov: PeriodOverview, agg: TodoRow | tuple | None = None) -> TodoRow:
    """把某期总览（待回填逐项）与库内聚合计数（待补附件 / 待核对）合成一行待办。

    * 待回填 = ``ov.gap_labels``（逐字复用）；若 ``ov.holder.state == collecting``
      且 ``raw_rows > 0`` 再追加 ``股东户数采集中``；
    * ``agg``：``TodoRow``（取其 ``no_file`` / ``unchecked``）、
      ``(no_file, unchecked)`` 二元组，或 ``None``（视为 0）。
    """
    fill_items: list[str] = list(ov.gap_labels)
    holder = ov.holder
    if (
        holder is not None
        and holder.state == rp.STATE_COLLECTING
        and holder.raw_rows > 0
    ):
        fill_items.append("股东户数采集中")
    no_file = 0
    unchecked = 0
    if isinstance(agg, TodoRow):
        no_file = int(agg.no_file or 0)
        unchecked = int(agg.unchecked or 0)
    elif isinstance(agg, tuple):
        if len(agg) >= 1:
            no_file = int(agg[0] or 0)
        if len(agg) >= 2:
            unchecked = int(agg[1] or 0)
    return TodoRow(
        end_date=ov.end_date,
        fill_items=tuple(fill_items),
        no_file=max(0, no_file),
        unchecked=max(0, unchecked),
    )


def deadline_text(today: str, deadline: str) -> str:
    """期限档文案（docs/45 §2.1.2）：已过 / 今日 / ≤7 天，其余（或无法解析）→ ``""``。

    ``rp.days_between(today, deadline)`` 的语义是 ``deadline - today``（自然日）：
    <0 → ``已过法定截止 N 天``；0 → ``今日法定截止``；≤7 → ``距法定截止 N 天``。
    """
    if not today or not deadline:
        return ""
    try:
        diff = rp.days_between(today, deadline)
    except ValueError:
        return ""
    if diff < 0:
        return f"已过法定截止 {-diff} 天"
    if diff == 0:
        return "今日法定截止"
    if diff <= 7:
        return f"距法定截止 {diff} 天"
    return ""


def clean_pub_date(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return rp.to_iso(text)
    except ValueError as exc:
        raise PeriodArchiveError(f"日期格式无效：{text}（应为 YYYY-MM-DD，可留空）") from exc


def validate_url(url: Any) -> str:
    """只接受 http/https（长度 ≤2048、无空白、有主机名）；返回去空白后的原串。"""
    text = str(url or "").strip()
    if not text:
        raise PeriodArchiveError("链接不能为空")
    if len(text) > MAX_URL:
        raise PeriodArchiveError(f"链接过长（≤{MAX_URL} 字符）")
    if any(ch.isspace() for ch in text):
        raise PeriodArchiveError("链接不能包含空白字符")
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        raise PeriodArchiveError("链接格式无效") from exc
    if (parts.scheme or "").lower() not in ("http", "https"):
        raise PeriodArchiveError("只支持 http/https 链接")
    if not parts.netloc:
        raise PeriodArchiveError("链接格式无效（缺少主机名）")
    return text


def is_valid_url(url: Any) -> bool:
    try:
        validate_url(url)
        return True
    except PeriodArchiveError:
        return False


#: 从任意文本里扫描链接的正则：到空白、引号、尖括号或中文标点为止（P1-10）
_URL_TEXT_RE = re.compile(
    r"https?://[^\s<>\"'`，。；：、！？（）【】《》「」『』“”‘’]+",
    re.IGNORECASE,
)
#: 扫描出的候选尾部要剥掉的半角/省略号标点（如 Markdown 的 ``(https://a.com/x)``）
_URL_TRAIL = ".,;:!?)]}>'\"…"


def extract_urls(text: Any) -> list[str]:
    """从任意文本里提取全部合法 http/https 链接（去重保序）；无则 ``[]``。

    规则（docs/45 §2.5.2）：

    1. 整体 ``strip()`` 后若 ``is_valid_url`` 成立 → 直接算 1 条（整串就是链接）；
    2. 否则按 ``_URL_TEXT_RE`` 扫描（到空白或中文标点为止），每个候选
       ``rstrip(_URL_TRAIL)``（去掉尾部 ``)`` / ``.`` / ``…`` 等）；
    3. 每个候选过 ``validate_url``（不合法丢弃，捕获 ``PeriodArchiveError``）；
    4. 去重保序返回。

    只做字符串处理，不联网、不访问剪贴板。
    """
    raw = str(text or "")
    stripped = raw.strip()
    if not stripped:
        return []
    if is_valid_url(stripped):
        return [stripped]
    out: list[str] = []
    seen: set[str] = set()
    for match in _URL_TEXT_RE.finditer(raw):
        cand = match.group(0).rstrip(_URL_TRAIL)
        if not cand:
            continue
        try:
            clean = validate_url(cand)
        except PeriodArchiveError:
            continue
        if clean in seen:
            continue
        seen.add(clean)
        out.append(clean)
    return out


def default_link_title(url: str) -> str:
    """默认链接标题 = 主机名（+ 路径尾段），≤120 字。"""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return str(url or "")[:MAX_TITLE]
    host = parts.hostname or parts.netloc or ""
    segs = [unquote(s) for s in parts.path.split("/") if s]
    tail = segs[-1] if segs else ""
    title = f"{host} · {tail}" if host and tail else (host or tail or str(url))
    return title[:MAX_TITLE]


def guess_doc_type(filename: str) -> str:
    """按文件名关键词猜文件类别；猜不中归 ``other``（顺序敏感：半年报先于年报）。"""
    name = str(filename or "").lower()
    if "更正" in name or "correction" in name:
        return "correction"
    if "半年" in name or "中报" in name or "semi" in name:
        return "semi"
    if "一季" in name or "第一季度" in name or "q1" in name:
        return "q1"
    if "三季" in name or "第三季度" in name or "q3" in name:
        return "q3"
    if "年报" in name or "年度报告" in name or "annual" in name:
        return "annual"
    if "研报" in name or "研究报告" in name or "research" in name:
        return "research"
    if "公告" in name or "announcement" in name:
        return "announcement"
    if "笔记" in name or "note" in name:
        return "note"
    return "other"


def normalize_ext(filename: str) -> str:
    suffix = os.path.splitext(str(filename or ""))[1].lstrip(".").lower()
    return suffix if suffix in ALLOWED_EXTS else "other"


def make_file_entry(path: Any, *, pub_date: str = "", note: str = "") -> PeriodFile:
    """由本地路径构造待登记条目（登记时 ``stat`` 一次；不存在不抛，``exists=False``）。"""
    raw = str(path or "").strip()
    if not raw:
        raise PeriodArchiveError("文件路径不能为空")
    norm = os.path.normpath(raw)
    if not os.path.isabs(norm):
        raise PeriodArchiveError(f"文件路径必须是绝对路径：{raw}")
    base = os.path.basename(norm)
    stem = os.path.splitext(base)[0] or base
    title = stem[:MAX_TITLE]
    ext = normalize_ext(base)
    doc_type = guess_doc_type(base)
    size_bytes = 0
    mtime = ""
    sha256 = ""
    exists = False
    try:
        st = os.stat(norm)
        exists = True
        size_bytes = max(0, int(st.st_size))
        mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))
    except OSError:
        exists = False
    if exists:
        # 登记时同算指纹（≤ HASH_SYNC_MAX_BYTES；超限/失败 → ""，不让保存失败）
        sha256 = sha256_file(norm, limit_bytes=HASH_SYNC_MAX_BYTES)
    return PeriodFile(
        path=norm,
        title=title,
        doc_type=doc_type,
        ext=ext,
        size_bytes=size_bytes,
        mtime=mtime,
        pub_date=clean_pub_date(pub_date),
        note=clean_note(note),
        sha256=sha256,
        exists=exists,
    )


def fmt_size(size: int | None) -> str:
    n = int(size or 0)
    if n < 0:
        n = 0
    if n < 1024:
        return f"{n} B"
    if n < 1024 ** 2:
        return f"{n / 1024:.1f} KB"
    if n < 1024 ** 3:
        return f"{n / 1024 ** 2:.1f} MB"
    return f"{n / 1024 ** 3:.1f} GB"


def fmt_time_short(ts: str) -> str:
    text = str(ts or "")
    return text[5:16] if len(text) >= 16 else (text or "—")


def host_of(url: str) -> str:
    try:
        parts = urlsplit(str(url or "").strip())
        return parts.netloc or ""
    except ValueError:
        return ""


def kind_label_of(kind: str) -> str:
    if kind == rp.KIND_PARTIAL:
        return "月度"
    return rp.KIND_LABELS.get(kind, kind)


# ---------------------------------------------------------------- 纯函数：托管 / 哈希 / 打开目标
def resolve_hosted_root(db_path: Any, override: Any = None) -> Path:
    """托管副本根目录：显式 ``override`` 优先，否则库同级 ``report_files``。

    只算路径，**不建目录**（目录由 ``copy_with_sha256`` 实际写入时创建）。
    """
    if override is not None and str(override).strip():
        return Path(str(override)).expanduser().resolve()
    base = Path(str(db_path)).resolve().parent
    return base / HOSTED_DIR_NAME


#: 文件名非法字符（Windows 保留字符 + 控制字符）
_ILLEGAL_STEM_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
#: Windows 设备保留名（忽略大小写；命中则前缀 ``_``）
_RESERVED_STEM_RE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$", re.IGNORECASE)


def safe_stem(text: Any, limit: int = HOSTED_STEM_MAX) -> str:
    """标题 → 可用作文件名段的字符串（中文原样保留；空 → ``file``）。

    规则：非法字符/控制字符 → ``_``；压空白；去首尾空格与点；Windows 保留名
    前缀 ``_``；截断 ``limit`` 字符。
    """
    raw = _ILLEGAL_STEM_RE.sub("_", str(text or ""))
    raw = " ".join(raw.split())
    lim = max(1, int(limit or HOSTED_STEM_MAX))
    stem = raw.strip(" .")[:lim].strip(" .")
    if not stem:
        return "file"
    if _RESERVED_STEM_RE.match(stem):
        stem = ("_" + stem)[:lim].strip(" .") or "file"
    return stem


def _path_seg(text: Any, default: str) -> str:
    """路径段清洗：非法字符/空白/分隔符 → ``_``；空 → ``default``。"""
    seg = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f\s]+', "_", str(text or "").strip()).strip("._")
    return seg or default


def hosted_rel_for(
    end_date: Any,
    ts_code: Any,
    doc_type: Any,
    title: Any,
    ext: Any,
    sha256: Any,
    *,
    stem_limit: int = HOSTED_STEM_MAX,
) -> str:
    """生成相对 ``hosted_root`` 的托管相对路径（恒 ``/`` 分隔）。

    形如 ``2026-09-30/600519_q3_标题_ab12cd34.pdf``。
    """
    sha = str(sha256 or "").strip().lower()
    if len(sha) < 8:
        raise PeriodArchiveError("托管指纹无效")
    end = _path_seg(end_date, "unknown")
    code = _path_seg(ts_code, "unknown")
    dt = _path_seg(doc_type, "other")
    suffix = str(ext or "").strip().lower().lstrip(".")
    if suffix not in ALLOWED_EXTS:
        suffix = "other"
    stem = safe_stem(title, stem_limit)
    return f"{end}/{code}_{dt}_{stem}_{sha[:8]}.{suffix}"


def hosted_abs(rel: Any, root: Any) -> Path:
    """``hosted_rel`` → 绝对路径（必须落在 ``root`` 之内）。

    Raises:
        PeriodArchiveError: rel 为空 / 绝对路径 / 带盘符 / 含 ``..`` 或空段 / 越界。
    """
    text = str(rel or "").strip().replace("\\", "/")
    invalid = PeriodArchiveError(f"托管路径非法：{rel}")
    if not text or text.startswith("/") or ":" in text:
        raise invalid
    parts = text.split("/")
    if any((not part) or part in (".", "..") for part in parts):
        raise invalid
    root_path = Path(str(root)).resolve()
    target = (root_path / text).resolve()
    if not target.is_relative_to(root_path):
        raise invalid
    return target


def sha256_file(path: Any, *, limit_bytes: int | None = None, chunk_size: int = COPY_CHUNK_SIZE) -> str:
    """分块算文件 sha256（64 位小写 hex）；任何错误 → ``""``（best-effort）。

    ``limit_bytes`` 给定且文件大小超过它时直接返回 ``""``（不读盘）。
    """
    try:
        if limit_bytes is not None and os.path.getsize(str(path)) > int(limit_bytes):
            return ""
        chunk = max(1, int(chunk_size or COPY_CHUNK_SIZE))
        digest = hashlib.sha256()
        with open(str(path), "rb") as fh:
            while True:
                block = fh.read(chunk)
                if not block:
                    break
                digest.update(block)
        return digest.hexdigest()
    except (OSError, ValueError):
        return ""


def _copy_error(exc: OSError, action: str) -> PeriodArchiveError:
    """把复制过程中的 ``OSError`` 映射为文案（§6）：空间/权限优先，其余带 ``action``。"""
    code = getattr(exc, "errno", None)
    if code == errno.ENOSPC:
        return PeriodArchiveError("磁盘空间不足")
    if isinstance(exc, PermissionError) or code in (errno.EACCES, errno.EPERM):
        return PeriodArchiveError("没有写入权限")
    return PeriodArchiveError(f"{action}：{exc.strerror or exc}")


def copy_with_sha256(
    src: Any, dst: Any, *, chunk_size: int = COPY_CHUNK_SIZE
) -> tuple[int, str]:
    """把 ``src`` 复制到 ``dst``（最终绝对路径），同时算 sha256。

    同目录临时文件（``{dst.name}.{8位随机}.tmp``）→ 分块读写 + 计算 →
    ``flush`` + ``fsync`` → ``os.replace`` 原子落位；``finally`` 清临时文件。

    Returns:
        ``(size_bytes, sha256)``（sha 为 64 位小写 hex）。

    Raises:
        PeriodArchiveError: 源缺失/不可读、目录不可建、不可写、空间不足等（§6 文案）。
    """
    src_path = Path(str(src))
    dst_path = Path(str(dst))
    base = src_path.name or str(src)
    if not src_path.is_file():
        raise PeriodArchiveError(f"源文件不存在（可能已移动）：{base}")
    chunk = max(1, int(chunk_size or COPY_CHUNK_SIZE))
    parent = dst_path.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _copy_error(exc, "无法创建托管目录") from exc

    tmp: Path | None = parent / f"{dst_path.name}.{uuid.uuid4().hex[:8]}.tmp"
    size = 0
    digest = hashlib.sha256()
    try:
        try:
            fin = open(src_path, "rb")
        except FileNotFoundError as exc:
            raise PeriodArchiveError(f"源文件不存在（可能已移动）：{base}") from exc
        except OSError as exc:
            raise PeriodArchiveError(f"无法读取源文件（可能已移动或无权限）：{base}") from exc
        with fin:
            try:
                fout = open(tmp, "wb")
            except OSError as exc:
                raise _copy_error(exc, "无法写入托管副本") from exc
            with fout:
                while True:
                    try:
                        block = fin.read(chunk)
                    except OSError as exc:
                        raise PeriodArchiveError(
                            f"无法读取源文件（可能已移动或无权限）：{base}"
                        ) from exc
                    if not block:
                        break
                    try:
                        fout.write(block)
                    except OSError as exc:
                        raise _copy_error(exc, "无法写入托管副本") from exc
                    digest.update(block)
                    size += len(block)
                try:
                    fout.flush()
                    os.fsync(fout.fileno())
                except OSError as exc:
                    raise _copy_error(exc, "无法写入托管副本") from exc
        try:
            os.replace(tmp, dst_path)
        except OSError as exc:
            raise _copy_error(exc, "无法写入托管副本") from exc
        tmp = None
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return size, digest.hexdigest()


def resolve_open_target(entry: Any, hosted_root: Any) -> tuple[str, str]:
    """条目打开目标（实时判盘，不信任内存态）。

    Returns:
        ``(目标绝对路径, state)``：``state`` ∈ {``ok``, ``copy_missing``, ``missing``}；
        ``missing`` 时路径为 ``""``。``hosted_rel`` 非法按「副本不存在」处理，不抛。
    """
    storage = str(getattr(entry, "storage", "") or "")
    path = str(getattr(entry, "path", "") or "")
    if storage == STORAGE_HOSTED:
        rel = str(getattr(entry, "hosted_rel", "") or "")
        copy_path: Path | None = None
        if rel:
            try:
                copy_path = hosted_abs(rel, hosted_root)
            except PeriodArchiveError:
                copy_path = None
        if copy_path is not None and copy_path.is_file():
            return str(copy_path), "ok"
        if path and os.path.isfile(path):
            return path, "copy_missing"
        return "", "missing"
    if path and os.path.isfile(path):
        return path, "ok"
    return "", "missing"


def entry_status(entry: Any, hosted_root: Any) -> tuple[str, str]:
    """弹窗「状态」列的唯一来源：``(state, 中文标签)``。"""
    _, state = resolve_open_target(entry, hosted_root)
    return state, OPEN_STATE_LABELS.get(state, state)


def check_label(state: Any, storage: Any = "") -> str:
    """页面明细/导出「状态」列：hosted 且正常 → 「托管」；其余同 ``CHECK_LABELS``。"""
    key = str(state or "")
    if key == CHECK_OK:
        if str(storage or "") == STORAGE_HOSTED:
            return STORAGE_TEXT[STORAGE_HOSTED]
        return CHECK_LABELS[CHECK_OK]
    return CHECK_LABELS.get(key, key)


# ---------------------------------------------------------------- 只读体检（只 stat，不写库）
def _stat_or_none(path: Any) -> os.stat_result | None:
    text = str(path or "").strip()
    if not text:
        return None
    try:
        return os.stat(text)
    except OSError:
        return None


def _mtime_text(st: os.stat_result) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))


def classify_check_target(target: CheckTarget, hosted_root: Any) -> CheckItem:
    """按 §3.3 判定表把一条 ``CheckTarget`` 判为 ``ok/missing/changed/copy_missing``。

    只 ``stat``（不读内容、不算哈希、不写库）；``actual_size/actual_mtime`` 取
    被探查路径的实测值；单项耗时 > ``CHECK_SLOW_S`` 置 ``slow=True``。
    """
    t0 = time.perf_counter()
    item = CheckItem(
        file_id=int(target.id),
        ts_code=target.ts_code or "",
        end_date=target.end_date or "",
        state=CHECK_OK,
    )
    storage = str(target.storage or STORAGE_LINKED)
    size_ref = max(0, int(target.size_bytes or 0))
    mtime_ref = str(target.mtime or "")

    if storage == STORAGE_HOSTED:
        rel = str(target.hosted_rel or "").strip()
        copy_path: Path | None = None
        if rel:
            try:
                copy_path = hosted_abs(rel, hosted_root)
            except PeriodArchiveError:
                copy_path = None
        st_copy = _stat_or_none(copy_path) if copy_path is not None else None
        if st_copy is not None:
            item.actual_size = max(0, int(st_copy.st_size))
            item.actual_mtime = _mtime_text(st_copy)
            # 托管副本只比大小（不比 mtime：复制会改写副本的 mtime）
            if size_ref > 0 and item.actual_size != size_ref:
                item.state = CHECK_CHANGED
        else:
            st_orig = _stat_or_none(target.path)
            if st_orig is not None:
                item.state = CHECK_COPY_MISSING
                item.actual_size = max(0, int(st_orig.st_size))
                item.actual_mtime = _mtime_text(st_orig)
            else:
                item.state = CHECK_MISSING
    else:
        st_orig = _stat_or_none(target.path)
        if st_orig is None:
            item.state = CHECK_MISSING
        else:
            item.actual_size = max(0, int(st_orig.st_size))
            item.actual_mtime = _mtime_text(st_orig)
            size_changed = size_ref > 0 and item.actual_size != size_ref
            mtime_changed = mtime_ref != "" and item.actual_mtime != mtime_ref
            if size_changed or mtime_changed:
                item.state = CHECK_CHANGED
    item.slow = (time.perf_counter() - t0) > CHECK_SLOW_S
    return item


def fetch_check_targets(conn: sqlite3.Connection, end_date: Any = "") -> list[CheckTarget]:
    """只读体检输入：``period_file`` 行（``end_date`` 非空则限本期）。

    Raises:
        sqlite3.Error: 查询失败（由调用方转错误码文案）；表不存在 → ``[]``。
    """
    sql = (
        "SELECT id, ts_code, end_date, title, path, storage, hosted_rel, sha256, "
        "size_bytes, mtime FROM period_file"
    )
    params: list[Any] = []
    end = str(end_date or "").strip()
    if end:
        sql += " WHERE end_date=?"
        params.append(end)
    sql += " ORDER BY end_date, ts_code, id"
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return []
        raise
    out: list[CheckTarget] = []
    for r in rows:
        # 位置索引同时兼容 tuple 与 sqlite3.Row
        out.append(
            CheckTarget(
                id=int(r[0]),
                ts_code=r[1] or "",
                end_date=r[2] or "",
                title=r[3] or "",
                path=r[4] or "",
                storage=r[5] or STORAGE_LINKED,
                hosted_rel=r[6] or "",
                sha256=r[7] or "",
                size_bytes=int(r[8] or 0),
                mtime=r[9] or "",
            )
        )
    return out


# ---------------------------------------------------------------- 期次推断 / 批量导入 / 去重文案
#: 文件名里的期次写法（中文关键词；长的优先，避免「年报」抢在「年度报告」前）
_PERIOD_CN_RE = re.compile(
    r"(?<!\d)(\d{4})\s*年\s*(第一季度|第三季度|半年度|一季|半年|中报|三季)"
)
_PERIOD_ANNUAL_RE = re.compile(r"(?<!\d)(\d{4})\s*年?\s*(年度报告|年报)")
_PERIOD_Q_RE = re.compile(r"(?<!\d)(\d{4})\s*[-_/]?\s*[Qq]([1-4])(?![0-9])")
_PERIOD_ISO_RE = re.compile(r"(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)")
_PERIOD_COMPACT_RE = re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)")
#: 季末月日（只有季末日期才算有效期次）
_QUARTER_ENDS: frozenset[tuple[int, int]] = frozenset({(3, 31), (6, 30), (9, 30), (12, 31)})


def _quarter_end_text(year: int, month: int, day: int) -> str:
    if not (1900 <= year <= 2999):
        return ""
    if (month, day) not in _QUARTER_ENDS:
        return ""
    try:
        date(year, month, day)
    except ValueError:
        return ""
    return f"{year:04d}-{month:02d}-{day:02d}"


def guess_period_from_name(filename: Any) -> str:
    """从文件名猜报告期末（仅季末；解析不到或非季末 → ``""``）。

    支持：``YYYY-MM-DD`` / ``YYYYMMDD`` / ``YYYY年(一季…年报)`` / ``YYYYQn``。
    """
    name = str(filename or "")
    if not name:
        return ""
    m = _PERIOD_CN_RE.search(name)
    if m:
        mapping = {
            "第一季度": (3, 31),
            "第三季度": (9, 30),
            "半年度": (6, 30),
            "一季": (3, 31),
            "半年": (6, 30),
            "中报": (6, 30),
            "三季": (9, 30),
        }
        md = mapping.get(m.group(2))
        if md is not None:
            text = _quarter_end_text(int(m.group(1)), md[0], md[1])
            if text:
                return text
    m = _PERIOD_ANNUAL_RE.search(name)
    if m:
        text = _quarter_end_text(int(m.group(1)), 12, 31)
        if text:
            return text
    m = _PERIOD_Q_RE.search(name)
    if m:
        q_map = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}
        md = q_map.get(int(m.group(2)))
        if md is not None:
            text = _quarter_end_text(int(m.group(1)), md[0], md[1])
            if text:
                return text
    for pat in (_PERIOD_ISO_RE, _PERIOD_COMPACT_RE):
        for m in pat.finditer(name):
            text = _quarter_end_text(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if text:
                return text
    return ""


def _import_title(base: str, ts_code: str) -> str:
    """导入条目的默认标题：剥 ``ts_code`` 前缀与单个分隔符、压空白、≤120。"""
    stem = os.path.splitext(base)[0] or base
    code = str(ts_code or "").strip()
    title = stem
    if code and title.lower().startswith(code.lower()):
        title = title[len(code):]
        title = re.sub(r"^[_\-.\s]+", "", title, count=1)
    title = " ".join(title.split())
    if not title:
        title = " ".join(stem.split())
    return title[:MAX_TITLE] or base[:MAX_TITLE]


def suggest_import_entry(path: Any, ts_code: str, end_date: Any) -> ImportSuggestion:
    """批量导入一行的预判：是否存在、默认标题/类别、是否疑似其它期次。

    文件不存在时 ``exists=False, entry=None``（不抛）。
    """
    raw = str(path or "").strip()
    base = os.path.basename(raw)
    end = str(end_date or "").strip()
    guessed = guess_period_from_name(base)
    other = bool(guessed and end and guessed != end)
    if not raw or not os.path.isfile(raw):
        return ImportSuggestion(path=raw, exists=False, entry=None, guessed_end=guessed, other_period=other)
    entry = make_file_entry(raw)
    entry = replace(
        entry,
        title=_import_title(base, ts_code),
        doc_type=guess_doc_type(base),
        pub_date="",
        source=SOURCE_IMPORT,
    )
    return ImportSuggestion(path=raw, exists=True, entry=entry, guessed_end=guessed, other_period=other)


def format_duplicate_note(hits: Iterable[DuplicateHit]) -> str:
    """内容相同提示（§6 E7/W1）；无命中 → ``""``。

    * 同档：``内容相同：该期该股已有『{title}』（路径不同，仍可保存）``
    * 跨档：``与 {ts_code} · {end_date} 的『{title}』相同[等 N 处]``
    """
    items = [h for h in (hits or ()) if h is not None]
    if not items:
        return ""
    same = [h for h in items if (h.scope or "same") == "same"]
    other = [h for h in items if (h.scope or "same") != "same"]
    parts: list[str] = []
    if same:
        parts.append(f"内容相同：该期该股已有『{same[0].title}』（路径不同，仍可保存）")
    if other:
        head = other[0]
        text = f"与 {head.ts_code} · {head.end_date} 的『{head.title}』"
        if len(other) > 1:
            text += f"等 {len(other)} 处"
        text += "相同"
        parts.append(text)
    return "；".join(parts)


# ---------------------------------------------------------------- 纯函数：操作留痕（docs/45 P1-6）
def _log_clip(text: Any, limit: int = MAX_LOG_VALUE) -> str:
    """留痕文本归一：折叠空白（首尾去空、内部连续空白压成 1 个空格），超长截断加 ``…``。

    截断后总长 ≤ ``limit``（取前 ``limit-1`` 字 + ``…``）；``limit<=0`` → ``""``。
    留痕**只存变更说明**：不写 memo/thesis 全文，也不写本地路径 / 托管相对路径 / URL。
    """
    if limit <= 0:
        return ""
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


def _log_tags_text(tags: Any) -> str:
    """标签串（留痕用）：``",".join(normalize_tags(...))``；历史脏数据退回朴素切分不抛。"""
    try:
        return ",".join(normalize_tags(tags))
    except PeriodArchiveError:
        parts: list[str] = []
        raw_items = list(tags) if isinstance(tags, (list, tuple)) else [tags]
        for raw in raw_items:
            for piece in re.split(r"[,，]", str(raw or "")):
                tag = piece.strip()
                if tag and tag not in parts:
                    parts.append(tag)
        return ",".join(parts)


def _log_file_key(path: Any) -> str:
    """文件条目身份：``normcase(normpath(path))``（**不用 id**：保存是「删掉重写」，id 每次都变）。"""
    raw = str(path or "").strip()
    if not raw:
        return ""
    return os.path.normcase(os.path.normpath(raw))


def _log_link_key(url: Any) -> str:
    """链接条目身份：URL 原文（去首尾空白）。"""
    return str(url or "").strip()


def diff_archive(
    old: ArchiveDetail | None,
    new: ArchiveDetail,
    ts_code: str,
    end_date: str,
) -> list[LogEntry]:
    """算出一份档案「从 ``old`` 到 ``new``」应写的留痕条目（纯函数、不碰 DB；docs/45 §2.2.3）。

    * ``old is None``（新建档案）→ **1 条** ``create``（不再逐条 ``add``：首建一次批量导入
      N 个文件也只有 1 条）；
    * ``old`` 存在 → note 四字段（结论 → 标签 → 备注 → 研报要点）→ 文件（身份 = path：
      先按新档顺序 add / update，再按旧档顺序 remove）→ 链接（身份 = url，同序）；
    * 完全无变化 → ``[]``。

    条目身份不用 ``id``（保存是「DELETE 全部后重写」，id 每次都会变）；``old_value`` /
    ``new_value`` 一律经 ``_log_clip`` 截断，**不含** path / hosted_rel / url / 正文全文。
    """
    code = str(ts_code or "").strip()
    end = str(end_date or "").strip()

    def _entry(
        entity: str,
        action: str,
        *,
        target: str = "",
        field: str = "",
        old_value: str = "",
        new_value: str = "",
        summary: str = "",
    ) -> LogEntry:
        return LogEntry(
            ts_code=code, end_date=end, entity=entity, action=action, target=target,
            field=field, old_value=old_value, new_value=new_value, summary=summary,
        )

    if old is None:
        return [
            _entry(
                "archive", "create", target="档案",
                summary=f"新建档案（文件 {len(new.files)} · 链接 {len(new.links)}）",
            )
        ]

    out: list[LogEntry] = []

    # ---- 档案级四字段：结论 → 标签 → 备注 → 研报要点 ----
    old_conclusion = old.conclusion or CONCLUSION_UNCHECKED
    new_conclusion = new.conclusion or CONCLUSION_UNCHECKED
    if old_conclusion != new_conclusion:
        old_cn = CONCLUSION_LABELS.get(old_conclusion, old_conclusion)
        new_cn = CONCLUSION_LABELS.get(new_conclusion, new_conclusion)
        out.append(_entry(
            "archive", "update", target="档案", field="conclusion",
            old_value=old_cn, new_value=new_cn,
            summary=f"核对结论：{old_cn} → {new_cn}",
        ))
    old_tags = _log_tags_text(old.tags)
    new_tags = _log_tags_text(new.tags)
    if old_tags != new_tags:
        shown_old = old_tags or "（无）"
        shown_new = new_tags or "（无）"
        out.append(_entry(
            "archive", "update", target="档案", field="tags",
            old_value=shown_old, new_value=shown_new,
            summary=f"标签：{shown_old} → {shown_new}",
        ))
    old_memo = str(old.memo or "").strip()
    new_memo = str(new.memo or "").strip()
    if old_memo != new_memo:
        out.append(_entry(
            "archive", "update", target="档案", field="memo",
            old_value=_log_clip(old_memo), new_value=_log_clip(new_memo),
            summary=f"修改备注（{len(old_memo)} → {len(new_memo)} 字）",
        ))
    old_thesis = str(old.thesis or "").strip()
    new_thesis = str(new.thesis or "").strip()
    if old_thesis != new_thesis:
        out.append(_entry(
            "archive", "update", target="档案", field="thesis",
            old_value=_log_clip(old_thesis), new_value=_log_clip(new_thesis),
            summary=f"修改研报要点（{len(old_thesis)} → {len(new_thesis)} 字）",
        ))

    # ---- 文件：同 path 比字段（title/doc_type/pub_date/note + storage）----
    old_files = {_log_file_key(f.path): f for f in old.files}
    new_files = {_log_file_key(f.path): f for f in new.files}
    file_fields = ("title", "doc_type", "pub_date", "note")
    for f in new.files:
        key = _log_file_key(f.path)
        title = str(f.title or "")
        label = LOG_FIELD_LABELS
        prev = old_files.get(key)
        if prev is None:
            if str(f.source or "") == SOURCE_IMPORT:
                summary = f"添加文件（批量导入）：{title}"
            else:
                summary = f"添加文件：{title}"
            out.append(_entry("file", "add", target=title, summary=summary))
            continue
        for field_key in file_fields:
            if field_key == "doc_type":
                old_raw, new_raw = prev.doc_type or "", f.doc_type or ""
                if old_raw == new_raw:
                    continue
                old_value = DOC_TYPE_TEXT.get(old_raw, old_raw)
                new_value = DOC_TYPE_TEXT.get(new_raw, new_raw)
            else:
                old_value = _log_clip(getattr(prev, field_key))
                new_value = _log_clip(getattr(f, field_key))
                if old_value == new_value:
                    continue
            out.append(_entry(
                "file", "update", target=title, field=field_key,
                old_value=old_value, new_value=new_value,
                summary=f"修改文件{label.get(field_key, field_key)}：{title}",
            ))
        prev_storage = prev.storage or STORAGE_LINKED
        next_storage = f.storage or STORAGE_LINKED
        if prev_storage != next_storage and next_storage in STORAGE_TEXT:
            if next_storage == STORAGE_HOSTED:
                action, summary = "host", f"纳入托管：{title}"
            else:
                action, summary = "unhost", f"取消托管：{title}"
            out.append(_entry(
                "file", action, target=title, field="storage",
                old_value=STORAGE_TEXT.get(prev_storage, prev_storage),
                new_value=STORAGE_TEXT.get(next_storage, next_storage),
                summary=summary,
            ))
    for f in old.files:
        if _log_file_key(f.path) in new_files:
            continue
        title = str(f.title or "")
        out.append(_entry("file", "remove", target=title, summary=f"移除文件：{title}"))

    # ---- 链接：同 url 比字段（title/link_type/pub_date/note）----
    old_links = {_log_link_key(l.url): l for l in old.links}
    new_links = {_log_link_key(l.url): l for l in new.links}
    link_fields = ("title", "link_type", "pub_date", "note")
    for l in new.links:
        key = _log_link_key(l.url)
        title = str(l.title or "")
        prev = old_links.get(key)
        if prev is None:
            out.append(_entry("link", "add", target=title, summary=f"添加链接：{title}"))
            continue
        for field_key in link_fields:
            if field_key == "link_type":
                old_raw, new_raw = prev.link_type or "", l.link_type or ""
                if old_raw == new_raw:
                    continue
                old_value = LINK_TYPE_TEXT.get(old_raw, old_raw)
                new_value = LINK_TYPE_TEXT.get(new_raw, new_raw)
            else:
                old_value = _log_clip(getattr(prev, field_key))
                new_value = _log_clip(getattr(l, field_key))
                if old_value == new_value:
                    continue
            out.append(_entry(
                "link", "update", target=title, field=field_key,
                old_value=old_value, new_value=new_value,
                summary=f"修改链接{LOG_FIELD_LABELS.get(field_key, field_key)}：{title}",
            ))
    for l in old.links:
        if _log_link_key(l.url) in new_links:
            continue
        title = str(l.title or "")
        out.append(_entry("link", "remove", target=title, summary=f"移除链接：{title}"))

    return out


# ---------------------------------------------------------------- 行转换
def _row_to_holder(r: sqlite3.Row) -> HolderStat:
    return HolderStat(
        end_date=r["end_date"],
        fetched_at=r["fetched_at"] or "",
        run_id=r["run_id"],
        pages=int(r["pages"] or 0),
        raw_rows=int(r["raw_rows"] or 0),
        raw_codes=int(r["raw_codes"] or 0),
        valid_codes=int(r["valid_codes"] or 0),
        valid_shsz=int(r["valid_shsz"] or 0),
        bj_codes=int(r["bj_codes"] or 0),
        null_codes=int(r["null_codes"] or 0),
        multi_codes=int(r["multi_codes"] or 0),
        revised_codes=int(r["revised_codes"] or 0),
        max_ann_date=r["max_ann_date"] or "",
        state=r["state"] or rp.STATE_NOT_FETCHED,
        no_change_streak=int(r["no_change_streak"] or 0),
        stable_since=r["stable_since"] or "",
        frozen=int(r["frozen"] or 0),
        new_after_freeze=int(r["new_after_freeze"] or 0),
        updated_at=r["updated_at"] or "",
    )


def _row_to_top10(r: sqlite3.Row) -> Top10Stat:
    return Top10Stat(
        dataset=r["dataset"],
        end_date=r["end_date"],
        fetched_at=r["fetched_at"] or "",
        run_id=r["run_id"],
        pages=int(r["pages"] or 0),
        raw_rows=int(r["raw_rows"] or 0),
        raw_codes=int(r["raw_codes"] or 0),
        shsz_stocks=int(r["shsz_codes"] or 0),
        bj_stocks=int(r["bj_codes"] or 0),
        boards=int(r["boards"] or 0),
        multi_ann_codes=int(r["multi_ann_codes"] or 0),
        dup_name_codes=int(r["dup_name_codes"] or 0),
        max_ann_date=r["max_ann_date"] or "",
        complete=bool(r["complete"]),
        updated_at=r["updated_at"] or "",
    )


def _row_to_note(r: sqlite3.Row, name: str = "") -> ArchiveRow:
    """``period_note`` 行 → ``ArchiveRow``（**按列名取值**，不按位置：旧库 ALTER 后
    ``thesis`` 在末尾、新库在 ``memo`` 之后）。"""
    return ArchiveRow(
        ts_code=r["ts_code"],
        end_date=r["end_date"],
        name=name,
        conclusion=r["conclusion"] or CONCLUSION_UNCHECKED,
        tags=r["tags"] or "",
        memo=r["memo"] or "",
        thesis=r["thesis"] or "",
        updated_at=r["updated_at"] or "",
        file_count=int(r["file_count"] or 0),
        link_count=int(r["link_count"] or 0),
    )


def _row_to_file(r: sqlite3.Row) -> PeriodFile:
    return PeriodFile(
        id=int(r["id"]),
        ts_code=r["ts_code"],
        end_date=r["end_date"],
        doc_type=r["doc_type"] or "other",
        title=r["title"] or "",
        path=r["path"] or "",
        ext=r["ext"] or "other",
        size_bytes=int(r["size_bytes"] or 0),
        mtime=r["mtime"] or "",
        storage=r["storage"] or STORAGE_LINKED,
        hosted_rel=r["hosted_rel"] or "",
        sha256=r["sha256"] or "",
        pub_date=r["pub_date"] or "",
        source=r["source"] or "manual",
        added_at=r["added_at"] or "",
        updated_at=r["updated_at"] or "",
        note=r["note"] or "",
    )


def _row_to_link(r: sqlite3.Row) -> PeriodLink:
    return PeriodLink(
        id=int(r["id"]),
        ts_code=r["ts_code"],
        end_date=r["end_date"],
        link_type=r["link_type"] or "other",
        title=r["title"] or "",
        url=r["url"] or "",
        pub_date=r["pub_date"] or "",
        added_at=r["added_at"] or "",
        updated_at=r["updated_at"] or "",
        note=r["note"] or "",
    )


# ---------------------------------------------------------------- 存储
class PeriodArchiveStore:
    """报告期档案库。每次操作独立连接（线程安全），不持有共享连接。"""

    def __init__(
        self,
        path: str | Path | None = None,
        now_fn=None,
        hosted_root: str | Path | None = None,
    ) -> None:
        if path is None:
            from core.store import get_store

            path = get_store().path
        self.path = Path(path)
        self._now = now_fn or _now_text
        self._lock = threading.RLock()
        self._ready = False
        #: 托管副本根目录（默认库同级 ``report_files``；**只算路径，不 mkdir**）
        self.hosted_root: Path = resolve_hosted_root(self.path, hosted_root)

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
        """只创建 8 张新表（CREATE IF NOT EXISTS），不碰任何旧表；旧库补 ``thesis`` 列。"""
        with self._lock:
            if self._ready:
                return
            conn = self._connect()
            try:
                conn.executescript(SCHEMA)
                self._migrate_columns(conn)
            finally:
                conn.close()
            self._ready = True

    @staticmethod
    def _migrate_columns(conn: sqlite3.Connection) -> None:
        """幂等列迁移（docs/45 D1）：旧库 ``period_note`` 缺 ``thesis`` 时 ALTER 补列。

        用 ``PRAGMA table_info`` 探测而不是版本号；SQLite ``ADD COLUMN`` 把列加在
        旧库列序末尾（新库在 ``memo`` 之后）→ 读取一律按列名（``sqlite3.Row``）。
        """
        cols = {r[1] for r in conn.execute("PRAGMA table_info(period_note)")}
        if "thesis" in cols:
            return
        try:
            conn.execute(
                "ALTER TABLE period_note ADD COLUMN thesis TEXT NOT NULL DEFAULT ''"
            )
        except sqlite3.OperationalError as exc:  # 并发升级：duplicate column 视为幂等
            if "duplicate column" not in str(exc).lower():
                raise

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        return row is not None

    # ---------- 托管副本（P1-1：复制 + 引用计数回收） ----------
    def hosted_abs(self, rel: str) -> Path:
        """托管相对路径 → 绝对路径（委托模块函数；非法 rel 抛 ``PeriodArchiveError``）。"""
        return hosted_abs(rel, self.hosted_root)

    def host_file(
        self,
        path: str,
        ts_code: str,
        end_date: str,
        *,
        doc_type: str = "",
        title: str = "",
        ext: str = "",
    ) -> HostedCopy:
        """把本地文件复制进 ``hosted_root`` 并算 sha256（**不写库、不改 entry**）。

        命名：``{end_date}/{ts_code}_{doc_type}_{safe_stem(title)}_{sha[:8]}.{ext}``；
        绝对路径超过 ``HOSTED_PATH_LIMIT`` 时把标题段按 10 字符递减重试，仍超即抛。

        Raises:
            PeriodArchiveError: 源缺失/不可读、无法写入、路径过长等（§6 文案）。
        """
        src = str(path or "").strip()
        base = os.path.basename(src) or src
        if not src or not os.path.isfile(src):
            raise PeriodArchiveError(f"源文件不存在（可能已移动）：{base}")
        try:
            end = rp.to_iso(end_date)
        except ValueError as exc:
            raise PeriodArchiveError(f"报告期格式无效：{end_date!r}") from exc
        meta = make_file_entry(src)
        doc = (str(doc_type or "").strip() or meta.doc_type or "other")
        name_title = str(title or "").strip() or meta.title or base
        suffix = str(ext or "").strip().lower().lstrip(".") or meta.ext or "other"
        if suffix not in ALLOWED_EXTS:
            suffix = "other"
        code = str(ts_code or "").strip()

        # 先算指纹（托管名里带 sha[:8]），再复制（复制时顺带再算一次并校核）
        sha = sha256_file(src)
        if len(sha) < 8:
            raise PeriodArchiveError(f"无法读取源文件（可能已移动或无权限）：{base}")

        target_rel = ""
        stem_limit = HOSTED_STEM_MAX
        while stem_limit >= 1:
            candidate = hosted_rel_for(
                end, code, doc, name_title, suffix, sha, stem_limit=stem_limit
            )
            if len(str(self.hosted_root / candidate)) <= HOSTED_PATH_LIMIT:
                target_rel = candidate
                break
            if stem_limit <= 1:
                break
            stem_limit = max(1, stem_limit - 10)
        if not target_rel:
            raise PeriodArchiveError(
                f"托管路径过长（>{HOSTED_PATH_LIMIT} 字符），无法托管"
            )
        target_abs = hosted_abs(target_rel, self.hosted_root)
        size, sha_copy = copy_with_sha256(src, target_abs)
        try:
            st = os.stat(src)
            mtime_text = _mtime_text(st)
        except OSError as exc:
            raise PeriodArchiveError(f"无法读取源文件（可能已移动或无权限）：{base}") from exc
        log.info(
            "纳入托管 %s · %s · %s · %s · %.1fMB",
            code or "unknown",
            end,
            target_rel,
            sha_copy[:12],
            size / 1e6,
        )
        return HostedCopy(
            hosted_rel=target_rel,
            sha256=sha_copy,
            size_bytes=size,
            mtime=mtime_text,
            ext=suffix,
        )

    def hosted_ref_count(
        self, rel: str, *, exclude_ts_code: str = "", exclude_end_date: str = ""
    ) -> int:
        """仍引用 ``rel`` 的登记行数；给 ``exclude_*`` 时排除该档案自身。"""
        text = str(rel or "").strip()
        if not text:
            return 0
        self.ensure_schema()
        ex_code = str(exclude_ts_code or "").strip()
        ex_end = str(exclude_end_date or "").strip()
        with self._read() as conn:
            if ex_code and ex_end:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM period_file WHERE hosted_rel=? "
                    "AND NOT (ts_code=? AND end_date=?)",
                    (text, ex_code, ex_end),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM period_file WHERE hosted_rel=?", (text,)
                ).fetchone()
        return int(row["n"] or 0) if row is not None else 0

    def hosted_count(self, ts_code: str, end_date: str) -> int:
        """该档 ``storage='hosted'`` 的登记行数（删除确认文案用）。"""
        self.ensure_schema()
        code = str(ts_code or "").strip()
        end = str(end_date or "").strip()
        if not code or not end:
            return 0
        with self._read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM period_file "
                "WHERE ts_code=? AND end_date=? AND storage=?",
                (code, end, STORAGE_HOSTED),
            ).fetchone()
        return int(row["n"] or 0) if row is not None else 0

    def unlink_hosted(self, rel: str) -> bool:
        """删除一个托管副本（**永不抛**）：越界/不存在/失败一律 False + ``log.warning``。"""
        text = str(rel or "").strip()
        if not text:
            return False
        try:
            target = hosted_abs(text, self.hosted_root)
        except PeriodArchiveError:
            log.warning("拒绝删除非法托管路径：%s", text[:120])
            return False
        try:
            target.unlink()
        except FileNotFoundError:
            return False
        except OSError as exc:
            log.warning("删除托管副本失败 %s：%s", text, exc)
            return False
        return True

    def _reclaim_hosted(self, rels: Iterable[str]) -> int:
        """回收一批托管副本：仅当无任何登记引用时删文件；返回实际删除数（永不抛）。

        必须在 DB 事务**提交之后**调用（D10）。
        """
        removed = 0
        seen: set[str] = set()
        for raw in rels or ():
            rel = str(raw or "").strip()
            if not rel or rel in seen:
                continue
            seen.add(rel)
            try:
                if self.hosted_ref_count(rel) > 0:
                    continue
                if self.unlink_hosted(rel):
                    removed += 1
            except Exception:  # noqa: BLE001 - 清理失败只记日志，绝不影响主流程
                log.warning("回收托管副本异常：%s", rel, exc_info=True)
        return removed

    def find_same_content(
        self,
        sha256: str,
        *,
        ts_code: str = "",
        end_date: str = "",
        exclude_paths: Iterable[str] = (),
        limit: int = 3,
    ) -> list[DuplicateHit]:
        """按内容指纹找其它登记：同档在前（``scope="same"``）、跨档在后（``"other"``）。

        两路查询均走 ``idx_period_file_sha``；``exclude_paths`` 里的路径不返回。
        """
        sha = str(sha256 or "").strip().lower()
        max_n = max(0, int(limit or 0))
        if not sha or max_n <= 0:
            return []
        self.ensure_schema()
        code = str(ts_code or "").strip()
        end = str(end_date or "").strip()
        excluded = [str(p) for p in (exclude_paths or ()) if str(p or "").strip()]
        marks = ",".join("?" * len(excluded))
        hits: list[DuplicateHit] = []
        seen_paths: set[str] = set()
        with self._read() as conn:
            if code and end:
                sql = (
                    "SELECT ts_code, end_date, title, path FROM period_file "
                    "WHERE ts_code=? AND end_date=? AND sha256=?"
                )
                params: list[Any] = [code, end, sha]
                if excluded:
                    sql += f" AND path NOT IN ({marks})"
                    params.extend(excluded)
                sql += " ORDER BY id LIMIT ?"
                params.append(max_n)
                for r in conn.execute(sql, params).fetchall():
                    path = r[3] or ""
                    if path in seen_paths:
                        continue
                    seen_paths.add(path)
                    hits.append(
                        DuplicateHit(
                            ts_code=r[0] or "",
                            end_date=r[1] or "",
                            title=r[2] or "",
                            path=path,
                            scope="same",
                        )
                    )
            remain = max_n - len(hits)
            if remain > 0:
                sql = "SELECT ts_code, end_date, title, path FROM period_file WHERE sha256=?"
                params = [sha]
                if code and end:
                    sql += " AND NOT (ts_code=? AND end_date=?)"
                    params.extend([code, end])
                if excluded:
                    sql += f" AND path NOT IN ({marks})"
                    params.extend(excluded)
                sql += " ORDER BY id LIMIT ?"
                params.append(remain)
                for r in conn.execute(sql, params).fetchall():
                    row_code = r[0] or ""
                    row_end = r[1] or ""
                    path = r[3] or ""
                    if path in seen_paths:
                        continue
                    seen_paths.add(path)
                    scope = "same" if (code and end and row_code == code and row_end == end) else "other"
                    hits.append(
                        DuplicateHit(
                            ts_code=row_code,
                            end_date=row_end,
                            title=r[2] or "",
                            path=path,
                            scope=scope,
                        )
                    )
        return hits[:max_n]

    # ---------- 只读查询 ----------
    def stocks(self, active_only: bool = True, keyword: str = "") -> list[StockOption]:
        """股票下拉池：``dim_stock``（默认只在册 active=1）；旧表缺失返回空。"""
        self.ensure_schema()
        kw = str(keyword or "").strip()
        with self._read() as conn:
            if not self._table_exists(conn, "dim_stock"):
                return []
            sql = "SELECT code, name FROM dim_stock"
            clauses: list[str] = []
            params: list[Any] = []
            if active_only:
                clauses.append("active=1")
            if kw:
                like = f"%{kw}%"
                clauses.append("(code LIKE ? OR COALESCE(name,'') LIKE ?)")
                params.extend([like, like])
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY code"
            rows = conn.execute(sql, params).fetchall()
        return [StockOption(code=r["code"], name=(r["name"] or "")) for r in rows]

    def stock_name(self, ts_code: str) -> str:
        self.ensure_schema()
        with self._read() as conn:
            if not self._table_exists(conn, "dim_stock"):
                return ""
            row = conn.execute(
                "SELECT name FROM dim_stock WHERE code=?", (str(ts_code or "").strip(),)
            ).fetchone()
        return (row["name"] or "") if row is not None else ""

    def period_brief(self, end_date: str) -> dict[str, Any] | None:
        """单个期次的只读元信息（弹窗标题/头部用）。"""
        self.ensure_schema()
        try:
            end = rp.to_iso(end_date)
        except ValueError as exc:
            raise PeriodArchiveError(f"报告期格式无效：{end_date!r}") from exc
        with self._read() as conn:
            if not self._table_exists(conn, "dim_report_period"):
                return None
            row = conn.execute(
                "SELECT end_date, kind, fiscal_year, deadline FROM dim_report_period WHERE end_date=?",
                (end,),
            ).fetchone()
        if row is None:
            return None
        return {
            "end_date": row["end_date"],
            "kind": row["kind"],
            "kind_label": kind_label_of(row["kind"]),
            "fiscal_year": int(row["fiscal_year"] or 0),
            "deadline": row["deadline"] or "",
        }

    def overview(self, ts_code: str = "") -> list[PeriodOverview]:
        """期次总览（按报告期降序）：以 ``dim_report_period`` 为唯一期次轴。

        Args:
            ts_code: 非空时附件计数 ``file_count/link_count/has_note`` 只统计该股
                （页面「股票」筛选 / 左侧附件列用）；其余字段与全量一致。
        """
        self.ensure_schema()
        code = str(ts_code or "").strip()
        now = self._now()
        today = now[:10]
        with self._read() as conn:
            if not self._table_exists(conn, "dim_report_period"):
                return []
            holder_map: dict[str, HolderStat] = {}
            if self._table_exists(conn, "holder_period_stat"):
                for r in conn.execute("SELECT * FROM holder_period_stat"):
                    holder_map[r["end_date"]] = _row_to_holder(r)
            float_map: dict[str, Top10Stat] = {}
            holders_map: dict[str, Top10Stat] = {}
            if self._table_exists(conn, "top10_period_stat"):
                for r in conn.execute("SELECT * FROM top10_period_stat"):
                    stat = _row_to_top10(r)
                    if stat.dataset == DATASET_FLOATHOLDERS:
                        float_map[stat.end_date] = stat
                    elif stat.dataset == DATASET_HOLDERS:
                        holders_map[stat.end_date] = stat
            file_map = self._count_by_end(conn, "period_file", code)
            link_map = self._count_by_end(conn, "period_link", code)
            if code:
                note_set = {
                    r["end_date"]
                    for r in conn.execute(
                        "SELECT end_date FROM period_note WHERE ts_code=?", (code,)
                    )
                }
            else:
                note_set = {
                    r["end_date"] for r in conn.execute("SELECT DISTINCT end_date FROM period_note")
                }
            rows = conn.execute(
                "SELECT end_date, kind, fiscal_year, deadline, created_at "
                "FROM dim_report_period ORDER BY end_date DESC"
            ).fetchall()
            universe = self._universe(conn)
        window = tuple(rp.completed_quarter_ends(today=today, limit=TOP10_WINDOW))
        out: list[PeriodOverview] = []
        for r in rows:
            end = r["end_date"]
            kind = r["kind"] or rp.kind_of(end)
            file_count = file_map.get(end, 0)
            link_count = link_map.get(end, 0)
            out.append(
                PeriodOverview(
                    end_date=end,
                    kind=kind,
                    kind_label=kind_label_of(kind),
                    fiscal_year=int(r["fiscal_year"] or 0),
                    deadline=r["deadline"] or "",
                    created_at=r["created_at"] or "",
                    holder=holder_map.get(end),
                    float_stat=float_map.get(end),
                    holders_stat=holders_map.get(end),
                    today=today,
                    top10_window=window,
                    universe=universe,
                    file_count=file_count,
                    link_count=link_count,
                    has_note=end in note_set,
                    counts_scope=code,
                )
            )
        return out

    @staticmethod
    def _count_by_end(conn: sqlite3.Connection, table: str, code: str) -> dict[str, int]:
        if code:
            rows = conn.execute(
                f"SELECT end_date, COUNT(*) AS n FROM {table} WHERE ts_code=? GROUP BY end_date",
                (code,),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT end_date, COUNT(*) AS n FROM {table} GROUP BY end_date"
            ).fetchall()
        return {r["end_date"]: int(r["n"] or 0) for r in rows}

    @staticmethod
    def _universe(conn: sqlite3.Connection) -> int:
        if not PeriodArchiveStore._table_exists(conn, "dim_stock"):
            return 0
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM dim_stock WHERE active=1 AND exchange IN ('SH','SZ')"
        ).fetchone()
        return int(row["n"] or 0) if row is not None else 0

    @staticmethod
    def _like(keyword: str) -> str:
        esc = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{esc}%"

    @staticmethod
    def _tag_like(tag: str) -> str:
        """标签精确匹配模式（配合 ``(',' || n.tags || ',') LIKE ? ESCAPE '\\'``）。

        ``tags`` 存 ASCII 逗号拼接（``",".join(tag_list)``）→ 两端补逗号后按
        ``%,{tag},%`` 匹配；标签里的 ``%`` / ``_`` / ``\\`` 先转义，防误匹配。
        """
        esc = tag.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%,{esc},%"

    def archives(
        self, end_date: str, keyword: str = "", ts_code: str = "", tag: str = ""
    ) -> list[ArchiveRow]:
        """本期档案（一行一只）；``keyword`` 匹配代码/名称/标签/备注/研报要点/文件与链接标题。

        Args:
            tag: 非空时只回含该标签的档案（精确匹配；与 ``keyword`` / ``ts_code`` 取交集）。
        """
        self.ensure_schema()
        try:
            end = rp.to_iso(end_date)
        except ValueError as exc:
            raise PeriodArchiveError(f"报告期格式无效：{end_date!r}") from exc
        kw = str(keyword or "").strip()
        code = str(ts_code or "").strip()
        tag_text = str(tag or "").strip()
        with self._read() as conn:
            has_stock = self._table_exists(conn, "dim_stock")
            sql = (
                "SELECT n.ts_code, n.end_date, n.conclusion, n.tags, n.memo, n.thesis, n.updated_at, "
                "(SELECT COUNT(*) FROM period_file f WHERE f.ts_code=n.ts_code AND f.end_date=n.end_date) AS file_count, "
                "(SELECT COUNT(*) FROM period_link l WHERE l.ts_code=n.ts_code AND l.end_date=n.end_date) AS link_count"
            )
            if has_stock:
                sql += ", COALESCE(s.name,'') AS name"
            sql += " FROM period_note n"
            if has_stock:
                sql += " LEFT JOIN dim_stock s ON s.code = n.ts_code"
            clauses = ["n.end_date = ?"]
            params: list[Any] = [end]
            if code:
                clauses.append("n.ts_code = ?")
                params.append(code)
            if tag_text:
                clauses.append("(',' || n.tags || ',') LIKE ? ESCAPE '\\'")
                params.append(self._tag_like(tag_text))
            if kw:
                like = self._like(kw)
                sub = (
                    "(n.ts_code LIKE ? ESCAPE '\\' "
                    + ("OR COALESCE(s.name,'') LIKE ? ESCAPE '\\' " if has_stock else "")
                    + "OR n.tags LIKE ? ESCAPE '\\' "
                    "OR n.memo LIKE ? ESCAPE '\\' "
                    "OR n.thesis LIKE ? ESCAPE '\\' "
                    "OR EXISTS (SELECT 1 FROM period_file f2 WHERE f2.ts_code=n.ts_code "
                    "AND f2.end_date=n.end_date AND f2.title LIKE ? ESCAPE '\\') "
                    "OR EXISTS (SELECT 1 FROM period_link l2 WHERE l2.ts_code=n.ts_code "
                    "AND l2.end_date=n.end_date AND (l2.title LIKE ? ESCAPE '\\' OR l2.url LIKE ? ESCAPE '\\')))"
                )
                clauses.append(sub)
                params.extend([like] * (8 if has_stock else 7))
            sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY n.updated_at DESC, n.ts_code"
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_note(r, r["name"] if has_stock else "") for r in rows]

    def archive(self, ts_code: str, end_date: str) -> ArchiveDetail | None:
        """一份档案的全部内容（note + files + links）；不存在返回 ``None``。"""
        self.ensure_schema()
        code = str(ts_code or "").strip()
        try:
            end = rp.to_iso(end_date)
        except ValueError as exc:
            raise PeriodArchiveError(f"报告期格式无效：{end_date!r}") from exc
        if not code:
            return None
        with self._read() as conn:
            return self._read_detail(conn, code, end)

    def _read_detail(
        self, conn: sqlite3.Connection, code: str, end: str
    ) -> ArchiveDetail | None:
        """在给定连接上读一份档案（``archive()`` 与 ``save_archive()`` 的 diff 共用）。

        与 ``archive()`` 同 SQL；note 不存在返回 ``None``。列一律按名取（``sqlite3.Row``）。
        """
        note = conn.execute(
            "SELECT * FROM period_note WHERE ts_code=? AND end_date=?", (code, end)
        ).fetchone()
        if note is None:
            return None
        files = conn.execute(
            "SELECT * FROM period_file WHERE ts_code=? AND end_date=? ORDER BY id",
            (code, end),
        ).fetchall()
        links = conn.execute(
            "SELECT * FROM period_link WHERE ts_code=? AND end_date=? ORDER BY id",
            (code, end),
        ).fetchall()
        name = ""
        if self._table_exists(conn, "dim_stock"):
            row = conn.execute("SELECT name FROM dim_stock WHERE code=?", (code,)).fetchone()
            if row is not None:
                name = row["name"] or ""
        return ArchiveDetail(
            ts_code=code,
            end_date=end,
            name=name,
            conclusion=note["conclusion"] or CONCLUSION_UNCHECKED,
            tags=normalize_tags(note["tags"] or ""),
            memo=note["memo"] or "",
            thesis=note["thesis"] or "",
            created_at=note["created_at"] or "",
            updated_at=note["updated_at"] or "",
            files=[_row_to_file(r) for r in files],
            links=[_row_to_link(r) for r in links],
        )

    def logs(self, end_date: str, ts_code: str = "", limit: int = LOG_LIMIT) -> list[LogEntry]:
        """操作留痕（docs/45 P1-6）：本期最近 ``limit`` 条，按 ``seq`` 降序（最新在前）。

        Args:
            end_date: 报告期（``YYYY-MM-DD``；非法格式抛 ``PeriodArchiveError``）。
            ts_code: 非空时只回该股（页面单期浏览不传；「按股」备选）。
            limit: 最多回多少条；``<= 0`` 直接返回 ``[]``（不读库）；非法值按 ``LOG_LIMIT``。

        孤儿日志是**特性**：档案删了仍可查它曾经存在过（不建外键、删档案不删日志）。
        """
        self.ensure_schema()
        try:
            end = rp.to_iso(end_date)
        except ValueError as exc:
            raise PeriodArchiveError(f"报告期格式无效：{end_date!r}") from exc
        try:
            lim = int(limit)
        except (TypeError, ValueError):
            lim = LOG_LIMIT
        if lim <= 0:
            return []
        code = str(ts_code or "").strip()
        sql = (
            "SELECT seq, at, ts_code, end_date, entity, action, target, field, "
            "old_value, new_value, summary FROM period_item_log WHERE end_date=?"
        )
        params: list[Any] = [end]
        if code:
            sql += " AND ts_code=?"
            params.append(code)
        sql += " ORDER BY seq DESC LIMIT ?"
        params.append(lim)
        with self._read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            LogEntry(
                ts_code=r["ts_code"] or "",
                end_date=r["end_date"] or "",
                entity=r["entity"] or "",
                action=r["action"] or "",
                target=r["target"] or "",
                field=r["field"] or "",
                old_value=r["old_value"] or "",
                new_value=r["new_value"] or "",
                summary=r["summary"] or "",
                at=r["at"] or "",
            )
            for r in rows
        ]

    @staticmethod
    def _write_log(conn: sqlite3.Connection, entries: Iterable[LogEntry], now: str) -> int:
        """把留痕条目写进 ``period_item_log``（**必须在调用方的业务事务内**）。

        * 逐条校验 ``entity`` / ``action`` 白名单，不合法抛 ``PeriodArchiveError`` ——
          在事务内抛出 → 业务写与留痕一起回滚（原子：要么都成功要么都不留痕）；
        * 所有文本列经 ``_log_clip`` 截断（``summary`` 用 ``MAX_LOG_SUMMARY``）；``at`` 取
          ``now``（本次写操作的 ``_now()``，同一事务内所有条目同一时间）。
        * 只 INSERT：不建触发器、不 UPDATE、不 DELETE。

        Returns:
            实际写入的行数。
        """
        rows: list[tuple[str, ...]] = []
        for entry in entries:
            if entry.entity not in LOG_ENTITIES or entry.action not in LOG_ACTIONS:
                raise PeriodArchiveError(
                    f"留痕事件无效：{entry.entity}/{entry.action}"
                )
            rows.append((
                str(now or ""),
                _log_clip(entry.ts_code),
                _log_clip(entry.end_date),
                entry.entity,
                entry.action,
                _log_clip(entry.target),
                _log_clip(entry.field),
                _log_clip(entry.old_value),
                _log_clip(entry.new_value),
                _log_clip(entry.summary, MAX_LOG_SUMMARY),
            ))
        for row in rows:
            conn.execute(
                "INSERT INTO period_item_log(at, ts_code, end_date, entity, action, target, "
                "field, old_value, new_value, summary) VALUES (?,?,?,?,?,?,?,?,?,?)",
                row,
            )
        return len(rows)

    #: ``log_period_event`` 允许的动作（``update`` 留给 A2 期级备注变更）
    PERIOD_LOG_ACTIONS: tuple[str, ...] = ("freeze", "reopen", "fetch", "backfill", "update")

    def log_period_event(
        self,
        end_date: str,
        action: str,
        *,
        target: str = "",
        summary: str = "",
        old_value: str = "",
        new_value: str = "",
        field: str = "",
    ) -> bool:
        """期次写操作留痕（docs/46 C1/P1-7）：``entity='period'``、``ts_code=''``，独立事务写 1 条。

        与档案 4 个写入点不同，封存/拉取/回填走各自 store 的事务（跨模块表依赖不做同事务）：
        业务**成功后**由页面调用本方法，审计旁路独立提交；留痕失败只在调用方 ``log.warning``，
        **不回退业务**。取消 / 失败不写留痕。

        Args:
            end_date: 报告期（``YYYY-MM-DD``；非法抛 ``PeriodArchiveError``）。
            action: ``freeze`` / ``reopen`` / ``fetch`` / ``backfill`` / ``update``（A2 备注），
                不在白名单抛 ``PeriodArchiveError("留痕事件无效：period/…")`` 且 0 行。
            target: 对象（整期 / 股东户数 / 十大流通 / 十大股东 / 期级备注）。
            summary: 摘要（经 ``_log_clip`` ≤ ``MAX_LOG_SUMMARY``）。
            old_value / new_value / field: 给 A2 备注变更用（其余留空）。
        """
        self.ensure_schema()
        try:
            end = rp.to_iso(end_date)
        except ValueError as exc:
            raise PeriodArchiveError(f"报告期格式无效：{end_date!r}") from exc
        if action not in LOG_ACTIONS or action not in self.PERIOD_LOG_ACTIONS:
            raise PeriodArchiveError(f"留痕事件无效：period/{action}")
        entry = LogEntry(
            ts_code="",
            end_date=end,
            entity="period",
            action=action,
            target=target,
            field=field,
            old_value=old_value,
            new_value=new_value,
            summary=summary,
        )
        now = self._now()
        with self._tx() as conn:
            n = self._write_log(conn, [entry], now)
        return n == 1

    def memo_of(self, end_date: str) -> str:
        """期级备注（docs/46 A2）：读 ``period_memo``，无行返回 ``""``。

        ``end_date`` 非法抛 ``PeriodArchiveError``；不校验备注内容、不改任何旧表。
        """
        self.ensure_schema()
        try:
            end = rp.to_iso(end_date)
        except ValueError as exc:
            raise PeriodArchiveError(f"报告期格式无效：{end_date!r}") from exc
        with self._read() as conn:
            row = conn.execute(
                "SELECT memo FROM period_memo WHERE end_date=?", (end,)
            ).fetchone()
        return str(row["memo"] or "") if row is not None else ""

    def set_memo(self, end_date: str, memo: str) -> bool:
        """期级备注 upsert（docs/46 A2）：去首尾空白；空串 = 删除该行；成功返回 True。

        > ``MAX_PERIOD_MEMO``（500 字）抛 ``PeriodArchiveError("期级备注过长（≤500 字）")``；
        非法 ``end_date`` 抛 ``PeriodArchiveError``。本方法**不写留痕**：由调用方（页面）
        在同一业务成功后调用 ``log_period_event(end, "update", target="期级备注",
        field="memo", …)`` 独立事务记录（审计旁路，失败不回退备注）。
        """
        self.ensure_schema()
        try:
            end = rp.to_iso(end_date)
        except ValueError as exc:
            raise PeriodArchiveError(f"报告期格式无效：{end_date!r}") from exc
        value = clean_period_memo(memo)
        now = self._now()
        with self._tx() as conn:
            if value:
                conn.execute(
                    "INSERT OR REPLACE INTO period_memo(end_date, memo, updated_at) "
                    "VALUES (?,?,?)",
                    (end, value, now),
                )
            else:
                conn.execute("DELETE FROM period_memo WHERE end_date=?", (end,))
        return True

    def revisions(self, end_date: str, limit: int = 200) -> list[PeriodRevision]:
        """股东户数修订日志（只读 ``holder_num_revision``；旧表缺失返回空）。"""
        self.ensure_schema()
        try:
            end = rp.to_iso(end_date)
        except ValueError as exc:
            raise PeriodArchiveError(f"报告期格式无效：{end_date!r}") from exc
        with self._read() as conn:
            if not self._table_exists(conn, "holder_num_revision"):
                return []
            rows = conn.execute(
                "SELECT seq, ts_code, end_date, old_ann_date, old_num, new_ann_date, new_num, "
                "kind, detected_at FROM holder_num_revision WHERE end_date=? "
                "ORDER BY seq DESC LIMIT ?",
                (end, int(limit)),
            ).fetchall()
        return [
            PeriodRevision(
                seq=int(r["seq"]),
                ts_code=r["ts_code"],
                end_date=r["end_date"],
                old_ann_date=r["old_ann_date"] or "",
                old_num=r["old_num"],
                new_ann_date=r["new_ann_date"] or "",
                new_num=r["new_num"],
                kind=r["kind"],
                detected_at=r["detected_at"] or "",
            )
            for r in rows
        ]

    def tag_stats(self, end_date: str = "") -> list[TagStat]:
        """标签统计（docs/45 P1-9）：返回 ``count`` 降序、同数按 ``tag`` 升序。

        Args:
            end_date: 空 = 全量档案；非空 = 只统计该期档案。

        读 ``period_note(end_date, tags, updated_at)`` 内存聚合（行数小）：
        每条档案经 ``normalize_tags`` 切分（同档重复标签已去重）；每条档案对
        某标签计 1，期次去重降序，``last_at = max(updated_at)``。
        """
        self.ensure_schema()
        end = ""
        if str(end_date or "").strip():
            try:
                end = rp.to_iso(end_date)
            except ValueError as exc:
                raise PeriodArchiveError(f"报告期格式无效：{end_date!r}") from exc
        with self._read() as conn:
            if end:
                rows = conn.execute(
                    "SELECT end_date, tags, updated_at FROM period_note WHERE end_date=?",
                    (end,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT end_date, tags, updated_at FROM period_note"
                ).fetchall()
        counts: dict[str, int] = {}
        periods: dict[str, set[str]] = {}
        last_at: dict[str, str] = {}
        for r in rows:
            raw_tags = r["tags"] or ""
            try:
                tag_list = normalize_tags(raw_tags)
            except PeriodArchiveError:
                # 历史脏数据（超长/超量标签）不让统计整页失败：退回朴素切分
                tag_list = [t.strip() for t in re.split(r"[,，]", str(raw_tags)) if t.strip()]
            if not tag_list:
                continue
            end_text = str(r["end_date"] or "")
            at = str(r["updated_at"] or "")
            for tag in tag_list:
                counts[tag] = counts.get(tag, 0) + 1
                periods.setdefault(tag, set()).add(end_text)
                if at > last_at.get(tag, ""):
                    last_at[tag] = at
        out = [
            TagStat(
                tag=tag,
                count=n,
                periods=tuple(sorted(periods.get(tag, ()), reverse=True)),
                last_at=last_at.get(tag, ""),
            )
            for tag, n in counts.items()
        ]
        out.sort(key=lambda s: (-s.count, s.tag))
        return out

    def todo_scan(self) -> list[TodoRow]:
        """按期聚合两类库内待办计数（docs/45 P1-5；零 DDL、纯派生）。

        返回 ``period_note`` 里出现过的**所有** ``end_date``（``fill_items=()``）：

        * ``no_file``：该期档案里未挂任何 ``period_file`` 的只数（链接不计）；
        * ``unchecked``：该期档案 ``conclusion = 'unchecked'`` 的只数。

        待回填（缺口 / 采集中）由页面拿 ``overview()`` + ``todo_of()`` 合成；
        1 条聚合 SQL（``NOT EXISTS`` 走 ``idx_period_file_archive``）。
        """
        self.ensure_schema()
        with self._read() as conn:
            rows = conn.execute(
                "SELECT n.end_date AS end_date, "
                "SUM(CASE WHEN NOT EXISTS (SELECT 1 FROM period_file f "
                "WHERE f.ts_code = n.ts_code AND f.end_date = n.end_date) "
                "THEN 1 ELSE 0 END) AS no_file, "
                "SUM(CASE WHEN n.conclusion = ? THEN 1 ELSE 0 END) AS unchecked "
                "FROM period_note n GROUP BY n.end_date ORDER BY n.end_date DESC",
                (CONCLUSION_UNCHECKED,),
            ).fetchall()
        return [
            TodoRow(
                end_date=r["end_date"],
                fill_items=(),
                no_file=int(r["no_file"] or 0),
                unchecked=int(r["unchecked"] or 0),
            )
            for r in rows
        ]

    # ---------- 写入（只写本模块新建的 5 张表；留痕与业务同事务） ----------
    def save_archive(
        self,
        ts_code: str,
        end_date: str,
        *,
        conclusion: str = CONCLUSION_UNCHECKED,
        tags: Any = None,
        memo: Any = "",
        thesis: Any = None,
        files: Iterable[Any] | None = None,
        links: Iterable[Any] | None = None,
    ) -> SaveResult:
        """保存一份档案（单事务）：upsert ``period_note`` + 删除并重写条目行。

        Args:
            thesis: 研报要点（docs/45 P1-9）。``None`` = 保留旧值（新建则 ``''``）；
                其它值经 ``clean_thesis`` 校验后覆盖。计入「空档案不保存」判定
                （只填研报要点也能保存）。

        留痕（docs/45 P1-6）：同一事务内读旧档 → 写 → 读回新档 → ``diff_archive`` →
        ``period_item_log``（``SaveResult.logged`` 为本次留痕行数；无改动为 0）。
        ``log.info`` 只记计数与代码/期次，不记正文、路径、URL。

        Raises:
            PeriodArchiveError: 校验失败（文案可直接给用户看）。
        """
        self.ensure_schema()
        code = str(ts_code or "").strip()
        if not code:
            raise PeriodArchiveError("请先选择股票")
        try:
            end = rp.to_iso(end_date)
        except ValueError as exc:
            raise PeriodArchiveError(f"报告期格式无效：{end_date!r}") from exc
        conclusion = str(conclusion or CONCLUSION_UNCHECKED).strip()
        if conclusion not in CONCLUSION_LABELS:
            raise PeriodArchiveError(f"未知核对结论：{conclusion}")
        memo_text = str(memo or "").strip()
        if len(memo_text) > MAX_MEMO:
            raise PeriodArchiveError(f"备注过长（≤{MAX_MEMO} 字）")
        if thesis is not None:
            thesis_text = clean_thesis(thesis)
        else:
            # thesis=None：保留旧值（新建则 ''）；「空档案」判定用最终将落库的值
            thesis_text = ""
            with self._read() as conn:
                old_thesis_row = conn.execute(
                    "SELECT thesis FROM period_note WHERE ts_code=? AND end_date=?",
                    (code, end),
                ).fetchone()
            if old_thesis_row is not None:
                thesis_text = old_thesis_row["thesis"] or ""
        tag_list = normalize_tags(tags)
        file_list, dup_files = self._normalize_files(files or [])
        link_list, dup_links = self._normalize_links(links or [])
        if not (
            conclusion != CONCLUSION_UNCHECKED
            or tag_list
            or memo_text
            or thesis_text
            or file_list
            or link_list
        ):
            raise PeriodArchiveError("空档案不保存（至少填结论 / 标签 / 备注 / 文件 / 链接 之一）")

        now = self._now()
        logged = 0
        with self._tx() as conn:
            if not self._table_exists(conn, "dim_stock"):
                raise PeriodArchiveError("数据库缺少 dim_stock（旧表未建立），暂不能保存档案")
            if not self._table_exists(conn, "dim_report_period"):
                raise PeriodArchiveError("数据库缺少 dim_report_period（旧表未建立），暂不能保存档案")
            stock = conn.execute("SELECT 1 FROM dim_stock WHERE code=?", (code,)).fetchone()
            if stock is None:
                raise PeriodArchiveError(f"股票代码不在 dim_stock：{code}")
            period = conn.execute(
                "SELECT 1 FROM dim_report_period WHERE end_date=?", (end,)
            ).fetchone()
            if period is None:
                raise PeriodArchiveError(f"报告期不在 dim_report_period：{end}")

            # 留痕（docs/45 P1-6）：写之前先读旧档，写完再读回新档，同事务内 diff → 写日志
            old_detail = self._read_detail(conn, code, end)
            old_note = conn.execute(
                "SELECT created_at FROM period_note WHERE ts_code=? AND end_date=?", (code, end)
            ).fetchone()
            created = old_note is None
            created_at = (old_note["created_at"] if old_note is not None else "") or now
            old_file_added = {
                r["path"]: (r["added_at"] or "")
                for r in conn.execute(
                    "SELECT path, added_at FROM period_file WHERE ts_code=? AND end_date=?",
                    (code, end),
                )
            }
            old_link_added = {
                r["url"]: (r["added_at"] or "")
                for r in conn.execute(
                    "SELECT url, added_at FROM period_link WHERE ts_code=? AND end_date=?",
                    (code, end),
                )
            }
            old_hosted_rels = {
                (r["hosted_rel"] or "")
                for r in conn.execute(
                    "SELECT DISTINCT hosted_rel FROM period_file "
                    "WHERE ts_code=? AND end_date=? AND hosted_rel<>''",
                    (code, end),
                )
            }
            conn.execute(
                "INSERT INTO period_note(ts_code, end_date, conclusion, tags, memo, thesis, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(ts_code, end_date) DO UPDATE SET "
                "conclusion=excluded.conclusion, tags=excluded.tags, memo=excluded.memo, "
                "thesis=excluded.thesis, updated_at=excluded.updated_at",
                (
                    code, end, conclusion, ",".join(tag_list), memo_text, thesis_text,
                    created_at, now,
                ),
            )
            conn.execute("DELETE FROM period_file WHERE ts_code=? AND end_date=?", (code, end))
            for f in file_list:
                added = old_file_added.get(f.path) or (f.added_at or "") or now
                conn.execute(
                    "INSERT INTO period_file(ts_code, end_date, doc_type, title, path, ext, "
                    "size_bytes, mtime, storage, hosted_rel, sha256, pub_date, source, "
                    "added_at, updated_at, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        code, end, f.doc_type, f.title, f.path, f.ext, int(f.size_bytes),
                        f.mtime, f.storage, f.hosted_rel, f.sha256, f.pub_date, f.source,
                        added, now, f.note,
                    ),
                )
            conn.execute("DELETE FROM period_link WHERE ts_code=? AND end_date=?", (code, end))
            for l in link_list:
                added = old_link_added.get(l.url) or (l.added_at or "") or now
                conn.execute(
                    "INSERT INTO period_link(ts_code, end_date, link_type, title, url, pub_date, "
                    "added_at, updated_at, note) VALUES (?,?,?,?,?,?,?,?,?)",
                    (code, end, l.link_type, l.title, l.url, l.pub_date, added, now, l.note),
                )
            # 留痕：读回刚写入的新档 → 与写前的旧档 diff → 同事务落 period_item_log
            new_detail = self._read_detail(conn, code, end)
            entries = diff_archive(old_detail, new_detail, code, end) if new_detail else []
            logged = self._write_log(conn, entries, now)
        # 事务已提交：仅回收「本次重写剔除且已无任何登记引用」的托管副本
        new_rels = {str(f.hosted_rel or "").strip() for f in file_list if f.hosted_rel}
        removed = self._reclaim_hosted(old_hosted_rels - new_rels)
        if removed:
            log.info("回收托管副本 %s 份（%s · %s）", removed, code, end)
        log.info(
            "保存报告期档案 %s · %s · 文件 %s · 链接 %s", code, end, len(file_list), len(link_list)
        )
        if logged:
            log.info("留痕 %s 条 · %s · %s", logged, code, end)
        return SaveResult(
            ts_code=code,
            end_date=end,
            files=len(file_list),
            links=len(link_list),
            created=created,
            skipped_files=dup_files,
            skipped_links=dup_links,
            hosted_removed=removed,
            logged=logged,
        )

    def _normalize_files(self, files: Iterable[Any]) -> tuple[list[PeriodFile], int]:
        out: list[PeriodFile] = []
        seen: set[str] = set()
        dup = 0
        for raw in files:
            if isinstance(raw, PeriodFile):
                src = raw
            elif isinstance(raw, dict):
                src = PeriodFile(
                    path=str(raw.get("path") or ""),
                    title=str(raw.get("title") or ""),
                    doc_type=str(raw.get("doc_type") or ""),
                    ext=str(raw.get("ext") or ""),
                    size_bytes=int(raw.get("size_bytes") or 0),
                    mtime=str(raw.get("mtime") or ""),
                    pub_date=str(raw.get("pub_date") or ""),
                    note=str(raw.get("note") or ""),
                    storage=str(raw.get("storage") or STORAGE_LINKED),
                    hosted_rel=str(raw.get("hosted_rel") or ""),
                    sha256=str(raw.get("sha256") or ""),
                    source=str(raw.get("source") or "manual"),
                    added_at=str(raw.get("added_at") or ""),
                )
            else:
                raise PeriodArchiveError("文件条目格式无效")
            raw_path = str(src.path or "").strip()
            if not raw_path:
                raise PeriodArchiveError("文件路径不能为空")
            path = os.path.normpath(raw_path)
            if not os.path.isabs(path):
                raise PeriodArchiveError(f"文件路径必须是绝对路径：{raw_path}")
            key = os.path.normcase(path)
            if key in seen:
                dup += 1
                continue
            seen.add(key)
            base = os.path.basename(path)
            title = clean_title(src.title, field_label="文件标题", default=os.path.splitext(base)[0] or base)
            doc_type = (src.doc_type or guess_doc_type(base) or "other").strip()
            if doc_type not in DOC_TYPE_TEXT:
                raise PeriodArchiveError(f"未知文件类别：{doc_type}")
            if not src.doc_type:
                doc_type = guess_doc_type(base)
            ext = (src.ext or "").strip().lower().lstrip(".")
            if ext not in ALLOWED_EXTS:
                ext = normalize_ext(base)
            storage = (src.storage or STORAGE_LINKED).strip()
            if storage not in STORAGES:
                raise PeriodArchiveError(f"未知存储方式：{storage}")
            source = (src.source or "manual").strip()
            if source not in SOURCES:
                raise PeriodArchiveError(f"未知来源：{source}")
            size_bytes = max(0, int(src.size_bytes or 0))
            mtime = str(src.mtime or "")
            # 登记时 stat 一次（字典/手工入参没有元信息时补齐；已给值不覆盖）
            if (not mtime or size_bytes == 0) and os.path.exists(path):
                try:
                    st = os.stat(path)
                    if not mtime:
                        mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))
                    if size_bytes == 0:
                        size_bytes = max(0, int(st.st_size))
                except OSError:
                    pass
            # 指纹：入参已带非空 sha256 → 原样保留不重算；空且文件在 → 现算（≤阈值）
            sha256_value = str(src.sha256 or "")
            if not sha256_value and os.path.exists(path):
                sha256_value = sha256_file(path, limit_bytes=HASH_SYNC_MAX_BYTES)
            out.append(
                PeriodFile(
                    path=path,
                    title=title,
                    doc_type=doc_type,
                    ext=ext,
                    size_bytes=size_bytes,
                    mtime=mtime,
                    pub_date=clean_pub_date(src.pub_date),
                    note=clean_note(src.note),
                    storage=storage,
                    hosted_rel=str(src.hosted_rel or ""),
                    sha256=sha256_value,
                    source=source,
                    added_at=str(src.added_at or ""),
                )
            )
        return out, dup

    def _normalize_links(self, links: Iterable[Any]) -> tuple[list[PeriodLink], int]:
        out: list[PeriodLink] = []
        seen: set[str] = set()
        dup = 0
        for raw in links:
            if isinstance(raw, PeriodLink):
                src = raw
            elif isinstance(raw, dict):
                src = PeriodLink(
                    url=str(raw.get("url") or ""),
                    title=str(raw.get("title") or ""),
                    link_type=str(raw.get("link_type") or "other"),
                    pub_date=str(raw.get("pub_date") or ""),
                    note=str(raw.get("note") or ""),
                    added_at=str(raw.get("added_at") or ""),
                )
            else:
                raise PeriodArchiveError("链接条目格式无效")
            url = validate_url(src.url)
            if url in seen:
                dup += 1
                continue
            seen.add(url)
            link_type = (src.link_type or "other").strip()
            if link_type not in LINK_TYPE_TEXT:
                raise PeriodArchiveError(f"未知链接类型：{link_type}")
            title = clean_title(src.title, field_label="链接标题", default=default_link_title(url))
            out.append(
                PeriodLink(
                    url=url,
                    title=title,
                    link_type=link_type,
                    pub_date=clean_pub_date(src.pub_date),
                    note=clean_note(src.note),
                    added_at=str(src.added_at or ""),
                )
            )
        return out, dup

    def _remove_original_files(self, paths: Iterable[str]) -> tuple[int, int, int, int]:
        """删除登记原文件（**永不抛**）：返回（已删 / 已缺失 / 跨档共享保留 / 失败）。

        同路径只处理一次；仍被其它 ``period_file`` 行引用的路径保留（跨档共享），
        避免删一份档案把另一份档案的文件删没。仅删普通文件，不删目录。
        """
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in paths or ():
            text = str(raw or "").strip()
            if not text:
                continue
            norm = os.path.normcase(os.path.abspath(text))
            if norm in seen:
                continue
            seen.add(norm)
            cleaned.append(text)
        if not cleaned:
            return 0, 0, 0, 0
        try:
            with self._read() as conn:
                remaining = {
                    os.path.normcase(os.path.abspath(r["path"]))
                    for r in conn.execute("SELECT path FROM period_file").fetchall()
                    if str(r["path"] or "").strip()
                }
        except Exception:  # noqa: BLE001 —— 查引用失败时保守处理：全部视为共享不删
            log.warning("删除档案：查询剩余文件引用失败，原文件一律保留", exc_info=True)
            return 0, 0, len(cleaned), 0
        removed = missing = shared = failed = 0
        for text in cleaned:
            norm = os.path.normcase(os.path.abspath(text))
            if norm in remaining:
                shared += 1
                continue
            try:
                if not os.path.exists(text):
                    missing += 1
                    continue
                if not os.path.isfile(text) or os.path.islink(text):
                    failed += 1
                    log.warning("拒绝删除非普通文件：%s", text)
                    continue
                os.remove(text)
                removed += 1
            except FileNotFoundError:
                missing += 1
            except OSError as exc:
                failed += 1
                log.warning("删除登记原文件失败 %s：%s", text, exc)
        return removed, missing, shared, failed

    def delete_archive(self, ts_code: str, end_date: str) -> DeleteResult:
        """删除一份档案（级联删 3 表行 + 删除登记的磁盘文件）。

        * 托管副本：提交后按引用计数回收无任何登记引用的副本（``hosted``）；
        * 登记原文件（``period_file.path``，含托管条目的原始路径）：提交后删除；
          仍被其它档案登记引用的路径保留（``originals_shared``）；文件本就不存在
          计入 ``originals_missing``；删除失败只记日志计入 ``originals_failed``，
          **不回滚**登记删除、不抛异常；
        * 留痕（docs/45 P1-6）：删到 ≥1 行时，同事务写 1 条 ``delete``（``summary``
          用**删除前**统计的文件/链接数）；磁盘删除结果只进 ``log.info``，不写表。
        """
        self.ensure_schema()
        code = str(ts_code or "").strip()
        end = str(end_date or "").strip()
        if not code or not end:
            return DeleteResult()
        now = self._now()
        logged = 0
        rels: list[str] = []
        paths: list[str] = []
        with self._tx() as conn:
            file_rows = conn.execute(
                "SELECT path, hosted_rel FROM period_file WHERE ts_code=? AND end_date=?",
                (code, end),
            ).fetchall()
            rels = [str(r["hosted_rel"] or "") for r in file_rows if str(r["hosted_rel"] or "")]
            paths = [str(r["path"] or "") for r in file_rows if str(r["path"] or "")]
            n_note = conn.execute(
                "DELETE FROM period_note WHERE ts_code=? AND end_date=?", (code, end)
            ).rowcount
            n_file = conn.execute(
                "DELETE FROM period_file WHERE ts_code=? AND end_date=?", (code, end)
            ).rowcount
            n_link = conn.execute(
                "DELETE FROM period_link WHERE ts_code=? AND end_date=?", (code, end)
            ).rowcount
            if max(0, n_note) + max(0, n_file) + max(0, n_link) >= 1:
                logged = self._write_log(
                    conn,
                    [
                        LogEntry(
                            ts_code=code,
                            end_date=end,
                            entity="archive",
                            action="delete",
                            target="档案",
                            summary=(
                                f"删除档案（文件 {max(0, n_file)} · 链接 {max(0, n_link)}）"
                            ),
                        )
                    ],
                    now,
                )
        hosted = self._reclaim_hosted(rels) if rels else 0
        orig_removed, orig_missing, orig_shared, orig_failed = (
            self._remove_original_files(paths) if paths else (0, 0, 0, 0)
        )
        res = DeleteResult(
            note=max(0, n_note),
            files=max(0, n_file),
            links=max(0, n_link),
            hosted=hosted,
            logged=logged,
            originals_removed=orig_removed,
            originals_missing=orig_missing,
            originals_shared=orig_shared,
            originals_failed=orig_failed,
        )
        if res.total:
            log.info("删除报告期档案 %s · %s · %s · 磁盘删除 %s", code, end, res, res.disk_removed)
        if logged:
            log.info("留痕 %s 条 · %s · %s", logged, code, end)
        return res

    def remove_file(self, file_id: int, ts_code: str = "", end_date: str = "") -> bool:
        """移除单个文件登记（只删登记行）；提交后回收无引用的托管副本（原文件不动）。

        留痕（docs/45 P1-6）：``DELETE`` 前先取该行 ``title`` / ``ts_code`` / ``end_date``
        （调用方没传 ``ts_code``/``end_date`` 时也照样能写对归属），删到 1 行 → 同事务写
        1 条 ``remove``（``target`` = 旧标题）。
        """
        self.ensure_schema()
        rels: list[str] = []
        with self._tx() as conn:
            if ts_code and end_date:
                rows = conn.execute(
                    "SELECT hosted_rel, title, ts_code, end_date FROM period_file "
                    "WHERE id=? AND ts_code=? AND end_date=?",
                    (int(file_id), ts_code, end_date),
                ).fetchall()
                rels = [(r["hosted_rel"] or "") for r in rows]
                cur = conn.execute(
                    "DELETE FROM period_file WHERE id=? AND ts_code=? AND end_date=?",
                    (int(file_id), ts_code, end_date),
                )
            else:
                rows = conn.execute(
                    "SELECT hosted_rel, title, ts_code, end_date FROM period_file WHERE id=?",
                    (int(file_id),),
                ).fetchall()
                rels = [(r["hosted_rel"] or "") for r in rows]
                cur = conn.execute("DELETE FROM period_file WHERE id=?", (int(file_id),))
            deleted = cur.rowcount > 0
            if deleted and rows:
                row = rows[0]
                title = str(row["title"] or "")
                self._write_log(
                    conn,
                    [
                        LogEntry(
                            ts_code=str(row["ts_code"] or ""),
                            end_date=str(row["end_date"] or ""),
                            entity="file",
                            action="remove",
                            target=title,
                            summary=f"移除文件：{title}",
                        )
                    ],
                    self._now(),
                )
        if deleted and rels:
            self._reclaim_hosted(rels)
        return deleted

    def remove_link(self, link_id: int, ts_code: str = "", end_date: str = "") -> bool:
        """移除单个链接登记。

        留痕（docs/45 P1-6）：``DELETE`` 前先取该行 ``title`` / ``ts_code`` / ``end_date``，
        删到 1 行 → 同事务写 1 条 ``remove``（``target`` = 旧标题）。
        """
        self.ensure_schema()
        with self._tx() as conn:
            if ts_code and end_date:
                rows = conn.execute(
                    "SELECT title, ts_code, end_date FROM period_link "
                    "WHERE id=? AND ts_code=? AND end_date=?",
                    (int(link_id), ts_code, end_date),
                ).fetchall()
                cur = conn.execute(
                    "DELETE FROM period_link WHERE id=? AND ts_code=? AND end_date=?",
                    (int(link_id), ts_code, end_date),
                )
            else:
                rows = conn.execute(
                    "SELECT title, ts_code, end_date FROM period_link WHERE id=?",
                    (int(link_id),),
                ).fetchall()
                cur = conn.execute("DELETE FROM period_link WHERE id=?", (int(link_id),))
            deleted = cur.rowcount > 0
            if deleted and rows:
                row = rows[0]
                title = str(row["title"] or "")
                self._write_log(
                    conn,
                    [
                        LogEntry(
                            ts_code=str(row["ts_code"] or ""),
                            end_date=str(row["end_date"] or ""),
                            entity="link",
                            action="remove",
                            target=title,
                            summary=f"移除链接：{title}",
                        )
                    ],
                    self._now(),
                )
            return deleted

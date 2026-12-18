"""股东户数（``stk_holdernumber``）取数、报告期规整与版本管理。

三层：
* ``raw_holder_num``：原始公告，PK(ts_code, end_date, ann_date)，只增不删；
* ``cur_holder_num``：当前口径，每 (ts_code, end_date) 一行——按 ann_date 取最新非空值；
* ``holder_num_revision``：当前值发生变化时的审计日志。

另含期次统计表 ``holder_period_stat`` 与批次日志 ``holder_ingest_run``，以及只读
时点查询 ``as_of``（只用 ann_date ≤ as_of 的公告，防前视）。设计见 docs/32。
"""
from __future__ import annotations

import collections
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

import requests

from core import report_period as rp
from core.applog import get_logger
from core.swmap import TUSHARE_API, load_token

log = get_logger("holder_num")

#: stk_holdernumber 单次返回上限；返回达到该值必须 offset 翻页，否则静默截断
PAGE_LIMIT = 5500
API_NAME = "stk_holdernumber"
MAX_PAGES = 12
REQUEST_TIMEOUT = 60.0

SCHEMA = rp.PERIOD_SCHEMA + """
CREATE TABLE IF NOT EXISTS raw_holder_num (
    ts_code      TEXT NOT NULL,
    end_date     TEXT NOT NULL,
    ann_date     TEXT NOT NULL,
    holder_num   INTEGER,
    first_seen_at TEXT NOT NULL DEFAULT '',
    last_seen_at TEXT NOT NULL DEFAULT '',
    run_id       INTEGER,
    PRIMARY KEY (ts_code, end_date, ann_date)
);
CREATE INDEX IF NOT EXISTS idx_raw_holder_end ON raw_holder_num(end_date);
CREATE INDEX IF NOT EXISTS idx_raw_holder_ann ON raw_holder_num(ann_date);

CREATE TABLE IF NOT EXISTS cur_holder_num (
    ts_code        TEXT NOT NULL,
    end_date       TEXT NOT NULL,
    ann_date       TEXT NOT NULL DEFAULT '',
    holder_num     INTEGER,
    status         TEXT NOT NULL DEFAULT 'null',   -- ok / null
    versions       INTEGER NOT NULL DEFAULT 0,
    distinct_values INTEGER NOT NULL DEFAULT 0,
    revision_count INTEGER NOT NULL DEFAULT 0,
    conflict       INTEGER NOT NULL DEFAULT 0,
    updated_at     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (ts_code, end_date)
);
CREATE INDEX IF NOT EXISTS idx_cur_holder_end ON cur_holder_num(end_date);

CREATE TABLE IF NOT EXISTS holder_num_revision (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_code       TEXT NOT NULL,
    end_date      TEXT NOT NULL,
    old_ann_date  TEXT NOT NULL DEFAULT '',
    old_num       INTEGER,
    new_ann_date  TEXT NOT NULL DEFAULT '',
    new_num       INTEGER,
    kind          TEXT NOT NULL,                  -- fill_null / revise / conflict
    detected_at   TEXT NOT NULL DEFAULT '',
    run_id        INTEGER
);
CREATE INDEX IF NOT EXISTS idx_holder_rev_end ON holder_num_revision(end_date, ts_code);

CREATE TABLE IF NOT EXISTS holder_period_stat (
    end_date         TEXT PRIMARY KEY,
    fetched_at       TEXT NOT NULL DEFAULT '',
    run_id           INTEGER,
    pages            INTEGER NOT NULL DEFAULT 0,
    raw_rows         INTEGER NOT NULL DEFAULT 0,
    raw_codes        INTEGER NOT NULL DEFAULT 0,
    valid_codes      INTEGER NOT NULL DEFAULT 0,
    valid_shsz       INTEGER NOT NULL DEFAULT 0,
    bj_codes         INTEGER NOT NULL DEFAULT 0,
    null_codes       INTEGER NOT NULL DEFAULT 0,
    multi_codes      INTEGER NOT NULL DEFAULT 0,
    revised_codes    INTEGER NOT NULL DEFAULT 0,
    max_ann_date     TEXT NOT NULL DEFAULT '',
    state            TEXT NOT NULL DEFAULT 'not_fetched',
    no_change_streak INTEGER NOT NULL DEFAULT 0,
    stable_since     TEXT NOT NULL DEFAULT '',
    frozen           INTEGER NOT NULL DEFAULT 0,
    new_after_freeze INTEGER NOT NULL DEFAULT 0,
    updated_at       TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS holder_ingest_run (
    run_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    end_date       TEXT NOT NULL,
    started_at     TEXT NOT NULL DEFAULT '',
    finished_at    TEXT NOT NULL DEFAULT '',
    pages          INTEGER NOT NULL DEFAULT 0,
    rows_fetched   INTEGER NOT NULL DEFAULT 0,
    rows_inserted  INTEGER NOT NULL DEFAULT 0,
    resolved_changed INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'running',
    error          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_holder_run_end ON holder_ingest_run(end_date);
"""

REVISION_KIND_LABELS = {
    "fill_null": "空值补数",
    "revise": "数值修订",
    "conflict": "同日冲突",
}


class HolderError(RuntimeError):
    """取数或入库失败（界面直接展示人话）。"""


# ---------------------------------------------------------------- 数据对象
@dataclass(frozen=True)
class RawRecord:
    ts_code: str
    end_date: str
    ann_date: str
    holder_num: int | None


@dataclass(frozen=True)
class FetchResult:
    rows: list[RawRecord]
    pages: int = 1


@dataclass(frozen=True)
class ResolvedValue:
    ann_date: str
    holder_num: int | None
    status: str                    # ok / null
    versions: int
    distinct_values: int
    conflict: bool


@dataclass
class PeriodInfo:
    end_date: str
    kind: str = rp.KIND_PARTIAL
    fiscal_year: int = 0
    deadline: str = ""
    created_at: str = ""
    note: str = ""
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
    def kind_label(self) -> str:
        return rp.KIND_LABELS.get(self.kind, self.kind)

    @property
    def state_label(self) -> str:
        if self.state == rp.STATE_FROZEN and self.new_after_freeze:
            return "已封存·有修订"
        if self.kind == rp.KIND_PARTIAL and self.state == rp.STATE_COLLECTING and self.raw_rows:
            return "部分披露"
        return rp.STATE_LABELS.get(self.state, self.state)

    @property
    def is_partial(self) -> bool:
        return self.kind == rp.KIND_PARTIAL

    @property
    def coverage_text(self) -> str:
        if self.raw_rows <= 0:
            return "未拉取"
        if self.kind == rp.KIND_PARTIAL:
            return f"{self.valid_shsz} 只"
        return f"沪深 {self.valid_shsz} 只"

    @property
    def display_label(self) -> str:
        """下拉展示文案：日期 · 类型 · 状态 · 覆盖。"""
        if self.raw_rows <= 0:
            return f"{self.end_date} · {self.kind_label} · 未拉取"
        tag = "月度" if self.kind == rp.KIND_PARTIAL else self.kind_label
        return f"{self.end_date} · {tag} · {self.state_label} · {self.coverage_text}"

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class IngestResult:
    end_date: str
    pages: int
    rows_fetched: int
    rows_inserted: int
    raw_updated: int
    cur_changed: int
    revisions_added: int
    period: PeriodInfo

    @property
    def summary(self) -> str:
        p = self.period
        bits = [
            f"{self.end_date}：原始 {self.rows_fetched} 行",
            f"新增 {self.rows_inserted} 行",
            f"有效 {p.valid_shsz} 只（沪深）",
        ]
        if self.revisions_added:
            bits.append(f"修订 {self.revisions_added} 条")
        bits.append(p.state_label)
        return " · ".join(bits)


@dataclass(frozen=True)
class HolderChangeRow:
    ts_code: str
    code: str
    name: str = ""
    cur_num: int | None = None
    prev_num: int | None = None
    change_num: int | None = None
    pct: float | None = None
    end_date: str = ""
    prev_end_date: str = ""
    cur_ann_date: str = ""
    prev_ann_date: str = ""
    l1_code: str = ""
    l1_name: str = ""
    l2_code: str = ""
    l2_name: str = ""
    abnormal: bool = False
    note: str = ""


@dataclass
class RevisionRow:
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
        return REVISION_KIND_LABELS.get(self.kind, self.kind)


# ---------------------------------------------------------------- 解析纯函数
def parse_holder_num(value: Any) -> int | None:
    """Tushare 的 holder_num → int 或 None。空串 / '-' / 非法都算缺失，绝不填 0。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value == value and value not in (float("inf"), float("-inf")) else None
    text = str(value).strip().replace(",", "")
    if not text or text in {"-", "--", "nan", "None", "null"}:
        return None
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def normalize_raw_records(records: Sequence[RawRecord], end_date: str) -> list[RawRecord]:
    """统一期次/公告日格式，过滤期次不匹配/缺代码/缺公告日的脏行，并按
    (ts_code, ann_date) 去重（同键取最后一条）。"""
    end = rp.to_iso(end_date)
    out: dict[tuple[str, str], RawRecord] = {}
    skipped = 0
    for rec in records:
        code = str(rec.ts_code or "").strip().upper()
        if not code:
            skipped += 1
            continue
        try:
            rec_end = rp.to_iso(rec.end_date or end)
            ann = rp.to_iso(rec.ann_date)
        except ValueError:
            skipped += 1
            continue
        if rec_end != end:
            skipped += 1
            continue
        out[(code, ann)] = RawRecord(code, end, ann, parse_holder_num(rec.holder_num))
    if skipped:
        log.warning("股东户数原始行清洗：跳过 %s 行（期次不匹配或缺键）", skipped)
    return list(out.values())


def resolve_records(records: Sequence[RawRecord]) -> ResolvedValue:
    """一组 (同一股、同一期) 的原始公告 → 当前值。

    - 最新非空 ``ann_date`` 的值胜出；全部为空 → status='null'，取最新公告日；
    - 同 ``ann_date`` 若出现多个不同非空值 → conflict=True；
    - versions = 原始公告数；distinct_values = 非空不同值个数。
    """
    ordered = sorted(records, key=lambda r: r.ann_date or "")
    nonnull = [r for r in ordered if r.holder_num is not None]
    by_ann: dict[str, set[int]] = collections.defaultdict(set)
    for r in nonnull:
        by_ann[r.ann_date].add(int(r.holder_num))
    conflict = any(len(vals) > 1 for vals in by_ann.values())
    distinct = len({int(r.holder_num) for r in nonnull})
    if nonnull:
        chosen = nonnull[-1]
        return ResolvedValue(chosen.ann_date, int(chosen.holder_num), "ok",
                             len(ordered), distinct, conflict)
    latest = ordered[-1].ann_date if ordered else ""
    return ResolvedValue(latest, None, "null", len(ordered), 0, conflict)


def _now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 网络取数
def _default_poster(api_name: str, params: dict[str, Any]) -> dict[str, Any]:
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
                raise HolderError(f"Tushare {api_name} 返回错误：{payload.get('msg') or payload.get('code')}")
            return payload
        except HolderError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 网络异常重试
            last_err = exc
            log.warning("Tushare %s 第 %s/3 次失败：%s", api_name, attempt + 1, exc)
            if attempt < 2:
                time.sleep(1.0 * (attempt + 1))
    raise HolderError(f"Tushare {api_name} 请求失败：{last_err}")


def fetch_period_raw(
    end_date: str,
    poster: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> FetchResult:
    """按 enddate 全量拉取某报告期（自动 offset 翻页，防止 5500 行静默截断）。"""
    end = rp.to_iso(end_date)
    compact = rp.to_compact(end)
    poster = poster or _default_poster
    raw_rows: list[RawRecord] = []
    pages = 0
    offset = 0
    while True:
        if pages >= MAX_PAGES:
            raise HolderError(f"报告期 {end} 超过 {MAX_PAGES} 页仍未取完，已中止以免静默截断")
        params: dict[str, Any] = {"enddate": compact}
        if offset:
            params["offset"] = offset
        payload = poster(API_NAME, params)
        pages += 1
        data = payload.get("data") or {}
        fields = data.get("fields") or []
        items = data.get("items") or []
        if not fields:
            fields = ["ts_code", "ann_date", "end_date", "holder_num"]
        for item in items:
            rec = dict(zip(fields, item)) if not isinstance(item, dict) else dict(item)
            try:
                raw_rows.append(RawRecord(
                    ts_code=str(rec.get("ts_code") or ""),
                    end_date=rp.to_iso(rec.get("end_date") or end),
                    ann_date=rp.to_iso(rec.get("ann_date") or ""),
                    holder_num=parse_holder_num(rec.get("holder_num")),
                ))
            except ValueError:
                continue
        if len(items) < PAGE_LIMIT:
            break
        offset += PAGE_LIMIT
    return FetchResult(rows=normalize_raw_records(raw_rows, end), pages=pages)


# ---------------------------------------------------------------- 存储
def _load_swmap():
    """名称/行业补充：映射表缺失时返回 None，不阻断数据层。"""
    try:
        from core.swmap import get_map

        return get_map()
    except Exception as exc:  # noqa: BLE001
        log.warning("读取申万映射表失败：%s", exc)
        return None


class HolderNumStore:
    """股东户数报告期库。每次操作用独立连接（线程安全），不持有共享连接。"""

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
                now = self._now()
                rows = [
                    (end, rp.kind_of(end), int(end[:4]), rp.deadline_of(end), now, "")
                    for end in rp.quarter_ends()
                ]
                conn.executemany(
                    "INSERT OR IGNORE INTO dim_report_period"
                    "(end_date, kind, fiscal_year, deadline, created_at, note) VALUES(?,?,?,?,?,?)",
                    rows,
                )
            finally:
                conn.close()
            self._ready = True

    def _ensure_period_row(self, conn: sqlite3.Connection, end_date: str, note: str = "") -> None:
        end = rp.to_iso(end_date)
        now = self._now()
        conn.execute(
            "INSERT OR IGNORE INTO dim_report_period"
            "(end_date, kind, fiscal_year, deadline, created_at, note) VALUES(?,?,?,?,?,?)",
            (end, rp.kind_of(end), int(end[:4]), rp.deadline_of(end), now, note),
        )

    # ---------- 入库 ----------
    def ingest_period(
        self,
        end_date: str,
        *,
        fetcher: Callable[[str], FetchResult | Sequence[RawRecord]] | None = None,
    ) -> IngestResult:
        """拉取并归并一个报告期（幂等）。异常包装为 HolderError 向上抛。"""
        self.ensure_schema()
        end = rp.to_iso(end_date)
        started = self._now()
        run_id: int | None = None
        try:
            fetch = fetcher or fetch_period_raw
            got = fetch(end)
            if isinstance(got, FetchResult):
                fetched, pages = list(got.rows), max(1, int(got.pages))
            else:
                fetched, pages = list(got), 1
            fetched = normalize_raw_records(fetched, end)
        except Exception as exc:
            msg = str(exc) or type(exc).__name__
            if isinstance(exc, HolderError):
                detail = msg
            else:
                detail = f"拉取股东户数失败：{msg}"
            self._log_failed_run(end, started, detail)
            if isinstance(exc, HolderError):
                raise
            raise HolderError(detail) from exc

        with self._tx() as conn:
            self._ensure_period_row(conn, end)
            cur = conn.execute(
                "INSERT INTO holder_ingest_run(end_date, started_at, status) VALUES(?,?, 'running')",
                (end, started),
            )
            run_id = int(cur.lastrowid)
            now = self._now()
            rows_inserted, raw_updated = self._store_raw(conn, end, fetched, run_id, now)
            cur_changed, revisions_added = self._rebuild_current(conn, end, run_id, now)
            prev = conn.execute(
                "SELECT * FROM holder_period_stat WHERE end_date=?", (end,)
            ).fetchone()
            period = self._write_stat(
                conn, end, fetched_at=now, run_id=run_id, pages=pages,
                prev_stat=prev, changed=(rows_inserted > 0 or raw_updated > 0 or cur_changed > 0),
                now=now,
            )
            conn.execute(
                "UPDATE holder_ingest_run SET finished_at=?, pages=?, rows_fetched=?, "
                "rows_inserted=?, resolved_changed=?, status='ok' WHERE run_id=?",
                (self._now(), pages, len(fetched), rows_inserted, cur_changed, run_id),
            )
        result = IngestResult(
            end_date=end, pages=pages, rows_fetched=len(fetched),
            rows_inserted=rows_inserted, raw_updated=raw_updated,
            cur_changed=cur_changed, revisions_added=revisions_added, period=period,
        )
        log.info("股东户数入库完成 · %s", result.summary)
        return result

    def _log_failed_run(self, end: str, started: str, error: str) -> None:
        try:
            with self._tx() as conn:
                self._ensure_period_row(conn, end)
                conn.execute(
                    "INSERT INTO holder_ingest_run(end_date, started_at, finished_at, status, error) "
                    "VALUES(?,?,?, 'failed', ?)",
                    (end, started, self._now(), str(error)[:500]),
                )
        except sqlite3.Error as exc:
            log.warning("记录失败批次日志失败：%s", exc)

    def _store_raw(
        self,
        conn: sqlite3.Connection,
        end: str,
        records: Sequence[RawRecord],
        run_id: int,
        now: str,
    ) -> tuple[int, int]:
        existing = {
            (r["ts_code"], r["ann_date"]): r["holder_num"]
            for r in conn.execute(
                "SELECT ts_code, ann_date, holder_num FROM raw_holder_num WHERE end_date=?", (end,)
            )
        }
        inserted = 0
        updated = 0
        for rec in records:
            key = (rec.ts_code, rec.ann_date)
            if key not in existing:
                conn.execute(
                    "INSERT INTO raw_holder_num"
                    "(ts_code, end_date, ann_date, holder_num, first_seen_at, last_seen_at, run_id) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (rec.ts_code, end, rec.ann_date, rec.holder_num, now, now, run_id),
                )
                inserted += 1
                existing[key] = rec.holder_num
            else:
                if existing[key] != rec.holder_num:
                    updated += 1
                    existing[key] = rec.holder_num
                conn.execute(
                    "UPDATE raw_holder_num SET holder_num=?, last_seen_at=?, run_id=? "
                    "WHERE ts_code=? AND end_date=? AND ann_date=?",
                    (rec.holder_num, now, run_id, rec.ts_code, end, rec.ann_date),
                )
        return inserted, updated

    def _rebuild_current(
        self, conn: sqlite3.Connection, end: str, run_id: int | None, now: str
    ) -> tuple[int, int]:
        raw_rows = conn.execute(
            "SELECT ts_code, ann_date, holder_num FROM raw_holder_num WHERE end_date=? "
            "ORDER BY ts_code, ann_date, rowid",
            (end,),
        ).fetchall()
        by_code: dict[str, list[RawRecord]] = collections.defaultdict(list)
        for r in raw_rows:
            by_code[r["ts_code"]].append(
                RawRecord(r["ts_code"], end, r["ann_date"], r["holder_num"])
            )
        old_rows = {
            r["ts_code"]: dict(r)
            for r in conn.execute("SELECT * FROM cur_holder_num WHERE end_date=?", (end,))
        }
        changed = 0
        revisions = 0
        for ts_code, records in by_code.items():
            res = resolve_records(records)
            old = old_rows.get(ts_code)
            if old is None:
                conn.execute(
                    "INSERT INTO cur_holder_num"
                    "(ts_code, end_date, ann_date, holder_num, status, versions, distinct_values, "
                    "revision_count, conflict, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (ts_code, end, res.ann_date, res.holder_num, res.status, res.versions,
                     res.distinct_values, 0, int(res.conflict), now),
                )
                changed += 1
                continue
            kind = ""
            if old["status"] != res.status or old["holder_num"] != res.holder_num:
                kind = "fill_null" if old["status"] != "ok" else "revise"
            elif res.conflict and not old["conflict"]:
                kind = "conflict"
            rev_count = int(old["revision_count"] or 0)
            if kind:
                conn.execute(
                    "INSERT INTO holder_num_revision"
                    "(ts_code, end_date, old_ann_date, old_num, new_ann_date, new_num, "
                    "kind, detected_at, run_id) VALUES(?,?,?,?,?,?,?,?,?)",
                    (ts_code, end, old["ann_date"], old["holder_num"], res.ann_date,
                     res.holder_num, kind, now, run_id),
                )
                rev_count += 1
                revisions += 1
            fields = (
                res.ann_date, res.holder_num, res.status, res.versions,
                res.distinct_values, rev_count, int(res.conflict),
            )
            old_fields = (
                old["ann_date"], old["holder_num"], old["status"], int(old["versions"]),
                int(old["distinct_values"]), int(old["revision_count"]), int(old["conflict"]),
            )
            if fields != old_fields:
                conn.execute(
                    "UPDATE cur_holder_num SET ann_date=?, holder_num=?, status=?, versions=?, "
                    "distinct_values=?, revision_count=?, conflict=?, updated_at=? "
                    "WHERE ts_code=? AND end_date=?",
                    (*fields, now, ts_code, end),
                )
                changed += 1
        return changed, revisions

    def _period_aggregates(self, conn: sqlite3.Connection, end: str) -> dict[str, Any]:
        agg = conn.execute(
            "SELECT COUNT(*) AS raw_rows, COUNT(DISTINCT ts_code) AS raw_codes, "
            "COALESCE(MAX(ann_date), '') AS max_ann_date, "
            "COALESCE(SUM(CASE WHEN holder_num IS NULL THEN 1 ELSE 0 END), 0) AS raw_nulls "
            "FROM raw_holder_num WHERE end_date=?",
            (end,),
        ).fetchone()
        raw_rows = int(agg["raw_rows"] or 0)
        raw_codes = int(agg["raw_codes"] or 0)
        valid_codes = int(conn.execute(
            "SELECT COUNT(*) FROM cur_holder_num WHERE end_date=? AND status='ok'", (end,)
        ).fetchone()[0])
        valid_shsz = int(conn.execute(
            "SELECT COUNT(*) FROM cur_holder_num WHERE end_date=? AND status='ok' "
            "AND (ts_code LIKE '%.SH' OR ts_code LIKE '%.SZ')",
            (end,),
        ).fetchone()[0])
        bj_codes = int(conn.execute(
            "SELECT COUNT(DISTINCT ts_code) FROM raw_holder_num "
            "WHERE end_date=? AND ts_code LIKE '%.BJ'",
            (end,),
        ).fetchone()[0])
        multi_codes = int(conn.execute(
            "SELECT COUNT(*) FROM (SELECT ts_code FROM raw_holder_num WHERE end_date=? "
            "GROUP BY ts_code HAVING COUNT(*) > 1)",
            (end,),
        ).fetchone()[0])
        revised_codes = int(conn.execute(
            "SELECT COUNT(*) FROM cur_holder_num WHERE end_date=? AND revision_count > 0", (end,)
        ).fetchone()[0])
        return {
            "raw_rows": raw_rows,
            "raw_codes": raw_codes,
            "valid_codes": valid_codes,
            "valid_shsz": valid_shsz,
            "bj_codes": bj_codes,
            "null_codes": max(0, raw_codes - valid_codes),
            "multi_codes": multi_codes,
            "revised_codes": revised_codes,
            "max_ann_date": str(agg["max_ann_date"] or ""),
        }

    def _write_stat(
        self,
        conn: sqlite3.Connection,
        end: str,
        *,
        fetched_at: str,
        run_id: int | None,
        pages: int,
        prev_stat: sqlite3.Row | None,
        changed: bool,
        now: str,
    ) -> PeriodInfo:
        aggs = self._period_aggregates(conn, end)
        prev_state = str(prev_stat["state"]) if prev_stat else rp.STATE_NOT_FETCHED
        prev_streak = int(prev_stat["no_change_streak"] or 0) if prev_stat else 0
        prev_since = str(prev_stat["stable_since"] or "") if prev_stat else ""
        prev_new = int(prev_stat["new_after_freeze"] or 0) if prev_stat else 0
        today = now[:10]
        dim = conn.execute(
            "SELECT deadline FROM dim_report_period WHERE end_date=?", (end,)
        ).fetchone()
        deadline = str(dim["deadline"] or "") if dim else rp.deadline_of(end)
        decision = rp.transition_state(
            prev_state, changed=changed, streak=prev_streak, today=today,
            deadline=deadline, stable_since=prev_since,
            has_rows=(aggs["raw_rows"] > 0),
        )
        frozen_flag = 1 if decision.state == rp.STATE_FROZEN else 0
        if prev_state == rp.STATE_FROZEN:
            new_after_freeze = 1 if (changed or prev_new) else 0
        else:
            new_after_freeze = 0
        conn.execute(
            "INSERT INTO holder_period_stat("
            "end_date, fetched_at, run_id, pages, raw_rows, raw_codes, valid_codes, valid_shsz, "
            "bj_codes, null_codes, multi_codes, revised_codes, max_ann_date, state, "
            "no_change_streak, stable_since, frozen, new_after_freeze, updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(end_date) DO UPDATE SET "
            "fetched_at=excluded.fetched_at, run_id=excluded.run_id, pages=excluded.pages, "
            "raw_rows=excluded.raw_rows, raw_codes=excluded.raw_codes, "
            "valid_codes=excluded.valid_codes, valid_shsz=excluded.valid_shsz, "
            "bj_codes=excluded.bj_codes, null_codes=excluded.null_codes, "
            "multi_codes=excluded.multi_codes, revised_codes=excluded.revised_codes, "
            "max_ann_date=excluded.max_ann_date, state=excluded.state, "
            "no_change_streak=excluded.no_change_streak, stable_since=excluded.stable_since, "
            "frozen=excluded.frozen, new_after_freeze=excluded.new_after_freeze, "
            "updated_at=excluded.updated_at",
            (
                end, fetched_at, run_id, int(pages), aggs["raw_rows"], aggs["raw_codes"],
                aggs["valid_codes"], aggs["valid_shsz"], aggs["bj_codes"], aggs["null_codes"],
                aggs["multi_codes"], aggs["revised_codes"], aggs["max_ann_date"],
                decision.state, int(decision.no_change_streak), decision.stable_since,
                frozen_flag, new_after_freeze, now,
            ),
        )
        got = conn.execute(
            "SELECT p.end_date, p.kind, p.fiscal_year, p.deadline, p.created_at, p.note, "
            "s.fetched_at, s.run_id, s.pages, s.raw_rows, s.raw_codes, s.valid_codes, "
            "s.valid_shsz, s.bj_codes, s.null_codes, s.multi_codes, s.revised_codes, "
            "s.max_ann_date, s.state, s.no_change_streak, s.stable_since, s.frozen, "
            "s.new_after_freeze, s.updated_at "
            "FROM dim_report_period p LEFT JOIN holder_period_stat s ON s.end_date=p.end_date "
            "WHERE p.end_date=?",
            (end,),
        ).fetchone()
        return _row_to_period(got)

    # ---------- 查询 ----------
    def list_periods(self, only_fetched: bool = False) -> list[PeriodInfo]:
        self.ensure_schema()
        with self._read() as conn:
            sql = (
                "SELECT p.end_date, p.kind, p.fiscal_year, p.deadline, p.created_at, p.note, "
                "s.fetched_at, s.run_id, s.pages, s.raw_rows, s.raw_codes, s.valid_codes, "
                "s.valid_shsz, s.bj_codes, s.null_codes, s.multi_codes, s.revised_codes, "
                "s.max_ann_date, s.state, s.no_change_streak, s.stable_since, s.frozen, "
                "s.new_after_freeze, s.updated_at "
                "FROM dim_report_period p LEFT JOIN holder_period_stat s ON s.end_date=p.end_date"
            )
            if only_fetched:
                sql += " WHERE s.raw_rows > 0"
            sql += " ORDER BY p.end_date DESC"
            return [_row_to_period(r) for r in conn.execute(sql)]

    def get_period(self, end_date: str) -> PeriodInfo | None:
        end = rp.to_iso(end_date)
        for p in self.list_periods():
            if p.end_date == end:
                return p
        return None

    def default_pair(self, universe_shsz: int = 0) -> tuple[str, str]:
        self.ensure_schema()
        return rp.default_pair(self.list_periods(only_fetched=True), universe_shsz)

    def set_frozen(self, end_date: str, frozen: bool) -> bool:
        """手动封存/重开。封存后不参与自动刷新；重开回到采集中。"""
        self.ensure_schema()
        end = rp.to_iso(end_date)
        now = self._now()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT 1 FROM holder_period_stat WHERE end_date=?", (end,)
            ).fetchone()
            if row is None:
                return False
            if frozen:
                conn.execute(
                    "UPDATE holder_period_stat SET state=?, frozen=1, new_after_freeze=0, "
                    "updated_at=? WHERE end_date=?",
                    (rp.STATE_FROZEN, now, end),
                )
            else:
                conn.execute(
                    "UPDATE holder_period_stat SET state=?, frozen=0, new_after_freeze=0, "
                    "no_change_streak=0, stable_since='', updated_at=? WHERE end_date=?",
                    (rp.STATE_COLLECTING, now, end),
                )
        log.info("报告期 %s 已%s", end, "封存" if frozen else "重开")
        return True

    def as_of(self, end_date: str, as_of_date: str) -> dict[str, tuple[int | None, str]]:
        """时点口径：只用 ann_date ≤ as_of 的公告，返回 {ts_code: (holder_num, ann_date)}。

        与当前层同一套规则：最新非空值胜出；无公告不出现在结果里；
        只有空公告的 code 返回 ``(None, 最新公告日)``。
        """
        self.ensure_schema()
        end = rp.to_iso(end_date)
        cutoff = rp.to_iso(as_of_date)
        with self._read() as conn:
            rows = conn.execute(
                "SELECT ts_code, ann_date, holder_num FROM raw_holder_num "
                "WHERE end_date=? AND ann_date<=? ORDER BY ts_code, ann_date, rowid",
                (end, cutoff),
            ).fetchall()
        by_code: dict[str, list[RawRecord]] = collections.defaultdict(list)
        for r in rows:
            by_code[r["ts_code"]].append(RawRecord(r["ts_code"], end, r["ann_date"], r["holder_num"]))
        out: dict[str, tuple[int | None, str]] = {}
        for code, recs in by_code.items():
            res = resolve_records(recs)
            out[code] = (res.holder_num, res.ann_date)
        return out

    def revisions(self, end_date: str, limit: int = 200) -> list[RevisionRow]:
        self.ensure_schema()
        end = rp.to_iso(end_date)
        with self._read() as conn:
            rows = conn.execute(
                "SELECT seq, ts_code, end_date, old_ann_date, old_num, new_ann_date, new_num, "
                "kind, detected_at FROM holder_num_revision WHERE end_date=? "
                "ORDER BY seq DESC LIMIT ?",
                (end, int(limit)),
            ).fetchall()
        return [
            RevisionRow(
                seq=int(r["seq"]), ts_code=r["ts_code"], end_date=r["end_date"],
                old_ann_date=r["old_ann_date"] or "", old_num=r["old_num"],
                new_ann_date=r["new_ann_date"] or "", new_num=r["new_num"],
                kind=r["kind"], detected_at=r["detected_at"] or "",
            )
            for r in rows
        ]

    def build_change_rows(
        self,
        cur_end: str,
        prev_end: str,
        *,
        include_bj: bool = False,
        with_industry: bool = True,
    ) -> list[HolderChangeRow]:
        """两期当前口径 → 页面榜单行（含变化率/异常标记/行业）。"""
        self.ensure_schema()
        cur_end = rp.to_iso(cur_end)
        prev_end = rp.to_iso(prev_end) if prev_end else ""
        with self._read() as conn:
            cur_rows = conn.execute(
                "SELECT ts_code, ann_date, holder_num, status FROM cur_holder_num WHERE end_date=?",
                (cur_end,),
            ).fetchall()
            prev_rows = conn.execute(
                "SELECT ts_code, ann_date, holder_num, status FROM cur_holder_num WHERE end_date=?",
                (prev_end,),
            ).fetchall() if prev_end else []
        prev_map = {r["ts_code"]: r for r in prev_rows}
        mp = _load_swmap() if with_industry else None
        out: list[HolderChangeRow] = []
        for r in cur_rows:
            ts_code = str(r["ts_code"])
            if not include_bj and not (ts_code.endswith(".SH") or ts_code.endswith(".SZ")):
                continue
            code = ts_code.split(".")[0]
            cur_num = r["holder_num"] if r["status"] == "ok" else None
            p = prev_map.get(ts_code)
            prev_num = (p["holder_num"] if p and p["status"] == "ok" else None)
            change = (cur_num - prev_num) if (cur_num is not None and prev_num is not None) else None
            pct = (change / prev_num * 100.0) if (change is not None and prev_num) else None
            reasons: list[str] = []
            if cur_num is None:
                reasons.append("本期缺失")
            if prev_num is None:
                reasons.append("上期缺失")
            elif prev_num < 100:
                reasons.append("上期<100户")
            if pct is not None and abs(pct) > 100.0:
                reasons.append("|变化率|>100%")
            abnormal = bool(reasons)
            name = l1_code = l1_name = l2_code = l2_name = ""
            if mp is not None:
                entry = mp.get(code)
                if entry is not None:
                    name = entry.name
                    l1_code, l1_name = entry.l1_code, entry.l1_name
                    l2_code, l2_name = entry.l2_code, entry.l2_name
            out.append(HolderChangeRow(
                ts_code=ts_code, code=code, name=name,
                cur_num=cur_num, prev_num=prev_num, change_num=change, pct=pct,
                end_date=cur_end, prev_end_date=prev_end,
                cur_ann_date=str(r["ann_date"] or ""),
                prev_ann_date=str(p["ann_date"] or "") if p else "",
                l1_code=l1_code or "", l1_name=l1_name or "",
                l2_code=l2_code or "", l2_name=l2_name or "",
                abnormal=abnormal,
                note=("异常：" + " · ".join(reasons)) if reasons else "",
            ))
        return out

    def universe_shsz(self) -> int:
        """沪深股票池只数（来自本地申万映射表，0 请求）。"""
        mp = _load_swmap()
        if mp is None:
            return 0
        try:
            return len(mp.stock_options())
        except Exception:  # noqa: BLE001
            return 0


def _row_to_period(r: sqlite3.Row) -> PeriodInfo:
    return PeriodInfo(
        end_date=r["end_date"],
        kind=r["kind"] or rp.KIND_PARTIAL,
        fiscal_year=int(r["fiscal_year"] or 0),
        deadline=r["deadline"] or "",
        created_at=r["created_at"] or "",
        note=r["note"] or "",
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

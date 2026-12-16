"""全市场实时快照落库（**独立库文件** `data/quote.db`），与评分库零耦合。

为什么必须单开一个库文件（这条是硬约束，不是偏好）：

1. 主库（评分/日线那一个文件）已 1.52GB / 393 万行。往里加一张"每次刷新重写
   5581 行"的表，会把备份、VACUUM、数据体检（docs/16）全部拖慢，而收益只有一个：
   下次打开页面能先看到上一份快照。
2. 更危险的是**口径**。一旦快照与历史日线同库，就会有人拿日线表里的昨收去算
   实时涨跌幅 —— 而日线最新只到 2026-12-04，实时快照是 12-07 的。这正是
   docs/17 R1 划的红线。分库是把这个歧路从结构上堵死：**本模块不 import
   `core.store`，全文不出现主库文件名、日线表名、主库门面类名**（自检里用源码
   扫描验证），也就没有任何"顺手读一下昨收"的可能。
3. 独立文件还有一个副作用上的好处：`data/quote.db` 删掉零风险 —— 它只装
   "上一刻的屏幕数据"，丢了下次刷新就回来；主库是三年的日线，删不得。

本模块只存**源端原始字段**，不存任何派生量：

* `pct` / `amp` / `up_limit` / `down_limit` 全部是 `StockQuote` 的 property 现算量。
  入库等于把"某一刻的算法"固化进数据，算法一改（比如涨跌停口径从 ST 5% 改成
  只看板块，docs/17 §3.4）库里就留下两套口径混杂的数值 —— 那正是 docs/17 R1
  要防的漂移。
* 读回来时 `status` **直接取库值**，绝不重新 `finalize()`：库里没存 `status_code`，
  重算时那条"状态码 02/03 → 停牌"的判据就缺了输入，会把停牌股判成 VALID，
  界面随即给出 −100%。这是本模块第二重要的约束。

线程模型：**每次操作开一条新连接、用完立刻关**（见 `_conn`）。UI 侧的写库发生在
`QThread` 的 worker 里、读库发生在主线程，同一个实例跨线程复用一旦持有 connection
就会撞 `check_same_thread`。库只有 1.25MB，连接开销可忽略，不值得为它引入锁。

时间口径：`captured_at` = 本机写入时刻 `YYYY-MM-DD HH:MM:SS`；
`quote_refresh_log.elapsed_ms` 记**取数**耗时（用户看到的「耗时 3.8s」），
`SaveResult.elapsed_ms` 记**写入**耗时，两者不是一回事。

异常口径：**本模块的公开方法一律不外抛，捕获 `Exception` 而不是只捕
`sqlite3.Error`/`OSError`**。理由是失败的代价不对称 ——

* 只捕 `sqlite3.Error`（QA 实测过）：`sqlite3.connect` 被替换、驱动内部错误、
  磁盘满时的某些平台异常会抛出别的类型，任何一种逃出 `save_snapshot` 都会让
  `ui/swquote_page.py` 的 `QuoteRefreshWorker.run` 整体失败 —— 结果是**取数成功了，
  快照却不展示**，用户看到"刷新失败"，白等 4 秒。落库本是旁路，不该有这个权力。
* 代价是可能吞掉本不该吞的编程错误，所以每个 `except` 都必须 `log.exception`
  （带栈），不允许静默。

`统计`/`读取` 类方法同理返回空值：页面在 `__init__` 里就要读一次快照库，
那里抛异常等于"打开页面即崩溃"，而它只是用来填一个可选的启动恢复。
"""
from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from core.applog import get_logger
from core.quote import INVALID, SUSPENDED, VALID, Snapshot, StockQuote

log = get_logger("quote_store")

ROOT = Path(__file__).resolve().parent.parent
#: 与主库（`core.store` 的库）**不是**同一个文件，见模块顶部第 1、2 条。
DB_PATH = ROOT / "data" / "quote.db"

#: 库里时间字符串的统一格式（源端日期/时间各自有自己的口径，不套这个）。
STAMP_FMT = "%Y-%m-%d %H:%M:%S"

#: 三态在库里的取值。用字符串而不是 0/1/2：`sqlite3` 命令行一眼能读，
#: 也避免"哪一版把 0 定义成停牌"这种跨版本歧义。
STATUS_VALUES: tuple[str, ...] = (VALID, SUSPENDED, INVALID)

#: 列顺序 = 建表顺序 = INSERT / SELECT 的列清单。三处共用这一份，
#: 避免"加了列忘了改 INSERT"（那种错在运行时才炸，且只在写入路径上炸）。
COLUMNS: tuple[str, ...] = (
    "code", "name", "trade_date", "quote_time",
    "price", "pre_close", "open", "high", "low",
    "volume", "amount", "status",
    "l1_code", "l1_name", "l2_code", "l2_name", "l3_code", "l3_name",
    "captured_at",
)
COLS_SQL = ", ".join(COLUMNS)
PLACEHOLDERS_SQL = ", ".join("?" for _ in COLUMNS)

#: 只加不删的补列清单（`CREATE TABLE IF NOT EXISTS` 对已存在的表什么都不做，
#: 老库因此永远缺这两列）。键是列名，值是 DDL 类型。
#:
#: 为什么存分类码而不只存名字：二级/三级的聚合按码分组（`docs/20 §3.5`），
#: 只存名字时「同一名称对应多个分类码」会静默合并。迁移是幂等的 ——
#: 已存在就跳过，不重写、不重建表、不动任何一行数据。
_ADDED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("l2_code", "TEXT"),
    ("l3_code", "TEXT"),
)

_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS {table} (
    code         TEXT PRIMARY KEY,      -- 6 位代码，不带交易所后缀
    name         TEXT NOT NULL,
    trade_date   TEXT NOT NULL,         -- 源端日期 YYYY-MM-DD
    quote_time   TEXT NOT NULL,         -- 源端时间 HH:MM:SS
    price        REAL,
    pre_close    REAL,
    open         REAL,
    high         REAL,
    low          REAL,
    volume       REAL,                  -- 股
    amount       REAL,                  -- 元
    status       TEXT NOT NULL,         -- valid / suspended / invalid（三态原值）
    l1_code      TEXT,
    l1_name      TEXT,
    l2_code      TEXT,                  -- 申万二级分类码（聚合按码，不按名）
    l2_name      TEXT,
    l3_code      TEXT,                  -- 申万三级分类码
    l3_name      TEXT,
    captured_at  TEXT NOT NULL          -- 本机写入时间 YYYY-MM-DD HH:MM:SS
);"""

SCHEMA = (
    _TABLE_DDL.format(table="fact_quote_latest")
    + _TABLE_DDL.format(table="fact_quote_prev")
    # 索引只给 latest：prev 只在"较上次刷新"里整表读一遍，没有按行业/状态查的路径。
    # 不建 pct 索引：5581 行全表扫描 < 1ms，且 pct 是派生值（见模块顶部）。
    + """
CREATE INDEX IF NOT EXISTS idx_quote_l1     ON fact_quote_latest(l1_code);
CREATE INDEX IF NOT EXISTS idx_quote_status ON fact_quote_latest(status);
"""
    + """
CREATE TABLE IF NOT EXISTS quote_refresh_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at TEXT NOT NULL,
    data_date   TEXT NOT NULL,
    data_time   TEXT NOT NULL,
    source      TEXT,
    total       INTEGER NOT NULL,
    valid       INTEGER NOT NULL,
    suspended   INTEGER NOT NULL,
    invalid     INTEGER NOT NULL,
    batch_ok    INTEGER NOT NULL,
    batch_total INTEGER NOT NULL,
    elapsed_ms  INTEGER NOT NULL,       -- 取数耗时（不是写库耗时）
    trigger     TEXT NOT NULL,          -- manual / retry / 自测
    wrote       INTEGER NOT NULL        -- 1 写入成功 / 0 跳过
);
CREATE INDEX IF NOT EXISTS idx_refresh_at ON quote_refresh_log(captured_at);
"""
)


# ---------------------------------------------------------------- 结果对象
@dataclass
class SaveResult:
    """一次落库的结果。**失败不抛异常**，靠这里把原因带回界面。

    `rows` 是实际写入的行数（失败时为 0）；`elapsed_ms` 是**写库**耗时，
    与 `Snapshot.elapsed`（取数耗时）无关。
    """

    ok: bool = False
    rows: int = 0
    elapsed_ms: int = 0
    error: str = ""


@dataclass
class LoadedSnapshot:
    """从库里读回的一份快照。字段刻意与 `Snapshot` 对齐，便于页面直接渲染。

    `quotes` 里的 `StockQuote.status` **是库里的原值**（见模块顶部第 2 条约束），
    `pct` 仍然由 property 基于库内 `price`/`pre_close` 现算 —— 库里没有 pct 列。
    """

    quotes: list[StockQuote] = field(default_factory=list)
    captured_at: str = ""
    data_date: str = ""
    data_time: str = ""
    total: int = 0
    source: str = ""


def now_text() -> str:
    """本机当前时刻 `YYYY-MM-DD HH:MM:SS`。写库时间戳统一走这里。"""
    return datetime.now().strftime(STAMP_FMT)


# ---------------------------------------------------------------- 存储
class QuoteStore:
    """`data/quote.db` 的读写门面。**无状态**：只有 path，所有连接用后即关。"""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else DB_PATH
        self._ready = False

    # ---------------- 连接 ----------------
    def _connect(self) -> sqlite3.Connection:
        """新建一条连接。PRAGMA 口径与 `core.store` 保持一致（WAL + NORMAL）。

        页缓存取 8MB 而不是主库的 64MB：本库最大也就 5581×2 行，
        8MB 已能一次装下整张表，再大为白给。
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA cache_size=-8192")
        return conn

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        """一次操作一条连接，**结束即关**（`with sqlite3.connect()` 只管事务不管关闭，
        长期运行会泄漏句柄，Windows 下表现为库文件被占用、删不掉）。"""
        conn = self._connect()
        try:
            if not self._ready:
                conn.executescript(SCHEMA)
                self._migrate(conn)
                self._ready = True
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """给老库补列（幂等），并把旧行的分类码回填掉。**只加列，不重建表。**

        `docs/18` 落库时只有 `l2_name`/`l3_name`，没有分类码。补码是二三层统计
        的前提（按码分组），但已存在的 `data/quote.db` 不会因为 DDL 改了
        就自动长出新列 —— `CREATE TABLE IF NOT EXISTS` 对已存在的表是空操作。

        回填是必要的，不是可选优化：ALTER 之后旧行的 `l2_code` 全是 NULL，
        而二三层聚合按码分组，整份旧快照会一次性落进「未分类」。实测 5581 行
        两列回填约 20ms，只在真正补列的那一次发生。

        表名与列名都来自本模块常量（不来自外部输入），拼接安全。
        """
        for table in ("fact_quote_latest", "fact_quote_prev"):
            have = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
            if not have:            # 表还没建出来（首次），DDL 已带新列
                continue
            added: list[str] = []
            for name, decl in _ADDED_COLUMNS:
                if name in have:
                    continue
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                added.append(name)
                log.info("快照库补列 · %s.%s %s", table, name, decl)
            if added:
                self._backfill_codes(conn, table, added)

    @staticmethod
    def _backfill_codes(conn: sqlite3.Connection, table: str, columns: list[str]) -> None:
        """用本地映射表把补出来的码列填满。映射不可用时留空并记日志（不阻断）。"""
        try:
            from core.swmap import get_map
            sw = get_map()
        except Exception:  # noqa: BLE001 —— 回填失败不该让取数/读库整体失败
            log.exception("快照库补列后回填失败：申万映射表不可用 · %s", table)
            return
        pairs: list[tuple[str, str, str]] = []
        for code, _name in sw.stock_options():
            entry = sw.get(code)
            if entry is not None:
                pairs.append((code, entry.l2_code, entry.l3_code))
        if not pairs:
            return
        for index, name in enumerate(("l2_code", "l3_code")):
            if name not in columns:
                continue
            conn.executemany(
                f"UPDATE {table} SET {name} = ? WHERE code = ?",
                [(row[index + 1], row[0]) for row in pairs],
            )
        log.info("快照库补列后已回填 · %s · %s 行 · %s", table, len(pairs), ",".join(columns))

    def close(self) -> None:
        """空实现：本类不持有任何连接/文件句柄。留着是为了让调用方的 `try/finally`
        有个统一的收尾口（将来若改为共享连接池，这里才是唯一要改的地方）。"""

    # ---------------- 写 ----------------
    def save_snapshot(self, snapshot: Snapshot, *, trigger: str = "manual") -> SaveResult:
        """把一份全市场快照写成"最新"，原最新滚动成"上一份"。

        单事务四步（任一步失败整体回滚，绝不留"prev 有、latest 空"的中间态）::

            DELETE fact_quote_prev
            INSERT fact_quote_prev SELECT * FROM fact_quote_latest
            DELETE fact_quote_latest
            INSERT fact_quote_latest (5581 行)
            INSERT quote_refresh_log  (1 行)

        **跳过条件**：`snapshot.all_failed` 或没有任何行。用 5581 行 INVALID 覆盖
        上一份还能看的快照，是这里唯一不能犯的错（docs/17 §3.5 要求"全批失败保留旧数据"）。

        **异常不外抛**：落库是旁路，失败不能阻断界面展示。任何异常都转成
        `SaveResult(ok=False, error=...)` 返回，**一个都不往上层抛**。
        捕获范围是 `Exception` 而非只捕 `sqlite3.Error`（理由见模块顶部「异常口径」）：
        这里逃出去的异常会连带把一次**成功的取数**报成刷新失败。
        `error` 里带上异常类型名（`RuntimeError: ...`），调试信息不丢；
        同时 `log.exception` 留栈，不会变成静默失败。
        """
        quotes = list(snapshot.quotes or [])
        if snapshot.all_failed:
            log.warning("快照全部批次失败，跳过落库（保留上一份）")
            return SaveResult(ok=False, rows=0, elapsed_ms=0,
                              error="全部批次失败，保留上一份快照")
        if not quotes:
            return SaveResult(ok=False, rows=0, elapsed_ms=0,
                              error="快照为空，保留上一份快照")

        captured = now_text()
        rows = self._quote_rows(snapshot, captured)
        counts = snapshot.counts()
        fetch_ms = int(round(max(0.0, float(snapshot.elapsed)) * 1000.0))
        started = time.perf_counter()
        try:
            with self._conn() as conn:
                conn.execute("DELETE FROM fact_quote_prev")
                conn.execute(
                    f"INSERT INTO fact_quote_prev ({COLS_SQL}) "
                    f"SELECT {COLS_SQL} FROM fact_quote_latest"
                )
                conn.execute("DELETE FROM fact_quote_latest")
                conn.executemany(
                    f"INSERT INTO fact_quote_latest ({COLS_SQL}) VALUES ({PLACEHOLDERS_SQL})",
                    rows,
                )
                conn.execute(
                    "INSERT INTO quote_refresh_log (captured_at, data_date, data_time, source,"
                    " total, valid, suspended, invalid, batch_ok, batch_total, elapsed_ms,"
                    " trigger, wrote) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        captured,
                        snapshot.data_date or "",
                        snapshot.data_time or "",
                        snapshot.source or "",
                        len(rows),
                        int(counts["valid"]),
                        int(counts["suspended"]),
                        int(counts["invalid"]),
                        int(snapshot.batch_ok),
                        int(snapshot.batch_total),
                        fetch_ms,
                        str(trigger or "manual"),
                        1,
                    ),
                )
        except Exception as exc:  # noqa: BLE001 —— 写库失败绝不外抛（见模块顶部「异常口径」）
            elapsed = int((time.perf_counter() - started) * 1000.0)
            log.exception("实时快照落库失败 · %s · %s", self.path, exc)
            # 带类型名：`sqlite3.Error` 的原文本就够读，但 `RuntimeError`/`PermissionError`
            # 这类只看 message 分不清是驱动坏了还是权限问题
            return SaveResult(ok=False, rows=0, elapsed_ms=elapsed,
                              error=f"{type(exc).__name__}: {exc}")

        elapsed = int((time.perf_counter() - started) * 1000.0)
        log.info("实时快照已落库 · %s 行 · %sms · 数据时间 %s · %s",
                 len(rows), elapsed, snapshot.stamp or "-", self.path)
        return SaveResult(ok=True, rows=len(rows), elapsed_ms=elapsed)

    @staticmethod
    def _quote_rows(snapshot: Snapshot, captured: str) -> list[tuple[Any, ...]]:
        """`Snapshot` → 待写入的行元组（列顺序严格按 `COLUMNS`）。

        两处必要的兜底：

        * `code` 去重。重复主键会让 `executemany` 抛 `IntegrityError`，而那会把
          整份快照回滚掉 —— 一只重复不该让 5580 只白写。后出现的覆盖先出现的。
        * `trade_date`/`quote_time` 为空时退回快照级时间戳（整批失败占位的
          INVALID 行没有自己的时间戳），因为这两列是 `NOT NULL`。
        """
        out: dict[str, tuple[Any, ...]] = {}
        for quote in snapshot.quotes:
            code = str(quote.code or "").strip()
            if not code:
                continue
            out[code] = (
                code,
                quote.name or "",
                quote.date or snapshot.data_date or "",
                quote.time or snapshot.data_time or "",
                quote.price,
                quote.pre_close,
                quote.open,
                quote.high,
                quote.low,
                quote.volume,
                quote.amount,
                str(quote.status or INVALID),
                quote.l1_code or "",
                quote.l1_name or "",
                quote.l2_code or "",
                quote.l2_name or "",
                quote.l3_code or "",
                quote.l3_name or "",
                captured,
            )
        return list(out.values())

    # ---------------- 读 ----------------
    def load_latest(self) -> LoadedSnapshot | None:
        """读"最新一份快照"。表空返回 None（页面据此进空态）。"""
        return self._load("fact_quote_latest")

    def load_prev(self) -> LoadedSnapshot | None:
        """读"上一份快照"（每次 save 前滚动进来的那份）。表空返回 None。"""
        return self._load("fact_quote_prev")

    def _load(self, table: str) -> LoadedSnapshot | None:
        if table not in ("fact_quote_latest", "fact_quote_prev"):   # 表名不可来自外部
            raise ValueError(f"未知表名：{table}")
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    f"SELECT {COLS_SQL} FROM {table} ORDER BY code"
                ).fetchall()
                stamp_row = None
                if rows:
                    # 快照级「数据日期/时间」只能从刷新日志里取：表内每行的
                    # `quote_time` 是**各批**自己的源端时间（12 批之间存在数秒差），
                    # 拿第一行的时间当快照时间会随代码排序漂移。
                    # 关联键用 `captured_at`（每次 save 一个值），它把行与日志对得上。
                    # `prev` 表不用这条路径：同一秒内连写两次时两次 captured_at 相同，
                    # 日志无法区分代际；此时用行内源端时间作近似（差几秒，仅界面提示用）。
                    stamp_row = conn.execute(
                        "SELECT data_date, data_time, source FROM quote_refresh_log"
                        " WHERE captured_at = ? ORDER BY id DESC LIMIT 1",
                        (str(rows[0]["captured_at"] or ""),),
                    ).fetchone()
        except Exception as exc:  # noqa: BLE001 —— 读失败返回 None（页面进空态，不崩）
            log.exception("读取实时快照失败 · %s · %s", table, exc)
            return None
        if not rows:
            return None
        quotes = [self._quote_from_row(row) for row in rows]
        first = rows[0]
        data_date = str(first["trade_date"] or "")
        data_time = str(first["quote_time"] or "")
        source = ""
        if stamp_row is not None:
            if table == "fact_quote_latest":      # 只有 latest 用日志里的精确快照时间
                data_date = str(stamp_row["data_date"] or data_date)
                data_time = str(stamp_row["data_time"] or data_time)
            source = str(stamp_row["source"] or "")
        return LoadedSnapshot(
            quotes=quotes,
            captured_at=str(first["captured_at"] or ""),
            data_date=data_date,
            data_time=data_time,
            total=len(quotes),
            source=source,
        )

    @staticmethod
    def _quote_from_row(row: sqlite3.Row) -> StockQuote:
        """库行 → `StockQuote`。**构造后不调 `finalize()`**。

        `status` 直接取库值：库里没有 `status_code`，重算会把停牌股判成 VALID，
        界面随即把「—」换成 −100%。这条错不会报错，只会给出错数据。
        库里出现不认识的状态值时按 INVALID 处理（宁可不展示涨跌幅）。
        """
        status = str(row["status"] or "").strip()
        if status not in STATUS_VALUES:
            status = INVALID
        return StockQuote(
            code=str(row["code"] or ""),
            name=str(row["name"] or ""),
            open=row["open"],
            pre_close=row["pre_close"],
            price=row["price"],
            high=row["high"],
            low=row["low"],
            volume=row["volume"],
            amount=row["amount"],
            date=str(row["trade_date"] or ""),
            time=str(row["quote_time"] or ""),
            status_code="",          # 库里没存；界面 tooltip 显示「—」
            source="db",
            status=status,
            l1_code=str(row["l1_code"] or ""),
            l1_name=str(row["l1_name"] or ""),
            l2_code=str(row["l2_code"] or ""),
            l2_name=str(row["l2_name"] or ""),
            l3_code=str(row["l3_code"] or ""),
            l3_name=str(row["l3_name"] or ""),
        )

    def recent_refreshes(self, limit: int = 20) -> list[dict]:
        """最近 N 次落库记录，新的在前。异常时返回空列表（旁路不阻断界面）。"""
        size = max(1, int(limit))
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    "SELECT * FROM quote_refresh_log ORDER BY id DESC LIMIT ?", (size,)
                ).fetchall()
        except Exception as exc:  # noqa: BLE001 —— 日志读取失败返回空列表
            log.exception("读取刷新日志失败 · %s", exc)
            return []
        return [dict(row) for row in rows]

    def stats(self) -> dict:
        """库体检：`{rows, prev_rows, log_rows, size_kb, last_captured_at}`。

        出任何异常都返回全 0 的字典而不是抛：这个方法只用来在界面上写一行
        「快照库 5581 行 / 1.25MB」，为它让页面崩掉不值。
        """
        empty = {"rows": 0, "prev_rows": 0, "log_rows": 0, "size_kb": 0.0,
                 "last_captured_at": ""}
        try:
            with self._conn() as conn:
                rows = int(conn.execute("SELECT COUNT(*) FROM fact_quote_latest").fetchone()[0])
                prev = int(conn.execute("SELECT COUNT(*) FROM fact_quote_prev").fetchone()[0])
                logs = int(conn.execute("SELECT COUNT(*) FROM quote_refresh_log").fetchone()[0])
                last = conn.execute(
                    "SELECT MAX(captured_at) FROM fact_quote_latest").fetchone()[0]
        except Exception as exc:  # noqa: BLE001 —— 统计失败返回全 0，只影响一行提示
            log.exception("读取快照库统计失败 · %s · %s", self.path, exc)
            return empty
        return {
            "rows": rows,
            "prev_rows": prev,
            "log_rows": logs,
            "size_kb": self._size_kb(),
            "last_captured_at": str(last or ""),
        }

    def integrity_check(self) -> str:
        """`PRAGMA integrity_check` 的原文（正常为 `ok`）。自检与排障用。"""
        try:
            with self._conn() as conn:
                row = conn.execute("PRAGMA integrity_check").fetchone()
        except Exception as exc:  # noqa: BLE001 —— 体检失败把错误原文交回调用方
            log.exception("快照库体检失败 · %s", self.path)
            return f"error: {type(exc).__name__}: {exc}"
        return str(row[0]) if row is not None else "unknown"

    def _size_kb(self) -> float:
        """库文件大小（KB，含 WAL）。WAL 模式下刚写完的数据可能还在 `-wal` 里，
        只算主文件会给出一个偏小的数。"""
        total = 0
        for suffix in ("", "-wal"):
            candidate = Path(str(self.path) + suffix)
            if candidate.exists():
                total += candidate.stat().st_size
        return round(total / 1024.0, 1)


# ---------------------------------------------------------------- 自测
def _self_test() -> int:
    """`python -m core.quote_store`：临时库上跑一遍 round-trip 与滚动语义。

    **绝不用 `data/quote.db`**：那个是真实用户数据，自测污染它与"写完不验证"一样糟。
    """
    import tempfile

    from core import applog

    applog.setup_logging(level="INFO", console=False)
    checks: list[tuple[str, bool]] = []

    def check(name: str, got, expect) -> None:
        """`got == expect` 即通过。与 `scripts/selfcheck.py` 同一种输出格式。"""
        ok = got == expect
        checks.append((name, ok))
        print(f"{'PASS' if ok else 'FAIL'}  {name}: got={got!r} expect={expect!r}")

    workdir = tempfile.mkdtemp(prefix="quote_store_selftest_")
    db = Path(workdir) / "quote.db"
    store = QuoteStore(db)

    def make(code: str, name: str, price: str, pre: str, volume: str, status_code: str):
        return StockQuote(
            code=code, name=name,
            open=float(price), pre_close=float(pre), price=float(price),
            high=float(price) * 1.01, low=float(price) * 0.99,
            volume=float(volume), amount=float(volume) * float(price),
            date="2026-12-07", time="14:03:52", status_code=status_code,
            l1_code="280000", l1_name="汽车", l2_name="乘用车", l3_name="电动乘用车",
        ).finalize()

    normal = make("600000", "浦发银行", "10.33", "10.00", "1000", "00")
    halt = make("603213", "镇洋发展", "0.000", "14.75", "0", "03")
    bad = StockQuote(code="600001", name="", status=INVALID, source="none")
    check("构造 · 三态齐备",
          (normal.status, halt.status, bad.status), (VALID, SUSPENDED, INVALID))

    snap1 = Snapshot(quotes=[normal, halt, bad], batch_total=1, batch_ok=1,
                     elapsed=3.76, data_date="2026-12-07", data_time="14:03:52",
                     source="sina")
    first = store.save_snapshot(snap1)
    check("首次 save 成功", first.ok, True)
    check("首次 save 行数", first.rows, 3)
    check("integrity_check", store.integrity_check(), "ok")

    loaded = store.load_latest()
    check("load_latest 非空", loaded is not None, True)
    if loaded is not None:
        check("load · total", loaded.total, 3)
        check("load · captured_at 已写", bool(loaded.captured_at), True)
        check("load · 数据时间", (loaded.data_date, loaded.data_time),
              ("2026-12-07", "14:03:52"))
        check("load · 期间 source", loaded.source, "sina")
        got = {q.code: q for q in loaded.quotes}
        check("load · code/name 一致",
              (got["600000"].code, got["600000"].name), ("600000", "浦发银行"))
        check("load · price/pre_close 一致",
              (got["600000"].price, got["600000"].pre_close), (10.33, 10.00))
        check("load · l1_name 一致", got["600000"].l1_name, "汽车")
        check("load · 涨跌幅由 property 现算",
              round(got["600000"].pct or 0, 4), round((10.33 - 10.00) / 10.00 * 100, 4))
        check("load · 停牌股 status 未被改写", got["603213"].status, SUSPENDED)
        check("load · 停牌股 pct 仍为 None", got["603213"].pct, None)
        check("load · 无效股 status 未被改写", got["600001"].status, INVALID)
    check("load_prev 首轮为空", store.load_prev(), None)

    snap2 = Snapshot(quotes=[normal, halt, bad], batch_total=1, batch_ok=1,
                     elapsed=4.10, data_date="2026-12-07", data_time="14:05:11",
                     source="sina")
    second = store.save_snapshot(snap2)
    check("第二次 save 成功", (second.ok, second.rows), (True, 3))
    prev = store.load_prev()
    check("load_prev 非空", prev is not None, True)
    if prev is not None and loaded is not None:
        check("prev · 时间等于第一次", prev.data_time, "14:03:52")
        check("prev · 行数等于第一次", prev.total, 3)
        check("prev · captured_at 等于第一次", prev.captured_at, loaded.captured_at)
        check("prev · 字段与第一次全等",
              [(q.code, q.price, q.pre_close, q.status, q.l1_name) for q in prev.quotes],
              [(q.code, q.price, q.pre_close, q.status, q.l1_name) for q in loaded.quotes])
    latest2 = store.load_latest()
    check("第二次后 latest 时间更新",
          latest2.data_time if latest2 else None, "14:05:11")

    check("log 两行", len(store.recent_refreshes()), 2)
    before = store.load_latest()
    failed = Snapshot(quotes=[StockQuote(code="600000", status=INVALID, source="none")],
                      batch_total=2, batch_ok=0, batch_failed=2, errors=["超时"])
    skipped = store.save_snapshot(failed)
    check("全批失败 ok=False", skipped.ok, False)
    check("全批失败 error 文案", skipped.error, "全部批次失败，保留上一份快照")
    after = store.load_latest()
    check("全批失败不动库",
          (after.total if after else None, after.data_time if after else None),
          (before.total if before else None, before.data_time if before else None))
    check("全批失败也不加 log", len(store.recent_refreshes()), 2)

    stat = store.stats()
    check("stats · rows", stat["rows"], 3)
    check("stats · prev_rows", stat["prev_rows"], 3)
    check("stats · log_rows", stat["log_rows"], 2)
    check("stats · size_kb 为正", stat["size_kb"] > 0, True)
    check("stats · last_captured_at", bool(stat["last_captured_at"]), True)

    # 独立库的铁证：源码里不该出现主库的任何符号（文件名 / 日线表 / 门面类）
    text = Path(__file__).read_text(encoding="utf-8")
    leaked = [needle for needle in ("rating" + ".db", "fact" + "_daily",
                                    "get" + "_store", "Rating" + "Store")
              if needle in text]
    check("源码不含主库符号", leaked, [])

    passed = sum(1 for _n, ok_flag in checks if ok_flag)
    print(f"\n自测 {passed}/{len(checks)} 通过"
          + (" · 全部通过 ✅" if passed == len(checks) else " · 有失败 ❌"))
    print(f"临时库：{db}")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(_self_test())

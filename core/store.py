"""评分快照存储（SQLite）：把每次全市场取数落成当日快照，供历史看板使用。

设计取舍（详见 docs/04）：
1. **只落全市场快照**：行业裁剪快照可由全市场快照本地筛出，落库只会造成重复计数，
   因此 save_snapshot 会拒收带行业过滤的批次（返回 skipped）。
2. **日频、同日覆盖**：主键 (snap_date, code)，同一天重复查询重写当日快照，
   避免一天查 20 次就产生 20 份快照、一年千万行。
3. **写入不打断主流程**：调用方在后台线程执行；本模块所有异常都向上抛，
   由调用方决定只记日志（入库失败 ≠ 查询失败）。
4. **NULL 语义**：接口返回 "--" 存 NULL，绝不用 0 代替。
5. **默认永久保留**：不自动清理，只提供手动 prune()。

写入耗时实测：空库 64ms，47 万行库 740–940ms（B-tree 索引随机写），必须离开 UI 线程。
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

from core.applog import get_logger

log = get_logger("store")

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "rating.db"

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 股票维表。两个来源，字段用途不同，不要混淆：
--   * `name/exchange/first_seen/last_seen` —— 来自评分快照（诊股榜单）与日线取数；
--     `first_seen/last_seen` 是"本程序第一次/最后一次看到这只票"，是**事实记录**，
--     任何主数据同步都不许改写它。
--   * `list_date/delist_date/list_status` —— 来自 Tushare `stock_basic`，是**权威口径**，
--     专门用来解决回测的幸存者偏差：没有退市日期，就只剩下"活到今天的票"这一个样本。
-- `active` 的语义：`list_status` 已知时以它为准（D/G → 0），未知时退回
-- "最近一次快照里还出现吗"的启发式。
CREATE TABLE IF NOT EXISTS dim_stock (
    code       TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    exchange   TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen  TEXT NOT NULL,
    active     INTEGER NOT NULL DEFAULT 1,
    list_date   TEXT,                      -- 上市日（ISO）；未知留 NULL
    delist_date TEXT,                      -- 退市日（ISO）；未退市留 NULL
    list_status TEXT NOT NULL DEFAULT ''   -- L/D/P/G；空 = 未知（仅快照来源，从未同步主数据）
);
CREATE TABLE IF NOT EXISTS dim_sw_l2 (
    l2_code TEXT PRIMARY KEY,
    l2_name TEXT NOT NULL,
    l1_code TEXT NOT NULL,
    l1_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS snap (
    snap_date    TEXT PRIMARY KEY,
    fetched_at   TEXT NOT NULL,
    row_count    INTEGER NOT NULL,
    cost_s       REAL    NOT NULL,
    l2_hit       INTEGER NOT NULL,
    l2_total     INTEGER NOT NULL,
    map_version  TEXT    NOT NULL DEFAULT '',
    schema_version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS fact_rating (
    snap_date     TEXT NOT NULL,
    code          TEXT NOT NULL,
    avg_score     REAL,
    tech_score    REAL,
    analyst_score REAL,
    fund_score    REAL,
    rv_score      REAL,
    risk_score    REAL,
    go_up         TEXT,
    l2_code       TEXT,
    PRIMARY KEY (snap_date, code)
);

CREATE INDEX IF NOT EXISTS idx_fact_code ON fact_rating(code, snap_date);
CREATE INDEX IF NOT EXISTS idx_fact_l2   ON fact_rating(snap_date, l2_code);

CREATE TABLE IF NOT EXISTS fact_ts_daily (
    trade_date      TEXT NOT NULL,
    code            TEXT NOT NULL,
    close           REAL,
    turnover_rate   REAL,
    turnover_rate_f REAL,
    pe              REAL,
    pe_ttm          REAL,
    pb              REAL,
    total_mv        REAL,
    circ_mv         REAL,
    dv_ttm          REAL,
    volume_ratio    REAL,
    PRIMARY KEY (trade_date, code)
);

CREATE INDEX IF NOT EXISTS idx_ts_code ON fact_ts_daily(code, trade_date);

-- 历史日线（Tushare `daily`）。与 fact_ts_daily 分开的理由见 docs/12 §6.1：
-- 1) 两者更新时间不同（daily 15–16 点 / daily_basic 17–19 点），生命周期独立；
-- 2) `fact_daily.close` 是交易所原始口径，`fact_ts_daily.close` 是衍生口径；
-- 3) 日线 1 年约 142MB，指标约 50MB，保留策略可能不同。
-- 冗余存 l1_code/l2_code 而不存名称：名称由 dim_sw_l2 反查，存码是为了
-- **历史回溯不依赖当前目录表版本**（申万改字改名时历史行仍指向同一个码）。
-- 规模档位不入库：口径改一次就要重刷全表，读时用 core.tsdaily.size_bucket() 算。
CREATE TABLE IF NOT EXISTS fact_daily (
    trade_date TEXT NOT NULL,      -- ISO：2026-11-19
    code       TEXT NOT NULL,      -- 去后缀：600519
    open       REAL, high REAL, low REAL, close REAL,
    pre_close  REAL, change REAL, pct_chg REAL,
    vol        REAL,               -- 手
    amount     REAL,               -- 千元
    adj_factor REAL,               -- 复权因子；当日无因子留 NULL
    total_mv   REAL,               -- 万元（同日 daily_basic），缺失 NULL
    l1_code    TEXT, l2_code TEXT, -- 申万分类码，未命中留空
    up_limit   REAL,               -- 涨停价（stk_limit）；未取到/无权限时 NULL
    down_limit REAL,               -- 跌停价；同上
    PRIMARY KEY (trade_date, code)
);

CREATE INDEX IF NOT EXISTS idx_daily_code ON fact_daily(code, trade_date);

-- 停复牌（Tushare `suspend_d`）。**为什么不塞进 fact_daily 的 trade_status 列**：
-- 停牌当日 `daily` 根本没有这一行（不是 vol=0，是整行不存在），所以"停牌标记"
-- 无处可挂 —— 硬给停牌股补一行空 OHLC 会破坏「单日行数 = 当日成交股票数」这个
-- 被台账、缺口计算、横截面统计共同依赖的口径。独立成表才不互相污染。
--
-- suspend_type：S = 当日停牌，R = 当日复牌。实测连续停牌期间**每天都有一条 S**
-- （688121 从 11-10 到 11-19 逐日都有），所以按日期直接 JOIN 即可判断，
-- 不需要「找最近一条 S 再向后填充」那种状态机。
-- suspend_timing 非空表示盘中停牌（如 09:30-10:30），当天仍可能有一行行情。
CREATE TABLE IF NOT EXISTS fact_suspend (
    trade_date     TEXT NOT NULL,
    code           TEXT NOT NULL,
    suspend_type   TEXT NOT NULL,   -- S 停牌 / R 复牌
    suspend_timing TEXT,            -- 停牌时段；全天停牌为 NULL
    PRIMARY KEY (trade_date, code)
);

CREATE INDEX IF NOT EXISTS idx_suspend_code ON fact_suspend(code, trade_date);

-- 除权除息事件（从 `fact_daily.adj_factor` 序列反推，**零请求**）。
--
-- 为什么从因子反推、不用 `dividend` 接口：因子是**阶跃函数** —— 不除权就不变，
-- 除权当天跳一次。实测全市场 5573 只、一年 243 个交易日共 4895 次跳变，
-- 集中在 5–7 月分红季（单日最多 176 只同日跳）。而 `dividend` 要多发请求，
-- 且只覆盖分红送转，**漏配股与缩股**；因子跳变是交易所口径，覆盖全部除权类型。
--
-- 用途（回测刚需）：把"价格跳空"拆成"除权"与"真跌"；算分红再投资；
-- 核对 `pre_close` 是否已按 `f(昨)/f(今)` 调整（实测 1 332 006 行仅 12 行偏差，
-- 全是送转股两位小数舍入）。
--
-- `ratio = factor / factor_prev`：>1 = 除权（价格向下调整），<1 极少见（缩股/反向拆股）。
CREATE TABLE IF NOT EXISTS dim_adj_event (
    code        TEXT NOT NULL,
    ex_date     TEXT NOT NULL,      -- 除权日 = 因子跳变的那个交易日
    factor_prev REAL NOT NULL,
    factor      REAL NOT NULL,
    ratio       REAL NOT NULL,
    PRIMARY KEY (code, ex_date)
);

CREATE INDEX IF NOT EXISTS idx_adj_event_date ON dim_adj_event(ex_date);

-- 日线入库台账。为什么不靠行数判断「这天入库了没有」：停牌股当日**无行**，
-- 单日行数在 5571–5573 之间波动（docs/12 §3.3），行数不能当中断/完成的判据。
-- 台账只记 trade_date 是否存在 + 该日取到几行 + 是否含因子/市值。
CREATE TABLE IF NOT EXISTS daily_ingest (
    trade_date TEXT PRIMARY KEY,
    row_count  INTEGER NOT NULL,
    has_factor INTEGER NOT NULL,
    has_basic  INTEGER NOT NULL,
    fetched_at TEXT NOT NULL,
    cost_s     REAL NOT NULL,
    has_limit   INTEGER NOT NULL DEFAULT 0,  -- 该日是否取到涨跌停价
    has_suspend INTEGER NOT NULL DEFAULT 0   -- 该日是否取到停复牌表
);

-- 交易日历（本地缓存，来自 Tushare `trade_cal`，一个区间只发 1 个请求）。
--
-- **为什么必须落库、且必须独立于 `daily_ingest`**：判断「某个交易日该不该有数据」
-- 需要一个**站在事实表之外**的权威口径。台账做不到这件事 —— 整日缺失时，那天会从
-- `fact_daily` 和 `daily_ingest` 里**一起消失**，用台账当判据等于用被检查的对象
-- 去证明自己完整（docs/16 §4）。
--
-- **为什么休市日也要存（is_open=0）**：只存开市日的话，"日历没覆盖到这里"与
-- "这天休市"无法区分，区间边界外会被误报成「缺天」。存全量日历后，覆盖范围由
-- `MIN/MAX(cal_date)` 给出，边界判断才有依据。
CREATE TABLE IF NOT EXISTS dim_trade_cal (
    cal_date  TEXT PRIMARY KEY,            -- ISO：2026-12-04
    is_open   INTEGER NOT NULL,            -- 1 开市 / 0 休市
    exchange  TEXT NOT NULL DEFAULT 'SSE',
    synced_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_trade_cal_open ON dim_trade_cal(is_open, cal_date);

CREATE VIEW IF NOT EXISTS v_latest AS
SELECT f.snap_date, f.code, st.name, st.exchange,
       f.avg_score, f.tech_score, f.analyst_score,
       f.fund_score, f.rv_score, f.risk_score,
       f.go_up, f.l2_code, d.l2_name, d.l1_code, d.l1_name
FROM fact_rating f
JOIN dim_stock st ON st.code = f.code
LEFT JOIN dim_sw_l2 d ON d.l2_code = f.l2_code
WHERE f.snap_date = (SELECT MAX(snap_date) FROM snap);
"""

_INSERT_FACT = (
    "INSERT INTO fact_rating VALUES (?,?,?,?,?,?,?,?,?,?)"
)

#: 股票池判据（回测候选池）。**只有这一份**，`stock_universe()` 与体检里的
#: 逐日池计数都引用它 —— 两处各写一份 SQL 的话，改了一处忘了另一处，
#: 体检的「应有行数」就会和回测的「候选池」悄悄对不上，而且不会报错。
_POOL_WHERE = (
    "(list_date IS NULL OR list_date='' OR list_date<=?) "
    "AND (delist_date IS NULL OR delist_date='' OR delist_date>=?)"
)

#: 老库需要补的列：`(表, 列, 声明)`。
#:
#: 只加不删、只补不改 —— `ALTER TABLE ADD COLUMN` 不能带非常量默认值、不能加主键，
#: 所以这里只放"可空"或"带常量默认值"的列。新库由 `SCHEMA` 直接建全，本表只服务
#: 已经在跑的老库（`data/rating.db` 里已有 133 万行，不能要求用户重建）。
_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    # 2026-11-20 步骤1：回测可成交性 + 停牌
    ("fact_daily", "up_limit", "REAL"),
    ("fact_daily", "down_limit", "REAL"),
    ("daily_ingest", "has_limit", "INTEGER NOT NULL DEFAULT 0"),
    ("daily_ingest", "has_suspend", "INTEGER NOT NULL DEFAULT 0"),
    # 2026-11-20 步骤2：股票主数据（上市日/退市日），解决幸存者偏差
    ("dim_stock", "list_date", "TEXT"),
    ("dim_stock", "delist_date", "TEXT"),
    ("dim_stock", "list_status", "TEXT NOT NULL DEFAULT ''"),
)


class StoreError(RuntimeError):
    pass


def _now_stamp() -> str:
    import time

    return time.strftime("%Y-%m-%d %H:%M:%S")


class RatingStore:
    """单文件 SQLite。每次操作独立连接（WAL 下开销可忽略），避免跨线程误用。"""

    def __init__(self, path: str | os.PathLike | None = None) -> None:
        self.path = Path(path) if path is not None else DB_PATH
        self._lock = threading.Lock()

    # ---------------- 连接与建表 ----------------
    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        # 页缓存 64MB（SQLite 默认只有 2MB = -2000）。实测同一批 134 万行：
        # 1833 → 约 1630ms（1.15×），是**写入侧唯一被实验证明有效的旋钮**（docs/14 §5 #6）。
        # 为什么不取 256MB（1.37×）：单连接就要占 256MB，而裁剪/清库期间会短暂并存
        # 2–3 个连接，桌面进程为最后那 20% 多吃几百 MB 不值。
        # 负数单位是 KiB —— `-65536` = 64MB，写成正数会被当"页数"（64MB 变 256KB）。
        conn.execute("PRAGMA cache_size=-65536")
        return conn

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        """用后即关。sqlite3 的 `with conn:` 只管事务不管关闭，长期运行会泄漏句柄
        （Windows 下表现为库文件被占用、无法备份/删除）。"""
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _ensure(self, conn: sqlite3.Connection) -> None:
        """建表 + 补列。**所有读写入口都必须走这里**，不要直接 `executescript(SCHEMA)`。

        为什么：`CREATE TABLE IF NOT EXISTS` 只对**新库**生效，对已存在的表**不会
        补列**。老库升级后若只跑 SCHEMA，`fact_daily` 会缺 `up_limit`，
        随后 `INSERT ... (up_limit)` 直接报 `no such column` —— 而且是运行到写库才报。
        补列在这里统一做，保证"打开就能用"，不需要用户手工迁移或删库重建。
        """
        conn.executescript(SCHEMA)
        for table, column, decl in _ADDED_COLUMNS:
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if not cols:
                continue  # 表还没建（SCHEMA 里没有它），不是本函数的事
            if column not in cols:
                # ALTER TABLE ADD COLUMN 只改元数据，133 万行也是毫秒级，不重建表
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
                log.info("库结构迁移 · %s 补列 %s %s", table, column, decl)

    def ensure_schema(self) -> None:
        with self._lock, self._conn() as conn:
            self._ensure(conn)
            conn.execute(
                "INSERT OR IGNORE INTO meta VALUES (?,?)", ("schema_version", str(SCHEMA_VERSION))
            )
            conn.commit()

    def exists(self) -> bool:
        return self.path.exists()

    def has_snapshot(self) -> bool:
        """库内是否至少有一份快照。

        用 `LIMIT 1` 做存在性判断而不是 `stats()`：后者要全表 COUNT 事实表，
        47 万行时要几十毫秒，而这里只为决定一句提示文案，不值得。
        """
        if not self.path.exists():
            return False
        try:
            with self._conn() as conn:
                self._ensure(conn)
                return conn.execute("SELECT 1 FROM snap LIMIT 1").fetchone() is not None
        except sqlite3.Error as exc:
            log.warning("查询快照存在性失败：%s", exc)
            return False

    def db_version(self) -> int:
        if not self.path.exists():
            return 0
        try:
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key='schema_version'"
                ).fetchone()
                return int(row["value"]) if row else 0
        except sqlite3.Error:
            return 0

    # ---------------- 写入 ----------------
    def save_snapshot(
        self,
        rows: Sequence,
        fetched_at: str,
        cost_s: float,
        l2_hit: int,
        l2_total: int,
        scope_l1: str = "",
        scope_l2: str = "",
        map_version: str = "",
        dim_l2: Sequence[dict] | None = None,
    ) -> dict[str, Any]:
        """落一份当日快照。返回 {written, skipped, reason, snap_date, rows}。

        scope_l1/scope_l2 非空表示该批次已被服务端按行业裁剪 → 不入库（避免重复计数）。
        """
        day = fetched_at[:10]
        if scope_l1 or scope_l2:
            log.info(
                "入库跳过 · %s · 行业裁剪批次（%s/%s）不入库，避免与全市场快照重复计数",
                day, scope_l1 or "-", scope_l2 or "-",
            )
            return {
                "written": False,
                "skipped": True,
                "reason": "行业裁剪快照不入库（可由全市场快照本地筛出）",
                "snap_date": day,
                "rows": 0,
            }
        if not rows:
            log.warning("入库跳过 · %s · 快照为空", day)
            return {
                "written": False,
                "skipped": True,
                "reason": "空快照",
                "snap_date": day,
                "rows": 0,
            }

        facts = [
            (
                day,
                r.code,
                r.avg_score,
                r.tech,
                r.analyst,
                r.fund,
                r.rv,
                r.risk,
                r.go_up,
                getattr(r, "l2_code", "") or None,
            )
            for r in rows
        ]
        stocks = [
            (r.code, r.name, r.exchange, day, day, 1)
            for r in rows
        ]

        with self._lock:
            t0 = time.perf_counter()
            conn = self._connect()
            try:
                self._ensure(conn)
                with conn:
                    if dim_l2:
                        conn.executemany(
                            "INSERT OR REPLACE INTO dim_sw_l2 VALUES (?,?,?,?)",
                            [
                                (d["l2_code"], d["l2_name"], d["l1_code"], d["l1_name"])
                                for d in dim_l2
                                if d.get("l2_code")
                            ],
                        )
                    # 维表 upsert：first_seen 保留首次，last_seen 推进到最新。
                    # `active` 不能无条件写 1：`list_status` 已由 stock_basic 定过
                    # （D 退市 / G 过会未交易）的行，不该因为出现在一张榜单里就复活。
                    conn.executemany(
                        "INSERT INTO dim_stock (code,name,exchange,first_seen,last_seen,active) "
                        "VALUES (?,?,?,?,?,?) "
                        "ON CONFLICT(code) DO UPDATE SET name=excluded.name, "
                        "exchange=excluded.exchange, last_seen=excluded.last_seen, "
                        "active=CASE WHEN dim_stock.list_status IN ('D','G') THEN 0 ELSE 1 END",
                        stocks,
                    )
                    conn.execute("DELETE FROM fact_rating WHERE snap_date=?", (day,))
                    conn.execute(
                        "INSERT OR REPLACE INTO snap "
                        "(snap_date,fetched_at,row_count,cost_s,l2_hit,l2_total,map_version,schema_version) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (day, fetched_at, len(rows), float(cost_s), int(l2_hit),
                         int(l2_total), map_version, SCHEMA_VERSION),
                    )
                    conn.executemany(_INSERT_FACT, facts)
                    # 当天消失的股票标记为不活跃（只动当天有快照的范围内，避免误伤）。
                    # `list_status=''` 这个条件很关键：主数据同步之后，"还在不在市"
                    # 由 `stock_basic` 说了算，不能再用"今天榜单里没出现"来推断 ——
                    # 否则北交所那 358 只票（榜单根本不覆盖）每天都会被标成不活跃。
                    conn.execute(
                        "UPDATE dim_stock SET active=0 "
                        "WHERE code NOT IN (SELECT code FROM fact_rating WHERE snap_date=?) "
                        "AND active=1 AND last_seen<date(?) AND list_status=''",
                        (day, day),
                    )
            finally:
                conn.close()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
        log.info(
            "入库完成 · %s · %s 行 · %.0fms · 二级命中 %s/%s · 映射版本 %s",
            day, len(facts), elapsed_ms, l2_hit, l2_total, map_version or "-",
        )
        if elapsed_ms > 1000:
            log.warning("入库耗时 %.0fms 偏长（库已增大），已异步执行故未阻塞界面", elapsed_ms)
        return {
            "written": True,
            "skipped": False,
            "reason": "",
            "snap_date": day,
            "rows": len(facts),
        }

    def sync_dim_l2(self, catalog: Sequence[dict]) -> int:
        """把申万二级目录同步进维表（映射刷新后调用）。"""
        items = [
            (d["l2_code"], d["l2_name"], d["l1_code"], d["l1_name"])
            for d in catalog
            if d.get("l2_code")
        ]
        if not items:
            log.debug("申万维表同步：无目录数据，跳过")
            return 0
        with self._lock:
            conn = self._connect()
            try:
                self._ensure(conn)
                with conn:
                    conn.executemany("INSERT OR REPLACE INTO dim_sw_l2 VALUES (?,?,?,?)", items)
            finally:
                conn.close()
        log.info("申万维表已同步 · %s 个二级", len(items))
        return len(items)

    # ---------------- 股票主数据（上市 / 退市） ----------------
    def sync_stock_basic(self, rows: Sequence[Any], synced_at: str = "") -> dict[str, Any]:
        """把 `stock_basic` 快照并进 `dim_stock`。返回 `{inserted, updated, delisted, total}`。

        必须同时做到三件事，缺一条就是错的：

        1. **补 `list_date` / `delist_date` / `list_status`** —— 这是解决幸存者偏差的
           全部依据，缺了等于没同步；
        2. **不改写 `first_seen` / `last_seen`** —— 它们是"本程序第一次/最后一次看到
           这只票"的事实记录。拿主数据覆盖，会让"2019 年就在库里的票"显示成今天才出现；
           新行的 last_seen 取同步日，只往后推（`MAX`），绝不回退；
        3. **让 `active` 与 `list_status` 一致** —— 300 多只已退市的票必须 active=0，
           否则"当前在市"口径会把它们算进来。

        `rows` 接受任何带 `code/name/exchange/list_date/delist_date/list_status`
        属性的对象（`core.basic.StockBasicRow` 或自检里的假行），**不做类型检查**：
        这一层只负责落库，转换在 `core.basic.build_rows()` 里做完了。
        """
        items: list[tuple] = []
        day = (synced_at or _now_stamp())[:10]
        delisted = 0
        for r in rows:
            code = str(getattr(r, "code", "") or "").strip()
            if not code:
                continue
            status = str(getattr(r, "list_status", "") or "").strip().upper()
            if status == "D":
                delisted += 1
            items.append((
                code,
                str(getattr(r, "name", "") or "").strip() or code,
                str(getattr(r, "exchange", "") or "").strip(),
                day, day,
                0 if status in {"D", "G"} else 1,
                str(getattr(r, "list_date", "") or "").strip() or None,
                str(getattr(r, "delist_date", "") or "").strip() or None,
                status,
            ))
        if not items:
            log.warning("股票主数据同步跳过：空快照（不清库、不改台账）")
            return {"inserted": 0, "updated": 0, "delisted": 0, "total": 0, "skipped": True}

        with self._lock:
            conn = self._connect()
            try:
                self._ensure(conn)
                with conn:
                    known = {r[0] for r in conn.execute("SELECT code FROM dim_stock")}
                    conn.executemany(
                        "INSERT INTO dim_stock "
                        "(code,name,exchange,first_seen,last_seen,active,"
                        " list_date,delist_date,list_status) "
                        "VALUES (?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(code) DO UPDATE SET "
                        "  name=excluded.name, exchange=excluded.exchange,"
                        # last_seen 只往后推：主数据同步不能把"最后一次见到"改小
                        "  last_seen=MAX(dim_stock.last_seen, excluded.last_seen),"
                        "  active=excluded.active,"
                        "  list_date=excluded.list_date,"
                        "  delist_date=excluded.delist_date,"
                        "  list_status=excluded.list_status",
                        items,
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO meta VALUES (?,?)",
                        ("stock_basic_at", synced_at or _now_stamp()),
                    )
            finally:
                conn.close()
        inserted = sum(1 for i in items if i[0] not in known)
        log.info(
            "股票主数据已同步 · 新增 %s 只 · 更新 %s 只 · 其中退市 %s 只 · 共 %s 只",
            inserted, len(items) - inserted, delisted, len(items),
        )
        return {
            "inserted": inserted,
            "updated": len(items) - inserted,
            "delisted": delisted,
            "total": len(items),
            "skipped": False,
        }

    def stock_basic_at(self) -> str:
        """上次同步股票主数据的时间（`YYYY-MM-DD HH:MM:SS`）；从未同步返回空串。

        用来判断"今天还要不要再发那 3 个请求"。库不存在/表没建时也返回空串 ——
        调用方据此重新同步，是正确行为。
        """
        if not self.path.exists():
            return ""
        try:
            with self._conn() as conn:
                self._ensure(conn)
                row = conn.execute(
                    "SELECT value FROM meta WHERE key='stock_basic_at'"
                ).fetchone()
                return str(row["value"]) if row else ""
        except sqlite3.Error as exc:
            log.warning("读主数据同步时间失败：%s", exc)
            return ""

    def stock_basic_stats(self) -> dict[str, Any]:
        """主数据覆盖情况：各状态只数 + 有多少行真的带上了上市/退市日期。

        为什么要数"带日期的行"：`total` 好看不代表有用。老库升级后 `dim_stock` 里
        5225 行全是快照来的、`list_date` 为空 —— 只看总数会误以为主数据已经齐了。
        """
        info: dict[str, Any] = {
            "total": 0, "listed": 0, "delisted": 0, "paused": 0, "unknown": 0,
            "with_list_date": 0, "with_delist_date": 0, "synced_at": self.stock_basic_at(),
        }
        if not self.path.exists():
            return info
        try:
            with self._conn() as conn:
                self._ensure(conn)
                info["total"] = conn.execute(
                    "SELECT COUNT(*) c FROM dim_stock").fetchone()["c"] or 0
                for row in conn.execute(
                    "SELECT list_status s, COUNT(*) c FROM dim_stock GROUP BY list_status"
                ):
                    key = {"L": "listed", "D": "delisted", "P": "paused"}.get(row["s"], "unknown")
                    info[key] += row["c"] or 0
                info["with_list_date"] = conn.execute(
                    "SELECT COUNT(*) c FROM dim_stock "
                    "WHERE list_date IS NOT NULL AND list_date<>''").fetchone()["c"] or 0
                info["with_delist_date"] = conn.execute(
                    "SELECT COUNT(*) c FROM dim_stock "
                    "WHERE delist_date IS NOT NULL AND delist_date<>''").fetchone()["c"] or 0
        except sqlite3.Error as exc:
            info["error"] = str(exc)
        return info

    def stock_universe(self, day: str = "") -> list[str]:
        """某交易日**在市**的股票池（回测候选池）。0 请求、0 联网。

        判据：`list_date <= day` 且（`delist_date` 为空 或 `delist_date >= day`）。

        三个刻意的取舍：

        * **退市日用 `>=` 而不是 `>`**：退市日当天通常仍有行情（风险警示期最后一天），
          `fact_daily` 里也有那一行。用 `>` 会造成"池子里没有、日线里却有"的矛盾。
        * **不看 `active`**：它表示"今天还在不在市"，与历史某日的池子无关 ——
          一只 2020 年退市的票，在 2019 年当然该在池子里。
        * **没有 `list_date` 的行不排除**：老库（或从未同步主数据）里日期全空，
          这时宁可多算不可漏算 —— 漏算正是幸存者偏差本身。`stock_basic_stats()`
          里的 `with_list_date` 就是给这种情况做体检的。
        """
        if not self.path.exists():
            return []
        target = (day or "").strip()
        with self._conn() as conn:
            self._ensure(conn)
            if not target:
                row = conn.execute("SELECT MAX(trade_date) d FROM fact_daily").fetchone()
                target = (row["d"] or "") if row else ""
            if not target:
                return []
            return [
                r["code"] for r in conn.execute(
                    f"SELECT code FROM dim_stock WHERE {_POOL_WHERE} ORDER BY code",
                    (target, target),
                )
            ]

    def read_stock_basic(self, codes: Sequence[str] | None = None) -> dict[str, dict[str, Any]]:
        """`code → {name, exchange, list_date, delist_date, list_status, active}`。

        全表 5600 行一次读完约 10ms，够用；要按代码过滤时传 `codes`（分批 IN，
        避免 SQLite 变量数上限）。**不做前缀/模糊匹配** —— 那是界面的活。
        """
        out: dict[str, dict[str, Any]] = {}
        if not self.path.exists():
            return out
        with self._conn() as conn:
            self._ensure(conn)
            sql = ("SELECT code,name,exchange,list_date,delist_date,list_status,active "
                   "FROM dim_stock")
            if codes is None:
                rows = conn.execute(sql + " ORDER BY code").fetchall()
            else:
                rows = []
                wanted = [str(c) for c in codes if c]
                for i in range(0, len(wanted), 500):
                    chunk = wanted[i:i + 500]
                    marks = ",".join("?" * len(chunk))
                    rows.extend(conn.execute(
                        f"{sql} WHERE code IN ({marks}) ORDER BY code", chunk).fetchall())
            for r in rows:
                out[r["code"]] = {
                    "name": r["name"] or "",
                    "exchange": r["exchange"] or "",
                    "list_date": r["list_date"] or "",
                    "delist_date": r["delist_date"] or "",
                    "list_status": r["list_status"] or "",
                    "active": int(r["active"] or 0),
                }
        return out

    # ---------------- 状态 ----------------
    def stats(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "exists": self.path.exists(),
            "size_mb": 0.0,
            "snapshots": 0,
            "facts": 0,
            "first": "",
            "last": "",
        }
        if not self.path.exists():
            return info
        info["size_mb"] = round(self.path.stat().st_size / 1024 / 1024, 1)
        try:
            with self._conn() as conn:
                self._ensure(conn)
                row = conn.execute(
                    "SELECT COUNT(*) c, MIN(snap_date) a, MAX(snap_date) b FROM snap"
                ).fetchone()
                info["snapshots"] = row["c"] or 0
                info["first"] = row["a"] or ""
                info["last"] = row["b"] or ""
                info["facts"] = conn.execute("SELECT COUNT(*) c FROM fact_rating").fetchone()["c"] or 0
        except sqlite3.Error as exc:
            info["error"] = str(exc)
        return info

    def dates(self, limit: int = 800) -> list[str]:
        if not self.path.exists():
            return []
        with self._conn() as conn:
            self._ensure(conn)
            return [
                r["snap_date"]
                for r in conn.execute(
                    "SELECT snap_date FROM snap ORDER BY snap_date DESC LIMIT ?", (limit,)
                )
            ]

    def latest_date(self) -> str:
        ds = self.dates(limit=1)
        return ds[0] if ds else ""

    def prev_date(self, day: str) -> str:
        if not self.path.exists():
            return ""
        with self._conn() as conn:
            self._ensure(conn)
            row = conn.execute(
                "SELECT MAX(snap_date) d FROM snap WHERE snap_date < ?", (day,)
            ).fetchone()
            return (row["d"] or "") if row else ""

    # ---------------- 读取（历史看板） ----------------
    def code_history(self, keyword: str, limit: int = 400) -> list[dict[str, Any]]:
        """按代码或名称查单股历史；keyword 优先当代码精确匹配。"""
        if not self.path.exists():
            return []
        kw = (keyword or "").strip()
        if not kw:
            return []
        with self._conn() as conn:
            self._ensure(conn)
            hit = conn.execute(
                "SELECT code,name FROM dim_stock WHERE code=? LIMIT 1", (kw,)
            ).fetchone()
            if hit is None:
                hit = conn.execute(
                    "SELECT code,name FROM dim_stock WHERE name LIKE ? ORDER BY code LIMIT 1",
                    (f"%{kw}%",),
                ).fetchone()
            if hit is None:
                return []
            rows = conn.execute(
                "SELECT f.snap_date, f.avg_score, f.tech_score, f.analyst_score, "
                "       f.fund_score, f.rv_score, f.risk_score, f.go_up, "
                "       d.l2_name, d.l1_name "
                "FROM fact_rating f LEFT JOIN dim_sw_l2 d ON d.l2_code=f.l2_code "
                "WHERE f.code=? ORDER BY f.snap_date DESC LIMIT ?",
                (hit["code"], limit),
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["code"] = hit["code"]
            item["name"] = hit["name"]
            out.append(item)
        return out

    def movers(self, top: int = 20, day: str = "") -> dict[str, Any]:
        """最新两日评分变化榜。返回 {day, prev, up:[...], down:[...]}。"""
        day = day or self.latest_date()
        prev = self.prev_date(day) if day else ""
        if not day or not prev:
            return {"day": day, "prev": prev, "up": [], "down": [], "reason": "需要至少两天的快照"}
        with self._conn() as conn:
            self._ensure(conn)
            base = (
                "SELECT n.code, st.name, d.l2_name, "
                "       p.avg_score AS prev_score, n.avg_score AS cur_score, "
                "       (n.avg_score - p.avg_score) AS diff, n.go_up "
                "FROM fact_rating n "
                "JOIN fact_rating p ON p.code = n.code AND p.snap_date = ? "
                "JOIN dim_stock st ON st.code = n.code "
                "LEFT JOIN dim_sw_l2 d ON d.l2_code = n.l2_code "
                "WHERE n.snap_date = ? AND n.avg_score IS NOT NULL AND p.avg_score IS NOT NULL "
            )
            up = conn.execute(
                base + "AND n.avg_score > p.avg_score ORDER BY diff DESC, n.code LIMIT ?",
                (prev, day, top),
            ).fetchall()
            down = conn.execute(
                base + "AND n.avg_score < p.avg_score ORDER BY diff ASC, n.code LIMIT ?",
                (prev, day, top),
            ).fetchall()
        return {
            "day": day,
            "prev": prev,
            "up": [dict(r) for r in up],
            "down": [dict(r) for r in down],
            "reason": "",
        }

    def industry_avg(self, day: str = "") -> list[dict[str, Any]]:
        day = day or self.latest_date()
        if not day:
            return []
        with self._conn() as conn:
            self._ensure(conn)
            rows = conn.execute(
                "SELECT d.l1_name, COUNT(*) n, ROUND(AVG(f.avg_score),2) avg_score "
                "FROM fact_rating f JOIN dim_sw_l2 d ON d.l2_code = f.l2_code "
                "WHERE f.snap_date=? AND f.avg_score IS NOT NULL "
                "GROUP BY d.l1_name ORDER BY avg_score DESC",
                (day,),
            ).fetchall()
        return [dict(r) for r in rows]

    def snapshot_summary(self, day: str) -> dict[str, Any]:
        if not day or not self.path.exists():
            return {}
        with self._conn() as conn:
            self._ensure(conn)
            row = conn.execute("SELECT * FROM snap WHERE snap_date=?", (day,)).fetchone()
        return dict(row) if row else {}

    def read_latest_snapshot(self) -> dict[str, Any]:
        """读出最新一天快照，还原为可展示的评分行列表。

        返回 {snap_date, fetched_at, rows:[dict]}，rows 为 fact_rating 联 dim_stock /
        dim_sw_l2，一级行业由 l2_code 反查申万目录得到（未命中二级的股票 industry 留空）。
        """
        if not self.path.exists():
            log.info("读库：库文件不存在，返回空")
            return {"snap_date": "", "fetched_at": "", "rows": []}
        with self._conn() as conn:
            self._ensure(conn)
            day = conn.execute("SELECT MAX(snap_date) d FROM snap").fetchone()
            if day is None or not day["d"]:
                log.info("读库：库中无任何快照")
                return {"snap_date": "", "fetched_at": "", "rows": []}
            day = day["d"]
            snap = conn.execute(
                "SELECT fetched_at FROM snap WHERE snap_date=?", (day,)
            ).fetchone()
            rows = conn.execute(
                "SELECT f.code, st.name, st.exchange, "
                "       f.avg_score, f.tech_score, f.analyst_score, "
                "       f.fund_score, f.rv_score, f.risk_score, f.go_up, "
                "       f.l2_code, d.l2_name, d.l1_code, d.l1_name "
                "FROM fact_rating f "
                "JOIN dim_stock st ON st.code = f.code "
                "LEFT JOIN dim_sw_l2 d ON d.l2_code = f.l2_code "
                "WHERE f.snap_date=? ORDER BY f.code",
                (day,),
            ).fetchall()
        log.info(
            "读库完成 · 快照 %s · %s 行 · 取数时间 %s",
            day, len(rows), (snap["fetched_at"] if snap else "-"),
        )
        return {
            "snap_date": day,
            "fetched_at": (snap["fetched_at"] if snap else ""),
            "rows": [dict(r) for r in rows],
        }

    # ---------------- 每日指标（daily_basic） ----------------
    def save_ts_daily(self, trade_date: str, rows: Sequence) -> dict[str, Any]:
        """写入某交易日的全市场指标。按 (trade_date, code) 覆盖。

        只存原始数值，**不存派生列**（规模档位、申万行业）：
        分档口径改一次就要重刷全部历史，而申万归属本地映射表已有，联查即可。
        """
        day = (trade_date or "").strip()
        if not day or not rows:
            log.info("每日指标入库跳过 · 日期为空或行数为 0")
            return {"written": False, "rows": 0, "trade_date": day}

        payload = [
            (
                day,
                str(r.code),
                r.close,
                r.turnover_rate,
                r.turnover_rate_f,
                r.pe,
                r.pe_ttm,
                r.pb,
                r.total_mv,
                r.circ_mv,
                getattr(r, "dv_ttm", None),
                getattr(r, "volume_ratio", None),
            )
            for r in rows
        ]

        with self._lock:
            t0 = time.perf_counter()
            conn = self._connect()
            try:
                self._ensure(conn)
                with conn:
                    # 先删后插：同一天重取时若股票数变少（退市），残留旧行会污染统计
                    conn.execute("DELETE FROM fact_ts_daily WHERE trade_date=?", (day,))
                    conn.executemany(
                        "INSERT INTO fact_ts_daily (trade_date,code,close,turnover_rate,"
                        "turnover_rate_f,pe,pe_ttm,pb,total_mv,circ_mv,dv_ttm,volume_ratio) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        payload,
                    )
            finally:
                conn.close()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

        log.info("每日指标入库 · %s · %s 行 · %.0fms", day, len(payload), elapsed_ms)
        return {"written": True, "rows": len(payload), "trade_date": day, "elapsed_ms": elapsed_ms}

    def has_ts_daily(self) -> bool:
        if not self.path.exists():
            return False
        try:
            with self._conn() as conn:
                self._ensure(conn)
                return conn.execute("SELECT 1 FROM fact_ts_daily LIMIT 1").fetchone() is not None
        except sqlite3.Error as exc:
            log.warning("查询每日指标存在性失败：%s", exc)
            return False

    def ts_dates(self, limit: int = 200) -> list[str]:
        """已入库的交易日，新→旧。"""
        if not self.path.exists():
            return []
        try:
            with self._conn() as conn:
                self._ensure(conn)
                rows = conn.execute(
                    "SELECT DISTINCT trade_date FROM fact_ts_daily "
                    "ORDER BY trade_date DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [r["trade_date"] for r in rows]
        except sqlite3.Error as exc:
            log.warning("查询每日指标日期失败：%s", exc)
            return []

    def read_ts_daily(self, day: str = "") -> dict[str, Any]:
        """读某交易日的指标；`day` 为空则取最新一天。

        返回 {trade_date, rows:[dict]}。日期用 ISO 格式返回，与界面输入一致。
        """
        empty = {"trade_date": "", "rows": []}
        if not self.path.exists():
            log.info("读库：库文件不存在，返回空")
            return empty
        with self._conn() as conn:
            self._ensure(conn)
            if day:
                target = day
            else:
                row = conn.execute("SELECT MAX(trade_date) d FROM fact_ts_daily").fetchone()
                if row is None or not row["d"]:
                    log.info("读库：库中无每日指标")
                    return empty
                target = row["d"]
            rows = conn.execute(
                "SELECT trade_date, code, close, turnover_rate, turnover_rate_f, pe, "
                "       pe_ttm, pb, total_mv, circ_mv, dv_ttm, volume_ratio "
                "FROM fact_ts_daily WHERE trade_date=? ORDER BY code",
                (target,),
            ).fetchall()
        log.info("读库完成 · 每日指标 %s · %s 行", target, len(rows))
        return {"trade_date": target, "rows": [dict(r) for r in rows]}

    # ---------------- 历史日线（daily） ----------------
    def save_daily(
        self, trade_date: str, rows: Sequence, cost_s: float = 0.0,
        suspended: Sequence[dict] | None = None,
    ) -> dict[str, Any]:
        """写入某交易日的全市场日线（+ 该日停复牌）。按 (trade_date, code) 覆盖，单事务。

        三个刻意的取舍：

        1. **先按日 DELETE 再插**（与 `save_ts_daily` 同一套）。同日重取时若股票数
           变少（退市/停牌），残留旧行会污染"该日全市场"的统计口径。
           `fact_suspend` 同样按日先删 —— 否则某只票隔天复牌后，前一天那条 S 会
           留在表里被误读成"还在停牌"。
        2. **台账与数据同事务**。`daily_ingest` 是增量判断的唯一依据，若数据写成功
           而台账没写，下次点【批量入库】会把这天重取一遍（费 5 个请求）；
           反过来台账写了而数据没写，那天就永久缺失且不会被发现 —— 两者必须原子。
        3. **不存派生列**（振幅、均价、前复权价、规模档位）。派生口径改一次就要重刷
           全表，读时现算才是可持续的（前复权尤其如此：它依赖查询区间的基准日，
           同一行在不同区间里前复权价本来就不同，根本没法存）。

        `suspended` 传 `[{code, suspend_type, suspend_timing}]`；为空表示该日没取到
        停复牌表（接口无权限/失败），此时台账 `has_suspend=0`，界面据此提示 ——
        **不能用"没传"表示"这天没停牌"**，两者含义相反。
        """
        day = (trade_date or "").strip()
        if not day or not rows:
            log.info("日线入库跳过 · 日期为空或行数为 0（%s / %s 行）", day or "-", len(rows))
            return {"written": False, "rows": 0, "trade_date": day, "elapsed_ms": 0.0}

        payload = [
            (
                day,
                str(r.code),
                r.open,
                r.high,
                r.low,
                r.close,
                r.pre_close,
                r.change,
                r.pct_chg,
                r.vol,
                r.amount,
                r.adj_factor,
                r.total_mv,
                getattr(r, "l1_code", "") or None,
                getattr(r, "l2_code", "") or None,
                getattr(r, "up_limit", None),
                getattr(r, "down_limit", None),
            )
            for r in rows
        ]
        has_factor = 1 if any(r.adj_factor is not None for r in rows) else 0
        has_basic = 1 if any(r.total_mv is not None for r in rows) else 0
        has_limit = 1 if any(getattr(r, "up_limit", None) is not None for r in rows) else 0
        susp = [
            (day, str(s.get("code") or ""), str(s.get("suspend_type") or ""),
             s.get("suspend_timing") or None)
            for s in (suspended or [])
            if s.get("code")
        ]
        has_suspend = 1 if suspended is not None else 0

        with self._lock:
            t0 = time.perf_counter()
            conn = self._connect()
            try:
                self._ensure(conn)
                with conn:
                    conn.execute("DELETE FROM fact_daily WHERE trade_date=?", (day,))
                    conn.executemany(
                        "INSERT INTO fact_daily (trade_date,code,open,high,low,close,"
                        "pre_close,change,pct_chg,vol,amount,adj_factor,total_mv,"
                        "l1_code,l2_code,up_limit,down_limit) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        payload,
                    )
                    if suspended is not None:
                        conn.execute("DELETE FROM fact_suspend WHERE trade_date=?", (day,))
                        if susp:
                            conn.executemany(
                                "INSERT OR REPLACE INTO fact_suspend "
                                "(trade_date,code,suspend_type,suspend_timing) VALUES (?,?,?,?)",
                                susp,
                            )
                    conn.execute(
                        "INSERT OR REPLACE INTO daily_ingest "
                        "(trade_date,row_count,has_factor,has_basic,fetched_at,cost_s,"
                        "has_limit,has_suspend) VALUES (?,?,?,?,?,?,?,?)",
                        (day, len(payload), has_factor, has_basic,
                         _now_stamp(), float(cost_s), has_limit, has_suspend),
                    )
            finally:
                conn.close()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

        log.info(
            "日线入库 · %s · %s 行 · 因子 %s · 市值 %s · 涨跌停 %s · 停复牌 %s 条 · %.0fms",
            day, len(payload), "有" if has_factor else "无", "有" if has_basic else "无",
            "有" if has_limit else "无", len(susp), elapsed_ms,
        )
        return {
            "written": True,
            "rows": len(payload),
            "trade_date": day,
            "elapsed_ms": elapsed_ms,
            "has_factor": has_factor,
            "has_basic": has_basic,
            "has_limit": has_limit,
            "has_suspend": has_suspend,
        }

    def read_daily(self, code: str = "", start: str = "", end: str = "") -> list[dict[str, Any]]:
        """读某只股票在区间内的日线，按 `trade_date` **升序**。

        升序是刻意的：前复权涨跌幅要"本行 / 上一行"，倒序读回来还得再翻一次；
        页面默认展示降序由 `TablePage` 的排序层负责，与数据顺序无关。
        `code` 传空表示不限股票（调试用），日期传空表示不限边。

        **注意 `l1_code`/`l2_code` 的 NULL 语义**：落库时空串写成 NULL，所以本方法
        返回的原始 dict 里这两列缺失时是 `None`，**不是 `''`**（`adj_factor`/`total_mv`
        同理）。想拿 `== ''` 判断"未命中申万"的人会永远判假 —— 要么先过
        `core.daily.rows_from_records()`（它把 `None` 归一成空串），要么按
        `not value` 判。这条坑来自"空串进库变 NULL、出库不变回来"的不对称。
        """
        if not self.path.exists():
            log.info("读库：库文件不存在，返回空")
            return []
        conds: list[str] = []
        args: list[Any] = []
        if code:
            conds.append("code = ?")
            args.append(str(code).strip())
        if start:
            conds.append("trade_date >= ?")
            args.append(start)
        if end:
            conds.append("trade_date <= ?")
            args.append(end)
        where = f" WHERE {' AND '.join(conds)}" if conds else ""
        with self._conn() as conn:
            self._ensure(conn)
            rows = conn.execute(
                "SELECT trade_date, code, open, high, low, close, pre_close, change, "
                "       pct_chg, vol, amount, adj_factor, total_mv, l1_code, l2_code, "
                "       up_limit, down_limit "
                f"FROM fact_daily{where} ORDER BY trade_date ASC, code ASC",
                args,
            ).fetchall()
        log.info("读库完成 · 日线 %s · %s ~ %s · %s 行", code or "全市场",
                 start or "-", end or "-", len(rows))
        return [dict(r) for r in rows]

    def read_suspend(self, start: str = "", end: str = "") -> list[dict[str, Any]]:
        """读区间的停复牌记录，按 `trade_date` 升序。

        返回 `[{trade_date, code, suspend_type, suspend_timing}]`。
        `suspend_type` 为 `'S'` 表示当日停牌、`'R'` 表示当日复牌（实测连续停牌期间
        每天都有一条 S，所以判断"某日是否停牌"直接看有没有 S 就行，无需状态机）。
        """
        if not self.path.exists():
            return []
        conds: list[str] = []
        args: list[Any] = []
        if start:
            conds.append("trade_date >= ?")
            args.append(start)
        if end:
            conds.append("trade_date <= ?")
            args.append(end)
        where = f" WHERE {' AND '.join(conds)}" if conds else ""
        try:
            with self._conn() as conn:
                self._ensure(conn)
                rows = conn.execute(
                    "SELECT trade_date, code, suspend_type, suspend_timing "
                    f"FROM fact_suspend{where} ORDER BY trade_date ASC, code ASC",
                    args,
                ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.Error as exc:
            log.warning("读停复牌失败：%s", exc)
            return []

    def suspend_map(self, day: str) -> dict[str, str]:
        """某交易日的停牌股票：`{code: suspend_timing or 'S'}`。

        只收 `suspend_type='S'` —— `R` 是"当天复牌"，它本来就有行情，不是停牌。
        """
        if not day or not self.path.exists():
            return {}
        try:
            with self._conn() as conn:
                self._ensure(conn)
                rows = conn.execute(
                    "SELECT code, suspend_timing FROM fact_suspend "
                    "WHERE trade_date=? AND suspend_type='S'", (day,)
                ).fetchall()
            return {str(r["code"]): (r["suspend_timing"] or "S") for r in rows}
        except sqlite3.Error as exc:
            log.warning("读停牌映射失败：%s", exc)
            return {}

    # ---------------- 除权事件（零请求，从因子序列反推） ----------------
    def next_trade_day_after(self, day: str) -> str:
        """库里**比 `day` 大的最小交易日**，没有则空串。零请求。

        只给除权事件的「缺口重推」用（`sync_adj_events` 配套，见 `daily_page.py`）。
        为什么需要它：批量入库是**从新到旧**取的，用户很可能先灌最近几天、之后才往前
        补一段更早的历史。那段缺口一旦补上，**缺口之后第一个已入库交易日**的前一日
        就从"缺口前那天"变成了"缺口最后一天"，它自己的 `ratio` 因此变了 ——
        而它不在本次 `filled` 里，永远不会被重推。不重推的后果是 `docs/14 §9.7`
        场景 A（ratio 变成跨缺口的累积值）和场景 B（首批边界那天除权永久漏记）。

        `SELECT MIN(trade_date) WHERE trade_date>?` 走主键 `(trade_date, code)` 的
        autoindex（前导列），134 万行也是毫秒级 —— 与 `sync_adj_events` 里那个
        `MAX(trade_date)<?` 同构。
        """
        if not day or not self.path.exists():
            return ""
        with self._lock, self._conn() as conn:
            self._ensure(conn)
            row = conn.execute(
                "SELECT MIN(trade_date) d FROM fact_daily WHERE trade_date>?", (day,)
            ).fetchone()
            return str(row["d"] or "") if row else ""

    def sync_adj_events(self, day: str) -> int:
        """按**单日**增量写入除权事件，返回写入条数。零请求。

        只跟**上一个有行情的交易日**比因子。为什么不用交易日历：除权只发生在交易日，
        停牌期间不会凭空出现除权日，所以"库里该股前一行"就是"该股上一个可交易日"，
        停多久都不影响 —— 复牌那天因子若跳了，正好记在复牌日。

        **必须从旧到新逐日调**（`sorted(filled)`）：批量入库本身是从新到旧取的，
        边取边推会让"前一日因子"取到更早的某天，`ratio` 全错且不报错。
        """
        if not day or not self.path.exists():
            return 0
        added = 0
        with self._lock:
            conn = self._connect()
            try:
                self._ensure(conn)
                row = conn.execute(
                    "SELECT MAX(trade_date) d FROM fact_daily WHERE trade_date<?", (day,)
                ).fetchone()
                prev_day = (row["d"] or "") if row else ""
                cur = {
                    str(r["code"]): float(r["adj_factor"])
                    for r in conn.execute(
                        "SELECT code, adj_factor FROM fact_daily "
                        "WHERE trade_date=? AND adj_factor IS NOT NULL AND adj_factor>0", (day,))
                }
                prev: dict[str, float] = {}
                if prev_day:
                    prev = {
                        str(r["code"]): float(r["adj_factor"])
                        for r in conn.execute(
                            "SELECT code, adj_factor FROM fact_daily "
                            "WHERE trade_date=? AND adj_factor IS NOT NULL AND adj_factor>0",
                            (prev_day,))
                    }
                items = [
                    (code, day, p, f, f / p)
                    for code, f in cur.items()
                    if (p := prev.get(code)) and abs(f - p) > 1e-9
                ]
                with conn:
                    # 先删再写：同一天重跑（补数）不会留下旧 ratio
                    conn.execute("DELETE FROM dim_adj_event WHERE ex_date=?", (day,))
                    if items:
                        conn.executemany(
                            "INSERT OR REPLACE INTO dim_adj_event "
                            "(code,ex_date,factor_prev,factor,ratio) VALUES (?,?,?,?,?)",
                            items,
                        )
                added = len(items)
            finally:
                conn.close()
        if added:
            log.info("除权事件 · %s · %s 只（对比 %s）", day, added, prev_day or "无前一日")
        return added

    def rebuild_adj_events(self) -> dict[str, Any]:
        """全量重建除权事件（一次性修复 / 老库升级）。零请求。

        用窗口函数一次扫全表（真实库实测 134 万行、4895 条事件，**28s**），比逐日增量
        贵两个数量级，只在「库里已有日线但事件表是空的」这种升级场景跑一次；
        日常入库走 `sync_adj_events(day)`（每天 ~20 条，**0.09s**）。
        """
        if not self.path.exists():
            return {"events": 0, "skipped": True}
        t0 = time.perf_counter()
        with self._lock:
            conn = self._connect()
            try:
                self._ensure(conn)
                with conn:
                    conn.execute("DELETE FROM dim_adj_event")
                    conn.execute(
                        "INSERT INTO dim_adj_event (code,ex_date,factor_prev,factor,ratio) "
                        "SELECT code, trade_date, prev, adj_factor, adj_factor/prev FROM ("
                        "  SELECT code, trade_date, adj_factor,"
                        "         LAG(adj_factor) OVER (PARTITION BY code ORDER BY trade_date) prev"
                        "    FROM fact_daily"
                        "   WHERE adj_factor IS NOT NULL AND adj_factor > 0"
                        ") WHERE prev IS NOT NULL AND prev > 0"
                        "  AND ABS(adj_factor - prev) > 1e-9"
                    )
                    n = conn.execute("SELECT COUNT(*) c FROM dim_adj_event").fetchone()["c"] or 0
            finally:
                conn.close()
        log.info("除权事件全量重建 · %s 条 · %.1fs", n, time.perf_counter() - t0)
        return {"events": n, "skipped": False}

    def adj_event_count(self) -> int:
        if not self.path.exists():
            return 0
        try:
            with self._conn() as conn:
                self._ensure(conn)
                return conn.execute("SELECT COUNT(*) c FROM dim_adj_event").fetchone()["c"] or 0
        except sqlite3.Error as exc:
            log.warning("读除权事件数失败：%s", exc)
            return 0

    def read_adj_events(self, code: str = "", start: str = "", end: str = ""
                        ) -> list[dict[str, Any]]:
        """除权事件：按股票 / 区间过滤。默认返回全部（几千条，很小）。

        `code` 传空 = 全市场；`start`/`end` 传空 = 不限。
        """
        if not self.path.exists():
            return []
        where: list[str] = []
        args: list[Any] = []
        if code:
            where.append("code=?")
            args.append(code)
        if start:
            where.append("ex_date>=?")
            args.append(start)
        if end:
            where.append("ex_date<=?")
            args.append(end)
        sql = "SELECT code,ex_date,factor_prev,factor,ratio FROM dim_adj_event"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY ex_date, code"
        try:
            with self._conn() as conn:
                self._ensure(conn)
                return [dict(r) for r in conn.execute(sql, args)]
        except sqlite3.Error as exc:
            log.warning("读除权事件失败：%s", exc)
            return []

    def adj_events_on(self, day: str) -> dict[str, float]:
        """某交易日的除权事件：`{code: ratio}`。回测里判"这天是不是除权日"用它。"""
        if not day or not self.path.exists():
            return {}
        try:
            with self._conn() as conn:
                self._ensure(conn)
                return {
                    str(r["code"]): float(r["ratio"])
                    for r in conn.execute(
                        "SELECT code, ratio FROM dim_adj_event WHERE ex_date=?", (day,))
                }
        except sqlite3.Error as exc:
            log.warning("读某日除权事件失败：%s", exc)
            return {}

    def daily_latest_factors(self) -> tuple[str, dict[str, float]]:
        """库里**最新交易日**的全市场复权因子：`(交易日, {code: adj_factor})`。

        横截面前复权拿它当统一基准：同一天的全市场必须共用一个基准日，
        各票各用各的基准就失去横向可比性（`docs/13` §12.2）。

        只收 `adj_factor` 非空的行 —— 缺因子的票进不了字典，调用方按「无基准」
        留空，而不是拿 1.0 顶替。停牌股在最新交易日没有行，自然也不在字典里：
        它"最近的因子是哪天"是调用方无法替它决定的事，这里不猜。

        库为空时返回 `("", {})`，调用方据此显示「前复权不可算」。
        """
        if not self.path.exists():
            return "", {}
        try:
            with self._conn() as conn:
                self._ensure(conn)
                head = conn.execute("SELECT MAX(trade_date) d FROM fact_daily").fetchone()
                day = str((head["d"] if head else "") or "")
                if not day:
                    return "", {}
                rows = conn.execute(
                    "SELECT code, adj_factor FROM fact_daily "
                    "WHERE trade_date = ? AND adj_factor IS NOT NULL", (day,)
                ).fetchall()
            return day, {str(r["code"]): float(r["adj_factor"]) for r in rows}
        except sqlite3.Error as exc:
            log.warning("读取基准日复权因子失败：%s", exc)
            return "", {}

    def daily_dates(self, limit: int = 0) -> list[str]:
        """已入库的交易日（**升序**）。`limit>0` 时取最新 N 天（仍按升序返回）。"""
        if not self.path.exists():
            return []
        try:
            with self._conn() as conn:
                self._ensure(conn)
                if limit and int(limit) > 0:
                    rows = conn.execute(
                        "SELECT DISTINCT trade_date FROM fact_daily "
                        "ORDER BY trade_date DESC LIMIT ?", (int(limit),)
                    ).fetchall()
                    return sorted(r["trade_date"] for r in rows)
                rows = conn.execute(
                    "SELECT DISTINCT trade_date FROM fact_daily ORDER BY trade_date ASC"
                ).fetchall()
            return [r["trade_date"] for r in rows]
        except sqlite3.Error as exc:
            log.warning("查询日线日期失败：%s", exc)
            return []

    def daily_ingest_map(self) -> dict[str, dict[str, Any]]:
        """日线入库台账：{trade_date: {row_count, has_factor, has_basic, has_limit,
        has_suspend, fetched_at, cost_s}}。

        数值原样返（SQLite 的 has_* 是 0/1 整数，界面比较时按真值用），
        不在这一层翻译成人话：台账是数据层事实，文案属于界面。

        `has_limit` / `has_suspend` 是 2026-11-20 新增的两列：老库补列时默认 0，
        含义是"这批历史数据没有涨跌停价 / 停牌记录"（因为它们是在扩接口之前入库的）。
        回测若看到这两个为 0，必须先重新入库该日，否则可成交性与停牌判断都是空的。
        """
        if not self.path.exists():
            return {}
        try:
            with self._conn() as conn:
                self._ensure(conn)
                rows = conn.execute(
                    "SELECT trade_date, row_count, has_factor, has_basic, has_limit, "
                    "       has_suspend, fetched_at, cost_s "
                    "FROM daily_ingest ORDER BY trade_date ASC"
                ).fetchall()
            return {r["trade_date"]: dict(r) for r in rows}
        except sqlite3.Error as exc:
            log.warning("查询日线台账失败：%s", exc)
            return {}

    def gap_days(self, until: str = "") -> list[str]:
        """库内最新交易日之后、`until`（含）之前，本地日历里尚未入库的开市日（升序）。

        **0 请求**：只读 `fact_daily` 的最大日期、`dim_trade_cal`、`daily_ingest`。
        只算**库尾之后**的缺口；库中间的洞由数据体检负责，不在这里混。
        库为空返回 `[]`（调用方应提示先批量入库）。

        `until` 的默认值取**本机今天**（`time.strftime`）：增量入库的语义是
        「把库尾补到今天」，含今天 —— 今天盘中时接口通常还没有当日数据，
        那属于「未就绪」而非缺口漏算，由调用方按「未就绪 · 跳过」处理。

        为什么要再过滤一次 `d > last`：`trade_days(start, end)` 是**闭区间**，
        `last` 当天本身也会被取出来；而 `last` 必然已在 `daily_ingest` 里
        （它来自 `fact_daily` 的实际数据），所以不过滤虽然结果相同，但过滤后
        语义更直白 —— "只补库尾之后的"，不让读者以为库尾那天也在候选里。
        """
        last = (self.daily_dates(limit=1) or [""])[-1]
        if not last:
            return []
        end = (until or "").strip() or time.strftime("%Y-%m-%d")
        if end <= last:
            return []
        have = self.daily_ingest_map()
        return [d for d in self.trade_days(last, end) if d > last and d not in have]

    def daily_missing_basic(self, days: Sequence[str] | None = None) -> list[str]:
        """**半完成日**：台账说日报已入库，但 `fact_ts_daily` 里没有这天数据。零请求。

        为什么会有这种天：`save_daily()` 与 `save_ts_daily()` 是**两个独立事务**
        （`ui/daily_page.py` 里前后相邻两行）。崩溃/关窗恰好落在中间时，日线、涨跌停、
        停牌、台账全部已提交，只有 `fact_ts_daily` 没写 —— 这一天的每日指标永久缺失。

        为什么要专门对账、不能靠台账字段：台账里确实有 `has_basic`，但它记的是
        **"取数取到了"**（`save_daily` 里看 `DailyRow.total_mv` 有没有值），不是
        **"写进去了"**。半完成日的 `has_basic` 也是 1，看它永远发现不了这个洞。

        为什么这天的代价特别高：`_need()` 只看 `has_limit`/`has_suspend`（都由
        `save_daily` 写），两个都是 1 → 判定"已入库、无需补" → **此后每次批量入库都
        跳过它**，而且没有任何提示。除非整库重灌，否则这个洞就一直留在那儿。

        对账口径刻意用 `has_basic=1` 过滤：`has_basic=0` 的天本来就没有指标可写
        （该日 `daily_basic` 取数失败，`notes` 里记着原因），不算半完成。

        `days` 是**可选的收窄开关**（2026-12-11 加，为【增量入库】）：

        * 省略 / `None` / 空 → 全量对账（历史行为，调用方原样不动）；
        * 给了清单 → 只对账 `[min(days), max(days)]` 这个区间，返回后再按清单过滤。

        为什么必须收窄：这个查询要 `LEFT JOIN (SELECT DISTINCT trade_date FROM
        fact_ts_daily)`，在 394 万行的库上**冷缓存 14.2 s / 热缓存 1.16 s**
        （2026-12-11 实测）。【增量入库】的日常是"只补 1~3 天"，为 3 天付 1 秒以上、
        冷缓存 14 秒是不可接受的 —— 收窄到本次目标区间后实测 **0.1~0.2 ms**，
        因为 `fact_ts_daily` 主键是 `(trade_date, code)`，`WHERE trade_date BETWEEN`
        直接走主键索引。

        为什么用 `BETWEEN min AND max` 而不是 `IN (?,?,…)`：`want` 在批量入库时
        可能有几百上千天，`IN` 会撞 SQLite 的变量数上限（默认 999）；区间是 2 个
        变量，且走同一条索引。区间比清单宽的部分（中间的休市日、清单外的天）
        返回后按 `set(days)` 过滤掉，不改变结果语义。
        """
        if not self.path.exists():
            return []
        wanted = sorted({str(d).strip() for d in (days or []) if str(d).strip()})
        try:
            with self._conn() as conn:
                self._ensure(conn)
                if not wanted:
                    rows = conn.execute(
                        "SELECT l.trade_date d FROM daily_ingest l "
                        "LEFT JOIN (SELECT DISTINCT trade_date d FROM fact_ts_daily) t "
                        "       ON t.d = l.trade_date "
                        "WHERE l.has_basic = 1 AND t.d IS NULL "
                        "ORDER BY l.trade_date ASC"
                    ).fetchall()
                    return [str(r["d"]) for r in rows]
                lo, hi = wanted[0], wanted[-1]
                rows = conn.execute(
                    "SELECT l.trade_date d FROM daily_ingest l "
                    "LEFT JOIN (SELECT DISTINCT trade_date d FROM fact_ts_daily "
                    "           WHERE trade_date BETWEEN ? AND ?) t "
                    "       ON t.d = l.trade_date "
                    "WHERE l.trade_date BETWEEN ? AND ? "
                    "  AND l.has_basic = 1 AND t.d IS NULL "
                    "ORDER BY l.trade_date ASC",
                    (lo, hi, lo, hi),
                ).fetchall()
            keep = set(wanted)
            return [str(r["d"]) for r in rows if str(r["d"]) in keep]
        except sqlite3.Error as exc:
            log.warning("对账半完成日失败：%s", exc)
            return []

    def has_daily(self, day: str) -> bool:
        """该交易日是否已入库（查台账，不扫事实表 —— 5573 行/天不值当）。"""
        day = (day or "").strip()
        if not day or not self.path.exists():
            return False
        try:
            with self._conn() as conn:
                self._ensure(conn)
                return conn.execute(
                    "SELECT 1 FROM daily_ingest WHERE trade_date=? LIMIT 1", (day,)
                ).fetchone() is not None
        except sqlite3.Error as exc:
            log.warning("查询日线入库状态失败：%s", exc)
            return False

    # ---------------- 交易日历（本地缓存） ----------------
    def sync_trade_cal(self, rows: Sequence[dict], exchange: str = "SSE") -> dict[str, Any]:
        """写入交易日历。幂等：同一天重复写直接覆盖，不做差量。

        输入是 `trade_cal` 的原样返回（`cal_date` + `is_open`），由调用方负责
        把 `20261204` 转成 `2026-12-04` —— 本模块不碰任何日期格式转换，
        保持"库里的日期永远是 ISO"这一条（`fact_daily.trade_date` 也是 ISO）。

        **休市日也写**（`is_open=0`）：见 `SCHEMA` 里 `dim_trade_cal` 的注释，
        只写开市日就无法区分"这天休市"与"日历没覆盖到这里"。
        """
        items: list[tuple[str, int, str, str]] = []
        stamp = _now_stamp()
        for row in rows or ():
            day = str(row.get("cal_date") or "").strip()
            if len(day) != 10:
                continue
            try:
                is_open = int(row.get("is_open") or 0)
            except (TypeError, ValueError):
                is_open = 0
            items.append((day, 1 if is_open else 0, exchange, stamp))
        if not items:
            return {"written": 0, "span": ("", ""), "open": 0}
        with self._lock, self._conn() as conn:
            self._ensure(conn)
            conn.executemany(
                "INSERT INTO dim_trade_cal (cal_date,is_open,exchange,synced_at) "
                "VALUES (?,?,?,?) ON CONFLICT(cal_date) DO UPDATE SET "
                "is_open=excluded.is_open, exchange=excluded.exchange, "
                "synced_at=excluded.synced_at",
                items,
            )
            conn.commit()
        lo = min(i[0] for i in items)
        hi = max(i[0] for i in items)
        return {"written": len(items), "span": (lo, hi),
                "open": sum(1 for i in items if i[1])}

    def trade_cal_span(self) -> tuple[str, str]:
        """本地日历的覆盖范围 `(最早, 最晚)`。空库返回 `("", "")`。"""
        if not self.path.exists():
            return ("", "")
        try:
            with self._conn() as conn:
                self._ensure(conn)
                row = conn.execute(
                    "SELECT MIN(cal_date) lo, MAX(cal_date) hi FROM dim_trade_cal"
                ).fetchone()
            return (str(row["lo"] or ""), str(row["hi"] or "")) if row else ("", "")
        except sqlite3.Error as exc:
            log.warning("查询交易日历范围失败：%s", exc)
            return ("", "")

    def trade_cal_covers(self, start: str, end: str) -> bool:
        """本地日历是否已覆盖 `[start, end]` 整个区间。

        判断"覆盖"必须看**两端都包住**，而不是"有交集"：只拉到 2026-12-04
        的日历，无法判断 2026-12-05 是不是交易日，那天的"缺失"就不能报。
        """
        lo, hi = self.trade_cal_span()
        s = (start or "").strip()
        e = (end or "").strip()
        return bool(lo and hi and s and e and lo <= s and hi >= e)

    def trade_days(self, start: str = "", end: str = "") -> list[str]:
        """本地日历里的**开市日**（ISO、升序）。`start`/`end` 留空表示不限。"""
        if not self.path.exists():
            return []
        try:
            with self._conn() as conn:
                self._ensure(conn)
                sql = "SELECT cal_date FROM dim_trade_cal WHERE is_open=1"
                args: list[Any] = []
                if start:
                    sql += " AND cal_date>=?"
                    args.append(str(start))
                if end:
                    sql += " AND cal_date<=?"
                    args.append(str(end))
                sql += " ORDER BY cal_date"
                return [str(r["cal_date"]) for r in conn.execute(sql, args)]
        except sqlite3.Error as exc:
            log.warning("查询交易日失败：%s", exc)
            return []

    # ---------------- 数据体检（连续性与完整性） ----------------
    #: 单日行数相对前一日的允许跳变（只）。实测 60 天区间是 5548→5578 的单调
    #: 缓慢增长，单日最大 +4（新股上市）；20 只的余量足够容纳集中上市，
    #: 又能在真出现"某天少了一大批"时报警。
    ROW_JUMP = 20

    #: `daily` 接口单次上限（`core/daily.py` 的 `MAX_ROWS`）。触顶 = 该日可能残缺。
    ROW_CAP = 6000

    def _daily_facts(self, start: str, end: str) -> dict[str, Any]:
        """一次扫描出体检需要的全部原始计数（**0 请求**，6 条 SQL）。

        为什么集中在这里：连续性和完整性是同一个扫描的两个视图。分成两次扫，
        33 万行时是 3 秒变 6 秒，400 万行时是 13 秒变 26 秒 —— 用户点一次
        「数据体检」不该等半分钟。
        """
        facts: dict[str, Any] = {
            "start": start, "end": end, "span": ("", ""), "covered": False,
            "open_days": [], "ledger": {}, "rows": {}, "nulls": {},
            "suspend": {}, "delist": {}, "pool": {}, "nobase": {},
            "ts_days": set(),
        }
        if not self.path.exists():
            return facts
        with self._conn() as conn:
            self._ensure(conn)
            lo, hi = conn.execute(
                "SELECT MIN(cal_date) lo, MAX(cal_date) hi FROM dim_trade_cal"
            ).fetchone()
            facts["span"] = (str(lo or ""), str(hi or ""))
            facts["covered"] = bool(lo and hi and lo <= start and hi >= end)
            facts["open_days"] = [
                str(r["cal_date"]) for r in conn.execute(
                    "SELECT cal_date FROM dim_trade_cal "
                    "WHERE is_open=1 AND cal_date>=? AND cal_date<=? ORDER BY cal_date",
                    (start, end),
                )
            ]
            facts["ledger"] = {
                str(r["trade_date"]): dict(r) for r in conn.execute(
                    "SELECT trade_date,row_count,has_basic,has_limit,has_suspend "
                    "FROM daily_ingest WHERE trade_date>=? AND trade_date<=?",
                    (start, end),
                )
            }
            for r in conn.execute(
                "SELECT trade_date, COUNT(*) n, "
                "       SUM(up_limit IS NULL) nu, SUM(down_limit IS NULL) nd, "
                "       SUM(total_mv IS NULL) nm, SUM(adj_factor IS NULL) nf "
                "FROM fact_daily WHERE trade_date>=? AND trade_date<=? "
                "GROUP BY trade_date",
                (start, end),
            ):
                day = str(r["trade_date"])
                facts["rows"][day] = int(r["n"] or 0)
                facts["nulls"][day] = (int(r["nu"] or 0), int(r["nd"] or 0),
                                       int(r["nm"] or 0), int(r["nf"] or 0))
            for r in conn.execute(
                "SELECT trade_date, COUNT(*) n FROM fact_suspend "
                "WHERE trade_date>=? AND trade_date<=? "
                "  AND suspend_type='S' AND suspend_timing IS NULL "
                "GROUP BY trade_date",
                (start, end),
            ):
                facts["suspend"][str(r["trade_date"])] = int(r["n"] or 0)
            for r in conn.execute(
                "SELECT delist_date d, COUNT(*) n FROM dim_stock "
                "WHERE delist_date>=? AND delist_date<=? AND delist_date<>'' "
                "GROUP BY delist_date",
                (start, end),
            ):
                facts["delist"][str(r["d"])] = int(r["n"] or 0)
            facts["ts_days"] = {
                str(r["trade_date"]) for r in conn.execute(
                    "SELECT DISTINCT trade_date FROM fact_ts_daily "
                    "WHERE trade_date>=? AND trade_date<=?", (start, end))
            }
            # 「无基础表代码」= 没有 list_date 且**整个区间一行行情都没有**。
            # 这类代码结构上不可校验（不知道它什么时候上市），必须从应有行数里
            # 扣掉，否则每天都会差同样几只（实测：`201872 招港B`，恒定 1 只）。
            nobase = [
                (str(r["code"]), str(r["delist_date"] or "")) for r in conn.execute(
                    "SELECT code, delist_date FROM dim_stock "
                    "WHERE (list_date IS NULL OR list_date='') "
                    "  AND code NOT IN (SELECT DISTINCT code FROM fact_daily "
                    "                   WHERE trade_date>=? AND trade_date<=?)",
                    (start, end),
                )
            ]
            # 逐日股票池：直接复用 `_POOL_WHERE`，保证与 `stock_universe()` 同口径。
            pool_sql = f"SELECT COUNT(*) n FROM dim_stock WHERE {_POOL_WHERE}"
            for day in facts["open_days"]:
                facts["pool"][day] = int(
                    conn.execute(pool_sql, (day, day)).fetchone()["n"] or 0)
                facts["nobase"][day] = sum(
                    1 for _code, dd in nobase if not dd or dd >= day)
        return facts

    def daily_continuity(self, start: str, end: str,
                         facts: dict[str, Any] | None = None) -> dict[str, Any]:
        """**连续性**：区间内该有的交易日，是不是一天不缺。0 请求。

        返回 `missing`（应有却没有）、`extra`（非交易日却有）、`ledger_only`
        （台账有、日线无）、`data_only`（日线有、台账无）。

        `covered=False` 时 `missing` 一律为空并置 `warning` —— 日历没覆盖到
        区间两端，就说不出"这天该有"，宁可不说也不能瞎报（`docs/16` §4）。
        """
        f = facts or self._daily_facts(start, end)
        have = set(f["rows"])
        ledger = set(f["ledger"])
        open_days = f["open_days"]
        out: dict[str, Any] = {
            "start": start, "end": end, "covered": f["covered"], "span": f["span"],
            "expect": len(open_days), "have": len(have),
            "missing": [], "extra": [], "ledger_only": sorted(ledger - have),
            "data_only": sorted(have - ledger), "warning": "",
        }
        if not f["covered"]:
            out["warning"] = (
                "交易日历未覆盖整个区间，无法判断「缺了哪些交易日」"
                f"（本地日历 {f['span'][0] or '-'} ~ {f['span'][1] or '-'}）"
            )
            return out
        want = set(open_days)
        out["missing"] = [d for d in open_days if d not in have]
        # 只报日历覆盖范围内的多余日期：区间外的不做判断
        lo, hi = f["span"]
        out["extra"] = [d for d in sorted(have)
                        if lo <= d <= hi and d not in want]
        return out

    def daily_completeness(self, start: str, end: str,
                           facts: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """**完整性**：逐交易日核对「行数守恒 + 四表齐全 + 字段无缺失 + 未触顶」。

        核心是一条恒等式（`docs/16` §3）：

        ```
        应有行数 = 股票池 − 全天停牌 − 退市日股 − 无基础表代码
        ```

        三个减项全部是**口径**而非"容错"：停牌股当日整行不存在；`stock_universe`
        把退市日当天算在池但当天不交易；没有 `list_date` 的代码（如 B 股）无从判断
        上市期。不减这三个，60 天里会有 60 天报错。
        """
        f = facts or self._daily_facts(start, end)
        days = f["open_days"] or sorted(f["rows"])
        out: list[dict[str, Any]] = []
        prev_rows = None
        for day in days:
            pool = f["pool"].get(day, 0)
            rows = f["rows"].get(day, 0)
            sus = f["suspend"].get(day, 0)
            deld = f["delist"].get(day, 0)
            nob = f["nobase"].get(day, 0)
            expect = pool - sus - deld - nob
            diff = rows - expect
            flags: list[str] = []
            rec = f["ledger"].get(day) or {}
            if day not in f["rows"]:
                # 整日缺失时不再逐表报"缺台账/缺指标"—— 那些是同一个事实的三种说法，
                # 一起列出来只会把真正的原因（这天没入库）淹掉。
                flags.append("缺失")
            else:
                if diff < 0:
                    flags.append("缺行")
                elif diff > 0:
                    flags.append("多行")
                if rows >= self.ROW_CAP:
                    flags.append("触顶")
                if any(f["nulls"].get(day, (0, 0, 0, 0))):
                    flags.append("字段缺失")
                if prev_rows is not None and abs(rows - prev_rows) > self.ROW_JUMP:
                    flags.append("行数突变")
                if day not in f["ledger"]:
                    flags.append("无台账")
                # 停牌表齐不齐看**台账的 has_suspend**，不看 fact_suspend 有没有行：
                # 当天无人停牌时表里就是 0 行，按行数判会把这天误报成"缺停牌表"。
                if not rec.get("has_suspend"):
                    flags.append("无停牌表")
                if day not in f["ts_days"]:
                    flags.append("无指标")
            out.append({
                "day": day, "pool": pool, "rows": rows, "suspend": sus,
                "delist": deld, "nobase": nob, "expect": expect, "diff": diff,
                "flags": flags, "ok": not flags,
            })
            if day in f["rows"]:
                prev_rows = rows
        return out

    def expected_rows(self, day: str) -> int:
        """某交易日**应有**的全市场行数（体检恒等式的单日版）。

        口径与 `daily_completeness()` 一致：池 − 全天停牌 − 退市日股 − 无基础表代码。
        区别只是"按天算"而不是"按区间批量算" —— 定向补缺只需要核对刚重取的那几天，
        为几天跑一次区间扫描不值当（3 年区间扫一遍要十几秒）。

        **「无基础表代码」的边界与批量版略有不同**：这里用"整张 fact_daily 里
        从来没有过行"，批量版用"在本次区间里没有过行"。前者不随区间漂移，也更贴合
        "结构上不可校验"的本意；两者只在"某代码只在区间外有行情"时才会分歧，
        而这类代码本身就是没有 list_date 的异常样本。
        ⚠️ 两份实现必须同步改 —— `selfcheck` 有一条断言专门比对同一天的结果。
        """
        target = (day or "").strip()
        if len(target) != 10:
            return 0
        with self._conn() as conn:
            self._ensure(conn)
            pool = conn.execute(
                f"SELECT COUNT(*) n FROM dim_stock WHERE {_POOL_WHERE}",
                (target, target),
            ).fetchone()["n"]
            sus = conn.execute(
                "SELECT COUNT(*) n FROM fact_suspend WHERE trade_date=? "
                "  AND suspend_type='S' AND suspend_timing IS NULL",
                (target,),
            ).fetchone()["n"]
            deld = conn.execute(
                "SELECT COUNT(*) n FROM dim_stock WHERE delist_date=?",
                (target,),
            ).fetchone()["n"]
            nob = conn.execute(
                "SELECT COUNT(*) n FROM dim_stock "
                "WHERE (list_date IS NULL OR list_date='') "
                "  AND code NOT IN (SELECT code FROM fact_daily)",
            ).fetchone()["n"]
        return max(0, int(pool or 0) - int(sus or 0) - int(deld or 0) - int(nob or 0))

    def daily_deep(self, start: str, end: str) -> dict[str, Any]:
        """**深度层**：值域与跨日衔接。0 请求，但比结构层重得多（随行数线性）。

        `pre_close` 衔接是唯一能发现「**未记录的除权**」的判据：某天除权了但
        `dim_adj_event` 没记，`pre_close` 就会与「前日 close × 因子比」对不上。
        用 `LAG` 窗口函数而不是相关子查询：实测 33 万行 1.8s vs 6.2s（3.4×）。

        默认不跑 —— 3 年 400 万行约 22 秒，而它查出的问题类型（除权漏记、
        价格越界）在结构层全绿时极少出现（实测当前库 4 项全 0）。
        """
        out: dict[str, Any] = {
            "pre_close": 0, "ohlc": 0, "pct_chg": 0, "limit": 0, "samples": [],
        }
        if not self.path.exists():
            return out
        try:
            with self._conn() as conn:
                self._ensure(conn)
                out["pre_close"] = int(conn.execute(
                    "WITH x AS ("
                    "  SELECT code,trade_date,pre_close,adj_factor,"
                    "         LAG(close) OVER w pc, LAG(adj_factor) OVER w pf "
                    "  FROM fact_daily WHERE trade_date>=? AND trade_date<=? "
                    "  WINDOW w AS (PARTITION BY code ORDER BY trade_date)) "
                    "SELECT COUNT(*) n FROM x "
                    "WHERE pf IS NOT NULL AND pf>0 AND adj_factor>0 "
                    "  AND ABS(pre_close - pc*(pf/adj_factor)) > 0.005*pc*(pf/adj_factor)",
                    (start, end)).fetchone()["n"] or 0)
                out["ohlc"] = int(conn.execute(
                    "SELECT COUNT(*) n FROM fact_daily WHERE trade_date>=? AND trade_date<=? "
                    "AND (high<MAX(open,close) OR low>MIN(open,close) OR low>high)",
                    (start, end)).fetchone()["n"] or 0)
                out["pct_chg"] = int(conn.execute(
                    "SELECT COUNT(*) n FROM fact_daily WHERE trade_date>=? AND trade_date<=? "
                    "AND pre_close>0 AND ABS(pct_chg-(close/pre_close-1)*100)>0.01",
                    (start, end)).fetchone()["n"] or 0)
                out["limit"] = int(conn.execute(
                    "SELECT COUNT(*) n FROM fact_daily WHERE trade_date>=? AND trade_date<=? "
                    "AND up_limit IS NOT NULL AND down_limit IS NOT NULL "
                    "AND (close>up_limit+0.011 OR close<down_limit-0.011)",
                    (start, end)).fetchone()["n"] or 0)
                out["samples"] = [
                    {"day": str(r["trade_date"]), "code": str(r["code"]),
                     "kind": "pre_close", "pre_close": r["pre_close"],
                     "expect": r["expect"]}
                    for r in conn.execute(
                        "WITH x AS ("
                        "  SELECT code,trade_date,pre_close,adj_factor,"
                        "         LAG(close) OVER w pc, LAG(adj_factor) OVER w pf "
                        "  FROM fact_daily WHERE trade_date>=? AND trade_date<=? "
                        "  WINDOW w AS (PARTITION BY code ORDER BY trade_date)) "
                        "SELECT code,trade_date,pre_close,pc*(pf/adj_factor) expect FROM x "
                        "WHERE pf IS NOT NULL AND pf>0 AND adj_factor>0 "
                        "  AND ABS(pre_close - pc*(pf/adj_factor)) > 0.005*pc*(pf/adj_factor) "
                        "ORDER BY trade_date LIMIT 20",
                        (start, end))
                ]
        except sqlite3.Error as exc:
            log.warning("深度检查失败：%s", exc)
            out["error"] = str(exc)
        return out

    def daily_health(self, start: str, end: str,
                     deep: bool = False) -> dict[str, Any]:
        """一次完整体检：连续性 + 完整性（+ 可选深度），并汇总「需补的交易日合集」。

        `need_days` 是给批量入库直接用的**可执行清单**：这些天重跑一遍（5 请求/天）
        就能补齐。`half` 是另一类 —— 日线是齐的、只缺 `fact_ts_daily`，
        补它只要 1 个请求（`daily_missing_basic()` 的口径），混进 `need_days`
        会让用户白花 4 倍请求。
        """
        s = (start or "").strip()
        e = (end or "").strip()
        if not s or not e or s > e:
            return {"start": s, "end": e, "error": "区间无效", "ok": False,
                    "need_days": [], "half": [], "need_cost": 0}
        f = self._daily_facts(s, e)
        cont = self.daily_continuity(s, e, facts=f)
        comp = self.daily_completeness(s, e, facts=f)
        half_set = set(self.daily_missing_basic())

        need: set[str] = set(cont["missing"]) | set(cont["ledger_only"])
        need |= set(cont["data_only"])
        half: list[str] = []
        for item in comp:
            if item["ok"]:
                continue
            flags = set(item["flags"])
            if item["day"] in half_set and flags <= {"无指标"}:
                half.append(item["day"])     # 只补指标：1 请求
            else:
                need.add(item["day"])
        bad_days = [it for it in comp if not it["ok"]]
        result = {
            "start": s, "end": e, "ok": False, "error": "",
            "calendar": {"covered": cont["covered"], "span": f["span"],
                         "expect": cont["expect"], "have": cont["have"],
                         "warning": cont["warning"]},
            "continuity": cont,
            "completeness": comp,
            "bad": bad_days,
            "half": sorted(half),
            "need_days": sorted(need),
            "rows": sum(f["rows"].values()),
        }
        result["need_cost"] = len(result["need_days"]) * 5 + len(result["half"])
        result["ok"] = (not result["need_days"] and not result["half"]
                        and not cont["extra"] and not result["error"]
                        and cont["covered"])
        if deep:
            result["deep"] = self.daily_deep(s, e)
        return result

    def prune_daily(self, keep: int = 250) -> dict[str, Any]:
        """保留最新 `keep` 个交易日，更早的**整日删除**（数据与台账一起删）。

        为什么整日删而不是按行删：按行删会把某天删成"半天"，那张日线就变成了
        一份看起来正常、实际残缺的数据 —— 比删掉更危险。整日删保证剩下的每一天
        都是完整快照，"这天有没有数据"永远只有有/无两种答案。

        为什么用"最老的保留日"作阈值而不是拼 IN 列表：`trade_date` 是 ISO
        字符串，字典序即时间序，`< 阈值` 与"删除更早的那些天"完全等价，
        而且不受 SQLite 变量上限（999）限制。

        注意一侧效应（刻意保留）：若刚补进来的一天比"库里第 keep 新的那天"还老，
        它会在入库后的这次裁剪里被删掉 —— 保留策略优先于单次补数，
        库口径恒为"最新 keep 个交易日"，裁剪天数由调用方写进提示行。
        """
        keep_n = max(1, int(keep))
        empty = {"removed_days": 0, "removed_rows": 0, "kept_days": 0}
        if not self.path.exists():
            return empty
        with self._lock:
            conn = self._connect()
            removed_days = 0
            removed_rows = 0
            kept = 0
            try:
                self._ensure(conn)
                days = [r["trade_date"] for r in conn.execute(
                    "SELECT DISTINCT trade_date FROM fact_daily ORDER BY trade_date DESC"
                ).fetchall() if r["trade_date"]]
                kept = len(days)
                if len(days) > keep_n:
                    # days 是降序：index keep_n-1 是"第 keep_n 新的那天"，也就是
                    # 保留集里最老的一天。比它更早的整日删掉，正好剩 keep_n 天。
                    cutoff = days[keep_n - 1]
                    with conn:
                        removed_rows = conn.execute(
                            "SELECT COUNT(*) c FROM fact_daily WHERE trade_date < ?", (cutoff,)
                        ).fetchone()["c"]
                        # 天数按**事实表**的真实日期数统计，而不是台账行数：
                        # 两者正常时一一对应，但一旦出现"事实表有日、台账无日"的脏数据
                        # （导入/手工改库/旧版本残留），拿台账计数就会报出与真实删除不符的天数。
                        removed_days = conn.execute(
                            "SELECT COUNT(DISTINCT trade_date) c FROM fact_daily "
                            "WHERE trade_date < ?", (cutoff,)
                        ).fetchone()["c"]
                        conn.execute("DELETE FROM fact_daily WHERE trade_date < ?", (cutoff,))
                        conn.execute("DELETE FROM fact_suspend WHERE trade_date < ?", (cutoff,))
                        # 裁掉的日线对应的除权事件也一并删：留着会指向库里已不存在的交易日
                        conn.execute("DELETE FROM dim_adj_event WHERE ex_date < ?", (cutoff,))
                        conn.execute("DELETE FROM daily_ingest WHERE trade_date < ?", (cutoff,))
                    kept = keep_n
            finally:
                conn.close()
        if removed_days or removed_rows:
            log.info(
                "日线裁剪 · 保留最新 %s 天 · 整日删除 %s 天 / %s 行",
                keep_n, removed_days, removed_rows,
            )
        return {"removed_days": removed_days, "removed_rows": removed_rows, "kept_days": kept}

    def clear_rating(self) -> dict[str, Any]:
        """只清诊股评分的两张表（`fact_rating` + `snap`），保留表结构与其他表。

        为什么范围这么窄：这个按钮长在「诊股评分」页上，用户的心理预期就是
        「清掉评分数据」。2026-12-14 曾因复用 `clear_all()` 一次删掉 790 万行
        日线/指标，评分页的按钮不该有这种越界能力。

        **刻意不清 `dim_stock`**：
        1) 它是共享主数据维表（名称/交易所/上市退市日期），历史日线页的名称回退
           也靠它；`read_latest_snapshot()` 是 `JOIN dim_stock`（内连接），
           本方法同时清空 `snap`，`MAX(snap_date)` 取不到会直接早退，不会走到 JOIN，
           所以留着它不会让读库出错，反而少毁一份共享数据；
        2) 清它必须连带清 `meta(stock_basic_at)`（否则当天再点【批量入库】会跳过
           主数据同步，一整天没有上市/退市日期），那属于「主数据」这条线，不归本页。

        **刻意不清 `dim_sw_l2`**：申万目录副本，由【刷新申万数据】重建；本页行业
        筛选实际读 `data/sw_l2_map.csv`，不依赖这张表。

        要全库清空，`clear_all()` 仍在，但不再挂到任何界面按钮上。
        """
        empty = {"removed_facts": 0, "removed_snapshots": 0}
        if not self.path.exists():
            log.info("清评分：库文件不存在，无需清除")
            return empty
        with self._lock:
            conn = self._connect()
            try:
                self._ensure(conn)
                with conn:
                    f = conn.execute("SELECT COUNT(*) c FROM fact_rating").fetchone()["c"]
                    s = conn.execute("SELECT COUNT(*) c FROM snap").fetchone()["c"]
                    conn.execute("DELETE FROM fact_rating")
                    conn.execute("DELETE FROM snap")
            finally:
                conn.close()
        log.warning("已清除诊股评分 · 删除 %s 行评分 / %s 份快照（表结构保留）", f, s)
        return {"removed_facts": f, "removed_snapshots": s}

    def clear_daily(self) -> dict[str, Any]:
        """只清历史日线的三张表（`fact_daily` + `daily_ingest` + `dim_adj_event`），
        并连带 `fact_suspend`；保留表结构与其他表。

        为什么除权事件也算"日线"：它是 `fact_daily.adj_factor` 的**派生**数据，
        日线删了还留着"某股某日除权"，会让下游以为那天有行情。

        为什么不复用 `clear_all()`：那个是**全库清空**（评分快照、诊股评分、每日指标
        一起没）。在「历史日线」页点一下按钮就把评分数据清掉，是不可撤销的误伤 ——
        按钮的语义必须与页面范围一致。

        要全库清空，`clear_all()` 仍在 store 层，但**不再挂到任何界面按钮**
        （2026-12-14 起评分页的【清除数据】只清 `fact_rating` + `snap`）。

        **刻意不清 `fact_ts_daily`**：虽然批量入库会顺手把 `daily_basic` 写进去
        （那份数据是"买一送一"的副产品），但它属于「每日指标」页的口径与入口。
        清了会让那一页莫名其妙变空；不清则两边各自独立，符合"谁的表谁清"。

        数据与台账同一个事务删：只删数据留下台账，下次【批量入库】会以为这些天
        都已入库而全部跳过（数据永久缺失且不会被发现）—— 这是本方法最容易写错的一处。
        """
        empty = {"removed_rows": 0, "removed_days": 0}
        if not self.path.exists():
            log.info("清日线：库文件不存在，无需清除")
            return empty
        with self._lock:
            conn = self._connect()
            try:
                self._ensure(conn)
                with conn:
                    rows = conn.execute("SELECT COUNT(*) c FROM fact_daily").fetchone()["c"]
                    # 天数按事实表统计（与 prune_daily 同口径）：台账可能因历史原因
                    # 与事实表不一致，报给用户的应是"实际删掉多少天数据"。
                    days = conn.execute(
                        "SELECT COUNT(DISTINCT trade_date) c FROM fact_daily"
                    ).fetchone()["c"]
                    conn.execute("DELETE FROM fact_daily")
                    conn.execute("DELETE FROM fact_suspend")
                    # 除权事件是 `fact_daily` 的**派生**数据：日线都删了还留着
                    # "某股某日除权"，会让下游以为那天有行情。
                    conn.execute("DELETE FROM dim_adj_event")
                    conn.execute("DELETE FROM daily_ingest")
            finally:
                conn.close()
        log.warning("已清空历史日线 · 删除 %s 行 / %s 个交易日（表结构保留）", rows, days)
        return {"removed_rows": rows, "removed_days": days}

    def clear_all(self) -> dict[str, Any]:
        """清空全部入库数据（快照、事实、股票维表、申万维表、每日指标、历史日线），保留表结构。

        注意：dim_sw_l2 是映射目录的库内副本，刷新映射时会重新同步，清空不影响
        data/sw_l2_map.csv 本地文件。
        新增表必须登记进这里 —— 否则「清除数据」之后页面还读得到旧行，
        用户会以为按钮失效（这是最容易被漏掉的一处）。
        """
        if not self.path.exists():
            log.info("清库：库文件不存在，无需清除")
            return {"removed_facts": 0, "removed_snapshots": 0, "removed_ts": 0,
                    "removed_daily": 0, "removed_daily_days": 0}
        with self._lock:
            conn = self._connect()
            try:
                self._ensure(conn)
                with conn:
                    f = conn.execute("SELECT COUNT(*) c FROM fact_rating").fetchone()["c"]
                    s = conn.execute("SELECT COUNT(*) c FROM snap").fetchone()["c"]
                    t = conn.execute("SELECT COUNT(*) c FROM fact_ts_daily").fetchone()["c"]
                    d = conn.execute("SELECT COUNT(*) c FROM fact_daily").fetchone()["c"]
                    dd = conn.execute("SELECT COUNT(*) c FROM daily_ingest").fetchone()["c"]
                    conn.execute("DELETE FROM fact_rating")
                    conn.execute("DELETE FROM snap")
                    conn.execute("DELETE FROM dim_stock")
                    conn.execute("DELETE FROM dim_sw_l2")
                    conn.execute("DELETE FROM fact_ts_daily")
                    conn.execute("DELETE FROM fact_daily")
                    conn.execute("DELETE FROM fact_suspend")
                    conn.execute("DELETE FROM dim_adj_event")
                    conn.execute("DELETE FROM daily_ingest")
                    # 主数据的同步时间也要一起清：`dim_stock` 已空，却留着"今天同步过"
                    # 的印记，会让当天再点【批量入库】时跳过同步，于是这一整天都没有
                    # 上市/退市日期（而且界面上看不出缺）。
                    conn.execute("DELETE FROM meta WHERE key='stock_basic_at'")
            finally:
                conn.close()
        log.warning(
            "已清空本地库 · 删除 %s 行评分 / %s 份快照 / %s 行每日指标 / %s 行日线（%s 天）"
            "（表结构保留）", f, s, t, d, dd,
        )
        return {"removed_facts": f, "removed_snapshots": s, "removed_ts": t,
                "removed_daily": d, "removed_daily_days": dd}

    # ---------------- 维护（手动） ----------------
    def prune(self, keep_days: int = 0, keep_from: str = "") -> dict[str, Any]:
        """手动清理。keep_days>0 保留最近 N 天；keep_from='YYYY-MM-DD' 保留该日及以后。"""
        if not self.path.exists():
            return {"removed": 0, "kept": 0}
        if keep_days <= 0 and not keep_from:
            log.warning("清理未执行：未指定清理条件（keep_days<=0 且 keep_from 为空）")
            return {"removed": 0, "kept": 0, "reason": "未指定清理条件"}
        with self._lock:
            conn = self._connect()
            try:
                self._ensure(conn)
                if keep_from:
                    cond, args = "snap_date < ?", (keep_from,)
                else:
                    cond, args = "snap_date < date('now', ?)", (f"-{int(keep_days)} day",)
                n = conn.execute(f"SELECT COUNT(*) c FROM snap WHERE {cond}", args).fetchone()["c"]
                with conn:
                    conn.execute(f"DELETE FROM fact_rating WHERE snap_date IN "
                                 f"(SELECT snap_date FROM snap WHERE {cond})", args)
                    conn.execute(f"DELETE FROM snap WHERE {cond}", args)
                    left = conn.execute("SELECT COUNT(*) c FROM snap").fetchone()["c"]
            finally:
                conn.close()
        log.info("清理旧快照 · 删除 %s 份 · 剩余 %s 份", n, left)
        return {"removed": n, "kept": left}

    def vacuum(self) -> None:
        if not self.path.exists():
            return
        with self._lock:
            conn = sqlite3.connect(str(self.path), timeout=30.0)
            try:
                before = self.path.stat().st_size if self.path.exists() else 0
                t0 = time.perf_counter()
                conn.execute("VACUUM")
                after = self.path.stat().st_size if self.path.exists() else 0
                log.info(
                    "压缩库完成 · %.1fMB → %.1fMB · %.0fms",
                    before / 1048576, after / 1048576, (time.perf_counter() - t0) * 1000,
                )
            finally:
                conn.close()


# ---------------------------------------------------------------- 单例
_INSTANCE: RatingStore | None = None


def get_store() -> RatingStore:
    global _INSTANCE
    if _INSTANCE is None:
        _INSTANCE = RatingStore()
    return _INSTANCE

"""申万行业映射表：本地快照 + 内存索引 + 手动刷新。

三条不变量：
1. **运行时只读** `data/sw_l2_map.csv`，取数链路不发任何映射请求；
2. **刷新只在用户点【刷新申万数据】时发生**，是显式动作，不做启动时静默更新
   （Tushare 有积分与频率限制，静默失败会拖慢启动且用户无感知）；
3. **映射缺失不是错误**，只说明新股尚未进入快照，二级行业降级为"未分类"。

数据源说明：`index_member_all` 里的 l1/l2/l3_code 是**指数代码**（801125.SI），
而百度榜单的行业码是**分类代码**（340500）。两套编码不同源，必须用
`index_classify` 建一次映射，这也是本模块存在的根本原因。
"""
from __future__ import annotations

import csv
import io
import json
import os
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

import requests

from core.applog import get_logger

log = get_logger("swmap")

ROOT = Path(__file__).resolve().parent.parent
MAP_PATH = ROOT / "data" / "sw_l2_map.csv"
CATALOG_PATH = ROOT / "data" / "sw_l2_catalog.csv"

TUSHARE_API = "https://api.tushare.pro"
# 本地私密配置（不入库，模板见 config/local.example.json）
CONFIG_PATH = ROOT / "config" / "local.json"
# 百度榜单宇宙只有沪深 A 股，无北交所
WANTED_EXCHANGES = {"SH", "SZ"}
# A 股在册公司 5400+，全量成分明显高于此值；低于阈值视为被静默截断
MIN_EXPECTED_ROWS = 5000
# 超过这个天数在界面上提示"该更新了"，但仍然不自动联网
STALE_DAYS = 30

MAP_COLS = [
    "code", "name", "exchange", "l1_code", "l1_name",
    "l2_code", "l2_name", "l3_code", "l3_name", "in_date",
]


class SwMapError(RuntimeError):
    pass


@dataclass(frozen=True)
class SwEntry:
    l1_code: str
    l1_name: str
    l2_code: str
    l2_name: str
    l3_code: str
    l3_name: str
    # 名称与交易所顺带存下：映射表本身就有这两列，而「每日指标」页拿到的
    # daily_basic 只有 ts_code 没有名称，靠这里补齐可以省一次 stock_basic 请求。
    name: str = ""
    exchange: str = ""


# ---------------------------------------------------------------- token
def load_token() -> str:
    """读取 Tushare token：环境变量 `TUSHARE_TOKEN` 优先，其次本地配置 `config/local.json`。

    本地配置不入库（见 `.gitignore`），模板见 `config/local.example.json`；
    token 只在请求体里使用，不写日志。
    """
    token = os.environ.get("TUSHARE_TOKEN", "").strip()
    if token:
        return token
    if CONFIG_PATH.is_file():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise SwMapError(f"本地配置读取失败：{CONFIG_PATH}（{exc}）") from exc
        if not isinstance(cfg, dict):
            raise SwMapError(f"本地配置格式错误：{CONFIG_PATH} 应为 JSON 对象")
        token = str(cfg.get("tushare_token") or "").strip()
        if token:
            return token
        raise SwMapError(f"本地配置缺少 tushare_token 字段：{CONFIG_PATH}")
    raise SwMapError(
        "未找到 Tushare token。请设置环境变量 TUSHARE_TOKEN，"
        "或复制 config/local.example.json 为 config/local.json 并填入 tushare_token。"
    )


def _call(token: str, api_name: str, params: dict) -> list[dict]:
    t0 = time.perf_counter()
    resp = requests.post(
        TUSHARE_API,
        json={"api_name": api_name, "token": token, "params": params, "fields": ""},
        timeout=60,
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("code") != 0:
        log.error("Tushare 调用失败 %s · code=%s · %s", api_name, payload.get("code"), payload.get("msg"))
        raise SwMapError(f"{api_name} 调用失败：{payload.get('msg')}")
    data = payload.get("data") or {}
    fields = data.get("fields") or []
    return [dict(zip(fields, item)) for item in (data.get("items") or [])]


# ---------------------------------------------------------------- 映射表
class SwMap:
    def __init__(self) -> None:
        self._idx: dict[str, SwEntry] = {}
        self._catalog: list[dict] = []
        self._stock_opts: list[tuple[str, str]] | None = None   # stock_options() 的缓存
        self.rows = 0
        self.mtime = 0.0
        self.age_days = 0.0
        self.load_ms = 0.0

    # ---------- 读 ----------
    def load(self) -> "SwMap":
        t0 = time.perf_counter()
        idx: dict[str, SwEntry] = {}
        l1_names: dict[str, str] = {}

        if MAP_PATH.exists():
            self.mtime = MAP_PATH.stat().st_mtime
            self.age_days = max(0.0, (time.time() - self.mtime) / 86400.0)
            with io.open(MAP_PATH, encoding="utf-8-sig", newline="") as fh:
                for raw in csv.DictReader(fh):
                    code = (raw.get("code") or "").strip()
                    if not code:
                        continue
                    entry = SwEntry(
                        l1_code=(raw.get("l1_code") or "").strip(),
                        l1_name=(raw.get("l1_name") or "").strip(),
                        l2_code=(raw.get("l2_code") or "").strip(),
                        l2_name=(raw.get("l2_name") or "").strip(),
                        l3_code=(raw.get("l3_code") or "").strip(),
                        l3_name=(raw.get("l3_name") or "").strip(),
                        name=(raw.get("name") or "").strip(),
                        exchange=(raw.get("exchange") or "").strip(),
                    )
                    idx[code] = entry
                    if entry.l1_code:
                        l1_names.setdefault(entry.l1_code, entry.l1_name)
        else:
            self.mtime = 0.0
            self.age_days = 0.0

        self._idx = idx
        self.rows = len(idx)
        self._stock_opts = None   # 重载后必须失效缓存，否则下拉里还是上一版的名称
        self._catalog = self._read_catalog(l1_names) or self._derive_catalog(l1_names)
        self.load_ms = (time.perf_counter() - t0) * 1000.0
        if self.rows:
            log.info(
                "映射表已加载 · %s 只 · %s 个二级 · %s 天前 · %.1fms",
                self.rows, len(self._catalog), int(self.age_days), self.load_ms,
            )
            if self.is_stale():
                log.warning("映射表已超 %s 天未更新，建议手动刷新", STALE_DAYS)
        else:
            log.warning("映射表缺失或为空：%s（二级行业功能不可用）", MAP_PATH)
        return self

    def _read_catalog(self, l1_names: dict[str, str]) -> list[dict]:
        if not CATALOG_PATH.exists():
            return []
        out: list[dict] = []
        with io.open(CATALOG_PATH, encoding="utf-8-sig", newline="") as fh:
            for raw in csv.DictReader(fh):
                l2_code = (raw.get("l2_code") or "").strip()
                if not l2_code:
                    continue
                l1_code = (raw.get("l1_code") or "").strip()
                out.append({
                    "l1_code": l1_code,
                    "l1_name": l1_names.get(l1_code, ""),
                    "l2_code": l2_code,
                    "l2_name": (raw.get("l2_name") or "").strip(),
                    "count": int(raw.get("count") or 0),
                })
        return out

    def _derive_catalog(self, l1_names: dict[str, str]) -> list[dict]:
        """目录文件缺失时，从映射表现算一份，保证二级下拉仍可用。"""
        counter = Counter(
            (e.l1_code, e.l2_code, e.l2_name) for e in self._idx.values() if e.l2_code
        )
        return [
            {
                "l1_code": l1_code,
                "l1_name": l1_names.get(l1_code, ""),
                "l2_code": l2_code,
                "l2_name": l2_name,
                "count": count,
            }
            for (l1_code, l2_code, l2_name), count in sorted(counter.items())
        ]

    # ---------- 查 ----------
    def get(self, code: str) -> SwEntry | None:
        return self._idx.get(str(code).strip())

    def l2_of(self, code: str) -> str:
        entry = self.get(code)
        return entry.l2_code if entry else ""

    def members_of(self, l2_code: str = "", l1_code: str = "") -> list[str]:
        """按二级 / 一级行业代码返回成分股 6 位代码（升序）；两者都空返回 ``[]``。

        给「行业 median 按需补齐」用（docs/48 §2.3 / §7.3 方案①）：只查本地映射表，
        零请求。传了 ``l2_code`` 时忽略 ``l1_code``。
        """
        l2 = str(l2_code or "").strip()
        l1 = str(l1_code or "").strip()
        if not l2 and not l1:
            return []
        out: list[str] = []
        for code, entry in self._idx.items():
            if l2:
                if entry.l2_code == l2:
                    out.append(code)
            elif entry.l1_code == l1:
                out.append(code)
        return sorted(out)

    def l2_name_of(self, l2_code: str) -> str:
        for item in self._catalog:
            if item["l2_code"] == l2_code:
                return item["l2_name"]
        return ""

    def l1_name_of(self, l1_code: str) -> str:
        for item in self._catalog:
            if item["l1_code"] == l1_code:
                return item["l1_name"]
        for entry in self._idx.values():
            if entry.l1_code == l1_code:
                return entry.l1_name
        return ""

    def l2_options(self, l1_code: str = "", with_count: bool = True) -> list[tuple[str, str]]:
        """返回 [(显示名, 二级分类码)]，按一级过滤；重名的二级加一级前缀区分。

        `with_count=False` 去掉「（N）」成分股数后缀——指标页的筛选项只要行业名，
        带数量会让下拉宽出一截，而那边的「命中 M / N 只」已经给了数量。
        """
        rows = [r for r in self._catalog if not l1_code or r["l1_code"] == l1_code]
        dup = Counter(r["l2_name"] for r in rows)
        out: list[tuple[str, str]] = []
        for item in rows:
            name = item["l2_name"]
            if dup[name] > 1:
                prefix = item["l1_name"] or item["l1_code"]
                name = f"{prefix}·{name}"
            label = f"{name}（{item['count']}）" if with_count else name
            out.append((label, item["l2_code"]))
        return out

    def l1_options(self) -> list[tuple[str, str]]:
        """返回 [(一级名, 一级分类码)]，按名称排序。

        顺序是「名在前、码在后」，与 `l2_options()` 一致；早期调用方
        （诊股评分页的行业下拉）按此解包，改动顺序必须同步全文搜索。
        """
        seen: dict[str, str] = {}
        for item in self._catalog:
            if item["l1_code"] and item["l1_code"] not in seen:
                seen[item["l1_code"]] = item["l1_name"]
        return sorted(((name, code) for code, name in seen.items()), key=lambda x: x[1])

    # ---------- 标注 ----------
    def annotate(self, rows: Sequence) -> tuple[int, int]:
        """给 RankRow 回填申万行业，返回 (命中数, 总数)。纯内存操作。

        **一级行业同样以申万为准**：榜单自带的 `industry/industry_code` 是百度口径，
        实测 5225 只里 4 只与申万不一致（其中 2 只是百度自己标错，见 docs/02 第 4 层），
        且读库路径的一级行业来自 `dim_sw_l2`，两条路径必须同源才不会出现
        「拉取数据」和「读取数据」显示不同行业。未命中映射时保留榜单原值，
        保证招港B 这类不在申万成分表的股票仍有一级行业可显示 —— 二级才降级为空。
        """
        hit = 0
        for row in rows:
            entry = self._idx.get(row.code)
            if entry is None:
                row.l2_name = ""
                row.l2_code = ""
                continue
            row.l2_name = entry.l2_name
            row.l2_code = entry.l2_code
            if entry.l1_code:
                row.industry = entry.l1_name
                row.industry_code = entry.l1_code
            hit += 1
        return hit, len(rows)

    def catalog(self) -> list[dict]:
        """二级目录（l1_code/l1_name/l2_code/l2_name/count），供落库同步维表。"""
        return list(self._catalog)

    def stock_options(self) -> list[tuple[str, str]]:
        """在市股票池：`[(code, name)]`，按代码升序。只读、零请求。

        为什么股票池取本地映射表而不是库里的 `dim_stock`：`dim_stock` 只在
        「诊股评分」成功取数入库后才有行，新装环境是 **0 行** —— 拿它填标的下拉，
        用户会看到一个空下拉，而映射表 CSV 一存在就有 5579 只在市股票（2026-11-19 实测）。

        缓存一份的原因：5579 条排序约 2ms，但页面每次刷新日期下拉都会重建标的
        下拉的话，这点开销会被放大；`load()` / `reload_map()` 会清掉缓存。
        """
        if self._stock_opts is None:
            self._stock_opts = sorted(
                ((code, entry.name) for code, entry in self._idx.items()),
                key=lambda item: item[0],
            )
        return list(self._stock_opts)

    def map_version(self) -> str:
        """映射表快照日期 YYYY-MM-DD；无表时返回空串。用于历史快照追溯。"""
        if not self.mtime:
            return ""
        return time.strftime("%Y-%m-%d", time.localtime(self.mtime))

    # ---------- 状态 ----------
    def is_stale(self) -> bool:
        return self.rows > 0 and self.age_days >= STALE_DAYS

    def status_text(self) -> str:
        if not self.rows:
            return "申万映射表未生成 · 点【刷新申万数据】拉取"
        stamp = time.strftime("%Y-%m-%d", time.localtime(self.mtime))
        text = f"申万映射 {stamp} · {self.rows} 只 · {len(self._catalog)} 个二级"
        if self.is_stale():
            text += f" · 已 {int(self.age_days)} 天未更新"
        return text

    # ---------- 写（联网刷新） ----------
    def refresh(self, on_progress: Callable[[str], None] | None = None) -> dict:
        """从 Tushare 重建映射表并落盘，成功后本实例已重载。"""
        t0 = time.perf_counter()
        say = on_progress or (lambda _msg: None)
        log.info("开始刷新申万映射表（Tushare）")
        token = load_token()

        # index_code → industry_code。转换是**一次性编译步骤**：结果落进 CSV 后，
        # 运行时全链路只用分类码，不再需要这张表（故不保留 industry_name 副本 ——
        # 名称直接取成员表原值，见下方 l1_name/l2_name/l3_name）
        codes: dict[str, str] = {}
        for level in ("L1", "L2", "L3"):
            say(f"读取申万分类表 {level}…")
            rows = _call(token, "index_classify", {"src": "SW2021", "level": level})
            for raw in rows:
                codes[raw["index_code"]] = raw["industry_code"]
            say(f"分类表 {level}：{len(rows)} 个")

        say("拉取成分表（约 5900 行）…")
        members = _call(token, "index_member_all", {"is_new": "Y"})
        if len(members) < MIN_EXPECTED_ROWS:
            say(f"成分表仅 {len(members)} 行，改按一级行业分批拉取…")
            members, seen = [], set()
            for index_code, industry_code in sorted(codes.items()):
                if not industry_code.endswith("0000"):
                    continue  # 只要一级
                chunk = _call(token, "index_member_all",
                              {"l1_code": index_code, "is_new": "Y"})
                fresh = [r for r in chunk if r["ts_code"] not in seen]
                members.extend(fresh)
                seen.update(r["ts_code"] for r in chunk)
                say(f"  {industry_code} → {len(chunk)} 行")

        say("剔除已退市股票…")
        # is_new=Y 只表示"最新分类归属"，仍含 300+ 只退市股，不过滤会让二级成分数虚高
        listed = {r["ts_code"] for r in _call(token, "stock_basic", {"list_status": "L"})}
        before = len(members)
        members = [r for r in members if r["ts_code"] in listed]
        say(f"在市 {len(listed)} 只 · 剔除退市 {before - len(members)} 行")

        out: list[dict] = []
        for raw in members:
            code, exchange = raw["ts_code"].split(".")
            out.append({
                "code": code,
                "name": raw.get("name", ""),
                "exchange": exchange,
                "l1_code": codes.get(raw["l1_code"], ""),
                "l1_name": raw["l1_name"],
                "l2_code": codes.get(raw["l2_code"], ""),
                "l2_name": raw["l2_name"],
                "l3_code": codes.get(raw["l3_code"], ""),
                "l3_name": raw["l3_name"] or "",
                "in_date": raw["in_date"] or "",
            })
        out.sort(key=lambda x: x["code"])
        if not out:
            log.error("刷新失败：Tushare 返回空成分表，已放弃写入（保留原映射表）")
            raise SwMapError("Tushare 返回空成分表，已放弃写入（保留原映射表）")

        say("写入本地映射表…")
        self._write_map(out)
        self._write_catalog(out)
        self.load()

        hit_scope = sum(1 for r in out if r["exchange"] in WANTED_EXCHANGES)
        elapsed = time.perf_counter() - t0
        log.info(
            "映射表刷新完成 · %s 行（沪深 %s）· %s 个二级 · %.1fs · 已原子替换",
            len(out), hit_scope, len(self._catalog), elapsed,
        )
        return {
            "rows": len(out),
            "scope": hit_scope,
            "l2": len(self._catalog),
            "elapsed": elapsed,
        }

    def _write_map(self, rows: list[dict]) -> None:
        MAP_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = MAP_PATH.with_name(MAP_PATH.name + ".tmp")
        with io.open(tmp, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=MAP_COLS)
            writer.writeheader()
            writer.writerows(rows)
        os.replace(tmp, MAP_PATH)  # 原子替换：写一半失败不会毁掉旧表

    def _write_catalog(self, rows: list[dict]) -> None:
        counter = Counter(
            (r["l2_code"], r["l2_name"], r["l1_code"])
            for r in rows if r["l2_code"] and r["exchange"] in WANTED_EXCHANGES
        )
        tmp = CATALOG_PATH.with_name(CATALOG_PATH.name + ".tmp")
        with io.open(tmp, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["l1_code", "l2_code", "l2_name", "count"])
            for (l2_code, l2_name, l1_code), count in sorted(counter.items()):
                writer.writerow([l1_code, l2_code, l2_name, count])
        os.replace(tmp, CATALOG_PATH)


# ---------------------------------------------------------------- 单例
_INSTANCE: SwMap | None = None


def get_map() -> SwMap:
    """进程内共享一份映射（首次使用时懒加载）。

    实测加载开销：5578 行 CSV 解析 + 建索引 + 目录装配 = 72–134ms（含冷启动磁盘读），
    只在首次调用与手动刷新后发生，取数链路本身不重复承担。
    """
    global _INSTANCE
    if _INSTANCE is None:
        _INSTANCE = SwMap().load()
    return _INSTANCE


def reload_map() -> SwMap:
    global _INSTANCE
    _INSTANCE = SwMap().load()
    return _INSTANCE

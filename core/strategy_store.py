"""策略筛选的持久化与公共 CSV 文件库。

存储位置（``data/strategy/``）：:

    data/strategy/
    ├─ library.json          公共 CSV 文件库元数据（全局共享，所有页面可引用）
    ├─ csv/<id>.csv          公共托管副本（导入时复制；删除原始文件不影响使用）
    └─ <target>/
       ├─ chains.json        该输出列表自己的策略链（步骤只存来源信息 + 快照元信息）
       └─ steps/<step_id>.json  各步骤的列快照（所选作用列的原始去重值）

- CSV 文件库跨页共享，不需要重复导入；
- “作用列”只存在各页步骤里；保存步骤时把所选列抽取为**步骤专属快照**，
  求值只读快照，与公共库文件解耦（删除/替换公共库文件不影响已保存步骤）；
- 文件级解析设置（编码/分隔符/含标题行）在导入时一次确定，供所有页面共用；
- 不建数据库表；JSON 用临时文件 + ``os.replace`` 原子写；
- 策略链求值只用内存缓存（按快照摘要/文件指纹 + 字段类型），不落派生表。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

from core.applog import get_logger
from core.strategy_filter import (
    MAX_CSV_BYTES,
    AdapterField,
    ChainResult,
    ColumnStats,
    CsvError,
    CsvTable,
    StepInvalid,
    StepSource,
    TargetAdapter,
    extract_column_payload,
    normalize_value,
    parse_csv,
    resolve_column,
    run_chain,
    scan_column,
)

log = get_logger("strategy")

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ROOT = ROOT / "data" / "strategy"
_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
_DELIM_RE = re.compile(r"^[^\r\n]$")

DEFAULT_CHAIN: dict[str, Any] = {"enabled": False, "steps": []}
DEFAULT_LIBRARY: dict[str, Any] = {"version": 1, "items": []}

TARGET_LABELS: dict[str, str] = {
    "rating": "诊股评分",
    "tsdaily": "每日指标",
}


def target_label(key: str) -> str:
    """输出列表 key → 中文页名（未知 key 原样返回，界面展示用）。"""
    k = str(key or "")
    return TARGET_LABELS.get(k, k)


class StrategyStore:
    """公共 CSV 文件库 + 按页策略链持久化 + 链求值入口。

    Args:
        root: 策略数据根目录（默认 ``data/strategy``）。
        target: 本实例绑定的输出列表 key（如 ``rating`` / ``tsdaily``）；
            策略链读写按 target 隔离，CSV 文件库全局共享。
    """

    def __init__(self, root: str | Path | None = None, target: str = "rating") -> None:
        tgt = str(target or "").strip()
        if not _ID_RE.fullmatch(tgt):
            raise ValueError(f"无效的 target key：{target!r}")
        self.base = Path(root) if root else DEFAULT_ROOT
        self.target = tgt
        self.root = self.base / tgt            # 本页链目录
        self.csv_dir = self.base / "csv"       # 公共文件库托管目录
        self.library_path = self.base / "library.json"
        self.chains_path = self.root / "chains.json"
        self.steps_dir = self.root / "steps"   # 本页各步骤的列快照目录
        self._lock = threading.RLock()
        self._table_cache: dict[tuple, tuple[CsvTable, str]] = {}
        self._set_cache: dict[tuple, ColumnStats] = {}
        self._snap_doc_cache: dict[tuple[str, int, int], dict[str, Any]] = {}

    def _owns(self, target: str) -> bool:
        """该 store 实例是否绑定到给定 target（仅用于策略链读写校验）。"""
        return str(target) == self.target

    # ---------------- 基础读写 ----------------
    @staticmethod
    def _write_bytes_atomic(path: Path, raw: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "wb") as fh:
            fh.write(raw)
        os.replace(tmp, path)

    @staticmethod
    def _write_json(path: Path, data: dict[str, Any], *, indent: int | None = 2) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            if indent is None:
                json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
            else:
                json.dump(data, fh, ensure_ascii=False, indent=indent)
        os.replace(tmp, path)

    @staticmethod
    def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                raise ValueError("顶层不是对象")
            return data
        except FileNotFoundError:
            return copy.deepcopy(default)
        except (OSError, ValueError) as exc:
            log.warning("策略筛选配置文件无法读取，按空配置处理 · %s · %s", path, exc)
            return copy.deepcopy(default)

    @staticmethod
    def _new_id(prefix: str, used: set[str]) -> str:
        for _ in range(100):
            cand = f"{prefix}{uuid.uuid4().hex[:8]}"
            if cand not in used:
                return cand
        raise RuntimeError("无法生成唯一 id")

    @staticmethod
    def _read_source(src_path: str | Path) -> bytes:
        p = Path(src_path)
        if not p.is_file():
            raise CsvError(f"文件不存在：{p}")
        size = p.stat().st_size
        if size > MAX_CSV_BYTES:
            raise CsvError(
                f"文件 {size / 1024 / 1024:.1f}MB 超过上限 "
                f"{MAX_CSV_BYTES // 1024 // 1024}MB"
            )
        try:
            raw = p.read_bytes()
        except OSError as exc:
            raise CsvError(f"文件读取失败：{exc}") from exc
        if len(raw) > MAX_CSV_BYTES:
            raise CsvError(
                f"文件 {len(raw) / 1024 / 1024:.1f}MB 超过上限 "
                f"{MAX_CSV_BYTES // 1024 // 1024}MB"
            )
        return raw

    def _item_path(self, item_id: str) -> Path:
        if not _ID_RE.fullmatch(str(item_id or "")):
            raise StepInvalid("CSV 条目 id 无效")
        return self.csv_dir / f"{item_id}.csv"

    def _clear_cache(self, item_id: str | None = None) -> None:
        if item_id is None:
            self._table_cache.clear()
            self._set_cache.clear()
            self._snap_doc_cache.clear()
            return
        for cache in (self._table_cache, self._set_cache):
            for key in list(cache):
                if key[0] == item_id:
                    cache.pop(key, None)

    # ---------------- 公共 CSV 文件库 ----------------
    def library(self) -> list[dict[str, Any]]:
        with self._lock:
            doc = self._read_json(self.library_path, DEFAULT_LIBRARY)
            items = doc.get("items")
            return copy.deepcopy(items) if isinstance(items, list) else []

    def _items_doc(self) -> list[dict[str, Any]]:
        doc = self._read_json(self.library_path, DEFAULT_LIBRARY)
        items = doc.get("items")
        return [it for it in items if isinstance(it, dict)] if isinstance(items, list) else []

    def _write_items(self, items: list[dict[str, Any]]) -> None:
        self._write_json(self.library_path, {"version": 1, "items": items})

    def item(self, item_id: str) -> dict[str, Any] | None:
        for it in self.library():
            if str(it.get("id")) == str(item_id):
                return it
        return None

    def find_by_name(self, name: str) -> dict[str, Any] | None:
        target = str(name or "").strip()
        if not target:
            return None
        for it in self.library():
            if str(it.get("name") or "") == target:
                return it
        return None

    def _meta_from_table(self, table: CsvTable, raw: bytes, name: str) -> dict[str, Any]:
        return {
            "name": name,
            "encoding": table.encoding,
            "delimiter": table.delimiter,
            "has_header": table.has_header,
            "rows": len(table.rows),
            "columns": table.column_count,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size": len(raw),
        }

    def import_csv(
        self,
        src_path: str | Path,
        *,
        name: str | None = None,
        encoding: str | None = None,
        delimiter: str | None = None,
        has_header: bool | None = None,
    ) -> dict[str, Any]:
        """导入 CSV 到公共文件库。同显示名已存在时按「替换」处理并保持 id 不变。"""
        raw = self._read_source(src_path)
        disp = (name or Path(src_path).name).strip() or Path(src_path).name
        table = parse_csv(
            raw,
            encoding=encoding,
            delimiter=delimiter,
            has_header=True if has_header is None else bool(has_header),
        )
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        meta = self._meta_from_table(table, raw, disp)
        with self._lock:
            items = self._items_doc()
            existing = next((it for it in items if str(it.get("name")) == disp), None)
            if existing is not None:
                item = existing
                item.update(meta)
                item["imported_at"] = now
                replaced = True
            else:
                used = {str(it.get("id")) for it in items}
                iid = self._new_id("c_", used)
                item = {"id": iid, "file": f"csv/{iid}.csv", "imported_at": now}
                item.update(meta)
                items.append(item)
                replaced = False
            self._write_bytes_atomic(self._item_path(str(item["id"])), raw)
            self._write_items(items)
            self._clear_cache(str(item["id"]))
        log.info(
            "公共 CSV 文件库%s · %s（id=%s）· %s 行 / %s 列 · %s / %s / 标题=%s",
            "替换" if replaced else "导入", disp, item["id"], meta["rows"],
            meta["columns"], meta["encoding"], meta["delimiter"], meta["has_header"],
        )
        return copy.deepcopy(item)

    def replace_csv(
        self,
        item_id: str,
        src_path: str | Path,
        *,
        encoding: str | None = None,
        delimiter: str | None = None,
        has_header: bool | None = None,
    ) -> dict[str, Any]:
        """用新文件替换公共库托管副本（保持 id 与显示名不变）。

        已保存步骤使用各自的列快照，**不会**自动改用新内容；需要更新时由
        步骤上的【刷新快照】手动重新提取。
        """
        raw = self._read_source(src_path)
        with self._lock:
            items = self._items_doc()
            item = next((it for it in items if str(it.get("id")) == str(item_id)), None)
            if item is None:
                raise CsvError("CSV 条目不存在（可能已被删除）")
            enc = encoding if encoding is not None else item.get("encoding")
            delim = delimiter if delimiter is not None else item.get("delimiter")
            hh = item.get("has_header", True) if has_header is None else has_header
            table = parse_csv(raw, encoding=enc, delimiter=delim, has_header=bool(hh))
            name = str(item.get("name") or Path(src_path).name)
            meta = self._meta_from_table(table, raw, name)
            item.update(meta)
            item["imported_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self._write_bytes_atomic(self._item_path(item_id), raw)
            self._write_items(items)
            self._clear_cache(item_id)
        log.info(
            "公共 CSV 文件库替换 · %s（id=%s）· %s 行 / %s 列",
            name, item_id, meta["rows"], meta["columns"],
        )
        return copy.deepcopy(item)

    def update_meta(
        self,
        item_id: str,
        *,
        encoding: str | None = None,
        delimiter: str | None = None,
        has_header: bool | None = None,
    ) -> dict[str, Any]:
        """修改文件级解析属性（重新按原字节解析、校验后写回元数据）。"""
        with self._lock:
            items = self._items_doc()
            item = next((it for it in items if str(it.get("id")) == str(item_id)), None)
            if item is None:
                raise CsvError("CSV 条目不存在（可能已被删除）")
            try:
                raw = self._item_path(item_id).read_bytes()
            except OSError as exc:
                raise CsvError(f"CSV 托管文件读取失败：{exc}") from exc
            enc = encoding if encoding is not None else item.get("encoding")
            delim = delimiter if delimiter is not None else item.get("delimiter")
            hh = item.get("has_header", True) if has_header is None else has_header
            table = parse_csv(raw, encoding=enc, delimiter=delim, has_header=bool(hh))
            meta = self._meta_from_table(table, raw, str(item.get("name") or ""))
            item.update(meta)
            self._write_items(items)
            self._clear_cache(item_id)
        return copy.deepcopy(item)

    def delete_csv(self, item_id: str) -> dict[str, Any] | None:
        """删除公共库条目与托管文件；已保存步骤使用各自列快照，不受影响。"""
        with self._lock:
            items = self._items_doc()
            removed = next((it for it in items if str(it.get("id")) == str(item_id)), None)
            if removed is None:
                return None
            items = [it for it in items if str(it.get("id")) != str(item_id)]
            self._write_items(items)
            try:
                self._item_path(item_id).unlink(missing_ok=True)
            except OSError:
                log.exception("删除托管 CSV 文件失败 · %s", item_id)
            self._clear_cache(item_id)
        log.warning("公共 CSV 文件库删除条目 · %s（id=%s）", removed.get("name"), item_id)
        return copy.deepcopy(removed)

    # ---------------- 策略链持久化（按 target 隔离） ----------------
    def _chains_doc(self) -> dict[str, Any]:
        doc = self._read_json(self.chains_path, DEFAULT_CHAIN)
        if not isinstance(doc.get("steps"), list):
            doc["steps"] = []
        return doc

    def target_exists(self, target: str) -> bool:
        """该页是否已有保存过的策略链配置（chains.json 存在）。"""
        if not self._owns(target):
            return False
        with self._lock:
            return self.chains_path.is_file()

    @staticmethod
    def _normalize_step(step: dict[str, Any]) -> dict[str, Any]:
        ci = step.get("column_index")
        try:
            ci = int(ci) if ci is not None else None
        except (TypeError, ValueError):
            ci = None
        snap_in = step.get("snapshot") if isinstance(step.get("snapshot"), dict) else {}

        def _int_of(v: Any) -> int:
            try:
                return int(v or 0)
            except (TypeError, ValueError):
                return 0

        return {
            "id": str(step.get("id") or ""),
            "op": "exclude" if str(step.get("op")) == "exclude" else "include",
            "csv_id": str(step.get("csv_id") or ""),
            "csv_name": str(step.get("csv_name") or ""),
            "column_name": str(step.get("column_name") or ""),
            "column_index": ci,
            "field": str(step.get("field") or ""),
            "enabled": bool(step.get("enabled", True)),
            "snapshot": {
                "count": _int_of(snap_in.get("count")),
                "rows": _int_of(snap_in.get("rows")),
                "empty": _int_of(snap_in.get("empty")),
                "at": str(snap_in.get("at") or ""),
                "sha256": str(snap_in.get("sha256") or ""),
            },
        }

    def chain(self, target: str) -> dict[str, Any]:
        if not self._owns(target):
            return copy.deepcopy(DEFAULT_CHAIN)
        with self._lock:
            doc = self._chains_doc()
            raw_steps = doc.get("steps")
            steps = (
                [self._normalize_step(s) for s in raw_steps if isinstance(s, dict)]
                if isinstance(raw_steps, list) else []
            )
            return {"enabled": bool(doc.get("enabled")), "steps": steps}

    def save_chain(
        self,
        target: str,
        chain: dict[str, Any],
        snapshots: Mapping[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """保存本页策略链（单链）；同步写入/更新步骤列快照并清理已删步骤的快照。

        Args:
            chain: ``{"enabled": bool, "steps": [...]}``；缺 id 的步骤自动补 ``s_`` 前缀 id。
            snapshots: 草稿快照载荷 ``{step_id: snapshot_doc}``（界面新增/改列/刷新时传入）；
                未传且步骤无快照文件时，对未归档步骤按公共库当前文件补建。
        """
        if not self._owns(target):
            raise ValueError(
                f"策略链属于页面 {target!r}，与本实例绑定的 {self.target!r} 不一致"
            )
        payloads = dict(snapshots or {})
        with self._lock:
            steps_in = chain.get("steps") if isinstance(chain, dict) else None
            steps: list[dict[str, Any]] = []
            used: set[str] = set()
            for raw in steps_in if isinstance(steps_in, list) else []:
                if not isinstance(raw, dict):
                    continue
                raw_id = str(raw.get("id") or "")
                ns = self._normalize_step(raw)
                if not ns["id"] or ns["id"] in used:
                    ns["id"] = self._new_id("s_", used)
                used.add(ns["id"])
                payload = payloads.get(raw_id)
                if payload is None:
                    payload = payloads.get(ns["id"])
                snap_path = self._snapshot_path(ns["id"])
                if payload is not None:
                    doc = self._snapshot_doc(ns, payload)
                    self._write_json(snap_path, doc, indent=None)
                    ns["snapshot"] = self.snapshot_meta(doc)
                    if not ns["csv_name"]:
                        ns["csv_name"] = str(doc["source"].get("csv_name") or "")
                    if ns["column_index"] is None:
                        ns["column_index"] = int(doc["source"].get("column_index") or 0)
                elif snap_path.is_file():
                    # 仅改规则/字段/启停：沿用既有快照；缺元信息时从文件补齐
                    if not ns["snapshot"].get("sha256"):
                        try:
                            doc = self._load_snapshot(ns)
                            ns["snapshot"] = self.snapshot_meta(doc)
                        except StepInvalid:
                            pass
                else:
                    # 补建：按公共库当前文件为该步骤提取快照（列失效时抛 StepInvalid）
                    doc = self.build_snapshot(ns)
                    self._write_json(snap_path, doc, indent=None)
                    ns["snapshot"] = self.snapshot_meta(doc)
                    if not ns["csv_name"]:
                        ns["csv_name"] = str(doc["source"].get("csv_name") or "")
                    if not ns["column_name"]:
                        ns["column_name"] = str(doc["source"].get("column_name") or "")
                    if ns["column_index"] is None:
                        ns["column_index"] = int(doc["source"].get("column_index") or 0)
                steps.append(ns)
            enabled = bool(chain.get("enabled")) if isinstance(chain, dict) else False
            doc_out = {
                "version": 1,
                "target": self.target,
                "enabled": enabled,
                "steps": steps,
            }
            self._write_json(self.chains_path, doc_out)
            # 清理：已删除步骤对应的快照文件一并删除（配置与列快照都不残留）
            keep = {s["id"] for s in steps}
            if self.steps_dir.is_dir():
                for f in self.steps_dir.glob("*.json"):
                    if f.stem not in keep:
                        try:
                            f.unlink()
                        except OSError:
                            log.exception("清理步骤快照失败 · %s", f)
            self._snap_doc_cache.clear()
            self._set_cache.clear()
        log.info("策略筛选已保存 · target=%s · enabled=%s · %s 步",
                 self.target, enabled, len(steps))
        return {"enabled": enabled, "steps": copy.deepcopy(steps)}

    def set_chain_enabled(self, target: str, enabled: bool) -> bool:
        """只改本页总开关；本页尚无已保存链配置时不新建文件，返回 False。"""
        if not self._owns(target):
            return False
        with self._lock:
            if not self.chains_path.is_file():
                return False
            doc = self._chains_doc()
            doc["version"] = 1
            doc["target"] = self.target
            doc["enabled"] = bool(enabled)
            self._write_json(self.chains_path, doc)
        log.info("策略筛选总开关已置为 %s · target=%s", bool(enabled), target)
        return True

    def references(self, csv_id: str) -> list[dict[str, Any]]:
        """列出以某公共 CSV 条目为来源的全部步骤（跨所有页面，含停用步骤）。

        仅作溯源信息展示；步骤求值使用各自保存的列快照，删除/替换公共库
        文件不会使这些步骤失效。
        """
        out: list[dict[str, Any]] = []
        with self._lock:
            targets: list[tuple[str, Path]] = []
            if self.base.is_dir():
                for sub in sorted(self.base.iterdir()):
                    if not sub.is_dir():
                        continue
                    tkey = sub.name
                    if not _ID_RE.fullmatch(tkey):
                        continue
                    cpath = sub / "chains.json"
                    if cpath.is_file():
                        targets.append((tkey, cpath))
            if not targets:
                return out
            docs = [(t, self._read_json(p, DEFAULT_CHAIN)) for t, p in targets]
        for tkey, doc in docs:
            steps = doc.get("steps")
            if not isinstance(steps, list):
                continue
            for i, st in enumerate(steps, 1):
                if not isinstance(st, dict):
                    continue
                if str(st.get("csv_id") or "") == str(csv_id):
                    out.append({
                        "target": tkey,
                        "target_label": target_label(tkey),
                        "step_no": i,
                        "step_id": str(st.get("id") or ""),
                        "op": str(st.get("op") or "include"),
                        "field": str(st.get("field") or ""),
                        "column_name": str(st.get("column_name") or ""),
                        "enabled": bool(st.get("enabled", True)),
                    })
        return out

    # ---------------- 解析 / 缓存 ----------------
    @staticmethod
    def effective_config(item: dict[str, Any], step: dict[str, Any] | None = None) -> dict[str, Any]:
        """文件级解析配置（编码/分隔符/是否含标题行）。

        解析设置属于公共库文件，导入时一次确定；旧配置中的步骤级 ``override``
        已不再影响求值（参数 ``step`` 仅为兼容旧调用保留）。
        """
        return {
            "encoding": str(item.get("encoding") or "utf-8"),
            "delimiter": str(item.get("delimiter") or ","),
            "has_header": bool(item.get("has_header", True)),
        }

    def _table_cached(
        self,
        item: dict[str, Any],
        config: dict[str, Any],
    ) -> tuple[CsvTable, str]:
        iid = str(item.get("id") or "")
        if item.get("id") is None:
            raise StepInvalid("CSV 条目 id 无效")
        path = self._item_path(iid)
        try:
            raw = path.read_bytes()
        except FileNotFoundError as exc:
            raise StepInvalid("CSV 托管文件丢失") from exc
        except OSError as exc:
            raise StepInvalid(f"CSV 文件读取失败：{exc}") from exc
        if len(raw) > MAX_CSV_BYTES:
            raise StepInvalid(
                f"CSV 超过 {MAX_CSV_BYTES // 1024 // 1024}MB 上限"
            )
        sha = hashlib.sha256(raw).hexdigest()
        key = (
            iid, sha, config["encoding"], config["delimiter"], bool(config["has_header"]),
        )
        cached = self._table_cache.get(key)
        if cached is not None:
            return cached
        try:
            table = parse_csv(
                raw,
                encoding=config["encoding"],
                delimiter=config["delimiter"],
                has_header=bool(config["has_header"]),
            )
        except CsvError as exc:
            raise StepInvalid(str(exc)) from exc
        self._table_cache[key] = (table, sha)
        return table, sha

    def preview_table(
        self,
        csv_id: str,
        override: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], CsvTable]:
        """按公共库文件级配置解析 CSV，供界面预览/选列。

        返回 ``(item, 生效配置, CsvTable)``；条目不存在或文件损坏抛 ``StepInvalid``。
        参数 ``override`` 仅为兼容旧调用保留，不再生效。
        """
        item = self.item(csv_id)
        if item is None:
            raise StepInvalid("CSV 已删除")
        cfg = self.effective_config(item)
        table, _sha = self._table_cached(item, cfg)
        return item, cfg, table

    def resolve_step(self, step: dict[str, Any], adapter: TargetAdapter) -> StepSource:
        """解析一个步骤：只读步骤自带的列快照，不再依赖公共库 CSV 文件。"""
        if not isinstance(step, dict):
            raise StepInvalid("步骤配置无效")
        field_key = str(step.get("field") or "")
        if adapter.field(field_key) is None:
            raise StepInvalid(f"匹配字段「{field_key or '空'}」无效")
        snap = self._load_snapshot(step)
        return self._source_from_snapshot(step, snap, adapter)

    def resolve_payload(
        self,
        step: dict[str, Any],
        payload: dict[str, Any],
        adapter: TargetAdapter,
    ) -> StepSource:
        """用内存中的快照载荷解析步骤（草稿步骤保存前预览/校验用）。"""
        return self._source_from_snapshot(step, payload, adapter)

    # ---------------- 步骤列快照（与公共库文件解耦） ----------------
    def _snapshot_path(self, step_id: str) -> Path:
        sid = str(step_id or "")
        if not _ID_RE.fullmatch(sid):
            raise StepInvalid("步骤 id 无效，无法定位列快照")
        return self.steps_dir / f"{sid}.json"

    def make_snapshot(
        self,
        step: dict[str, Any],
        table: CsvTable,
        index: int,
        *,
        csv_id: str,
        csv_name: str,
    ) -> dict[str, Any]:
        """按一张已解析 CSV 表与所选列生成步骤快照文档（不写盘）。"""
        payload = extract_column_payload(table, index)
        src = payload["source"]
        if not src.get("column_name"):
            src["column_name"] = str(step.get("column_name") or "")
        src["csv_id"] = str(csv_id or "")
        src["csv_name"] = str(csv_name or "")
        return {
            "version": 1,
            "target": self.target,
            "step_id": str(step.get("id") or ""),
            "source": src,
            "extracted_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "total_rows": int(payload["total_rows"]),
            "empty": int(payload["empty"]),
            "values": payload["values"],
        }

    def build_snapshot(self, step: dict[str, Any]) -> dict[str, Any]:
        """按公共库当前文件为步骤重新提取列快照（保存补建 / 手动刷新用）。"""
        if not isinstance(step, dict):
            raise StepInvalid("步骤配置无效")
        csv_id = str(step.get("csv_id") or "")
        item = self.item(csv_id)
        if item is None:
            raise StepInvalid(
                "来源 CSV 已从公共库删除，无法重新提取快照；请编辑该步骤改选文件"
            )
        cfg = self.effective_config(item)
        table, _sha = self._table_cached(item, cfg)
        idx = resolve_column(
            table, step.get("column_index"), str(step.get("column_name") or "")
        )
        return self.make_snapshot(
            step, table, idx, csv_id=csv_id, csv_name=str(item.get("name") or ""),
        )

    @staticmethod
    def snapshot_meta(doc: Mapping[str, Any]) -> dict[str, Any]:
        """从快照文档提炼嵌入步骤配置的小元信息（不内嵌列值）。"""
        values = doc.get("values") if isinstance(doc.get("values"), list) else []
        src = doc.get("source") if isinstance(doc.get("source"), dict) else {}
        raw = json.dumps(
            {"values": values, "column": [src.get("column_name"), src.get("column_index")]},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        return {
            "count": len(values),
            "rows": int(doc.get("total_rows") or 0),
            "empty": int(doc.get("empty") or 0),
            "at": str(doc.get("extracted_at") or ""),
            "sha256": hashlib.sha256(raw).hexdigest()[:16],
        }

    def _snapshot_doc(self, step: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        """把界面/内存传来的快照载荷规范化为落盘文档（来源信息以步骤为准）。"""
        if not isinstance(payload, dict):
            raise StepInvalid("步骤列快照载荷无效")
        raw_vals = payload.get("values")
        if not isinstance(raw_vals, list):
            raise StepInvalid("步骤列快照缺少列值")
        values: list[str] = []
        seen: set[str] = set()
        for v in raw_vals:
            s = str(v).strip()
            if s and s not in seen:
                seen.add(s)
                values.append(s)
        src_in = payload.get("source") if isinstance(payload.get("source"), dict) else {}
        ci = step.get("column_index")
        if ci is None:
            ci = src_in.get("column_index")
        try:
            ci = int(ci) if ci is not None else 0
        except (TypeError, ValueError):
            ci = 0
        source = {
            "csv_id": str(step.get("csv_id") or src_in.get("csv_id") or ""),
            "csv_name": str(step.get("csv_name") or src_in.get("csv_name") or ""),
            "column_name": str(step.get("column_name") or src_in.get("column_name") or ""),
            "column_index": ci,
            "column_label": str(src_in.get("column_label") or ""),
            "encoding": str(src_in.get("encoding") or ""),
            "delimiter": str(src_in.get("delimiter") or ","),
            "has_header": bool(src_in.get("has_header", True)),
        }
        if not source["column_label"]:
            source["column_label"] = source["column_name"] or f"第 {ci + 1} 列"
        return {
            "version": 1,
            "target": self.target,
            "step_id": str(step.get("id") or ""),
            "source": source,
            "extracted_at": str(payload.get("extracted_at") or time.strftime("%Y-%m-%d %H:%M:%S")),
            "total_rows": int(payload.get("total_rows") or 0),
            "empty": int(payload.get("empty") or 0),
            "values": values,
        }

    def _load_snapshot(self, step: dict[str, Any]) -> dict[str, Any]:
        sid = str(step.get("id") or "")
        path = self._snapshot_path(sid)
        try:
            st = path.stat()
        except FileNotFoundError as exc:
            raise StepInvalid("步骤列快照缺失（请编辑该步骤重新选择列或刷新快照）") from exc
        except OSError as exc:
            raise StepInvalid(f"步骤列快照读取失败：{exc}") from exc
        key = (str(path), st.st_mtime_ns, st.st_size)
        cached = self._snap_doc_cache.get(key)
        if cached is not None:
            return cached
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
            if not isinstance(doc, dict):
                raise ValueError("快照顶层不是对象")
        except (OSError, ValueError) as exc:
            raise StepInvalid(f"步骤列快照损坏：{exc}") from exc
        if not isinstance(doc.get("values"), list):
            raise StepInvalid("步骤列快照损坏：缺少列值")
        self._snap_doc_cache[key] = doc
        return doc

    def _stats_from_values(
        self,
        raw_values: list[Any],
        kind: str,
        *,
        total_rows: int,
        empty: int,
        cache_key: tuple,
    ) -> ColumnStats:
        cached = self._set_cache.get(cache_key)
        if cached is not None:
            return cached
        values: set[str] = set()
        unrecognized = 0
        samples: list[str] = []
        for raw in raw_values:
            nv = normalize_value(raw, kind)
            if nv:
                values.add(nv)
            else:
                unrecognized += 1
                if len(samples) < 3:
                    s = str(raw).strip()
                    samples.append(s if len(s) <= 20 else s[:19] + "…")
        stats = ColumnStats(
            values=frozenset(values),
            total_rows=total_rows,
            empty=empty,
            unrecognized=unrecognized,
            samples=tuple(samples),
        )
        self._set_cache[cache_key] = stats
        return stats

    def _source_from_snapshot(
        self,
        step: dict[str, Any],
        snap: dict[str, Any],
        adapter: TargetAdapter,
    ) -> StepSource:
        if not isinstance(step, dict):
            raise StepInvalid("步骤配置无效")
        if not isinstance(snap, dict) or not isinstance(snap.get("values"), list):
            raise StepInvalid("步骤列快照无效")
        field_key = str(step.get("field") or "")
        fspec = adapter.field(field_key)
        if fspec is None:
            raise StepInvalid(f"匹配字段「{field_key or '空'}」无效")
        src = snap.get("source") if isinstance(snap.get("source"), dict) else {}
        raw_vals = snap["values"]
        kind = fspec.kind
        meta_in = step.get("snapshot") if isinstance(step.get("snapshot"), dict) else {}
        sha = str(meta_in.get("sha256") or "")
        key_src: Any = sha if sha else ("mem", id(snap))
        cache_key = ("snap", key_src, len(raw_vals), kind)
        stats = self._stats_from_values(
            raw_vals, kind,
            total_rows=int(snap.get("total_rows") or 0),
            empty=int(snap.get("empty") or 0),
            cache_key=cache_key,
        )
        ci = src.get("column_index")
        try:
            ci = int(ci) if ci is not None else 0
        except (TypeError, ValueError):
            ci = 0
        col_label = str(src.get("column_label") or "").strip()
        if not col_label:
            cname = str(src.get("column_name") or "")
            col_label = cname or f"第 {ci + 1} 列"
        eff = {
            "encoding": str(src.get("encoding") or "utf-8"),
            "delimiter": str(src.get("delimiter") or ","),
            "has_header": bool(src.get("has_header", True)),
        }
        return StepSource(
            values=stats.values,
            csv_name=str(src.get("csv_name") or ""),
            column_index=ci,
            column_label=col_label,
            stats=stats,
            effective=eff,
        )

    def apply_chain(
        self,
        target: str,
        rows: list[Any],
        adapter: TargetAdapter,
    ) -> ChainResult:
        """读取本页策略链并对 ``rows`` 求值（纯内存 + 缓存；零联网）。"""
        if not self._owns(target):
            raise ValueError(
                f"策略链属于页面 {target!r}，与本实例绑定的 {self.target!r} 不一致"
            )
        if adapter.key != self.target:
            raise ValueError(
                f"适配器 {adapter.key!r} 与存储实例绑定的 {self.target!r} 不一致"
            )
        chain = self.chain(target)
        return run_chain(rows, chain, adapter, self.resolve_step)


# ---------------------------------------------------------------- 默认适配器
RATING_ADAPTER = TargetAdapter(
    key="rating",
    label="诊股评分",
    fields=(
        AdapterField("code", "代码", "code", "code"),
        AdapterField("name", "名称", "text", "name"),
        AdapterField("exchange", "交易所", "text", "exchange"),
        AdapterField("industry", "一级行业", "text", "industry"),
        AdapterField("l2_name", "二级行业", "text", "l2_name"),
    ),
)

# 每日指标页（TsRow）的文本字段与评分页同构；只写属性名，不依赖 TsRow 类
TSDAILY_ADAPTER = TargetAdapter(
    key="tsdaily",
    label="每日指标",
    fields=(
        AdapterField("code", "代码", "code", "code"),
        AdapterField("name", "名称", "text", "name"),
        AdapterField("exchange", "交易所", "text", "exchange"),
        AdapterField("industry", "一级行业", "text", "l1_name"),
        AdapterField("l2_name", "二级行业", "text", "l2_name"),
    ),
)

_stores: dict[str, StrategyStore] = {}
_store_lock = threading.Lock()


def get_strategy_store(target: str = "rating") -> StrategyStore:
    """按输出列表返回进程内单例（默认 ``data/strategy/<target>``）。

    公共 CSV 文件库全局共享；策略链按 target 各自独立。
    自检/测试可构造独立 root 的 ``StrategyStore(root, target)`` 实例。
    """
    tgt = str(target or "rating")
    with _store_lock:
        st = _stores.get(tgt)
        if st is None:
            st = StrategyStore(target=tgt)
            _stores[tgt] = st
        return st

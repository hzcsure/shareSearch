"""策略筛选面板（一期仅用于诊股评分页，底层通用）。

两个区：
1. 策略链：总开关 / 单链步骤（添加、排序、启用、编辑、删除）+ 即时预览每步效果；
   添加/编辑步骤时在同一个对话框里完成“导入本地 CSV + 解析设置 + 选作用列 + 匹配字段 + 规则”。
2. 公共 CSV 文件库：跨页共享（``data/strategy/library.json`` + ``csv/<id>.csv``），
   所有页面都可以引用，不需要重复导入；步骤保存时把所选作用列抽取为步骤专属
   列快照（``data/strategy/<target>/steps/<step_id>.json``），求值只读快照，
   删除/替换公共库文件不影响已保存步骤；本区保留 预览 / 删除。

模态对话框；点【保存】写盘并通知页面重算（自动生效）。
"""
from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.applog import get_logger
from core.strategy_filter import (
    DELIMITER_LABELS,
    ENCODINGS,
    MAX_CSV_BYTES,
    CsvError,
    CsvTable,
    StepInvalid,
    TargetAdapter,
    detect_delimiter,
    detect_encoding,
    normalize_value,
    parse_csv,
    resolve_column,
    run_chain,
    scan_column,
)
from core.strategy_store import StrategyStore, target_label

log = get_logger("strategy")

OP_LABELS = {"include": "保留命中", "exclude": "排除命中"}
GRAY = QColor("#80868b")
RED = QColor("#c5221f")


def _delim_label(d: str) -> str:
    return DELIMITER_LABELS.get(d, d)


def _repolish(widget: QWidget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)


class DelimiterPicker(QWidget):
    """分隔符选择：常用 , ; | Tab + 自定义单个字符。"""

    changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.cb = QComboBox()
        for d, label in ((",", "逗号 ,"), (";", "分号 ;"), ("|", "竖线 |"), ("\t", "Tab")):
            self.cb.addItem(label, d)
        self.cb.addItem("自定义…", "custom")
        self.ed = QLineEdit()
        self.ed.setMaxLength(1)
        self.ed.setFixedWidth(46)
        self.ed.setPlaceholderText("单字符")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        lay.addWidget(self.cb)
        lay.addWidget(self.ed)
        self.cb.currentIndexChanged.connect(self._on_cb_changed)
        self.ed.textChanged.connect(self._on_edit_changed)
        self._sync_edit_visible()

    def _on_cb_changed(self, *_args: Any) -> None:
        self._sync_edit_visible()
        self.changed.emit()

    def _on_edit_changed(self, *_args: Any) -> None:
        if self.cb.currentData() == "custom":
            self.changed.emit()

    def _sync_edit_visible(self) -> None:
        self.ed.setVisible(self.cb.currentData() == "custom")

    def delimiter(self) -> str:
        """当前分隔符；自定义无效（不是单个字符）时返回空串。"""
        if self.cb.currentData() == "custom":
            s = self.ed.text()
            return s if len(s) == 1 and s not in "\r\n" else ""
        return str(self.cb.currentData())

    def set_delimiter(self, d: str) -> None:
        d = d or ","
        self.cb.blockSignals(True)
        self.ed.blockSignals(True)
        vals = [str(self.cb.itemData(i)) for i in range(self.cb.count())]
        if d in vals and d != "custom":
            self.cb.setCurrentIndex(vals.index(d))
            self.ed.clear()
        else:
            self.cb.setCurrentIndex(vals.index("custom"))
            self.ed.setText(d[:1])
        self.cb.blockSignals(False)
        self.ed.blockSignals(False)
        self._sync_edit_visible()


class TextPreviewDialog(QDialog):
    """只读文本预览（CSV 名单前若干行）。"""

    def __init__(self, parent: QWidget | None, title: str, text: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(820, 520)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)
        ed = QPlainTextEdit()
        ed.setReadOnly(True)
        ed.setPlainText(text)
        ed.setStyleSheet(
            'font-family: Consolas, "Microsoft YaHei UI", monospace; font-size: 12px;'
        )
        outer.addWidget(ed, 1)
        foot = QHBoxLayout()
        foot.addStretch(1)
        btn = QPushButton("关闭")
        btn.clicked.connect(self.accept)
        foot.addWidget(btn)
        outer.addLayout(foot)


class StepEditDialog(QDialog):
    """新增 / 编辑步骤（合并操作面板：导入文件或引用公共库 → 解析设置 → 选作用列/字段/规则）。"""

    IMPORT_SENTINEL = "__import__"
    PENDING_SENTINEL = "__pending__"
    SAVED_SENTINEL = "__saved__"

    def __init__(
        self,
        parent: QWidget | None,
        adapter: TargetAdapter,
        store: StrategyStore,
        base_rows: list[Any],
        step: dict[str, Any] | None = None,
        csv_preselect: str = "",
        draft_payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(parent)
        self._adapter = adapter
        self._store = store
        self._base_rows = list(base_rows or [])
        editing = isinstance(step, dict)
        self._orig = copy.deepcopy(step) if editing else None
        self._orig_payload = (
            copy.deepcopy(draft_payload)
            if editing and isinstance(draft_payload, dict) else None
        )
        self._result_payload: dict[str, Any] | None = None
        self._need_snapshot = False
        self._step = copy.deepcopy(step) if editing else {
            "id": "",
            "op": "include",
            "csv_id": csv_preselect or "",
            "csv_name": "",
            "column_name": "",
            "column_index": None,
            "field": adapter.fields[0].key if adapter.fields else "",
            "enabled": True,
            "snapshot": {},
        }
        self._col_index: int | None = self._step.get("column_index")
        self._col_name: str = str(self._step.get("column_name") or "")
        self._table: CsvTable | None = None
        self._cfg: dict[str, Any] = {}
        self._parse_err = ""
        self._refreshing = False
        self._result: dict[str, Any] | None = None
        # 待导入的新文件（在点“确定”时才写入公共 CSV 文件库）
        self._pending_path = ""
        self._pending_name = ""
        self._pending_raw: bytes | None = None
        self._is_import = False
        self._last_idx = 0
        self.setWindowTitle("编辑步骤" if editing else "添加步骤")
        self.resize(680, 430)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        row1 = QHBoxLayout()
        row1.setSpacing(6)
        row1.addWidget(QLabel("CSV 文件（公共库）"))
        self.cb_csv = QComboBox()
        self.cb_csv.setMinimumWidth(280)
        row1.addWidget(self.cb_csv, 1)
        row1.addSpacing(8)
        row1.addWidget(QLabel("规则"))
        self.cb_op = QComboBox()
        self.cb_op.addItem("保留命中（交集）", "include")
        self.cb_op.addItem("排除命中（剔除）", "exclude")
        idx_op = self.cb_op.findData(self._step.get("op") or "include")
        self.cb_op.setCurrentIndex(max(idx_op, 0))
        row1.addWidget(self.cb_op)
        outer.addLayout(row1)

        row_parse = QHBoxLayout()
        row_parse.setSpacing(6)
        row_parse.addWidget(QLabel("编码"))
        self.cb_enc = QComboBox()
        self.cb_enc.setEditable(True)
        self.cb_enc.addItems(list(ENCODINGS))
        self.cb_enc.setMinimumWidth(110)
        row_parse.addWidget(self.cb_enc)
        row_parse.addSpacing(6)
        row_parse.addWidget(QLabel("分隔符"))
        self.delim = DelimiterPicker()
        row_parse.addWidget(self.delim)
        row_parse.addSpacing(6)
        self.chk_header = QCheckBox("含标题行")
        row_parse.addWidget(self.chk_header)
        row_parse.addSpacing(6)
        lb_parse_note = QLabel("解析设置：导入时一次确定，全页共用")
        lb_parse_note.setObjectName("hint")
        row_parse.addWidget(lb_parse_note)
        row_parse.addStretch(1)
        outer.addLayout(row_parse)

        row2 = QHBoxLayout()
        row2.setSpacing(6)
        row2.addWidget(QLabel("作用列（本步）"))
        self.cb_col = QComboBox()
        self.cb_col.setMinimumWidth(280)
        row2.addWidget(self.cb_col, 1)
        row2.addSpacing(8)
        row2.addWidget(QLabel("匹配列表字段"))
        self.cb_field = QComboBox()
        for f in adapter.fields:
            self.cb_field.addItem(f.label, f.key)
        idx_f = self.cb_field.findData(self._step.get("field"))
        self.cb_field.setCurrentIndex(max(idx_f, 0))
        row2.addWidget(self.cb_field)
        outer.addLayout(row2)

        self.lb_info = QLabel()
        self.lb_info.setWordWrap(True)
        self.lb_info.setObjectName("hint")
        outer.addWidget(self.lb_info)
        self.lb_err = QLabel()
        self.lb_err.setWordWrap(True)
        self.lb_err.setObjectName("errorHint")
        outer.addWidget(self.lb_err)

        outer.addStretch(1)
        foot = QHBoxLayout()
        foot.addStretch(1)
        self.btn_ok = QPushButton("确定")
        self.btn_ok.setObjectName("primary")
        self.btn_cancel = QPushButton("取消")
        self.btn_ok.clicked.connect(self._on_accept)
        self.btn_cancel.clicked.connect(self.reject)
        foot.addWidget(self.btn_ok)
        foot.addWidget(self.btn_cancel)
        outer.addLayout(foot)

        # 填充公共库文件列表
        lib = self._store.library()
        if not lib:
            self.cb_csv.addItem("（请选择或导入 CSV 文件）", None)
        lib_ids: set[str] = set()
        for it in lib:
            lib_ids.add(str(it.get("id")))
            self.cb_csv.addItem(
                f"{it.get('name', '')}（{it.get('rows', 0)} 行 / {it.get('columns', 0)} 列）",
                str(it.get("id")),
            )
        orig_csv = str((self._orig or {}).get("csv_id") or "")
        if self._orig is not None and orig_csv and orig_csv not in lib_ids:
            src_name = str(self._orig.get("csv_name") or orig_csv)
            self.cb_csv.addItem(f"（公共库已删除）{src_name}", orig_csv)
        self.cb_csv.addItem("＋ 导入本地 CSV 文件…", self.IMPORT_SENTINEL)
        want_csv = str(self._step.get("csv_id") or "")
        idx_csv = self.cb_csv.findData(want_csv)
        if idx_csv < 0 and lib:
            idx_csv = 0
        if idx_csv < 0:
            idx_csv = 0
        self.cb_csv.setCurrentIndex(max(idx_csv, 0))
        self._last_idx = self.cb_csv.currentIndex()

        self.cb_csv.currentIndexChanged.connect(self._on_csv_changed)
        self.cb_op.currentIndexChanged.connect(lambda _i: self._refresh_preview())
        self.cb_col.currentIndexChanged.connect(self._on_col_changed)
        self.cb_field.currentIndexChanged.connect(lambda _i: self._refresh_preview())
        self.cb_enc.currentTextChanged.connect(lambda _t: self._on_parse_cfg_changed())
        self.delim.changed.connect(self._on_parse_cfg_changed)
        self.chk_header.toggled.connect(lambda _v: self._on_parse_cfg_changed())

        if self.cb_csv.currentData() == self.IMPORT_SENTINEL:
            # 构造时不弹文件框：显示提示，用户点开后选择文件
            self._is_import = False
            self._enable_parse_controls(False)
            self._parse_err = "请选择【导入本地 CSV 文件…】并选择文件"
            self.cb_col.addItem("（请先选择或导入 CSV 文件）", None)
            self._refresh_preview()
        else:
            self._apply_item_config(select_item=str(self.cb_csv.currentData() or ""))
            self._refresh_columns()

    # ---------------- 模式与配置 ----------------
    def _enable_parse_controls(self, enabled: bool) -> None:
        for w in (self.cb_enc, self.delim, self.chk_header):
            w.setEnabled(enabled)

    def _apply_item_config(self, select_item: str) -> None:
        self._is_import = False
        self._enable_parse_controls(False)
        item = self._store.item(select_item)
        if not item:
            return
        self._refreshing = True
        self.cb_enc.setCurrentText(str(item.get("encoding") or "utf-8"))
        self.delim.set_delimiter(str(item.get("delimiter") or ","))
        self.chk_header.setChecked(bool(item.get("has_header", True)))
        self._refreshing = False

    def _parse_cfg(self) -> dict[str, Any]:
        return {
            "encoding": self.cb_enc.currentText().strip() or None,
            "delimiter": self.delim.delimiter() or None,
            "has_header": self.chk_header.isChecked(),
        }

    def _restore_combo(self) -> None:
        self.cb_csv.blockSignals(True)
        self.cb_csv.setCurrentIndex(max(self._last_idx, 0))
        self.cb_csv.blockSignals(False)

    def _orig_col_label(self) -> str:
        if not self._orig:
            return ""
        cn = str(self._orig.get("column_name") or "")
        if cn:
            return cn
        ci = self._orig.get("column_index")
        return f"第 {int(ci) + 1} 列" if ci is not None else "未选列"

    def _source_changed(self) -> bool:
        """当前选择的来源（CSV 文件 + 作用列）是否相对已保存步骤发生了变化。"""
        if self._is_import or self._orig is None:
            return True
        cur_csv = str(self.cb_csv.currentData() or "")
        if cur_csv != str(self._orig.get("csv_id") or ""):
            return True
        if self._col_index != self._orig.get("column_index"):
            return True
        if self._table is not None and self._table.has_header:
            new_name = self._col_name
        elif self._table is not None:
            new_name = ""
        else:
            new_name = str(self._orig.get("column_name") or "")
        return new_name != str(self._orig.get("column_name") or "")

    def _current_csv_name(self) -> str:
        if self._is_import:
            return self._pending_name
        csv_id = str(self.cb_csv.currentData() or "")
        item = self._store.item(csv_id) if csv_id else None
        if item is not None:
            return str(item.get("name") or "")
        if self._orig is not None and csv_id == str(self._orig.get("csv_id") or ""):
            return str(self._orig.get("csv_name") or "")
        return ""

    def _pick_import_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择要导入的 CSV 文件", "",
            "CSV / 文本 (*.csv *.txt *.tsv);;所有文件 (*)",
        )
        if not path:
            self._restore_combo()
            return
        raw = self._read_file_bytes(path)
        if raw is None:
            self._restore_combo()
            return
        self._pending_path = path
        self._pending_name = Path(path).name
        self._pending_raw = raw
        self._is_import = True
        # 自动探测解析设置，可在本面板修改
        self._refreshing = True
        self.cb_enc.setCurrentText(detect_encoding(raw))
        try:
            text = raw.decode(self.cb_enc.currentText().strip() or "utf-8", errors="ignore")
        except LookupError:
            text = ""
        self.delim.set_delimiter(detect_delimiter(text) if text else ",")
        self.chk_header.setChecked(True)
        self._refreshing = False
        self._enable_parse_controls(True)
        # 在组合框里加入/更新“待导入”条目并选中
        label = f"【待导入】{self._pending_name}（{len(raw) / 1024:.1f} KB）"
        pend_idx = self.cb_csv.findData(self.PENDING_SENTINEL)
        self.cb_csv.blockSignals(True)
        if pend_idx < 0:
            imp_idx = self.cb_csv.findData(self.IMPORT_SENTINEL)
            self.cb_csv.insertItem(max(imp_idx, 0), label, self.PENDING_SENTINEL)
            pend_idx = self.cb_csv.findData(self.PENDING_SENTINEL)
        else:
            self.cb_csv.setItemText(pend_idx, label)
        self.cb_csv.setCurrentIndex(pend_idx)
        self._last_idx = pend_idx
        self.cb_csv.blockSignals(False)
        self._col_name = ""
        self._col_index = None
        self._refresh_columns()

    def _read_file_bytes(self, path: str) -> bytes | None:
        try:
            p = Path(path)
            size = p.stat().st_size
            if size > MAX_CSV_BYTES:
                QMessageBox.warning(
                    self, "文件过大",
                    f"文件 {size / 1024 / 1024:.1f}MB 超过上限 "
                    f"{MAX_CSV_BYTES // 1024 // 1024}MB。",
                )
                return None
            return p.read_bytes()
        except OSError as exc:
            QMessageBox.warning(self, "读取失败", str(exc))
            return None

    # ---------------- 事件 ----------------
    def _on_csv_changed(self, *_args: Any) -> None:
        if self._refreshing:
            return
        data = self.cb_csv.currentData()
        if data == self.IMPORT_SENTINEL:
            self._pick_import_file()
            return
        if data == self.PENDING_SENTINEL:
            self._is_import = True
            self._enable_parse_controls(True)
            self._last_idx = self.cb_csv.currentIndex()
            self._refresh_columns()
            return
        self._last_idx = self.cb_csv.currentIndex()
        self._apply_item_config(select_item=str(data or ""))
        self._refresh_columns()

    def _on_parse_cfg_changed(self) -> None:
        if self._refreshing or not self._is_import:
            return
        self._refresh_columns()

    def _on_col_changed(self, *_args: Any) -> None:
        if self._refreshing:
            return
        idx = self.cb_col.currentData()
        if idx == self.SAVED_SENTINEL:
            self._col_index = (self._orig or {}).get("column_index")
            self._col_name = str((self._orig or {}).get("column_name") or "")
        else:
            self._col_index = int(idx) if idx is not None else None
            self._col_name = (
                self._table.columns[self._col_index]
                if self._table is not None and self._col_index is not None
                and self._table.has_header and 0 <= self._col_index < self._table.column_count
                else ""
            )
        self._refresh_preview()

    # ---------------- 列与预览 ----------------
    def _refresh_columns(self) -> None:
        self._table = None
        self.cb_col.blockSignals(True)
        self.cb_col.clear()
        if self._is_import:
            if not self._pending_raw:
                self._parse_err = "请选择要导入的 CSV 文件"
                self.cb_col.addItem("（请选择 CSV 文件）", None)
                self.cb_col.blockSignals(False)
                self._refresh_preview()
                return
            cfg = self._parse_cfg()
            if cfg["delimiter"] is None:
                self._parse_err = "自定义分隔符需要填 1 个字符"
                self.cb_col.addItem("（自定义分隔符无效）", None)
                self.cb_col.blockSignals(False)
                self._refresh_preview()
                return
            try:
                table: CsvTable | None = parse_csv(self._pending_raw, **cfg)
            except CsvError as exc:
                self._parse_err = f"无法解析 CSV：{exc}"
                self.cb_col.addItem(f"（无法解析：{exc}）", None)
                self.cb_col.blockSignals(False)
                self._refresh_preview()
                return
            self._cfg = cfg
            self._parse_err = ""
            self._table = table
            for idx, label in table.column_options():
                sample = table.sample_value(idx)
                text = f"{label} · 例: {sample}" if sample else label
                self.cb_col.addItem(text, idx)
            pick = 0
            if table.has_header and self._col_name:
                matches = [i for i, c in enumerate(table.columns) if c == self._col_name]
                if len(matches) == 1:
                    pick = matches[0]
                elif len(matches) > 1 and self._col_index in matches:
                    pick = int(self._col_index)
            elif self._col_index is not None and 0 <= int(self._col_index) < table.column_count:
                pick = int(self._col_index)
            self.cb_col.setCurrentIndex(max(self.cb_col.findData(pick), 0))
            self.cb_col.blockSignals(False)
            idx_sel = self.cb_col.currentData()
            if idx_sel is not None:
                self._col_index = int(idx_sel)
                self._col_name = table.columns[self._col_index] if table.has_header else ""
            self._refresh_preview()
            return

        csv_id = str(self.cb_csv.currentData() or "")
        if not csv_id or csv_id in (self.IMPORT_SENTINEL, self.PENDING_SENTINEL):
            self._parse_err = "请选择 CSV 文件"
            self.cb_col.addItem("（请先选择或导入 CSV 文件）", None)
            self.cb_col.blockSignals(False)
            self._refresh_preview()
            return
        try:
            _item, cfg, table = self._store.preview_table(csv_id, None)
            self._cfg = cfg
        except StepInvalid as exc:
            # 编辑既有步骤而来源文件已从公共库删除：沿用已保存快照（不改来源）
            if (
                self._orig is not None
                and csv_id == str(self._orig.get("csv_id") or "")
                and self._orig.get("snapshot")
            ):
                self._parse_err = ""
                self._table = None
                self.cb_col.addItem(
                    f"{self._orig_col_label()}（沿用已保存快照）", self.SAVED_SENTINEL
                )
                self.cb_col.blockSignals(False)
                self._refresh_preview()
                return
            self._parse_err = f"无法读取 CSV：{exc}"
            self.cb_col.addItem(f"（无法解析：{exc}）", None)
            self.cb_col.blockSignals(False)
            self._refresh_preview()
            return
        self._parse_err = ""
        self._table = table
        # 编辑已有步骤：若原作用列在当前文件里找不到（如文件被替换），
        # 提供「沿用已保存快照」占位项，避免静默改选到其他列。
        saved_placeholder = False
        if self._orig is not None and csv_id == str(self._orig.get("csv_id") or ""):
            try:
                resolve_column(
                    table,
                    self._orig.get("column_index"),
                    str(self._orig.get("column_name") or ""),
                )
            except StepInvalid:
                self.cb_col.addItem(
                    f"{self._orig_col_label()}（沿用已保存快照）", self.SAVED_SENTINEL
                )
                saved_placeholder = True
        for idx, label in table.column_options():
            sample = table.sample_value(idx)
            text = f"{label} · 例: {sample}" if sample else label
            self.cb_col.addItem(text, idx)
        if saved_placeholder:
            pick_data: Any = self.SAVED_SENTINEL
        else:
            pick = 0
            if table.has_header and self._col_name:
                want = self._col_name
                matches = [i for i, c in enumerate(table.columns) if c == want]
                if len(matches) == 1:
                    pick = matches[0]
                elif len(matches) > 1 and self._col_index in matches:
                    pick = int(self._col_index)
            elif self._col_index is not None and 0 <= int(self._col_index) < table.column_count:
                pick = int(self._col_index)
            pick_data = pick
        self.cb_col.setCurrentIndex(max(self.cb_col.findData(pick_data), 0))
        self.cb_col.blockSignals(False)
        chosen = self.cb_col.currentData()
        if chosen == self.SAVED_SENTINEL:
            self._col_index = (self._orig or {}).get("column_index")
            self._col_name = str((self._orig or {}).get("column_name") or "")
        elif chosen is not None:
            self._col_index = int(chosen)
            self._col_name = table.columns[self._col_index] if table.has_header else ""
        self._refresh_preview()

    def _build_step(self) -> dict[str, Any] | None:
        csv_id = (
            self.PENDING_SENTINEL if self._is_import
            else str(self.cb_csv.currentData() or "")
        )
        if not csv_id or csv_id in (self.IMPORT_SENTINEL, self.SAVED_SENTINEL):
            return None
        field = str(self.cb_field.currentData() or "")
        if not field:
            return None
        idx = self.cb_col.currentData()
        if idx is None:
            return None
        col_name = ""
        if idx == self.SAVED_SENTINEL:
            idx_val = (self._orig or {}).get("column_index")
            if idx_val is None:
                return None
            col_name = str((self._orig or {}).get("column_name") or "")
        else:
            idx_val = int(idx)
            if self._table is not None and self._table.has_header:
                if not (0 <= idx_val < self._table.column_count):
                    return None
                col_name = self._table.columns[idx_val]
        orig = self._orig or {}
        return {
            "id": str(orig.get("id") or ""),
            "op": str(self.cb_op.currentData() or "include"),
            "csv_id": csv_id,
            "csv_name": self._current_csv_name(),
            "column_name": col_name,
            "column_index": int(idx_val),
            "field": field,
            "enabled": bool(orig.get("enabled", True)),
            "snapshot": copy.deepcopy(orig.get("snapshot") or {}),
        }

    def _refresh_preview(self) -> None:
        if self._refreshing:
            return
        self._need_snapshot = False
        step = self._build_step()
        if step is None:
            self._set_error(self._parse_err or "请选择 CSV 文件并选择作用列与匹配字段")
            return
        f = self._adapter.field(step["field"])
        if f is None:
            self._set_error("匹配列表字段无效")
            return
        from_snapshot = False
        saved_note = ""
        use_saved = (
            self._orig is not None
            and not self._source_changed()
        )
        if use_saved:
            probe = dict(self._orig or {})
            probe["field"] = step["field"]
            probe["op"] = step["op"]
            try:
                if self._orig_payload is not None:
                    src = self._store.resolve_payload(
                        probe, self._orig_payload, self._adapter
                    )
                else:
                    src = self._store.resolve_step(probe, self._adapter)
            except StepInvalid as exc:
                if self._table is not None and step["column_index"] is not None:
                    self._need_snapshot = True
                    use_saved = False
                    saved_note = f"原快照不可用（{exc}），确定后将按当前文件重建快照"
                else:
                    self._set_error(
                        f"该步暂不可用：{exc}；可编辑步骤改选公共库文件或删除该步"
                    )
                    return
            else:
                stats = src.stats
                values = src.values
                csv_name = src.csv_name
                eff = src.effective
                col_text = src.column_label
                from_snapshot = True
        if not use_saved:
            table = self._table
            if table is None:
                self._set_error(self._parse_err or "无法解析 CSV")
                return
            idx = step["column_index"]
            if idx is None:
                self._set_error(self._parse_err or "请选择作用列")
                return
            try:
                stats = scan_column(table, int(idx), f.kind)
            except StepInvalid as exc:
                self._set_error(f"该步暂不可用：{exc}")
                return
            values = stats.values
            csv_name = str(step.get("csv_name") or "")
            eff = dict(self._cfg) if self._cfg else {
                "encoding": table.encoding,
                "delimiter": table.delimiter,
                "has_header": table.has_header,
            }
            col_text = table.column_label(int(idx))
        attr = f.attr or f.key
        matched = 0
        for row in self._base_rows:
            nv = normalize_value(getattr(row, attr, None), f.kind)
            if nv and nv in values:
                matched += 1
        base_n = len(self._base_rows)
        if step["op"] == "include":
            effect = f"当前列表命中 {matched}/{base_n} 只（保留命中 {matched} 只）"
        else:
            effect = f"当前列表命中 {matched}/{base_n} 只（将剔除 {matched} 只，余 {base_n - matched} 只）"
        if from_snapshot:
            head = (
                f"已保存列快照：{csv_name} · 列「{col_text}」\n"
                "（本步使用保存时的列快照，与公共库文件解耦；"
                "如需按公共库当前文件更新，请在步骤列表点【刷新】）\n"
            )
        elif self._is_import:
            head = (
                f"待导入文件：{csv_name}（确定后写入公共 CSV 文件库）\n"
                "（确定后同时提取本步列快照，之后与文件解耦）\n"
            )
        else:
            head = (
                f"公共库文件：{csv_name}\n"
                "（确定后按所选列提取本步快照，之后与文件解耦）\n"
                + (f"{saved_note}\n" if saved_note else "")
            )
        info = (
            head
            + f"解析：{eff.get('encoding')} / {_delim_label(str(eff.get('delimiter')))} / "
            + ("含标题行" if eff.get("has_header") else "无标题行")
            + "\n"
            + f"CSV 数据 {stats.total_rows} 行 · 去重有效值 {stats.distinct} 个 · "
            + f"空值 {stats.empty} 行" + (
                f" · 未识别 {stats.unrecognized} 行（样本：{'、'.join(stats.samples)}）"
                if stats.unrecognized else ""
            ) + f"\n{effect}"
        )
        self.lb_err.setText("")
        self.lb_info.setObjectName("hint")
        self.lb_info.setText(info)
        _repolish(self.lb_info)
        self.btn_ok.setEnabled(True)

    def _set_error(self, msg: str) -> None:
        self.lb_info.setText("")
        self.lb_err.setText(msg)
        self.btn_ok.setEnabled(False)

    def _on_accept(self) -> None:
        step = self._build_step()
        if step is None:
            return
        if self._is_import:
            if not self._pending_path or not self._pending_name:
                return
            existing = self._store.find_by_name(self._pending_name)
            if existing is not None:
                refs = self._store.references(str(existing.get("id")))
                extra = (
                    f"当前有 {len(refs)} 个步骤的快照取自它；替换不会自动更新已保存步骤"
                    "（它们继续使用各自快照），需要时可在步骤列表点【刷新】。\n"
                    if refs else ""
                )
                ret = QMessageBox.question(
                    self, "替换同名文件",
                    f"公共 CSV 文件库中已有同名文件「{self._pending_name}」。{extra}\n"
                    "继续将用新文件替换它？",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
                )
                if ret != QMessageBox.Yes:
                    return
            cfg = self._parse_cfg()
            if cfg["delimiter"] is None:
                QMessageBox.warning(self, "格式有误", "自定义分隔符需要填 1 个字符")
                return
            try:
                item = self._store.import_csv(
                    self._pending_path, name=self._pending_name, **cfg
                )
            except CsvError as exc:
                QMessageBox.warning(self, "导入失败", str(exc))
                return
            step["csv_id"] = str(item["id"])
            step["csv_name"] = str(item.get("name") or self._pending_name)

        need_snapshot = (
            self._is_import
            or self._orig is None
            or self._source_changed()
            or self._need_snapshot
        )
        if need_snapshot:
            table = self._table
            if table is None:
                QMessageBox.warning(
                    self, "无法提取快照",
                    self._parse_err or "请选择有效的 CSV 文件和作用列",
                )
                return
            idx = step["column_index"]
            if idx is None or not (0 <= int(idx) < table.column_count):
                QMessageBox.warning(self, "无法提取快照", "作用列无效，请重新选择列")
                return
            csv_name = str(step.get("csv_name") or "")
            if not csv_name:
                item_now = self._store.item(str(step.get("csv_id") or ""))
                csv_name = str(item_now.get("name") or "") if item_now else ""
                step["csv_name"] = csv_name
            payload = self._store.make_snapshot(
                step, table, int(idx), csv_id=str(step.get("csv_id") or ""),
                csv_name=csv_name,
            )
            payload["step_id"] = str(step.get("id") or "")
            try:
                self._store.resolve_payload(step, payload, self._adapter)
            except StepInvalid as exc:
                QMessageBox.warning(self, "步骤不可用", str(exc))
                return
            step["snapshot"] = self._store.snapshot_meta(payload)
            self._result_payload = payload
        else:
            orig = self._orig or {}
            step["csv_name"] = str(step.get("csv_name") or orig.get("csv_name") or "")
            step["snapshot"] = copy.deepcopy(orig.get("snapshot") or {})
            probe = dict(step)
            try:
                if self._orig_payload is not None:
                    self._store.resolve_payload(probe, self._orig_payload, self._adapter)
                else:
                    self._store.resolve_step(probe, self._adapter)
            except StepInvalid as exc:
                QMessageBox.warning(self, "步骤不可用", str(exc))
                return
            self._result_payload = None
        self._result = step
        self.accept()

    def result_step(self) -> dict[str, Any] | None:
        return self._result

    def result_payload(self) -> dict[str, Any] | None:
        """本次确定时新提取的列快照载荷；仅改规则/字段/启停时为 None（沿用旧快照）。"""
        return self._result_payload


class StrategyPanel(QDialog):
    """策略筛选维护面板：策略链 + 公共 CSV 文件库。"""

    saved = Signal()

    STEP_HEADERS = ["#", "启用", "规则", "来源文件（步骤快照独立）", "作用列 → 匹配字段", "效果", "操作"]
    CSV_HEADERS = ["文件名", "数据行", "编码", "分隔符", "标题行", "快照来源", "操作"]

    def __init__(
        self,
        parent: QWidget | None,
        target_key: str,
        target_label: str,
        adapter: TargetAdapter,
        store: StrategyStore,
        base_rows: list[Any] | None = None,
    ) -> None:
        super().__init__(parent)
        if store.target != target_key:
            raise ValueError(
                f"面板 target={target_key!r} 与存储实例绑定的 {store.target!r} 不一致"
            )
        self._target = target_key
        self._target_label = target_label
        self._adapter = adapter
        self._store = store
        self._base_rows = list(base_rows or [])
        self._saved_ok = False
        self._updating = False
        self._result = None

        existing = store.chain(target_key)
        self._steps: list[dict[str, Any]] = copy.deepcopy(existing.get("steps") or [])
        # 草稿态新提取/刷新的快照载荷（step_id → 快照文档）；点【保存】时才落盘
        self._draft_snapshots: dict[str, dict[str, Any]] = {}
        init_enabled = bool(existing.get("enabled")) if store.target_exists(target_key) else True
        self._initial_enabled = init_enabled
        self._baseline = json.dumps(
            {"enabled": init_enabled, "steps": self._steps},
            ensure_ascii=False, sort_keys=True,
        )

        self.setWindowTitle(f"策略筛选 — {target_label}")
        self.resize(980, 680)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        head = QHBoxLayout()
        title = QLabel("策略筛选")
        title.setObjectName("panelTitle")
        head.addWidget(title)
        head.addSpacing(8)
        self.chk_enabled = QCheckBox("启用策略筛选（保存后自动作用于该输出列表）")
        self.chk_enabled.setChecked(init_enabled)
        self.chk_enabled.toggled.connect(self._on_enabled_toggled)
        head.addWidget(self.chk_enabled)
        head.addStretch(1)
        outer.addLayout(head)

        self.lb_state = QLabel()
        self.lb_state.setObjectName("hint")
        self.lb_state.setWordWrap(True)
        outer.addWidget(self.lb_state)

        # ---- 策略链 ----
        sec1 = QHBoxLayout()
        sec1.setSpacing(8)
        lb1 = QLabel("策略链")
        lb1.setObjectName("groupTitle")
        note1 = QLabel(
            "按顺序执行 · 保留命中＝CSV 集合 ∩ 当前结果；排除命中＝当前结果 \\ CSV 集合"
            "（两者组合与顺序无关，顺序只影响中间计数）"
        )
        note1.setObjectName("hint")
        self.btn_add = QPushButton("＋ 添加步骤")
        self.btn_add.clicked.connect(self._add_step)
        sec1.addWidget(lb1)
        sec1.addWidget(note1)
        sec1.addStretch(1)
        sec1.addWidget(self.btn_add)
        outer.addLayout(sec1)

        self.tbl_steps = QTableWidget(0, len(self.STEP_HEADERS))
        self.tbl_steps.setHorizontalHeaderLabels(self.STEP_HEADERS)
        self.tbl_steps.verticalHeader().setVisible(False)
        self.tbl_steps.verticalHeader().setDefaultSectionSize(30)
        self.tbl_steps.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_steps.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_steps.setAlternatingRowColors(True)
        hh = self.tbl_steps.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        hh.setSectionResizeMode(4, QHeaderView.Stretch)
        hh.setSectionResizeMode(5, QHeaderView.Stretch)
        self.tbl_steps.setMinimumHeight(150)
        outer.addWidget(self.tbl_steps, 1)

        # ---- 公共 CSV 文件库 ----
        sec2 = QHBoxLayout()
        sec2.setSpacing(8)
        lb2 = QLabel("公共 CSV 文件库（所有页面共用）")
        lb2.setObjectName("groupTitle")
        lb2.setToolTip(
            "公共 CSV 文件库（data/strategy/library.json + csv/）：\n"
            "导入的 CSV 文件由所有页面共用，任何页面都可直接引用，不需要重复导入。\n"
            "导入与解析设置在【添加步骤】面板中一次完成；步骤保存时会把所选作用列\n"
            "抽取成步骤专属的列快照（data/strategy/<页面>/steps/），求值只读快照。\n"
            "因此删除公共库文件或替换文件不影响已保存步骤；需要按最新文件更新某步时，\n"
            "在步骤列表对该步点【刷新】。这里保留 预览 / 删除。"
        )
        self.lb_csv_count = QLabel("0 个文件")
        self.lb_csv_count.setObjectName("hint")
        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("筛选公共文件库：按文件名搜索…")
        self.ed_search.setClearButtonEnabled(True)
        self.ed_search.setFixedWidth(200)
        self.ed_search.textChanged.connect(lambda _t: self._refresh_csv_table())
        sec2.addWidget(lb2)
        sec2.addWidget(self.lb_csv_count)
        sec2.addStretch(1)
        sec2.addWidget(self.ed_search)
        outer.addLayout(sec2)

        self.tbl_csv = QTableWidget(0, len(self.CSV_HEADERS))
        self.tbl_csv.setHorizontalHeaderLabels(self.CSV_HEADERS)
        self.tbl_csv.verticalHeader().setVisible(False)
        self.tbl_csv.verticalHeader().setDefaultSectionSize(30)
        self.tbl_csv.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_csv.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_csv.setAlternatingRowColors(True)
        hh2 = self.tbl_csv.horizontalHeader()
        hh2.setSectionResizeMode(QHeaderView.ResizeToContents)
        hh2.setSectionResizeMode(0, QHeaderView.Stretch)
        self.tbl_csv.setMinimumHeight(160)
        outer.addWidget(self.tbl_csv, 1)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        self.lb_msg = QLabel("")
        self.lb_msg.setObjectName("hint")
        self.btn_save = QPushButton("保存")
        self.btn_save.setObjectName("primary")
        self.btn_save.clicked.connect(self._save)
        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.reject)
        foot.addWidget(self.lb_msg, 1)
        foot.addWidget(self.btn_save)
        foot.addWidget(self.btn_close)
        outer.addLayout(foot)

        self._refresh_steps_table()
        self._refresh_csv_table()

    # ---------------- 草稿与状态 ----------------
    def _draft_chain(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.chk_enabled.isChecked()),
            "steps": copy.deepcopy(self._steps),
        }

    def _is_dirty(self) -> bool:
        cur = json.dumps(self._draft_chain(), ensure_ascii=False, sort_keys=True)
        return cur != self._baseline

    def _set_msg(self, text: str) -> None:
        self.lb_msg.setText(text)

    def _on_enabled_toggled(self, _checked: bool) -> None:
        if self._updating:
            return
        self._recalc()

    def _on_step_enabled_toggled(self, idx: int, checked: bool) -> None:
        if self._updating:
            return
        if 0 <= idx < len(self._steps):
            self._steps[idx]["enabled"] = bool(checked)
            self._recalc()

    # ---------------- 策略链表格 ----------------
    def _refresh_steps_table(self) -> None:
        self._updating = True
        lib = {str(it.get("id")): it for it in self._store.library()}
        self.tbl_steps.setRowCount(len(self._steps))
        for row, step in enumerate(self._steps):
            it_no = QTableWidgetItem(str(row + 1))
            it_no.setTextAlignment(Qt.AlignCenter)
            self.tbl_steps.setItem(row, 0, it_no)

            wrap = QWidget()
            lay = QHBoxLayout(wrap)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(0)
            chk = QCheckBox()
            chk.setChecked(bool(step.get("enabled", True)))
            chk.setToolTip("停用该步：保留在链里但计算时跳过")
            chk.toggled.connect(
                lambda v, i=row: self._on_step_enabled_toggled(i, v)
            )
            lay.addWidget(chk, 0, Qt.AlignCenter)
            self.tbl_steps.setCellWidget(row, 1, wrap)

            rule = OP_LABELS.get(str(step.get("op")), str(step.get("op")))
            self.tbl_steps.setItem(row, 2, QTableWidgetItem(rule))

            cid = str(step.get("csv_id") or "")
            src_name = str(step.get("csv_name") or "").strip()
            if not src_name and cid in lib:
                src_name = str(lib[cid].get("name") or cid)
            snap_meta = step.get("snapshot") if isinstance(step.get("snapshot"), dict) else {}
            has_snap = bool(snap_meta.get("sha256"))
            if not src_name:
                src_name = "（未选来源）"
            if cid and cid not in lib and src_name and not src_name.startswith("（"):
                csv_text = f"{src_name}（公共库已删）"
                src_color: QColor | None = GRAY
            else:
                csv_text = src_name
                src_color = None if has_snap else RED
            item_csv = QTableWidgetItem(csv_text)
            if src_color is not None:
                item_csv.setForeground(src_color)
            if has_snap:
                snap_tip = (
                    f"列快照：{snap_meta.get('count', 0)} 个原始值 · "
                    f"提取于 {snap_meta.get('at', '')}\n"
                    "求值只读该快照：删除/替换公共库来源文件不影响本步；\n"
                    "如需按公共库当前文件更新，请点【刷新】。"
                )
            else:
                snap_tip = "缺少列快照：该步将失效，请编辑该步重新选择列或刷新快照。"
            item_csv.setToolTip(snap_tip)
            self.tbl_steps.setItem(row, 3, item_csv)

            ci = step.get("column_index")
            if step.get("column_name"):
                col_ref = str(step["column_name"])
            elif ci is not None:
                col_ref = f"第 {int(ci) + 1} 列"
            else:
                col_ref = "未选列"
            field_name = self._adapter.field_label(str(step.get("field") or ""))
            comb = f"{col_ref} → {field_name}"
            self.tbl_steps.setItem(row, 4, QTableWidgetItem(comb))

            self.tbl_steps.setItem(row, 5, QTableWidgetItem(""))

            ops = QWidget()
            ol = QHBoxLayout(ops)
            ol.setContentsMargins(2, 0, 2, 0)
            ol.setSpacing(3)
            b_up = QPushButton("↑")
            b_up.setFixedSize(28, 24)
            b_up.setToolTip("上移")
            b_up.setEnabled(row > 0)
            b_up.clicked.connect(lambda _=False, i=row: self._move_step(i, -1))
            b_dn = QPushButton("↓")
            b_dn.setFixedSize(28, 24)
            b_dn.setToolTip("下移")
            b_dn.setEnabled(row < len(self._steps) - 1)
            b_dn.clicked.connect(lambda _=False, i=row: self._move_step(i, 1))
            b_ed = QPushButton("编辑")
            b_ed.setFixedHeight(24)
            b_ed.clicked.connect(lambda _=False, i=row: self._edit_step(i))
            b_rf = QPushButton("刷新")
            b_rf.setFixedHeight(24)
            b_rf.setToolTip(
                "按公共库当前文件重新提取本步作用列的列快照（替换文件后使用；保存后生效）"
            )
            b_rf.clicked.connect(lambda _=False, i=row: self._refresh_snapshot(i))
            b_del = QPushButton("删除")
            b_del.setFixedHeight(24)
            b_del.clicked.connect(lambda _=False, i=row: self._delete_step(i))
            for b in (b_up, b_dn, b_ed, b_rf, b_del):
                ol.addWidget(b)
            self.tbl_steps.setCellWidget(row, 6, ops)
        self._updating = False
        self._recalc()

    def _resolve_draft_step(self, step: dict[str, Any], adapter: TargetAdapter) -> Any:
        """草稿求值解析：未保存的新步骤/改列/刷新用内存快照，其余读磁盘快照。"""
        sid = str(step.get("id") or "")
        payload = self._draft_snapshots.get(sid)
        if payload is not None:
            return self._store.resolve_payload(step, payload, adapter)
        return self._store.resolve_step(step, adapter)

    def _new_step_id(self) -> str:
        used = {str(s.get("id") or "") for s in self._steps} | set(self._draft_snapshots)
        for _ in range(100):
            cand = f"s_{uuid.uuid4().hex[:8]}"
            if cand not in used:
                return cand
        raise RuntimeError("无法生成唯一步骤 id")

    def _recalc(self) -> None:
        # 用草稿（含未保存更改与草稿快照）求值，而非已保存链
        result = run_chain(
            self._base_rows, self._draft_chain(), self._adapter, self._resolve_draft_step
        )
        self._result = result
        n_steps = len(self._steps)
        enabled = self.chk_enabled.isChecked()
        if n_steps == 0:
            text = "尚未添加步骤 · 当前不筛选" if enabled else "策略筛选未生效（无步骤）"
            obj = "hint"
        elif not enabled:
            text = f"策略筛选未生效（已保存 {n_steps} 步，勾选上方总开关并保存后才会作用于列表）"
            obj = "hint"
        elif result.state == "empty":
            text = "策略筛选未生效（没有启用的步骤）"
            obj = "hint"
        elif result.state == "all_invalid":
            text = f"策略筛选已失效（{result.invalid} 步失效已跳过）· 当前不筛选 · 请修改或删除标红的步骤"
            obj = "errorHint"
        elif result.state == "degraded":
            text = (
                f"生效中 · {result.executed} 步有效（{result.invalid} 步失效已跳过）· "
                f"列表 {result.input} → {result.kept} 只"
            )
            obj = "warnHint"
        else:
            text = f"生效中 · {result.executed} 步 · 列表 {result.input} → {result.kept} 只"
            obj = "hint"
        self.lb_state.setText(text)
        self.lb_state.setObjectName(obj)
        _repolish(self.lb_state)

        self._updating = True
        for row, oc in enumerate(result.steps):
            if row >= self.tbl_steps.rowCount():
                break
            color: QColor | None = None
            if oc.status == "disabled":
                eff = "已停用"
                color = GRAY
                tip = "该步已停用，不参与筛选"
            elif oc.status == "invalid":
                eff = f"失效：{oc.reason}"
                color = RED
                tip = (
                    f"失效原因：{oc.reason}\n"
                    "该步会自动跳过，其余步骤继续；编辑该步重新选择列/文件、"
                    "点【刷新】或删除该步可修复。"
                )
            elif oc.op == "include":
                prefix = "" if enabled else "未生效 · "
                eff = f"{prefix}{oc.before} → {oc.after} 只（命中 {oc.matched}）"
                tip = self._outcome_tip(oc)
            else:
                prefix = "" if enabled else "未生效 · "
                eff = f"{prefix}{oc.before} → {oc.after} 只（剔除 {oc.removed}）"
                tip = self._outcome_tip(oc)
            item = QTableWidgetItem(eff)
            if color is not None:
                item.setForeground(color)
            item.setToolTip(tip)
            self.tbl_steps.setItem(row, 5, item)
        self._updating = False

    @staticmethod
    def _outcome_tip(oc: Any) -> str:
        tip = (
            f"CSV：{oc.csv_name or oc.csv_id}\n列：{oc.column_label}\n"
            f"匹配字段：{oc.field_label}"
        )
        st = oc.stats
        if st is not None:
            tip += (
                f"\nCSV 数据 {st.total_rows} 行 · 去重有效值 {st.distinct} · "
                f"空值 {st.empty} · 未识别 {st.unrecognized}"
            )
        if oc.effective:
            tip += (
                f"\n生效配置：{oc.effective.get('encoding')} / "
                f"{_delim_label(str(oc.effective.get('delimiter')))} / "
                f"{'含标题行' if oc.effective.get('has_header') else '无标题行'}"
            )
        return tip

    def _add_step(self) -> None:
        dlg = StepEditDialog(
            self, self._adapter, self._store, self._base_rows, step=None,
        )
        if dlg.exec() != QDialog.Accepted:
            return
        step = dlg.result_step()
        if not step:
            return
        if not str(step.get("id") or ""):
            step["id"] = self._new_step_id()
        payload = dlg.result_payload()
        if payload is not None:
            payload["step_id"] = str(step.get("id") or "")
            self._draft_snapshots[str(step["id"])] = payload
        self._steps.append(step)
        self._refresh_steps_table()
        self._set_msg("已添加步骤（含列快照；保存后生效）")

    def _edit_step(self, idx: int) -> None:
        if not (0 <= idx < len(self._steps)):
            return
        sid = str(self._steps[idx].get("id") or "")
        dlg = StepEditDialog(
            self, self._adapter, self._store, self._base_rows,
            step=self._steps[idx],
            draft_payload=self._draft_snapshots.get(sid),
        )
        if dlg.exec() != QDialog.Accepted:
            return
        step = dlg.result_step()
        if not step:
            return
        payload = dlg.result_payload()
        if payload is not None:
            sid = str(step.get("id") or "")
            payload["step_id"] = sid
            self._draft_snapshots[sid] = payload
        self._steps[idx] = step
        self._refresh_steps_table()
        self._set_msg("已修改步骤（尚未保存）")

    def _delete_step(self, idx: int) -> None:
        if not (0 <= idx < len(self._steps)):
            return
        removed = self._steps.pop(idx)
        sid = str((removed or {}).get("id") or "")
        if sid:
            self._draft_snapshots.pop(sid, None)
        self._refresh_steps_table()
        self._set_msg("已删除步骤（保存后同时清理该步配置与列快照文件）")

    def _refresh_snapshot(self, idx: int) -> None:
        """按公共库当前文件重新提取本步作用列的列快照（保存后生效）。"""
        if not (0 <= idx < len(self._steps)):
            return
        step = self._steps[idx]
        sid = str(step.get("id") or "")
        if not sid:
            step["id"] = self._new_step_id()
            sid = step["id"]
        try:
            payload = self._store.build_snapshot(step)
        except (StepInvalid, CsvError) as exc:
            QMessageBox.warning(
                self, "刷新快照失败",
                f"第 {idx + 1} 步无法从公共库当前文件重新提取快照：\n{exc}\n\n"
                "可编辑该步骤改选文件/列，或删除该步骤。",
            )
            return
        payload["step_id"] = sid
        try:
            self._store.resolve_payload(step, payload, self._adapter)
        except StepInvalid as exc:
            QMessageBox.warning(self, "刷新快照失败", str(exc))
            return
        src = payload.get("source") if isinstance(payload.get("source"), dict) else {}
        step["csv_id"] = str(src.get("csv_id") or step.get("csv_id") or "")
        step["csv_name"] = str(src.get("csv_name") or step.get("csv_name") or "")
        step["column_name"] = str(src.get("column_name") or "")
        if src.get("column_index") is not None:
            try:
                step["column_index"] = int(src["column_index"])
            except (TypeError, ValueError):
                pass
        step["snapshot"] = self._store.snapshot_meta(payload)
        self._draft_snapshots[sid] = payload
        self._refresh_steps_table()
        self._set_msg(
            f"已按公共库当前文件刷新第 {idx + 1} 步快照（{step['snapshot'].get('count', 0)} 个值；保存后生效）"
        )

    def _move_step(self, idx: int, delta: int) -> None:
        j = idx + delta
        if not (0 <= idx < len(self._steps) and 0 <= j < len(self._steps)):
            return
        self._steps[idx], self._steps[j] = self._steps[j], self._steps[idx]
        self._refresh_steps_table()
        self._set_msg("已调整步骤顺序（尚未保存）")

    # ---------------- 公共 CSV 文件库 ----------------
    def _refresh_csv_table(self) -> None:
        items = self._store.library()
        needle = self.ed_search.text().strip().lower()
        shown = [
            it for it in items
            if not needle or needle in str(it.get("name") or "").lower()
        ]
        self._updating = True
        self.tbl_csv.setRowCount(len(shown))
        for row, it in enumerate(shown):
            iid = str(it.get("id") or "")
            name_item = QTableWidgetItem(str(it.get("name") or ""))
            name_item.setToolTip(
                f"导入时间：{it.get('imported_at', '')}\n"
                f"{it.get('rows', 0)} 行 / {it.get('columns', 0)} 列\n"
                f"托管文件：{it.get('file', '')}"
            )
            self.tbl_csv.setItem(row, 0, name_item)
            for col, text in (
                (1, str(it.get("rows", 0))),
                (2, str(it.get("encoding", ""))),
                (3, _delim_label(str(it.get("delimiter", ",")))),
                (4, "有" if it.get("has_header", True) else "无"),
            ):
                cell = QTableWidgetItem(text)
                cell.setTextAlignment(Qt.AlignCenter)
                self.tbl_csv.setItem(row, col, cell)
            refs = self._store.references(iid)
            ref_cell = QTableWidgetItem(f"{len(refs)} 步" if refs else "—")
            ref_cell.setTextAlignment(Qt.AlignCenter)
            if refs:
                ref_cell.setToolTip(
                    f"有 {len(refs)} 个步骤保存时从该文件提取了列快照。\n"
                    "步骤求值使用各自快照：删除/替换该文件不影响这些步骤。"
                )
            self.tbl_csv.setItem(row, 5, ref_cell)

            ops = QWidget()
            ol = QHBoxLayout(ops)
            ol.setContentsMargins(2, 0, 2, 0)
            ol.setSpacing(3)
            b_prev = QPushButton("预览")
            b_prev.setFixedHeight(24)
            b_prev.clicked.connect(lambda _=False, x=iid: self._preview_csv(x))
            b_del = QPushButton("删除")
            b_del.setFixedHeight(24)
            b_del.clicked.connect(lambda _=False, x=iid: self._delete_csv(x))
            for b in (b_prev, b_del):
                ol.addWidget(b)
            self.tbl_csv.setCellWidget(row, 6, ops)
        self._updating = False
        suffix = f" · 显示 {len(shown)}" if needle else ""
        self.lb_csv_count.setText(f"{len(items)} 个文件{suffix}")

    def _delete_csv(self, item_id: str) -> None:
        item = self._store.item(item_id)
        if item is None:
            self._refresh_csv_table()
            return
        refs = self._store.references(item_id)
        lines: list[str] = []
        for ref in refs:
            tlabel = str(ref.get("target_label") or target_label(ref.get("target") or ""))
            rule = OP_LABELS.get(ref["op"], ref["op"])
            stop = "" if ref["enabled"] else "（已停用）"
            col = str(ref.get("column_name") or "").strip()
            col_txt = f" · 列「{col}」" if col else ""
            lines.append(
                f"· {tlabel} 第 {ref['step_no']} 步（{rule}{col_txt}）{stop}"
            )
        if refs:
            shown = "\n".join(lines[:12]) + ("\n…" if len(lines) > 12 else "")
            body = (
                f"公共 CSV 文件库中的「{item.get('name', '')}」是以下 {len(refs)} 个步骤的"
                f"来源（这些步骤使用各自保存的列快照）：\n"
                f"{shown}\n\n"
                "删除文件不影响已保存步骤（仍按各自列快照筛选），但删除后不可恢复；"
                "仅影响后续新增步骤与对这些步骤点【刷新】。"
            )
        else:
            body = (
                f"公共 CSV 文件库中的「{item.get('name', '')}」没有步骤快照取自它，"
                "删除后不可恢复（需要重新导入）。"
            )
        ret = QMessageBox.question(
            self, "删除公共 CSV 文件", body + "\n\n确定删除吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if ret != QMessageBox.Yes:
            return
        self._store.delete_csv(item_id)
        tail = (
            f"不影响已保存步骤（{len(refs)} 个步骤的快照来源已不存于公共库）"
            if refs else "无步骤快照取自它"
        )
        self._set_msg(f"已删除 {item.get('name', '')} · {tail}")
        self._refresh_csv_table()
        self._refresh_steps_table()

    def _preview_csv(self, item_id: str) -> None:
        try:
            item, cfg, table = self._store.preview_table(item_id, None)
        except StepInvalid as exc:
            QMessageBox.warning(self, "预览失败", str(exc))
            return
        lines = [
            f"文件名：{item.get('name', '')}",
            f"编码：{table.encoding} · 分隔符：{_delim_label(table.delimiter)} · "
            f"{'含标题行' if table.has_header else '无标题行'}",
            f"数据行：{len(table.rows)} · 列数：{table.column_count}",
            "",
            "列：" + " | ".join(table.columns),
            "",
        ]
        for i, row in enumerate(table.rows[:50], 1):
            lines.append(f"{i:>3}. " + " | ".join(row))
        if len(table.rows) > 50:
            lines.append(f"…（其余 {len(table.rows) - 50} 行未显示）")
        TextPreviewDialog(self, f"预览 — {item.get('name', '')}", "\n".join(lines)).exec()

    # ---------------- 保存 / 关闭 ----------------
    def _save(self) -> None:
        chain = self._draft_chain()
        try:
            saved = self._store.save_chain(
                self._target, chain, snapshots=self._draft_snapshots
            )
        except (OSError, StepInvalid, CsvError) as exc:
            QMessageBox.warning(self, "保存失败", str(exc))
            return
        self._steps = copy.deepcopy(saved.get("steps") or [])
        self._draft_snapshots.clear()
        self._saved_ok = True
        log.info(
            "策略筛选面板保存 · target=%s · enabled=%s · %d 步",
            self._target, saved.get("enabled"), len(self._steps),
        )
        self.saved.emit()
        self.accept()

    def reject(self) -> None:  # noqa: D401
        if self._saved_ok or not self._is_dirty():
            super().reject()
            return
        ret = QMessageBox.question(
            self, "放弃修改", "有尚未保存的修改，确定放弃并关闭吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if ret == QMessageBox.Yes:
            super().reject()

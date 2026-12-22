"""报告期管理页的「新建 / 编辑档案」弹窗（docs/42 P0 §3.5.5 + docs/44 §3.5）。

规则（全部同步执行，读本地小表毫秒级，不引入后台线程）：

* 报告期只读（来自左侧选中期次）；股票在新建时可选（可输入过滤），已存在档案时
  询问是否打开编辑；打开已有档案后股票锁定；
* 结论 / 标签（预置 4 个 chip + 自定义）/ 备注（≤2000 字）/ 研报要点（≤1000 字，可空，
  计入「空档案不保存」判定；docs/45 P1-9）；
* 文件只登记本地路径（多选、不复制、同档同 path 跳过、不存在拒绝）；
  右键【纳入托管…】才复制进 ``data/report_files``（本次会话新建的副本记在
  ``_session_copies``，保存 / 放弃 / 失败时按引用计数回收）；
* 批量导入【批量导入…】：确认表（可改标题 / 类别 / 日期）→ ``source='import'``；
* 链接只存不访问（http/https 白名单、≤2048、同档同 URL 跳过）；粘贴分享文案时
  自动识别首个 http/https 链接并归一填回（``extract_urls``，docs/45 P1-10；
  不读剪贴板 = 不 import ``QApplication`` / ``QClipboard``，只看 ``ed_url`` 的文本变化）；
* 保存 = 一个事务（``PeriodArchiveStore.save_archive``）；空档案拒绝保存；
* 策略评估（docs/48 阶段一，仅人读结论 / 不改库结构）：池别 + P0 五项结论 + 期级口径，
  点【写入策略块】写入备注头部（≤400 字）并同步 ``策略:`` / ``V-`` 标签；
  期级口径行在保存时写入 ``period_memo``（≤500 字，保留原期级备注）；
* 数值评估（docs/48 阶段二，仅年报期）：【运行数值评估】在后台线程拉取 5 接口 × 3 个年报期
  并落 ``fact_fina_period`` / ``period_eval_item``（按需补齐申万行业分位到 ``stat_ind_median``），
  结果在只读面板展示 22 项；可勾选【评估后填入策略控件】把池别 + P0 五项填回表单，
  仍需【写入策略块】+【保存】才落到档案（自动路径永不产出 veto，阈值红旗只到待核）；
* 文件/链接行右键：打开 / 编辑标题与类别（类型）/ 纳入托管 / 取消托管 / 移除。
"""
from __future__ import annotations

import dataclasses
import os
from typing import Any, Iterable

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QThread, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core import report_period as rp
from core.applog import get_logger
from core.period_eval import T_TO_ITEM, is_fy
from core.period_import import ImportBundle, clip_text
from core.period_strategy import (
    MAX_ITEM_NOTE,
    P0_ITEMS,
    PARAM_SPECS,
    POOL_OPTIONS,
    STATUS_OPTIONS,
    build_params_line,
    build_strategy_block,
    merge_memo_strategy_block,
    merge_period_params,
    parse_params_text,
    parse_strategy_block,
    pool_from_tags,
    strip_strategy_block,
    sync_strategy_tags,
)
from ui.period_eval_worker import PeriodEvalWorker
from ui.period_import_worker import PeriodImportWorker
from core.period_archive import (
    CONCLUSION_UNCHECKED,
    CONCLUSIONS,
    DOC_TYPE_TEXT,
    DOC_TYPES,
    HOSTED_CONFIRM_BYTES,
    HOSTED_TIP_PREFIX,
    LINK_TYPE_TEXT,
    LINK_TYPES,
    MAX_MEMO,
    MAX_PERIOD_MEMO,
    MAX_TAG_LEN,
    MAX_TAGS,
    MAX_THESIS,
    MAX_TITLE,
    MAX_URL,
    OPEN_STATE_LABELS,
    PRESET_TAGS,
    SOURCE_IMPORT,
    STORAGE_HOSTED,
    STORAGE_LINKED,
    STORAGE_TEXT,
    ArchiveDetail,
    DuplicateHit,
    ImportSuggestion,
    PeriodArchiveError,
    PeriodArchiveStore,
    PeriodFile,
    PeriodLink,
    SaveResult,
    StockOption,
    clean_note,
    clean_pub_date,
    clean_title,
    default_link_title,
    entry_status,
    extract_urls,
    fmt_size,
    format_duplicate_note,
    make_file_entry,
    normalize_ext,
    resolve_open_target,
    suggest_import_entry,
    validate_url,
)
from ui.table_page import clip

log = get_logger("period_dialog")

MUTED = QColor("#9aa0a6")
WARN = QColor("#b06000")
BLUE = QColor("#1a73e8")


# ---------------------------------------------------------------- 打开外部资源
def open_local_path(path: str) -> tuple[bool, str]:
    """用系统默认程序打开本地文件；缺失/失败只提示不抛。"""
    text = str(path or "").strip()
    if not text or not os.path.exists(text):
        return False, f"文件不存在（可能已移动）：{text or '（空路径）'}"
    if not QDesktopServices.openUrl(QUrl.fromLocalFile(text)):
        return False, f"无法调用系统默认程序打开该文件：{os.path.basename(text)}"
    return True, f"已打开：{os.path.basename(text)}"


def open_external_url(url: str) -> tuple[bool, str]:
    """用默认浏览器打开链接；打开前再次做 scheme 白名单校验。"""
    try:
        clean = validate_url(url)
    except PeriodArchiveError as exc:
        return False, str(exc)
    if not QDesktopServices.openUrl(QUrl(clean)):
        return False, "无法调用默认浏览器打开该链接"
    return True, f"已打开链接：{clean}"


# ---------------------------------------------------------------- 表格模型
def _make_table(view: QTableView, columns: tuple[tuple[str, str, int], ...]) -> QTableView:
    view.setAlternatingRowColors(True)
    view.setSelectionBehavior(QAbstractItemView.SelectRows)
    view.setSelectionMode(QAbstractItemView.SingleSelection)
    view.setEditTriggers(QAbstractItemView.NoEditTriggers)
    view.setSortingEnabled(False)
    view.setWordWrap(False)
    view.setTextElideMode(Qt.ElideRight)
    view.verticalHeader().setVisible(False)
    view.verticalHeader().setDefaultSectionSize(26)
    header = view.horizontalHeader()
    header.setHighlightSections(False)
    header.setSectionResizeMode(QHeaderView.Interactive)
    header.setStretchLastSection(True)
    for i, (_k, _t, width) in enumerate(columns):
        view.setColumnWidth(i, width)
    return view


FILE_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("title", "标题", 170),
    ("doc_type", "类别", 80),
    ("size", "大小", 74),
    ("status", "状态", 66),
    ("storage", "存储", 52),
    ("path", "路径", 300),
)
LINK_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("title", "标题", 170),
    ("link_type", "类型", 80),
    ("url", "URL", 440),
)
#: 批量导入确认表列（文件名 / 标题 / 类别 / 日期 / 状态）
BATCH_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("name", "文件名", 160),
    ("title", "标题", 170),
    ("doc_type", "类别", 80),
    ("pub_date", "日期", 84),
    ("status", "状态", 92),
)
#: 批量导入确认表行状态（优先级：文件不存在 → 已登记·跳过 → 疑似其它期次 → 将添加）
BATCH_STATUS_ADD = "将添加"
BATCH_STATUS_DUP = "已登记·跳过"
BATCH_STATUS_MISSING = "文件不存在"
BATCH_STATUS_OTHER = "疑似其它期次"
BATCH_IMPORTABLE = (BATCH_STATUS_ADD, BATCH_STATUS_OTHER)


class _FileTableModel(QAbstractTableModel):
    """待保存文件表：6 列（含「存储」列与由 ``entry_status`` 派生的状态/tooltip）。"""

    def __init__(self) -> None:
        super().__init__()
        self._rows: list[PeriodFile] = []
        self._root: Any = None

    def set_rows(self, rows: list[PeriodFile], hosted_root: Any = None) -> None:
        """刷新行，并按 ``entry_status`` 回写每行 ``open_state/exists``。"""
        self.beginResetModel()
        self._root = hosted_root
        if hosted_root is not None:
            for f in rows:
                state, _label = entry_status(f, hosted_root)
                f.open_state = state
                f.exists = state != "missing"
        self._rows = list(rows)
        self.endResetModel()

    def row_at(self, row: int) -> PeriodFile | None:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(FILE_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return FILE_COLUMNS[section][1]
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        return None

    @staticmethod
    def _state_of(f: PeriodFile) -> str:
        return f.open_state or ("ok" if f.exists else "missing")

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        f = self._rows[index.row()]
        key = FILE_COLUMNS[index.column()][0]
        if role == Qt.DisplayRole:
            if key == "title":
                return f.title or "—"
            if key == "doc_type":
                return f.doc_type_label
            if key == "size":
                return fmt_size(f.size_bytes) if f.exists else "—"
            if key == "status":
                state = self._state_of(f)
                return OPEN_STATE_LABELS.get(state, state)
            if key == "storage":
                return STORAGE_TEXT.get(f.storage or STORAGE_LINKED, f.storage or "")
            if key == "path":
                return f.path
            return ""
        if role == Qt.TextAlignmentRole:
            if key in {"doc_type", "size", "status", "storage"}:
                return int(Qt.AlignCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            if key == "status":
                if self._state_of(f) != "ok":
                    return WARN
            if key == "storage":
                return BLUE if (f.storage or "") == STORAGE_HOSTED else MUTED
            if key == "path":
                return MUTED
            if key == "size" and not f.exists:
                return MUTED
        if role == Qt.ToolTipRole:
            bits = [f.path]
            if (f.storage or "") == STORAGE_HOSTED and f.hosted_rel:
                bits.append(f"托管副本：{HOSTED_TIP_PREFIX}/{f.hosted_rel}")
            if f.sha256:
                bits.append(f"SHA-256 {f.sha256[:12]}…")
            state = self._state_of(f)
            if state == "copy_missing":
                bits.append("托管副本缺失（打开时回退原文件）")
            elif state == "missing":
                bits.append("文件不存在（可能已移动；记录保留）")
            if f.exists:
                bits.append(f"大小 {fmt_size(f.size_bytes)} · 修改 {f.mtime or '—'}")
            if f.note:
                bits.append(f"说明：{f.note}")
            return "\n".join(bits)
        return None


class _LinkTableModel(QAbstractTableModel):
    def __init__(self) -> None:
        super().__init__()
        self._rows: list[PeriodLink] = []

    def set_rows(self, rows: list[PeriodLink]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def row_at(self, row: int) -> PeriodLink | None:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(LINK_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return LINK_COLUMNS[section][1]
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        l = self._rows[index.row()]
        key = LINK_COLUMNS[index.column()][0]
        if role == Qt.DisplayRole:
            if key == "title":
                return l.title or "—"
            if key == "link_type":
                return l.link_type_label
            if key == "url":
                return l.url
            return ""
        if role == Qt.TextAlignmentRole:
            if key == "link_type":
                return int(Qt.AlignCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            if key == "url":
                return MUTED
        if role == Qt.ToolTipRole:
            bits = [l.url]
            if l.note:
                bits.append(f"说明：{l.note}")
            return "\n".join(bits)
        return None


def _style_hint(lb: QLabel, text: str, kind: str = "hint", limit: int = 150) -> None:
    if lb.objectName() != kind:
        lb.setObjectName(kind)
        style = lb.style()
        if style is not None:
            style.unpolish(lb)
            style.polish(lb)
    lb.setText(clip(text, limit))
    lb.setToolTip(str(text))


# ---------------------------------------------------------------- 元信息小弹窗
class FileMetaDialog(QDialog):
    """编辑文件标题 / 类别 / 披露日期 / 说明（Path 不变）。"""

    def __init__(self, entry: PeriodFile, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("编辑文件信息")
        self.resize(500, 250)
        self.result_data: dict[str, Any] | None = None
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        form = QHBoxLayout()
        form.setSpacing(6)
        lb_title = QLabel("标题")
        lb_title.setObjectName("fieldLabel")
        form.addWidget(lb_title)
        self.ed_title = QLineEdit(entry.title)
        self.ed_title.setMaxLength(MAX_TITLE)
        self.ed_title.setMinimumWidth(300)
        form.addWidget(self.ed_title, 1)
        lb_type = QLabel("类别")
        lb_type.setObjectName("fieldLabel")
        form.addWidget(lb_type)
        self.cb_doc_type = QComboBox()
        for key, label in DOC_TYPES:
            self.cb_doc_type.addItem(label, key)
        self.cb_doc_type.setCurrentIndex(max(self.cb_doc_type.findData(entry.doc_type), 0))
        form.addWidget(self.cb_doc_type)
        root.addLayout(form)

        form2 = QHBoxLayout()
        form2.setSpacing(6)
        lb_pub = QLabel("披露日期")
        lb_pub.setObjectName("fieldLabel")
        form2.addWidget(lb_pub)
        self.ed_pub = QLineEdit(entry.pub_date)
        self.ed_pub.setPlaceholderText("YYYY-MM-DD（可空）")
        self.ed_pub.setMaxLength(10)
        self.ed_pub.setFixedWidth(120)
        form2.addWidget(self.ed_pub)
        lb_note = QLabel("说明")
        lb_note.setObjectName("fieldLabel")
        form2.addWidget(lb_note)
        self.ed_note = QLineEdit(entry.note)
        self.ed_note.setMaxLength(200)
        self.ed_note.setPlaceholderText("一句话说明（≤200 字，可空）")
        form2.addWidget(self.ed_note, 1)
        root.addLayout(form2)

        lb_path = QLabel(f"路径：{entry.path}")
        lb_path.setObjectName("hint")
        lb_path.setWordWrap(True)
        root.addWidget(lb_path)

        self.lb_hint = QLabel("")
        self.lb_hint.setObjectName("hint")
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        root.addWidget(self.lb_hint)
        root.addStretch(1)

        row = QHBoxLayout()
        row.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btn_ok = QPushButton("确定")
        btn_ok.setObjectName("primary")
        btn_ok.clicked.connect(self._on_ok)
        row.addWidget(btn_cancel)
        row.addWidget(btn_ok)
        root.addLayout(row)

    def _on_ok(self) -> None:
        try:
            title = clean_title(self.ed_title.text(), field_label="文件标题")
            if not title:
                raise PeriodArchiveError("标题不能为空")
            pub = clean_pub_date(self.ed_pub.text())
            note = clean_note(self.ed_note.text())
        except PeriodArchiveError as exc:
            _style_hint(self.lb_hint, str(exc), "errorHint")
            return
        self.result_data = {
            "title": title,
            "doc_type": self.cb_doc_type.currentData() or "other",
            "pub_date": pub,
            "note": note,
        }
        self.accept()


class BatchImportDialog(QDialog):
    """批量导入确认表（640×420）：5 列，可改标题 / 类别 / 日期；跳过行灰显。

    ``rows`` 每项：``{"path", "sug", "status", "ed_title", "cb_type", "ed_date"}``；
    跳过行（``文件不存在`` / ``已登记·跳过``）无编辑控件（对应值为 ``None``），
    可导出行（``将添加`` / ``疑似其它期次``）带编辑控件。点【确定添加】才 ``accept()``。
    """

    def __init__(
        self,
        paths: Iterable[str],
        ts_code: str,
        end_date: str,
        store: PeriodArchiveStore,
        existing_paths: Iterable[str] = (),
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("批量导入文件")
        self.resize(640, 420)
        self._ts_code = str(ts_code or "").strip()
        self._end_date = str(end_date or "").strip()
        self._entries: list[PeriodFile] = []
        self.rows: list[dict[str, Any]] = []

        existing = self._existing_keys(store, existing_paths)
        for raw in paths or ():
            text = str(raw or "").strip()
            if not text:
                continue
            sug = suggest_import_entry(text, self._ts_code, self._end_date)
            key = os.path.normcase(os.path.normpath(text))
            if not sug.exists:
                status = BATCH_STATUS_MISSING
            elif key in existing:
                status = BATCH_STATUS_DUP
            elif sug.other_period:
                status = BATCH_STATUS_OTHER
            else:
                status = BATCH_STATUS_ADD
            self.rows.append(
                {
                    "path": text,
                    "sug": sug,
                    "status": status,
                    "ed_title": None,
                    "cb_type": None,
                    "ed_date": None,
                }
            )

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)
        lb_head = QLabel(f"批量导入到 {self._ts_code} · {self._end_date}（确认后可改标题 / 类别 / 日期）")
        lb_head.setObjectName("hint")
        root.addWidget(lb_head)

        self.table = QTableWidget(len(self.rows), len(BATCH_COLUMNS))
        self.table.setHorizontalHeaderLabels([c[1] for c in BATCH_COLUMNS])
        _make_table(self.table, BATCH_COLUMNS)
        self._fill_rows()
        root.addWidget(self.table, 1)

        self.lb_hint = QLabel("")
        self.lb_hint.setObjectName("hint")
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        root.addWidget(self.lb_hint)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        self.btn_ok = QPushButton("确定添加")
        self.btn_ok.setObjectName("primary")
        self.btn_ok.clicked.connect(self._on_ok)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(self.btn_ok)
        root.addLayout(btn_row)

        n_ok = self.importable_count()
        self.btn_ok.setEnabled(n_ok > 0)
        if n_ok <= 0:
            self._set_hint("没有可导入的文件（均已登记或不存在）", "errorHint")
        else:
            self._set_hint(
                f"共 {len(self.rows)} 个文件：可添加 {n_ok} 个（可改标题 / 类别 / 日期后确定）",
                "hint",
            )

    # ---------------- 结果 ----------------
    def result_entries(self) -> list[PeriodFile]:
        """已确认的条目（``accept()`` 前为空）。"""
        return list(self._entries)

    def importable_count(self) -> int:
        """可导出行数（``将添加`` + ``疑似其它期次``）。"""
        return sum(1 for r in self.rows if r["status"] in BATCH_IMPORTABLE)

    def skipped_parts(self) -> list[str]:
        """跳过原因汇总：``["已登记 1", "不存在 1"]``（顺序固定）。"""
        dup = sum(1 for r in self.rows if r["status"] == BATCH_STATUS_DUP)
        missing = sum(1 for r in self.rows if r["status"] == BATCH_STATUS_MISSING)
        parts: list[str] = []
        if dup:
            parts.append(f"已登记 {dup}")
        if missing:
            parts.append(f"不存在 {missing}")
        return parts

    def other_period_count(self) -> int:
        """疑似其它期次（已含在可导出行里）的行数。"""
        return sum(1 for r in self.rows if r["status"] == BATCH_STATUS_OTHER)

    # ---------------- 内部 ----------------
    def _existing_keys(
        self, store: PeriodArchiveStore, existing_paths: Iterable[str]
    ) -> set[str]:
        """已登记路径键集合（本弹窗现有待保存条目 + 该档已落库文件）。"""
        keys: set[str] = set()
        for p in existing_paths or ():
            text = str(p or "").strip()
            if text:
                keys.add(os.path.normcase(os.path.normpath(text)))
        try:
            detail: ArchiveDetail | None = store.archive(self._ts_code, self._end_date)
        except Exception:  # noqa: BLE001 —— 读库异常按「无已登记」处理，不阻断确认表
            log.warning("批量导入读取已有档案失败", exc_info=True)
            detail = None
        if detail is not None:
            for f in detail.files:
                keys.add(os.path.normcase(os.path.normpath(f.path)))
        return keys

    def _set_hint(self, text: str, kind: str = "hint") -> None:
        limit = 150 if kind == "hint" else 170
        _style_hint(self.lb_hint, text, kind, limit)

    def _fill_rows(self) -> None:
        for r, row in enumerate(self.rows):
            importable = row["status"] in BATCH_IMPORTABLE
            sug: ImportSuggestion = row["sug"]
            entry = sug.entry
            base = os.path.basename(row["path"]) or row["path"]
            it_name = QTableWidgetItem(base)
            it_name.setToolTip(row["path"])
            if importable:
                default_title = entry.title if entry is not None else ""
                it_title = QTableWidgetItem(default_title)
                it_type = QTableWidgetItem(entry.doc_type_label if entry is not None else "")
                it_date = QTableWidgetItem("")
                ed_title = QLineEdit(default_title)
                ed_title.setMaxLength(MAX_TITLE)
                self.table.setCellWidget(r, 1, ed_title)
                cb_type = QComboBox()
                for key, label in DOC_TYPES:
                    cb_type.addItem(label, key)
                if entry is not None:
                    cb_type.setCurrentIndex(max(cb_type.findData(entry.doc_type), 0))
                self.table.setCellWidget(r, 2, cb_type)
                ed_date = QLineEdit("")
                ed_date.setMaxLength(10)
                ed_date.setPlaceholderText("YYYY-MM-DD（可空）")
                self.table.setCellWidget(r, 3, ed_date)
                row["ed_title"] = ed_title
                row["cb_type"] = cb_type
                row["ed_date"] = ed_date
                it_status = QTableWidgetItem(row["status"])
                if row["status"] == BATCH_STATUS_OTHER:
                    it_status.setForeground(WARN)
                    it_status.setToolTip(
                        f"文件名中的期次 {sug.guessed_end or '—'} 与本档案期次 "
                        f"{self._end_date} 不同（仍可导入）"
                    )
            else:
                it_title = QTableWidgetItem((entry.title if entry is not None else "") or "—")
                it_type = QTableWidgetItem(
                    (entry.doc_type_label if entry is not None else "") or "—"
                )
                it_date = QTableWidgetItem("")
                it_status = QTableWidgetItem(row["status"])
            self.table.setItem(r, 0, it_name)
            self.table.setItem(r, 1, it_title)
            self.table.setItem(r, 2, it_type)
            self.table.setItem(r, 3, it_date)
            self.table.setItem(r, 4, it_status)
            if not importable:
                for c in range(len(BATCH_COLUMNS)):
                    cell = self.table.item(r, c)
                    if cell is not None:
                        cell.setFlags(cell.flags() & ~Qt.ItemIsEnabled)
                        cell.setForeground(MUTED)

    def _on_ok(self) -> None:
        """校验全部可导出行（标题必填 / 日期可空但须合法）；通过后置条目并 accept。"""
        if self.importable_count() <= 0:
            self._set_hint("没有可导入的文件（均已登记或不存在）", "errorHint")
            return
        entries: list[PeriodFile] = []
        for i, row in enumerate(self.rows, 1):
            if row["status"] not in BATCH_IMPORTABLE:
                continue
            sug: ImportSuggestion = row["sug"]
            entry = sug.entry
            if entry is None:
                continue
            ed_title = row["ed_title"]
            cb_type = row["cb_type"]
            ed_date = row["ed_date"]
            raw_title = ed_title.text() if ed_title is not None else ""
            try:
                title = clean_title(raw_title, field_label="文件标题")
            except PeriodArchiveError as exc:
                self._set_hint(f"{exc}（第 {i} 行）", "errorHint")
                return
            if not title:
                self._set_hint(f"标题不能为空（第 {i} 行）", "errorHint")
                return
            try:
                pub = clean_pub_date(ed_date.text() if ed_date is not None else "")
            except PeriodArchiveError:
                self._set_hint(
                    f"日期格式无效（第 {i} 行，应为 YYYY-MM-DD，可留空）", "errorHint"
                )
                return
            doc_type = (
                str(cb_type.currentData() or "other")
                if cb_type is not None
                else (entry.doc_type or "other")
            )
            if doc_type not in DOC_TYPE_TEXT:
                self._set_hint(f"未知文件类别：{doc_type}（第 {i} 行）", "errorHint")
                return
            entries.append(
                dataclasses.replace(
                    entry,
                    title=title,
                    doc_type=doc_type,
                    pub_date=pub,
                    source=SOURCE_IMPORT,
                )
            )
        self._entries = entries
        self.accept()


class LinkMetaDialog(QDialog):
    """编辑链接标题 / 类型 / 发布日期 / 说明（URL 不变）。"""

    def __init__(self, entry: PeriodLink, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("编辑链接信息")
        self.resize(500, 250)
        self.result_data: dict[str, Any] | None = None
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        form = QHBoxLayout()
        form.setSpacing(6)
        lb_title = QLabel("标题")
        lb_title.setObjectName("fieldLabel")
        form.addWidget(lb_title)
        self.ed_title = QLineEdit(entry.title)
        self.ed_title.setMaxLength(MAX_TITLE)
        self.ed_title.setMinimumWidth(300)
        form.addWidget(self.ed_title, 1)
        lb_type = QLabel("类型")
        lb_type.setObjectName("fieldLabel")
        form.addWidget(lb_type)
        self.cb_link_type = QComboBox()
        for key, label in LINK_TYPES:
            self.cb_link_type.addItem(label, key)
        self.cb_link_type.setCurrentIndex(
            max(self.cb_link_type.findData(entry.link_type), 0)
        )
        form.addWidget(self.cb_link_type)
        root.addLayout(form)

        form2 = QHBoxLayout()
        form2.setSpacing(6)
        lb_pub = QLabel("发布日期")
        lb_pub.setObjectName("fieldLabel")
        form2.addWidget(lb_pub)
        self.ed_pub = QLineEdit(entry.pub_date)
        self.ed_pub.setPlaceholderText("YYYY-MM-DD（可空）")
        self.ed_pub.setMaxLength(10)
        self.ed_pub.setFixedWidth(120)
        form2.addWidget(self.ed_pub)
        lb_note = QLabel("说明")
        lb_note.setObjectName("fieldLabel")
        form2.addWidget(lb_note)
        self.ed_note = QLineEdit(entry.note)
        self.ed_note.setMaxLength(200)
        self.ed_note.setPlaceholderText("一句话说明（≤200 字，可空）")
        form2.addWidget(self.ed_note, 1)
        root.addLayout(form2)

        lb_url = QLabel(f"链接：{entry.url}")
        lb_url.setObjectName("hint")
        lb_url.setWordWrap(True)
        root.addWidget(lb_url)

        self.lb_hint = QLabel("")
        self.lb_hint.setObjectName("hint")
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        root.addWidget(self.lb_hint)
        root.addStretch(1)

        row = QHBoxLayout()
        row.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btn_ok = QPushButton("确定")
        btn_ok.setObjectName("primary")
        btn_ok.clicked.connect(self._on_ok)
        row.addWidget(btn_cancel)
        row.addWidget(btn_ok)
        root.addLayout(row)

    def _on_ok(self) -> None:
        try:
            title = clean_title(self.ed_title.text(), field_label="链接标题")
            if not title:
                raise PeriodArchiveError("标题不能为空")
            pub = clean_pub_date(self.ed_pub.text())
            note = clean_note(self.ed_note.text())
        except PeriodArchiveError as exc:
            _style_hint(self.lb_hint, str(exc), "errorHint")
            return
        self.result_data = {
            "title": title,
            "link_type": self.cb_link_type.currentData() or "other",
            "pub_date": pub,
            "note": note,
        }
        self.accept()


# ---------------------------------------------------------------- 主弹窗
class ArchiveDialog(QDialog):
    """新建 / 编辑档案（880×620）。保存成功置 ``saved=True`` 与 ``last_result``。"""

    def __init__(
        self,
        store: PeriodArchiveStore,
        end_date: str,
        ts_code: str = "",
        stocks: list[StockOption] | None = None,
        parent: QWidget | None = None,
        *,
        import_poster: Any = None,
    ) -> None:
        super().__init__(parent)
        self._store = store
        self.end_date = rp.to_iso(end_date)
        self.ts_code = ""
        self._stocks = list(stocks) if stocks is not None else store.stocks()
        self._name_by_code = {s.code: s.name for s in self._stocks}
        self._code_by_name: dict[str, str] = {}
        for s in self._stocks:
            if s.name and s.name not in self._code_by_name:
                self._code_by_name[s.name] = s.code
        self._brief = store.period_brief(self.end_date) or {
            "end_date": self.end_date, "kind_label": "", "deadline": "", "kind": "",
        }

        self.files: list[PeriodFile] = []
        self.links: list[PeriodLink] = []
        self.tags: list[str] = []
        self.tag_btns: dict[str, QPushButton] = {}
        self.last_result: SaveResult | None = None
        self.saved = False
        self._edit_mode = False
        self._loading = False
        self._force_close = False
        #: 链接输入框的上一文本（粘贴识别守卫，见 ``_on_url_text_changed``）
        self._url_prev = ""
        self._baseline: tuple = ()
        #: 本次会话新建的托管副本（相对路径）；保存 / 放弃 / 失败时按引用计数回收
        self._session_copies: list[str] = []
        # ---- 结构化导入（Tushare；只在新建时可用，后台线程抓取） ----
        self._import_poster = import_poster
        self._import_worker: PeriodImportWorker | None = None
        self._import_thread: QThread | None = None
        self._import_running = False
        self._import_cancel_requested = False
        self._close_after_import = False
        self._last_bundle: ImportBundle | None = None
        #: 上一次自动写入的备注 / 要点（再次导入时若用户未改动则覆盖，改过则追加）
        self._auto_memo = ""
        self._auto_thesis = ""
        self.last_import_stats: dict[str, Any] = {}
        # ---- 策略评估（docs/48 阶段一：仅人读结论；不改库结构） ----
        self._strategy_snapshot: tuple = ()
        self._params_applied = False
        self._period_params_target = ""
        # ---- 数值评估（docs/48 阶段二：后台线程取数 + 22 项落库；仅年报期） ----
        self._eval_worker: PeriodEvalWorker | None = None
        self._eval_thread: QThread | None = None
        self._eval_running = False
        self._eval_cancel_requested = False
        self._close_after_eval = False
        self.last_eval_result: dict[str, Any] | None = None

        # 880×700：加「研报要点」输入区（78px + 标签行）后保持与 B1 前等量的可见高度
        # （内容仍在 QScrollArea 内，小屏可滚动）
        self.resize(880, 700)
        self._build_ui()
        self._reset_strategy_ui()
        self._apply_import_ui()
        self._apply_eval_ui()
        # P1-10：粘贴分享文案 → 归一为首个链接（不读剪贴板，只看文本变化；信号在
        # lb_hint 建好之后连接，保证槽里可以安全用 _hint / _warn）
        self.ed_url.textChanged.connect(self._on_url_text_changed)
        self._refresh_all()
        if ts_code:
            self.load_archive(ts_code)
        else:
            self._baseline = self._state_key()
            self._set_window_title()

        sh = QShortcut(QKeySequence("Ctrl+Return"), self)
        sh.setContext(Qt.WindowShortcut)
        sh.activated.connect(self.save)
        sh2 = QShortcut(QKeySequence("Esc"), self)
        sh2.setContext(Qt.WindowShortcut)
        sh2.activated.connect(self.reject)

    # ---------------- UI 构建 ----------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        header = QFrame()
        header.setObjectName("panelAlt")
        h = QHBoxLayout(header)
        h.setContentsMargins(10, 6, 10, 6)
        h.setSpacing(8)

        lb_stock = QLabel("股票")
        lb_stock.setObjectName("fieldLabel")
        h.addWidget(lb_stock)
        self.cb_stock = QComboBox()
        self.cb_stock.setEditable(True)
        self.cb_stock.setInsertPolicy(QComboBox.NoInsert)
        self.cb_stock.setMinimumWidth(190)
        self.cb_stock.setToolTip(
            "输入代码（600519）或名称片段（茅台）过滤候选，↑↓ 回车确认；\n"
            "已存在档案的股票会询问是否打开编辑；默认只在册股票"
        )
        self.cb_stock.lineEdit().setPlaceholderText("输入代码 / 名称 过滤")
        self.cb_stock.blockSignals(True)
        for s in self._stocks:
            text = f"{s.code} {s.name}".strip()
            self.cb_stock.addItem(text, s.code)
        self.cb_stock.setCurrentIndex(-1)
        self.cb_stock.setEditText("")
        self.cb_stock.blockSignals(False)
        comp = self.cb_stock.completer()
        if comp is not None:
            comp.setCompletionMode(QCompleter.PopupCompletion)
            comp.setFilterMode(Qt.MatchContains)
            comp.setCaseSensitivity(Qt.CaseInsensitive)
            comp.setMaxVisibleItems(12)
        self.cb_stock.activated.connect(self._on_stock_picked)
        self.cb_stock.lineEdit().returnPressed.connect(self._on_stock_return)
        h.addWidget(self.cb_stock)

        h.addSpacing(14)
        lb_period = QLabel("报告期")
        lb_period.setObjectName("fieldLabel")
        h.addWidget(lb_period)
        deadline = self._brief.get("deadline") or "—"
        kind_label = self._brief.get("kind_label") or ""
        self.lb_period = QLabel(f"{self.end_date}（{kind_label} · 法定截止 {deadline}）")
        self.lb_period.setToolTip("报告期来自左侧选中期次，只读；要换期请关闭后重选")
        h.addWidget(self.lb_period)
        h.addStretch(1)
        root.addWidget(header)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        content = QWidget()
        cv = QVBoxLayout(content)
        cv.setContentsMargins(0, 0, 8, 0)
        cv.setSpacing(10)
        scroll.setWidget(content)
        root.addWidget(scroll, 1)

        # 结构化导入（Tushare）：仅新建档案时可用；点击后后台抓取并排版展示
        import_head = QHBoxLayout()
        import_head.setSpacing(8)
        lb_import = QLabel("结构化导入")
        lb_import.setObjectName("fieldLabel")
        lb_import.setFixedWidth(64)
        import_head.addWidget(lb_import)
        self.btn_import = QPushButton("自动导入结构化信息")
        self.btn_import.setToolTip(
            "从 Tushare 抓取披露日程 / 财务指标 / 利润表 / 资产负债表 / 现金流量表 / 分红 /\n"
            "盈利预测 / 公告 / 研报 / 机构调研 / 股东户数 / 十大股东（只读请求，不写库）；\n"
            "无权限或失败的来源自动跳过并标注，结果先预览再写入 备注 / 研报要点 / 链接"
        )
        self.btn_import.clicked.connect(self._on_import_clicked)
        import_head.addWidget(self.btn_import)
        self.lb_import_status = QLabel("尚未导入")
        self.lb_import_status.setObjectName("hint")
        self.lb_import_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_import_status.setMinimumWidth(1)
        import_head.addWidget(self.lb_import_status, 1)
        cv.addLayout(import_head)
        self.ed_import_preview = QPlainTextEdit()
        self.ed_import_preview.setReadOnly(True)
        self.ed_import_preview.setFixedHeight(150)
        self.ed_import_preview.setPlaceholderText("导入结果预览（按来源分节：状态 / 数据行）")
        self.ed_import_preview.setVisible(False)
        cv.addWidget(self.ed_import_preview)

        # 核对结论
        row_c = QHBoxLayout()
        row_c.setSpacing(8)
        lb_c = QLabel("核对结论")
        lb_c.setObjectName("fieldLabel")
        lb_c.setFixedWidth(64)
        row_c.addWidget(lb_c)
        self.cb_conclusion = QComboBox()
        for key, label in CONCLUSIONS:
            self.cb_conclusion.addItem(label, key)
        self.cb_conclusion.setCurrentIndex(0)
        self.cb_conclusion.setToolTip("未核 / 一致 / 有修订 / 存疑；默认未核")
        self.cb_conclusion.currentIndexChanged.connect(self._on_changed)
        row_c.addWidget(self.cb_conclusion)
        row_c.addStretch(1)
        cv.addLayout(row_c)

        # 策略评估（docs/48 阶段一：池别 + P0 五项结论 + 期级口径；只生成人读块，不改库结构）
        strat_head = QHBoxLayout()
        strat_head.setSpacing(8)
        lb_strat = QLabel("策略评估")
        lb_strat.setObjectName("fieldLabel")
        lb_strat.setFixedWidth(64)
        strat_head.addWidget(lb_strat)
        lb_pool = QLabel("池别")
        strat_head.addWidget(lb_pool)
        self.cb_strategy_pool = QComboBox()
        for key, label in POOL_OPTIONS:
            self.cb_strategy_pool.addItem(label, key)
        self.cb_strategy_pool.setToolTip(
            "策略评估池别（四选一）：核心池 / 观察池 / 剔除池 / 待核池；\n"
            "点【写入策略块】后同步标签（策略:核心池）与备注头部；不改核对结论语义"
        )
        self.cb_strategy_pool.currentIndexChanged.connect(self._on_strategy_changed)
        strat_head.addWidget(self.cb_strategy_pool)
        strat_head.addStretch(1)
        self.btn_strategy_apply = QPushButton("写入策略块")
        self.btn_strategy_apply.setToolTip(
            "把池别 + P0 五项结论写入备注头部（≤400 字）并同步策略标签；\n"
            "同时把期级口径写入期级备注（period_memo ≤500 字）；点【保存】后生效"
        )
        self.btn_strategy_apply.clicked.connect(self._on_strategy_apply)
        strat_head.addWidget(self.btn_strategy_apply)
        cv.addLayout(strat_head)

        strat_grid = QGridLayout()
        strat_grid.setHorizontalSpacing(6)
        strat_grid.setVerticalSpacing(4)
        strat_grid.setColumnStretch(2, 1)
        self._strategy_status: dict[str, QComboBox] = {}
        self._strategy_note: dict[str, QLineEdit] = {}
        for row_i, (code, label) in enumerate(P0_ITEMS):
            lb_item = QLabel(f"{code} {label}")
            lb_item.setToolTip("P0 否决候选（原文：真实性 / 受益权 / 融资风险）：阈值红旗只到「待核」，证据确证才「否决」")
            combo = QComboBox()
            for key, lab in STATUS_OPTIONS:
                combo.addItem(lab, key)
            combo.currentIndexChanged.connect(self._on_strategy_changed)
            ed_note = QLineEdit()
            ed_note.setMaxLength(MAX_ITEM_NOTE)
            ed_note.setPlaceholderText("一句话依据 / 关键数值（≤40 字）")
            ed_note.textChanged.connect(self._on_strategy_changed)
            strat_grid.addWidget(lb_item, row_i, 0)
            strat_grid.addWidget(combo, row_i, 1)
            strat_grid.addWidget(ed_note, row_i, 2)
            self._strategy_status[code] = combo
            self._strategy_note[code] = ed_note
        cv.addLayout(strat_grid)

        params_grid = QGridLayout()
        params_grid.setHorizontalSpacing(8)
        params_grid.setVerticalSpacing(4)
        self._param_combos: dict[str, QComboBox] = {}
        for i, (key, label, opts, default) in enumerate(PARAM_SPECS):
            cell = QHBoxLayout()
            cell.setSpacing(4)
            lb_param = QLabel(label)
            lb_param.setObjectName("hint")
            combo = QComboBox()
            for val, lab in opts:
                combo.addItem(lab, val)
            idx = combo.findData(default)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            combo.setToolTip("期级口径（整期共用；写入 period_memo 头部一行，≤500 字）")
            combo.currentIndexChanged.connect(self._on_strategy_changed)
            cell.addWidget(lb_param)
            cell.addWidget(combo)
            params_grid.addLayout(cell, i // 3, i % 3)
            self._param_combos[key] = combo
        cv.addLayout(params_grid)

        self.ed_strategy_preview = QPlainTextEdit()
        self.ed_strategy_preview.setReadOnly(True)
        self.ed_strategy_preview.setFixedHeight(86)
        self.ed_strategy_preview.setPlaceholderText("策略块预览（点【写入策略块】写入备注头部）")
        cv.addWidget(self.ed_strategy_preview)

        # 数值评估（docs/48 阶段二：仅年报期；后台线程取数 + 22 项落库）
        eval_head = QHBoxLayout()
        eval_head.setSpacing(8)
        lb_eval = QLabel("数值评估")
        lb_eval.setObjectName("fieldLabel")
        lb_eval.setFixedWidth(64)
        eval_head.addWidget(lb_eval)
        self.btn_eval = QPushButton("运行数值评估")
        self.btn_eval.clicked.connect(self._on_eval_clicked)
        eval_head.addWidget(self.btn_eval)
        self.cb_eval_fill = QCheckBox("评估后填入策略控件")
        self.cb_eval_fill.setChecked(True)
        self.cb_eval_fill.setToolTip(
            "评估完成后把池别 + P0 五项结论填入上方控件（不改备注 / 标签）；\n"
            "仍需点【写入策略块】并【保存】才会写入档案"
        )
        eval_head.addWidget(self.cb_eval_fill)
        self.lb_eval_status = QLabel("尚未评估")
        self.lb_eval_status.setObjectName("hint")
        self.lb_eval_status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_eval_status.setMinimumWidth(1)
        eval_head.addWidget(self.lb_eval_status, 1)
        cv.addLayout(eval_head)
        self.ed_eval_preview = QPlainTextEdit()
        self.ed_eval_preview.setReadOnly(True)
        self.ed_eval_preview.setFixedHeight(170)
        self.ed_eval_preview.setPlaceholderText(
            "数值评估结果（22 项：通过 / 未过 / 待核 / 不适用，仅年报期可用）"
        )
        self.ed_eval_preview.setVisible(False)
        cv.addWidget(self.ed_eval_preview)

        # 标签
        row_t = QHBoxLayout()
        row_t.setSpacing(6)
        lb_t = QLabel("标签")
        lb_t.setObjectName("fieldLabel")
        lb_t.setFixedWidth(64)
        row_t.addWidget(lb_t)
        self.tag_layout = QHBoxLayout()
        self.tag_layout.setSpacing(4)
        row_t.addLayout(self.tag_layout)
        self.ed_tag = QLineEdit()
        self.ed_tag.setMaxLength(MAX_TAG_LEN)
        self.ed_tag.setFixedWidth(104)
        self.ed_tag.setPlaceholderText("自定义标签")
        self.ed_tag.setToolTip(f"自定义标签（≤{MAX_TAG_LEN} 字，回车添加；最多 {MAX_TAGS} 个）")
        self.ed_tag.returnPressed.connect(self._on_add_tag)
        row_t.addWidget(self.ed_tag)
        self.btn_add_tag = QPushButton("添加")
        self.btn_add_tag.setToolTip("把自定义标签加入档案")
        self.btn_add_tag.clicked.connect(self._on_add_tag)
        row_t.addWidget(self.btn_add_tag)
        row_t.addStretch(1)
        cv.addLayout(row_t)

        # 备注
        memo_head = QHBoxLayout()
        lb_m = QLabel("备注")
        lb_m.setObjectName("fieldLabel")
        memo_head.addWidget(lb_m)
        memo_head.addStretch(1)
        self.lb_count = QLabel(f"0/{MAX_MEMO}")
        self.lb_count.setObjectName("hint")
        memo_head.addWidget(self.lb_count)
        cv.addLayout(memo_head)
        self.ed_memo = QPlainTextEdit()
        self.ed_memo.setPlaceholderText("核对要点 / 结论 / 后续待办（≤2000 字）")
        self.ed_memo.setFixedHeight(92)
        self.ed_memo.textChanged.connect(self._on_memo_changed)
        cv.addWidget(self.ed_memo)

        # 研报要点（docs/45 P1-9：单列 ≤1000 字，可空，计入「空档案不保存」判定）
        thesis_head = QHBoxLayout()
        self.lb_thesis = QLabel("研报要点")
        self.lb_thesis.setObjectName("fieldLabel")
        thesis_head.addWidget(self.lb_thesis)
        thesis_head.addStretch(1)
        self.lb_thesis_count = QLabel(f"0/{MAX_THESIS}")
        self.lb_thesis_count.setObjectName("hint")
        thesis_head.addWidget(self.lb_thesis_count)
        cv.addLayout(thesis_head)
        self.ed_thesis = QPlainTextEdit()
        self.ed_thesis.setPlaceholderText("研报核心观点 / 投资逻辑 / 目标价依据（≤1000 字）")
        self.ed_thesis.setFixedHeight(78)
        self.ed_thesis.textChanged.connect(self._on_thesis_changed)
        cv.addWidget(self.ed_thesis)

        # 文件区
        files_head = QHBoxLayout()
        self.lb_files = QLabel("文件（0）")
        self.lb_files.setObjectName("groupTitle")
        files_head.addWidget(self.lb_files)
        files_head.addStretch(1)
        self.btn_add_files = QPushButton("+ 添加文件…")
        self.btn_add_files.setToolTip("选择一个或多个本地文件：只登记路径与元信息，不复制、不改动磁盘文件")
        self.btn_add_files.clicked.connect(self._on_add_files_dialog)
        files_head.addWidget(self.btn_add_files)
        self.btn_batch_import = QPushButton("批量导入…")
        self.btn_batch_import.setToolTip(
            "批量导入多个本地文件：确认表可改标题 / 类别 / 日期，来源记为批量导入（保存后生效）"
        )
        self.btn_batch_import.clicked.connect(self._on_batch_import)
        files_head.addWidget(self.btn_batch_import)
        cv.addLayout(files_head)

        self.file_model = _FileTableModel()
        self.file_table = QTableView()
        _make_table(self.file_table, FILE_COLUMNS)
        self.file_table.setModel(self.file_model)
        self.file_table.setFixedHeight(138)
        self.file_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.file_table.customContextMenuRequested.connect(self._file_menu)
        self.file_table.doubleClicked.connect(self._on_file_double_clicked)
        cv.addWidget(self.file_table)

        # 链接区
        links_head = QHBoxLayout()
        self.lb_links = QLabel("链接（0）")
        self.lb_links.setObjectName("groupTitle")
        links_head.addWidget(self.lb_links)
        links_head.addStretch(1)
        cv.addLayout(links_head)

        self.link_model = _LinkTableModel()
        self.link_table = QTableView()
        _make_table(self.link_table, LINK_COLUMNS)
        self.link_table.setModel(self.link_model)
        self.link_table.setFixedHeight(110)
        self.link_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.link_table.customContextMenuRequested.connect(self._link_menu)
        self.link_table.doubleClicked.connect(self._on_link_double_clicked)
        cv.addWidget(self.link_table)

        add_link_row = QHBoxLayout()
        add_link_row.setSpacing(6)
        self.ed_url = QLineEdit()
        self.ed_url.setPlaceholderText("https://…（仅 http/https，只存不联网校验）")
        self.ed_url.setMaxLength(MAX_URL)
        self.ed_url.returnPressed.connect(self._on_add_link_clicked)
        add_link_row.addWidget(self.ed_url, 1)
        self.cb_link_type = QComboBox()
        for key, label in LINK_TYPES:
            self.cb_link_type.addItem(label, key)
        add_link_row.addWidget(self.cb_link_type)
        self.btn_add_link = QPushButton("添加链接")
        self.btn_add_link.setToolTip("添加链接到本次待保存列表（保存后落库）")
        self.btn_add_link.clicked.connect(self._on_add_link_clicked)
        add_link_row.addWidget(self.btn_add_link)
        cv.addLayout(add_link_row)

        self.lb_hint = QLabel("")
        self.lb_hint.setObjectName("hint")
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        root.addWidget(self.lb_hint)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_save = QPushButton("保存")
        self.btn_save.setObjectName("primary")
        self.btn_save.setToolTip("保存档案（Ctrl+Enter）· 文件仅登记路径、链接仅存地址")
        self.btn_save.clicked.connect(self.save)
        btn_row.addWidget(self.btn_cancel)
        btn_row.addWidget(self.btn_save)
        root.addLayout(btn_row)

    # ---------------- 提示 ----------------
    def _hint(self, text: str) -> None:
        _style_hint(self.lb_hint, text, "hint")

    def _warn(self, text: str) -> None:
        _style_hint(self.lb_hint, text, "warnHint", 170)

    def _error(self, text: str) -> None:
        _style_hint(self.lb_hint, text, "errorHint", 170)

    # ---------------- 策略评估（docs/48 阶段一：不改库，只写人读结论） ----------------
    def _collect_strategy_state(self) -> dict[str, Any]:
        """当前控件的策略状态 → ``{"pool": key, "items": {code: {"status","note"}}}``。"""
        pool = str(self.cb_strategy_pool.currentData() or "")
        items: dict[str, dict[str, str]] = {}
        for code, _label in P0_ITEMS:
            status = str(self._strategy_status[code].currentData() or "")
            note = self._strategy_note[code].text().strip()
            if status:
                items[code] = {"status": status, "note": note}
        return {"pool": pool, "items": items}

    def _collect_strategy_params(self) -> dict[str, str]:
        """当前控件的期级口径 → 参数字典。"""
        return {
            key: str(self._param_combos[key].currentData() or default)
            for key, _label, _opts, default in PARAM_SPECS
        }

    def _strategy_widget_key(self) -> tuple:
        """策略控件状态快照（用于 dirty 与「是否已写入」判定）。"""
        state = self._collect_strategy_state()
        params = self._collect_strategy_params()
        return (
            state["pool"],
            tuple(
                (
                    code,
                    state["items"].get(code, {}).get("status", ""),
                    state["items"].get(code, {}).get("note", ""),
                )
                for code, _label in P0_ITEMS
            ),
            tuple(sorted(params.items())),
        )

    def _refresh_strategy_preview(self) -> None:
        state = self._collect_strategy_state()
        block = build_strategy_block(self.end_date, state["pool"], state["items"])
        self.ed_strategy_preview.setPlainText(block or "（未填策略评估）")

    def _reset_strategy_ui(self) -> None:
        """新建态默认：池未设置 / 五项未评 / 口径默认；快照与控件一致。"""
        prev_loading = self._loading
        self._loading = True
        try:
            self.cb_strategy_pool.setCurrentIndex(0)
            for code, _label in P0_ITEMS:
                self._strategy_status[code].setCurrentIndex(0)
                self._strategy_note[code].clear()
            for key, _label, _opts, default in PARAM_SPECS:
                combo = self._param_combos[key]
                idx = combo.findData(default)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
        finally:
            self._loading = prev_loading
        self._strategy_snapshot = self._strategy_widget_key()
        self._params_applied = False
        self._refresh_strategy_preview()

    def _load_strategy_ui(self, detail: ArchiveDetail) -> None:
        """编辑态：从档案备注块 + 标签 + 期级备注恢复策略控件。"""
        state = parse_strategy_block(detail.memo)
        pool = state["pool"] or pool_from_tags(detail.tags)
        try:
            period_memo = self._store.memo_of(self.end_date)
        except Exception:  # noqa: BLE001 —— 读取期级备注失败退默认口径
            log.warning("读取期级备注失败，策略口径退回默认", exc_info=True)
            period_memo = ""
        params = parse_params_text(period_memo)
        prev_loading = self._loading
        self._loading = True
        try:
            idx = self.cb_strategy_pool.findData(pool)
            self.cb_strategy_pool.setCurrentIndex(idx if idx >= 0 else 0)
            for code, _label in P0_ITEMS:
                entry = state["items"].get(code) or {}
                s_idx = self._strategy_status[code].findData(entry.get("status", ""))
                self._strategy_status[code].setCurrentIndex(s_idx if s_idx >= 0 else 0)
                self._strategy_note[code].setText(str(entry.get("note") or "")[:MAX_ITEM_NOTE])
            for key, _label, _opts, default in PARAM_SPECS:
                combo = self._param_combos[key]
                idx = combo.findData(params.get(key, default))
                if idx >= 0:
                    combo.setCurrentIndex(idx)
        finally:
            self._loading = prev_loading
        self._strategy_snapshot = self._strategy_widget_key()
        self._params_applied = False
        self._refresh_strategy_preview()

    def _on_strategy_changed(self, *_args) -> None:
        if self._loading:
            return
        self._refresh_strategy_preview()
        self._on_changed()

    def _on_strategy_apply(self) -> bool:
        """把策略控件写入备注头部 + 策略标签 + 期级口径（只改表单；保存才落库）。"""
        if self._eval_running:
            self._error("正在运行数值评估，请等待完成或先取消评估")
            return False
        if self._import_running:
            self._error("正在导入结构化信息，请等待完成或先取消导入")
            return False
        state = self._collect_strategy_state()
        params = self._collect_strategy_params()
        block = build_strategy_block(self.end_date, state["pool"], state["items"])
        memo = self.ed_memo.toPlainText()
        new_memo, lost = merge_memo_strategy_block(memo, block)
        try:
            new_tags = sync_strategy_tags(self.tags, state["pool"], state["items"])
        except PeriodArchiveError as exc:
            self._error(str(exc))
            return False
        params_line = build_params_line(params)
        try:
            period_memo = self._store.memo_of(self.end_date)
        except Exception as exc:  # noqa: BLE001
            self._error(f"读取期级备注失败：{clip(str(exc), 40)}")
            return False
        new_period_memo, pm_lost = merge_period_params(period_memo, params_line)
        if pm_lost > 0:
            self._error(
                f"期级口径写入期级备注将超 {MAX_PERIOD_MEMO} 字（需再删 {pm_lost} 字），"
                "请先到报告期管理页精简期级备注"
            )
            return False
        self.ed_memo.blockSignals(True)
        self.ed_memo.setPlainText(new_memo)
        self.ed_memo.blockSignals(False)
        self.lb_count.setText(f"{len(new_memo)}/{MAX_MEMO}")
        self.tags = new_tags
        self._rebuild_tags()
        self._strategy_snapshot = self._strategy_widget_key()
        self._params_applied = True
        self._period_params_target = new_period_memo
        self._refresh_strategy_preview()
        self._on_changed()
        bits = [
            f"策略块 {len(block)} 字已置于备注头部"
            if block
            else "未填策略评估，已清除旧策略块"
        ]
        if lost > 0:
            bits.append(f"备注尾部截断 {lost} 字（≤{MAX_MEMO} 字）")
        text = "；".join(bits) + f"（备注 {len(new_memo)}/{MAX_MEMO}，保存后生效）"
        if lost > 0:
            self._warn(text)
        else:
            self._hint(text)
        return True

    # ---------------- 链接输入框：粘贴识别（P1-10） ----------------
    def _clear_url_input(self) -> None:
        """程序化清空 ``ed_url`` 并同步粘贴守卫的上一文本（不触发识别）。"""
        self.ed_url.blockSignals(True)
        self.ed_url.clear()
        self.ed_url.blockSignals(False)
        self._url_prev = ""

    def _on_url_text_changed(self, text: str) -> None:
        """从粘贴文本里识别首个 http/https 链接并归一填回（只看文本变化，不读剪贴板）。

        ``abs(长度差) <= 1`` 视为逐字键入 / 退格 → 不干预；识别不到链接 → 原样留在框里
        （点【添加链接】时照旧由 ``validate_url`` 报错）；识别到多个 → 只填第 1 个并告警。
        """
        prev, self._url_prev = self._url_prev, text
        if abs(len(text) - len(prev)) <= 1:
            return
        urls = extract_urls(text)
        if not urls:
            return
        first = urls[0]
        if first != text:
            self.ed_url.blockSignals(True)
            self.ed_url.setText(first)
            self.ed_url.blockSignals(False)
            self._url_prev = first
        if len(urls) > 1:
            self._warn(f"已从粘贴内容识别 {len(urls)} 个链接 · 只填入第 1 个（其余请逐个粘贴）")
        else:
            self._hint("已从粘贴内容识别链接 · 按回车或点【添加链接】加入")

    # ---------------- 股票 ----------------
    def _set_window_title(self) -> None:
        if self._edit_mode and self.ts_code:
            name = self._name_by_code.get(self.ts_code) or self._store.stock_name(self.ts_code) or ""
            prefix = "* " if self.is_dirty() else ""
            self.setWindowTitle(f"{prefix}编辑档案 · {self.ts_code} {name} · {self.end_date}".replace("  ", " "))
        else:
            prefix = "* " if self.is_dirty() else ""
            self.setWindowTitle(f"{prefix}新建档案 · {self.end_date}")

    def _code_from_combo(self) -> str:
        if self._edit_mode and self.ts_code:
            return self.ts_code
        text = self.cb_stock.currentText().strip()
        if not text:
            return ""
        idx = self.cb_stock.findText(text)
        if idx >= 0 and self.cb_stock.itemData(idx):
            return str(self.cb_stock.itemData(idx))
        if self.cb_stock.currentIndex() >= 0 and self.cb_stock.currentData():
            if text == self.cb_stock.itemText(self.cb_stock.currentIndex()):
                return str(self.cb_stock.currentData())
        token = text.split()[0]
        if token in self._name_by_code:
            return token
        if text in self._code_by_name:
            return self._code_by_name[text]
        return ""

    def _set_stock_display(self, code: str, name: str = "") -> None:
        name = name or self._name_by_code.get(code, "")
        text = f"{code} {name}".strip()
        self.cb_stock.blockSignals(True)
        idx = self.cb_stock.findData(code)
        if idx >= 0:
            self.cb_stock.setCurrentIndex(idx)
        else:
            self.cb_stock.addItem(text, code)
            self.cb_stock.setCurrentIndex(self.cb_stock.count() - 1)
        self.cb_stock.setEditText(text)
        self.cb_stock.blockSignals(False)

    def _reset_stock_selection(self) -> None:
        self.ts_code = ""
        self.cb_stock.blockSignals(True)
        self.cb_stock.setCurrentIndex(-1)
        self.cb_stock.setEditText("")
        self.cb_stock.blockSignals(False)

    def select_stock(self, code: str, confirm_existing: bool = True) -> bool:
        """编程入口：按代码选股；若该股本期已有档案则（可选）确认后打开编辑。"""
        code = str(code or "").strip()
        if not code or code not in self._name_by_code:
            self._error(f"股票代码不在 dim_stock（在册股）：{code or '（空）'}")
            return False
        if self._edit_mode:
            return self.ts_code == code
        existing = self._store.archive(code, self.end_date)
        if existing is not None and confirm_existing:
            ans = QMessageBox.question(
                self,
                "该股本期已有档案",
                f"{code} 在 {self.end_date} 已有档案，是否打开编辑？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if ans == QMessageBox.Yes:
                self.load_archive(code)
                return True
            self._reset_stock_selection()
            self._hint("该股本期已有档案 · 如需修改请从档案表双击编辑")
            return False
        self.ts_code = code
        self._set_stock_display(code)
        self._on_changed()
        return True

    def _on_stock_picked(self, index: int = -1) -> None:
        if self._loading:
            return
        code = ""
        if index is not None and index >= 0 and self.cb_stock.itemData(index):
            code = str(self.cb_stock.itemData(index))
        else:
            text = self.cb_stock.currentText().strip()
            if text in self._code_by_name:
                code = self._code_by_name[text]
            else:
                code = self._code_from_combo()
        if code:
            self.select_stock(code)

    def _on_stock_return(self) -> None:
        if self._loading or self._edit_mode:
            return
        code = self._code_from_combo()
        if code:
            self.select_stock(code)
        else:
            text = self.cb_stock.currentText().strip()
            if text:
                self._warn(f"未找到股票：{text}（输入代码或名称片段后从候选选择）")

    # ---------------- 载入 ----------------
    def load_archive(self, ts_code: str) -> bool:
        """载入已有档案进入编辑态；不存在返回 False。"""
        detail: ArchiveDetail | None = self._store.archive(ts_code, self.end_date)
        if detail is None:
            return False
        self._loading = True
        try:
            self._edit_mode = True
            self.ts_code = ts_code
            self.files = [dataclasses.replace(f) for f in detail.files]
            self.links = [dataclasses.replace(l) for l in detail.links]
            self.tags = list(detail.tags)
            idx = self.cb_conclusion.findData(detail.conclusion)
            self.cb_conclusion.setCurrentIndex(max(idx, 0))
            self.ed_memo.setPlainText(detail.memo)
            self.ed_thesis.setPlainText(detail.thesis or "")
            self._load_strategy_ui(detail)
            self._set_stock_display(ts_code, detail.name or self._store.stock_name(ts_code))
            self.cb_stock.setEnabled(False)
            self._clear_url_input()
            self._apply_import_ui()
            self._refresh_all()
            self._baseline = self._state_key()
            self._set_window_title()
            self._hint(
                f"正在编辑 {ts_code} · {self.end_date}：文件 {len(self.files)} · 链接 {len(self.links)}"
            )
        finally:
            self._loading = False
        return True

    # ---------------- 标签 / 备注 ----------------
    def _rebuild_tags(self) -> None:
        while self.tag_layout.count():
            item = self.tag_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self.tag_btns = {}
        ordered: list[str] = list(PRESET_TAGS) + [t for t in self.tags if t not in PRESET_TAGS]
        for tag in ordered:
            btn = QPushButton(tag)
            btn.setObjectName("chip")
            btn.setCheckable(True)
            btn.setChecked(tag in self.tags)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip("点击添加 / 移除标签" + ("" if tag in PRESET_TAGS else "（自定义）"))
            btn.clicked.connect(lambda checked, t=tag: self._toggle_tag(t, checked))
            self.tag_layout.addWidget(btn)
            self.tag_btns[tag] = btn

    def _toggle_tag(self, tag: str, checked: bool) -> None:
        if checked:
            if tag not in self.tags:
                if len(self.tags) >= MAX_TAGS:
                    self._error(f"标签最多 {MAX_TAGS} 个")
                    self._rebuild_tags()
                    return
                self.tags.append(tag)
        else:
            if tag in self.tags:
                self.tags.remove(tag)
        self._rebuild_tags()
        self._on_changed()

    def _on_add_tag(self) -> None:
        text = self.ed_tag.text().strip().replace(",", "").replace("，", "")
        if not text:
            return
        if len(text) > MAX_TAG_LEN:
            self._error(f"标签过长（单标签 ≤{MAX_TAG_LEN} 字）")
            return
        if text in self.tags:
            self.ed_tag.clear()
            self._hint(f"标签已存在：{text}")
            return
        if len(self.tags) >= MAX_TAGS:
            self._error(f"标签最多 {MAX_TAGS} 个")
            return
        self.tags.append(text)
        self.ed_tag.clear()
        self._rebuild_tags()
        self._on_changed()

    def _on_memo_changed(self) -> None:
        text = self.ed_memo.toPlainText()
        if len(text) > MAX_MEMO:
            cursor = self.ed_memo.textCursor()
            pos = cursor.position()
            self.ed_memo.blockSignals(True)
            self.ed_memo.setPlainText(text[:MAX_MEMO])
            cursor = self.ed_memo.textCursor()
            cursor.setPosition(min(pos, MAX_MEMO))
            self.ed_memo.setTextCursor(cursor)
            self.ed_memo.blockSignals(False)
            self._warn(f"备注最多 {MAX_MEMO} 字（超出部分已截断）")
            text = text[:MAX_MEMO]
        self.lb_count.setText(f"{len(text)}/{MAX_MEMO}")
        if not self._loading:
            self._on_changed()

    def _on_thesis_changed(self) -> None:
        """研报要点：超 ``MAX_THESIS`` 截断并 ``#warnHint``；更新右端计数。"""
        text = self.ed_thesis.toPlainText()
        if len(text) > MAX_THESIS:
            cursor = self.ed_thesis.textCursor()
            pos = cursor.position()
            self.ed_thesis.blockSignals(True)
            self.ed_thesis.setPlainText(text[:MAX_THESIS])
            cursor = self.ed_thesis.textCursor()
            cursor.setPosition(min(pos, MAX_THESIS))
            self.ed_thesis.setTextCursor(cursor)
            self.ed_thesis.blockSignals(False)
            self._warn(f"研报要点最多 {MAX_THESIS} 字（超出部分已截断）")
            text = text[:MAX_THESIS]
        self.lb_thesis_count.setText(f"{len(text)}/{MAX_THESIS}")
        if not self._loading:
            self._on_changed()

    # ---------------- 行刷新 ----------------
    def _refresh_all(self) -> None:
        self._rebuild_tags()
        self._refresh_files()
        self._refresh_links()
        self.lb_count.setText(f"{len(self.ed_memo.toPlainText())}/{MAX_MEMO}")
        self.lb_thesis_count.setText(f"{len(self.ed_thesis.toPlainText())}/{MAX_THESIS}")
        self._refresh_strategy_preview()

    def _refresh_files(self) -> None:
        for f in self.files:
            state, _label = entry_status(f, self._store.hosted_root)
            f.open_state = state
            f.exists = state != "missing"
        self.file_model.set_rows(self.files, self._store.hosted_root)
        self.lb_files.setText(f"文件（{len(self.files)}）")

    def _refresh_links(self) -> None:
        self.link_model.set_rows(self.links)
        self.lb_links.setText(f"链接（{len(self.links)}）")

    # ---------------- 状态 / dirty ----------------
    def _state_key(self) -> tuple:
        return (
            self.cb_conclusion.currentData() or CONCLUSION_UNCHECKED,
            tuple(self.tags),
            self.ed_memo.toPlainText(),
            self.ed_thesis.toPlainText(),
            tuple(
                (
                    f.path,
                    f.title,
                    f.doc_type,
                    f.pub_date,
                    f.note,
                    f.storage,
                    f.hosted_rel,
                    f.sha256,
                    f.source,
                )
                for f in self.files
            ),
            tuple((l.url, l.title, l.link_type, l.pub_date, l.note) for l in self.links),
            self._strategy_widget_key(),
        )

    def is_dirty(self) -> bool:
        return self._state_key() != self._baseline

    def _on_changed(self, *_args) -> None:
        if self._loading:
            return
        self._set_window_title()

    # ---------------- 添加 / 编辑 / 移除 文件 ----------------
    def _on_add_files_dialog(self) -> None:
        paths, _sel = QFileDialog.getOpenFileNames(
            self,
            "添加文件（仅登记路径，不复制）",
            "",
            "所有文件 (*.*)",
        )
        if paths:
            self.add_paths(paths)

    def add_paths(self, paths: list[str]) -> int:
        """添加本地文件到待保存列表；重复 / 不存在跳过并提示。返回成功添加数。

        成功加入且算得 ``sha256`` 的条目会查同内容命中（DB + 内存）：有命中时把
        P0 原提示文本后追加「；内容相同：…」并改用 ``#warnHint``；无命中时文案逐字不变。
        """
        added = 0
        dup = 0
        missing = 0
        missing_last = ""
        bad = ""
        added_entries: list[PeriodFile] = []
        seen = {os.path.normcase(os.path.normpath(f.path)) for f in self.files}
        for raw in paths or []:
            text = str(raw or "").strip()
            if not text:
                continue
            norm = os.path.normpath(os.path.abspath(text))
            if not os.path.exists(norm):
                missing += 1
                missing_last = norm
                continue
            try:
                entry = make_file_entry(norm)
            except PeriodArchiveError as exc:
                bad = str(exc)
                continue
            key = os.path.normcase(entry.path)
            if key in seen:
                dup += 1
                continue
            seen.add(key)
            self.files.append(entry)
            added_entries.append(entry)
            added += 1
        self._refresh_files()
        if added:
            self._on_changed()
        dup_note = self._duplicate_note_for(added_entries)
        if bad and not added and not dup and not missing:
            self._error(bad)
        elif dup or missing or bad:
            bits: list[str] = []
            if added:
                bits.append(f"已添加 {added} 个文件")
            if dup:
                bits.append(f"已跳过 {dup} 个：该期该股已登记过这个文件，已跳过")
            if missing:
                bits.append(f"已跳过 {missing} 个：文件不存在（可能已移动）")
            if bad:
                bits.append(bad)
            text_warn = "；".join(bits)
            if dup_note:
                self._warn(f"{text_warn}；{dup_note}")
            else:
                self._warn(text_warn)
            if missing_last:
                self.lb_hint.setToolTip(f"{self.lb_hint.toolTip()}\n{missing_last}".strip())
        elif added:
            text_hint = f"已添加 {added} 个文件（仅登记路径，不复制）"
            if dup_note:
                self._warn(f"{text_hint}；{dup_note}")
            else:
                self._hint(text_hint)
        return added

    def _duplicate_note_for(self, entries: Iterable[PeriodFile]) -> str:
        """若干新增条目的同内容提示（无命中 / 无可解析股票 / 无 sha → ``""``）。"""
        code = self.ts_code if self._edit_mode else self._code_from_combo()
        if not code:
            return ""
        notes: list[str] = []
        for entry in entries or ():
            sha = str(entry.sha256 or "").strip()
            if not sha:
                continue
            hits = self._dedup_hits(sha, exclude_path=entry.path)
            note = format_duplicate_note(hits)
            if note and note not in notes:
                notes.append(note)
        return "；".join(notes)

    def _dedup_hits(self, sha256: str, *, exclude_path: str = "") -> list[DuplicateHit]:
        """同内容命中：合并 store 查询（同档 + 跨档）与内存 ``self.files``（同档）。

        无股票代码时只查内存；同 path 去重只留一条；返回 ≤3 条（同档在前、跨档在后）。
        """
        sha = str(sha256 or "").strip().lower()
        if not sha:
            return []
        code = self.ts_code if self._edit_mode else self._code_from_combo()
        ex_key = ""
        if exclude_path:
            ex_key = os.path.normcase(os.path.normpath(exclude_path))
        hits: list[DuplicateHit] = []
        seen: set[str] = set()
        if code:
            try:
                found = self._store.find_same_content(
                    sha,
                    ts_code=code,
                    end_date=self.end_date,
                    exclude_paths=[exclude_path] if exclude_path else [],
                    limit=3,
                )
            except Exception:  # noqa: BLE001 —— 去重提示失败不影响登记/托管
                log.warning("查询同内容登记失败", exc_info=True)
                found = []
            for h in found:
                key = os.path.normcase(os.path.normpath(h.path)) if h.path else ""
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                hits.append(h)
        for f in self.files:
            if str(f.sha256 or "").lower() != sha:
                continue
            key = os.path.normcase(os.path.normpath(f.path))
            if ex_key and key == ex_key:
                continue
            if key in seen:
                continue
            seen.add(key)
            hits.append(
                DuplicateHit(
                    ts_code=code,
                    end_date=self.end_date,
                    title=f.title,
                    path=f.path,
                    scope="same",
                )
            )
            if len(hits) >= 3:
                break
        return hits[:3]

    def _on_file_double_clicked(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        self._edit_file(index.row())

    def _build_file_menu(self, row: int) -> QMenu:
        """构建文件行右键菜单（供自检直测）：打开 / 编辑标题与类别… / 纳入托管… / 取消托管… / 移除。"""
        entry = self.file_model.row_at(row) if row >= 0 else None
        has = entry is not None
        storage = (entry.storage or STORAGE_LINKED) if entry is not None else ""
        menu = QMenu(self)
        act_open = menu.addAction("打开")
        act_open.setEnabled(has)
        act_open.triggered.connect(lambda _c=False, r=row: self._open_file(r))
        act_edit = menu.addAction("编辑标题与类别…")
        act_edit.setEnabled(has)
        act_edit.triggered.connect(lambda _c=False, r=row: self._edit_file(r))
        act_host = menu.addAction("纳入托管…")
        act_host.setEnabled(has and storage == STORAGE_LINKED)
        act_host.triggered.connect(lambda _c=False, r=row: self.host_file(r))
        act_unhost = menu.addAction("取消托管…")
        act_unhost.setEnabled(has and storage == STORAGE_HOSTED)
        act_unhost.triggered.connect(lambda _c=False, r=row: self.unhost_file(r))
        act_rm = menu.addAction("移除")
        act_rm.setEnabled(has)
        act_rm.triggered.connect(lambda _c=False, r=row: self._remove_file(r))
        return menu

    def _file_menu(self, pos) -> None:
        idx = self.file_table.indexAt(pos)
        row = idx.row() if idx.isValid() else -1
        menu = self._build_file_menu(row)
        menu.exec(self.file_table.viewport().mapToGlobal(pos))

    def _open_file(self, row: int) -> bool:
        """打开文件条目：托管副本优先；副本缺失回退原文件并提示；全缺只提示。"""
        entry = self.file_model.row_at(row)
        if entry is None:
            return False
        target, state = resolve_open_target(entry, self._store.hosted_root)
        if state == "missing":
            ok, msg = open_local_path(entry.path)
            self._warn(msg)
            return False
        if state == "copy_missing":
            ok, msg = open_local_path(entry.path)
            if ok:
                self._warn(
                    f"托管副本缺失，已打开原文件：{os.path.basename(entry.path)}"
                )
                return True
            self._error(msg)
            return False
        ok, msg = open_local_path(target)
        if not ok:
            self._warn(msg)
            return False
        self._hint(msg)
        return True

    # ---------------- 托管 / 取消托管（P1-1） ----------------
    def _hosted_rels(self) -> set[str]:
        """当前待保存列表中仍以托管方式引用的副本相对路径集合。"""
        return {
            f.hosted_rel
            for f in self.files
            if f.storage == STORAGE_HOSTED and f.hosted_rel
        }

    def _reclaim_session_copies(self, keep_rels: set[str]) -> int:
        """回收本次会话新建且不再被引用的托管副本；返回实际删除数，**永不抛**。"""
        removed = 0
        keep = set(keep_rels or ())
        try:
            for rel in list(self._session_copies):
                if rel in keep:
                    continue
                try:
                    if self._store.hosted_ref_count(rel) > 0:
                        continue
                    if self._store.unlink_hosted(rel):
                        removed += 1
                except Exception:  # noqa: BLE001 —— 清理失败只记日志，不影响主流程
                    log.warning("回收会话托管副本失败：%s", rel, exc_info=True)
                    continue
                if rel in self._session_copies:
                    self._session_copies.remove(rel)
        except Exception:  # noqa: BLE001
            log.warning("回收会话托管副本异常", exc_info=True)
        return removed

    def host_file(self, row: int) -> bool:
        """把文件条目复制纳入托管（内存改值，保存后生效）；成功返回 True。"""
        entry = self.file_model.row_at(row)
        if entry is None:
            return False
        code = self.ts_code if self._edit_mode else self._code_from_combo()
        if not code:
            self._warn("请先选择股票（再纳入托管）")
            return False
        if entry.storage == STORAGE_HOSTED:
            return False
        if not os.path.isfile(entry.path):
            self._error(
                f"纳入托管失败：源文件不存在（可能已移动）：{os.path.basename(entry.path)}（原登记未改）"
            )
            return False
        base = os.path.basename(entry.path)
        try:
            size = os.path.getsize(entry.path)
        except OSError:
            size = max(0, int(entry.size_bytes or 0))
        if size > HOSTED_CONFIRM_BYTES:
            ans = QMessageBox.question(
                self,
                "文件较大",
                f"{base} 大小 {fmt_size(size)}，复制并计算 SHA-256 可能需要数秒，仍要纳入托管？\n"
                f"目标：{HOSTED_TIP_PREFIX}/{self.end_date}/",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                self._hint("已取消纳入托管")
                return False
        try:
            res = self._store.host_file(
                entry.path,
                code,
                self.end_date,
                doc_type=entry.doc_type,
                title=entry.title,
                ext=entry.ext,
            )
        except PeriodArchiveError as exc:
            self._error(f"纳入托管失败：{exc}（原登记未改）")
            return False
        except Exception as exc:  # noqa: BLE001 —— 槽函数异常不外抛给 Qt
            log.exception("纳入托管失败")
            self._error(f"纳入托管失败：{clip(str(exc), 60)}（原登记未改）")
            return False
        entry.storage = STORAGE_HOSTED
        entry.hosted_rel = res.hosted_rel
        entry.sha256 = res.sha256
        entry.ext = res.ext or entry.ext
        entry.size_bytes = entry.size_bytes or res.size_bytes
        entry.mtime = entry.mtime or res.mtime
        self._session_copies.append(res.hosted_rel)
        self._refresh_files()
        self._on_changed()
        hits = self._dedup_hits(entry.sha256, exclude_path=entry.path)
        if hits:
            self._warn(
                f"已纳入托管：{base}（保存后生效）；{format_duplicate_note(hits)}"
            )
        else:
            self._hint(f"已纳入托管：{base}（保存后生效）")
        return True

    def unhost_file(self, row: int) -> bool:
        """取消托管（内存改回链接；本次新建副本立即删，已落库副本保存后回收）。"""
        entry = self.file_model.row_at(row)
        if entry is None:
            return False
        if entry.storage != STORAGE_HOSTED:
            return False
        rel = str(entry.hosted_rel or "")
        ans = QMessageBox.question(
            self,
            "取消托管",
            f"取消托管将删除本应用复制的副本，文件改回仅登记路径（原文件不受影响）：\n"
            f"副本：{HOSTED_TIP_PREFIX}/{rel}\n"
            f"原文件：{entry.path}\n"
            f"（若其它档案仍引用同一副本则保留文件）此操作不可撤销",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if ans != QMessageBox.Yes:
            return False
        entry.storage = STORAGE_LINKED
        entry.hosted_rel = ""
        if rel and rel in self._session_copies:
            self._reclaim_session_copies(self._hosted_rels())
            self._hint("已取消托管（本次新建的副本已删；保存后生效，原文件不动）")
        else:
            self._hint("已取消托管（保存后回收副本；放弃编辑则不删）")
        self._refresh_files()
        self._on_changed()
        return True

    def _on_batch_import(self) -> int:
        """[批量导入…] 槽：多选文件 → 确认表 → 追加条目（source='import'），返回新增数。"""
        code = self._code_from_combo()
        if not code:
            self._warn("请先选择股票（再批量导入）")
            return 0
        paths, _sel = QFileDialog.getOpenFileNames(
            self,
            "批量导入文件（可多选）",
            "",
            "所有文件 (*.*)",
        )
        if not paths:
            return 0
        dlg = BatchImportDialog(
            paths,
            code,
            self.end_date,
            self._store,
            existing_paths=[f.path for f in self.files],
            parent=self,
        )
        if dlg.exec() != QDialog.Accepted:
            return 0
        entries = dlg.result_entries()
        if not entries:
            return 0
        self.files.extend(
            dataclasses.replace(e, source=SOURCE_IMPORT) for e in entries
        )
        n = len(entries)
        self._refresh_files()
        self._on_changed()
        skip_parts = dlg.skipped_parts()
        other = dlg.other_period_count()
        skipped_n = 0
        for part in skip_parts:
            tail = str(part).rsplit(" ", 1)[-1]
            if tail.isdigit():
                skipped_n += int(tail)
        if not skip_parts and other == 0:
            self._hint(f"已批量导入 {n} 个文件（保存后生效）")
        else:
            parts = list(skip_parts)
            if other:
                parts.append(f"疑似其它期次 {other}")
            self._warn(f"已批量导入 {n} 个；跳过 {skipped_n} 个：{'、'.join(parts)}")
        return n

    def _edit_file(self, row: int) -> bool:
        entry = self.file_model.row_at(row)
        if entry is None:
            return False
        dlg = FileMetaDialog(entry, self)
        if dlg.exec() != QDialog.Accepted or not dlg.result_data:
            return False
        data = dlg.result_data
        entry.title = data["title"]
        entry.doc_type = data["doc_type"]
        entry.pub_date = data["pub_date"]
        entry.note = data["note"]
        self._refresh_files()
        self._on_changed()
        self._hint("已更新文件信息（保存后生效）")
        return True

    def _remove_file(self, row: int) -> bool:
        if not (0 <= row < len(self.files)):
            return False
        entry = self.files.pop(row)
        self._refresh_files()
        self._on_changed()
        self._hint(f"已从待保存列表移除文件：{entry.title or os.path.basename(entry.path)}（保存后生效）")
        return True

    # ---------------- 添加 / 编辑 / 移除 链接 ----------------
    def _on_add_link_clicked(self) -> None:
        self.add_link()

    def add_link(
        self,
        url: str | None = None,
        link_type: str | None = None,
        *,
        title: str = "",
        pub_date: str = "",
        note: str = "",
    ) -> bool:
        """添加链接到待保存列表：http/https 白名单 + 长度 + 同档同 URL 跳过。"""
        from_input = url is None
        raw_url = self.ed_url.text() if from_input else str(url or "")
        if link_type is None:
            link_type = self.cb_link_type.currentData() or "other"
        try:
            clean = validate_url(raw_url)
        except PeriodArchiveError as exc:
            self._error(str(exc))
            return False
        if any(l.url == clean for l in self.links):
            self._warn("该期该股已登记过这个链接，已跳过")
            return False
        if link_type not in LINK_TYPE_TEXT:
            self._error(f"未知链接类型：{link_type}")
            return False
        try:
            clean_pub = clean_pub_date(pub_date)
            clean_note_text = clean_note(note)
            title_text = clean_title(
                title, field_label="链接标题", default=default_link_title(clean)
            )
        except PeriodArchiveError as exc:
            self._error(str(exc))
            return False
        self.links.append(
            PeriodLink(
                url=clean,
                title=title_text,
                link_type=str(link_type),
                pub_date=clean_pub,
                note=clean_note_text,
            )
        )
        if from_input:
            self._clear_url_input()
        self._refresh_links()
        self._on_changed()
        self._hint("已添加链接（只存地址，不联网校验）")
        return True

    def _on_link_double_clicked(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        self._edit_link(index.row())

    def _link_menu(self, pos) -> None:
        idx = self.link_table.indexAt(pos)
        row = idx.row() if idx.isValid() else -1
        menu = QMenu(self)
        act_open = menu.addAction("打开")
        act_open.setEnabled(row >= 0)
        act_open.triggered.connect(lambda _c=False, r=row: self._open_link(r))
        act_edit = menu.addAction("编辑标题与类型…")
        act_edit.setEnabled(row >= 0)
        act_edit.triggered.connect(lambda _c=False, r=row: self._edit_link(r))
        act_rm = menu.addAction("移除")
        act_rm.setEnabled(row >= 0)
        act_rm.triggered.connect(lambda _c=False, r=row: self._remove_link(r))
        menu.exec(self.link_table.viewport().mapToGlobal(pos))

    def _open_link(self, row: int) -> bool:
        entry = self.link_model.row_at(row)
        if entry is None:
            return False
        ok, msg = open_external_url(entry.url)
        if not ok:
            self._error(msg)
            return False
        self._hint(msg)
        return True

    def _edit_link(self, row: int) -> bool:
        entry = self.link_model.row_at(row)
        if entry is None:
            return False
        dlg = LinkMetaDialog(entry, self)
        if dlg.exec() != QDialog.Accepted or not dlg.result_data:
            return False
        data = dlg.result_data
        entry.title = data["title"]
        entry.link_type = data["link_type"]
        entry.pub_date = data["pub_date"]
        entry.note = data["note"]
        self._refresh_links()
        self._on_changed()
        self._hint("已更新链接信息（保存后生效）")
        return True

    def _remove_link(self, row: int) -> bool:
        if not (0 <= row < len(self.links)):
            return False
        entry = self.links.pop(row)
        self._refresh_links()
        self._on_changed()
        self._hint(f"已从待保存列表移除链接：{entry.title or entry.url}（保存后生效）")
        return True

    # ---------------- 结构化导入（Tushare；仅新建可用） ----------------
    def _apply_import_ui(self) -> None:
        """导入按钮三态：新建空闲「自动导入…」/ 运行中「取消导入」/ 编辑态禁用。"""
        if not hasattr(self, "btn_import"):
            return
        if self._import_running:
            if self._import_cancel_requested:
                self.btn_import.setText("取消中…")
                self.btn_import.setEnabled(False)
            else:
                self.btn_import.setText("取消导入")
                self.btn_import.setEnabled(True)
            self.btn_import.setToolTip("正在抓取结构化信息：点击请求取消（结果不写入）")
            return
        self.btn_import.setText("自动导入结构化信息")
        if self._edit_mode:
            self.btn_import.setEnabled(False)
            self.btn_import.setToolTip("自动导入只在新建档案时可用（编辑已有档案请手工补充）")
        elif self._eval_running:
            self.btn_import.setEnabled(False)
            self.btn_import.setToolTip("正在运行数值评估，完成或取消后再导入")
        else:
            self.btn_import.setEnabled(True)
            self.btn_import.setToolTip(
                "从 Tushare 抓取披露日程 / 财务指标 / 利润表 / 资产负债表 / 现金流量表 / 分红 /\n"
                "盈利预测 / 公告 / 研报 / 机构调研 / 股东户数 / 十大股东（只读请求，不写库）；\n"
                "无权限或失败的来源自动跳过并标注，结果先预览再写入 备注 / 研报要点 / 链接"
            )

    def _import_callback_is_current(self) -> bool:
        try:
            sender = self.sender()
        except Exception:  # noqa: BLE001
            sender = None
        if sender is None:
            return True
        return sender is self._import_worker

    def _on_import_clicked(self) -> bool:
        if self._eval_running:
            self._error("正在运行数值评估，请等待完成或先取消评估")
            return False
        if self._import_running:
            if self._import_cancel_requested:
                return False
            self._import_cancel_requested = True
            worker = self._import_worker
            if worker is not None:
                try:
                    worker.cancel()
                except Exception:  # noqa: BLE001
                    pass
            self._apply_import_ui()
            self._hint("正在取消导入…")
            return False
        if self._edit_mode:
            self._hint("自动导入只在新建档案时可用")
            return False
        code = self._code_from_combo()
        if not code:
            self._error("请先选择股票（输入代码或名称片段后从候选选择）")
            return False
        return self.start_import(code)

    def start_import(self, code: str = "") -> bool:
        """启动后台结构化导入（``code`` 为空则取当前股票框）。"""
        if self._import_running or self._eval_running:
            return False
        if self._edit_mode:
            self._hint("自动导入只在新建档案时可用")
            return False
        code = str(code or "").strip() or self._code_from_combo()
        if not code:
            self._error("请先选择股票（输入代码或名称片段后从候选选择）")
            return False
        self._import_running = True
        self._import_cancel_requested = False
        self._close_after_import = False
        self._apply_import_ui()
        self._apply_eval_ui()
        self.lb_import_status.setText(f"正在导入 {code} · {self.end_date}…")
        worker = PeriodImportWorker(code, self.end_date, poster=self._import_poster)
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_import_progress)
        worker.done.connect(self._on_import_done)
        worker.failed.connect(self._on_import_failed)
        worker.done.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._on_import_thread_finished)
        self._import_worker = worker
        self._import_thread = thread
        thread.start()
        log.info("开始结构化导入 · %s · %s", code, self.end_date)
        return True

    def _on_import_progress(self, payload) -> None:
        if not self._import_callback_is_current():
            return
        if isinstance(payload, dict):
            text = str(payload.get("text") or "")
        else:
            text = str(payload or "")
        if text:
            self.lb_import_status.setText(clip(text, 70))
            self.lb_import_status.setToolTip(text)
        if self._import_cancel_requested:
            self.lb_import_status.setText("正在取消导入…")

    def _on_import_done(self, bundle) -> None:
        if not self._import_callback_is_current():
            return
        self._import_running = False
        self._import_cancel_requested = False
        self._apply_import_ui()
        self._apply_eval_ui()
        if self._close_after_import:
            self._finish_close_after_import()
            return
        if not isinstance(bundle, ImportBundle):
            self._error("导入结果无效")
            return
        self.apply_import(bundle)

    def _on_import_failed(self, payload) -> None:
        if not self._import_callback_is_current():
            return
        self._import_running = False
        code = ""
        msg = ""
        if isinstance(payload, dict):
            code = str(payload.get("code") or "")
            msg = str(payload.get("message") or "")
        else:
            msg = str(payload or "")
        self._apply_import_ui()
        self._apply_eval_ui()
        if self._close_after_import:
            self._finish_close_after_import()
            return
        if code == "E04":
            text = msg or "已取消导入"
            self.lb_import_status.setText(text)
            self._hint(text)
        else:
            text = f"导入失败 · {msg or '未知错误'}"
            self.lb_import_status.setText(clip(text, 70))
            self.lb_import_status.setToolTip(text)
            self._error(text)
        self._import_cancel_requested = False

    def _on_import_thread_finished(self) -> None:
        thread = self.sender()
        if thread is not self._import_thread:
            return
        worker = self._import_worker
        self._import_thread = None
        self._import_worker = None
        try:
            if worker is not None:
                worker.deleteLater()
            if thread is not None:
                thread.deleteLater()
        except Exception:  # noqa: BLE001
            pass

    def apply_import(self, bundle: ImportBundle) -> dict[str, Any]:
        """把导入结果排版展示并写入表单（备注 / 研报要点 / 链接）。

        * 备注 / 要点：表单为空或与上次自动写入内容相同时覆盖，否则追加（超长截断）；
        * 链接：按 URL 去重后追加到待保存链接列表；
        * 只改表单，不落库（点【保存】才写入）。
        """
        self._last_bundle = bundle
        self.ed_import_preview.setPlainText(bundle.render())
        self.ed_import_preview.setVisible(True)
        added_links = 0
        for link in bundle.links:
            if any(l.url == link.url for l in self.links):
                continue
            try:
                clean = validate_url(link.url)
                clean_pub = clean_pub_date(link.pub_date)
                clean_note_text = clean_note(link.note)
                title_text = clean_title(
                    link.title, field_label="链接标题", default=default_link_title(clean)
                )
            except PeriodArchiveError:
                continue
            if any(l.url == clean for l in self.links):
                continue
            link_type = link.link_type if link.link_type in LINK_TYPE_TEXT else "other"
            self.links.append(
                PeriodLink(
                    url=clean,
                    title=title_text,
                    link_type=link_type,
                    pub_date=clean_pub,
                    note=clean_note_text,
                )
            )
            added_links += 1
        if added_links:
            self._refresh_links()
        memo_written = False
        if bundle.memo:
            cur_block, cur_rest = strip_strategy_block(self.ed_memo.toPlainText())
            cur = cur_rest.strip()
            if not cur or cur == self._auto_memo.strip():
                new_rest = clip_text(bundle.memo, MAX_MEMO)
            else:
                new_rest = clip_text(cur.rstrip() + "\n\n" + bundle.memo, MAX_MEMO)
            if cur_block:
                new_memo, _lost = merge_memo_strategy_block(new_rest, cur_block)
            else:
                new_memo = new_rest
            self.ed_memo.setPlainText(new_memo)
            self._auto_memo = bundle.memo
            memo_written = True
        thesis_written = False
        if bundle.thesis:
            cur_th = self.ed_thesis.toPlainText().strip()
            if not cur_th or cur_th == self._auto_thesis.strip():
                new_thesis = clip_text(bundle.thesis, MAX_THESIS)
            else:
                new_thesis = clip_text(cur_th.rstrip() + "\n\n" + bundle.thesis, MAX_THESIS)
            self.ed_thesis.setPlainText(new_thesis)
            self._auto_thesis = bundle.thesis
            thesis_written = True
        if added_links or memo_written or thesis_written:
            self._on_changed()
        writes: list[str] = []
        if memo_written:
            writes.append("备注")
        if thesis_written:
            writes.append("要点")
        if added_links:
            writes.append(f"链接 {added_links}")
        stats = {
            "memo_written": memo_written,
            "thesis_written": thesis_written,
            "links_added": added_links,
            "ok": bundle.ok_count,
            "empty": bundle.empty_count,
            "denied": bundle.denied_count,
            "error": bundle.error_count,
            "summary": bundle.summary_text(),
        }
        self.last_import_stats = stats
        head = f"导入完成：{bundle.summary_text()}"
        if writes:
            msg = f"{head}；已写入 {' / '.join(writes)}（保存后生效）"
        else:
            msg = f"{head}；无可写入内容"
        self.lb_import_status.setText(clip(msg, 70))
        self.lb_import_status.setToolTip(msg)
        if bundle.denied_count or bundle.error_count:
            self._warn(msg)
        elif writes:
            self._hint(msg)
        else:
            self._warn(msg)
        return stats

    def _request_close_after_import(self) -> None:
        if self._close_after_import:
            return
        self._close_after_import = True
        self._import_cancel_requested = True
        worker = self._import_worker
        if worker is not None:
            try:
                worker.cancel()
            except Exception:  # noqa: BLE001
                pass
        self._apply_import_ui()
        self._hint("正在取消导入，完成后关闭…")

    def _finish_close_after_import(self) -> None:
        self._close_after_import = False
        self._import_cancel_requested = False
        self._force_close = True
        self._reclaim_session_copies(set())
        super().reject()


    # ---------------- 数值评估（docs/48 阶段二：后台线程；仅年报期） ----------------
    def _eval_callback_is_current(self) -> bool:
        try:
            sender = self.sender()
        except Exception:  # noqa: BLE001
            sender = None
        if sender is None:
            return True
        return sender is self._eval_worker

    def _apply_eval_ui(self) -> None:
        """评估按钮三态：空闲年报期可用 / 运行中「取消评估」/ 非年报期或导入中禁用。"""
        if not hasattr(self, "btn_eval"):
            return
        if self._eval_running:
            if self._eval_cancel_requested:
                self.btn_eval.setText("取消中…")
                self.btn_eval.setEnabled(False)
            else:
                self.btn_eval.setText("取消评估")
                self.btn_eval.setEnabled(True)
            self.btn_eval.setToolTip("正在取数 / 计算行业分位 / 评估 22 项：点击请求取消（已完成部分保留）")
            return
        self.btn_eval.setText("运行数值评估")
        if not is_fy(self.end_date):
            self.btn_eval.setEnabled(False)
            self.btn_eval.setToolTip("数值评估只支持年报期（12-31）；非年报期 22 项均为不适用")
        elif self._import_running:
            self.btn_eval.setEnabled(False)
            self.btn_eval.setToolTip("正在导入结构化信息，完成或取消后再运行数值评估")
        else:
            self.btn_eval.setEnabled(True)
            self.btn_eval.setToolTip(
                "年报期可用：后台从 Tushare 取 5 接口 × 3 个年报期（只读请求）→ 落 fact_fina_period →\n"
                "按需补齐所属申万行业负债率分位 → 计算 22 项并落 period_eval_item；\n"
                "结果先预览，可填入策略控件（仍需【写入策略块】+【保存】才写入档案）"
            )

    def _on_eval_clicked(self) -> bool:
        if self._import_running:
            self._error("正在导入结构化信息，请等待完成或先取消导入")
            return False
        if self._eval_running:
            if self._eval_cancel_requested:
                return False
            self._eval_cancel_requested = True
            worker = self._eval_worker
            if worker is not None:
                try:
                    worker.cancel()
                except Exception:  # noqa: BLE001
                    pass
            self._apply_eval_ui()
            self._hint("正在取消评估…")
            return False
        if not is_fy(self.end_date):
            self._hint("数值评估只支持年报期（12-31）；非年报期 22 项均为不适用")
            return False
        code = self.ts_code if self._edit_mode else self._code_from_combo()
        if not code:
            self._error("请先选择股票（输入代码或名称片段后从候选选择）")
            return False
        return self.start_eval(code)

    def start_eval(self, code: str = "") -> bool:
        """启动后台数值评估（``code`` 为空则取当前股票 / 编辑态股票）。"""
        if self._eval_running or self._import_running:
            return False
        if not is_fy(self.end_date):
            self._hint("数值评估只支持年报期（12-31）；非年报期 22 项均为不适用")
            return False
        code = str(code or "").strip()
        if not code:
            code = self.ts_code if self._edit_mode else self._code_from_combo()
        if not code:
            self._error("请先选择股票（输入代码或名称片段后从候选选择）")
            return False
        self._eval_running = True
        self._eval_cancel_requested = False
        self._close_after_eval = False
        self._apply_eval_ui()
        self._apply_import_ui()
        self.lb_eval_status.setText(f"正在评估 {code} · {self.end_date}…")
        self.lb_eval_status.setToolTip("")
        worker = PeriodEvalWorker(
            self._store,
            code,
            self.end_date,
            poster=self._import_poster,
            params=self._collect_strategy_params(),
        )
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_eval_progress)
        worker.done.connect(self._on_eval_done)
        worker.failed.connect(self._on_eval_failed)
        worker.done.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(self._on_eval_thread_finished)
        self._eval_worker = worker
        self._eval_thread = thread
        thread.start()
        log.info("开始数值评估 · %s · %s", code, self.end_date)
        return True

    def _eval_progress_text(self, payload: Any) -> str:
        if not isinstance(payload, dict):
            return str(payload or "")
        phase = str(payload.get("phase") or "")
        done = payload.get("done")
        total = payload.get("total")
        end = str(payload.get("end_date") or "")
        if phase == "median":
            return f"行业分位补齐 {done}/{total} · {end}"
        api = str(payload.get("api") or "")
        if api:
            return f"取数 {done}/{total} · {end} {api}"
        return f"取数 {done}/{total} 完成"

    def _on_eval_progress(self, payload) -> None:
        if not self._eval_callback_is_current():
            return
        text = self._eval_progress_text(payload)
        if text:
            self.lb_eval_status.setText(clip(text, 70))
            self.lb_eval_status.setToolTip(text)
        if self._eval_cancel_requested:
            self.lb_eval_status.setText("正在取消评估…")

    def _on_eval_done(self, result) -> None:
        if not self._eval_callback_is_current():
            return
        self._eval_running = False
        self._eval_cancel_requested = False
        self._apply_eval_ui()
        self._apply_import_ui()
        if self._close_after_eval:
            self._finish_close_after_eval()
            return
        if not isinstance(result, dict) or not result.get("ok"):
            self._error("评估结果无效")
            return
        self.last_eval_result = result
        summary = str(result.get("summary") or "")
        self.ed_eval_preview.setPlainText(summary)
        self.ed_eval_preview.setVisible(True)
        head = summary.splitlines()[0] if summary else "数值评估完成"
        fill = False
        if self.cb_eval_fill.isChecked():
            fill = self._fill_strategy_from_eval(result)
        self.lb_eval_status.setText(clip(head, 70))
        self.lb_eval_status.setToolTip(head)
        errors = result.get("errors") or {}
        median = result.get("median") or {}
        med_bad = bool(median) and median.get("ok") is False
        msg = f"评估完成 · 池={result.get('pool_label') or ''}"
        if fill:
            msg += "；已填入策略控件（点【写入策略块】后保存生效）"
        elif self.cb_eval_fill.isChecked():
            msg += "；未找到可填入的 P0 项"
        if errors:
            msg += f"；取数降级 {len(errors)} 项（见预览）"
        if med_bad and median.get("error"):
            msg += f"；行业分位不可用（{clip(str(median.get('error')), 30)}）"
        if errors or med_bad:
            self._warn(msg)
        else:
            self._hint(msg)

    def _fill_strategy_from_eval(self, result: dict[str, Any]) -> bool:
        """把评估结果里的池别 + P0 五项填入策略控件（只改表单，不写备注 / 标签）。"""
        rows = result.get("items") or []
        by_code = {
            str(r.get("item_code") or ""): r for r in rows if isinstance(r, dict)
        }
        pool = str(result.get("pool") or "")
        filled = 0
        prev_loading = self._loading
        self._loading = True
        try:
            idx = self.cb_strategy_pool.findData(pool)
            if idx >= 0:
                self.cb_strategy_pool.setCurrentIndex(idx)
            for t_code, item_code in T_TO_ITEM.items():
                row = by_code.get(item_code)
                if row is None:
                    continue
                res = str(row.get("result") or "")
                status = {
                    "pass": "pass", "pending": "pending", "na": "na",
                    "fail": "pending", "veto": "veto",
                }.get(res, "")
                if not status:
                    continue
                combo = self._strategy_status.get(t_code)
                if combo is None:
                    continue
                s_idx = combo.findData(status)
                if s_idx < 0:
                    continue
                combo.setCurrentIndex(s_idx)
                note = str(row.get("result_reason") or "")[:MAX_ITEM_NOTE]
                self._strategy_note[t_code].setText(note)
                filled += 1
        finally:
            self._loading = prev_loading
        if filled:
            self._refresh_strategy_preview()
            self._on_changed()
        return filled > 0

    def _on_eval_failed(self, payload) -> None:
        if not self._eval_callback_is_current():
            return
        self._eval_running = False
        code = ""
        msg = ""
        if isinstance(payload, dict):
            code = str(payload.get("code") or "")
            msg = str(payload.get("message") or "")
        else:
            msg = str(payload or "")
        self._apply_eval_ui()
        self._apply_import_ui()
        if self._close_after_eval:
            self._finish_close_after_eval()
            return
        self._eval_cancel_requested = False
        if code == "E04":
            text = msg or "已取消评估"
            self.lb_eval_status.setText(text)
            self._hint(text)
        else:
            text = f"评估失败 · {msg or '未知错误'}"
            self.lb_eval_status.setText(clip(text, 70))
            self.lb_eval_status.setToolTip(text)
            self._error(text)

    def _on_eval_thread_finished(self) -> None:
        thread = self.sender()
        if thread is not self._eval_thread:
            return
        worker = self._eval_worker
        self._eval_thread = None
        self._eval_worker = None
        try:
            if worker is not None:
                worker.deleteLater()
            if thread is not None:
                thread.deleteLater()
        except Exception:  # noqa: BLE001
            pass

    def _request_close_after_eval(self) -> None:
        if self._close_after_eval:
            return
        self._close_after_eval = True
        self._eval_cancel_requested = True
        worker = self._eval_worker
        if worker is not None:
            try:
                worker.cancel()
            except Exception:  # noqa: BLE001
                pass
        self._apply_eval_ui()
        self._hint("正在取消数值评估，完成后关闭…")

    def _finish_close_after_eval(self) -> None:
        self._close_after_eval = False
        self._eval_cancel_requested = False
        self._force_close = True
        self._reclaim_session_copies(set())
        super().reject()

    # ---------------- 保存 / 取消 ----------------
    def save(self) -> bool:
        if self._eval_running:
            self._error("正在运行数值评估，请等待完成或先取消评估")
            return False
        if self._import_running:
            self._error("正在导入结构化信息，请等待完成或先取消导入")
            return False
        code = self._code_from_combo() if not self._edit_mode else self.ts_code
        if not code:
            self._error("请先选择股票（输入代码或名称片段后从候选选择）")
            return False
        conclusion = self.cb_conclusion.currentData() or CONCLUSION_UNCHECKED
        memo = self.ed_memo.toPlainText()
        thesis = self.ed_thesis.toPlainText()
        # 策略评估：控件有改动必须已写入表单（避免备注/标签与控件不一致）
        if self._strategy_snapshot != self._strategy_widget_key():
            self._error("策略评估有改动尚未写入（请先点【写入策略块】）")
            return False
        period_target: str | None = None
        if self._params_applied:
            try:
                existing_pm = self._store.memo_of(self.end_date)
                merged_pm, pm_lost = merge_period_params(
                    existing_pm, build_params_line(self._collect_strategy_params())
                )
            except PeriodArchiveError as exc:
                self._error(str(exc))
                return False
            except Exception as exc:  # noqa: BLE001
                log.exception("读取期级备注失败")
                self._error(f"读取期级备注失败：{clip(str(exc), 40)}")
                return False
            if pm_lost > 0:
                self._error(
                    f"期级口径写入期级备注将超 {MAX_PERIOD_MEMO} 字（需再删 {pm_lost} 字），"
                    "请先到报告期管理页精简期级备注"
                )
                return False
            period_target = merged_pm
        try:
            result = self._store.save_archive(
                code,
                self.end_date,
                conclusion=conclusion,
                tags=list(self.tags),
                memo=memo,
                thesis=thesis,
                files=self.files,
                links=self.links,
            )
        except PeriodArchiveError as exc:
            n = self._reclaim_session_copies(set())
            suffix = f"（已清理本次新复制的 {n} 份托管副本）" if n > 0 else ""
            self._error(f"{exc}{suffix}")
            return False
        except Exception as exc:  # noqa: BLE001 —— 槽函数异常不外抛给 Qt
            log.exception("保存报告期档案失败")
            n = self._reclaim_session_copies(set())
            suffix = f"（已清理本次新复制的 {n} 份托管副本）" if n > 0 else ""
            self._error(
                f"保存失败 · 数据库被占用，请稍后重试（{clip(str(exc), 30)}）{suffix}"
            )
            return False
        if period_target is not None:
            try:
                self._store.set_memo(self.end_date, period_target)
            except Exception:  # noqa: BLE001 —— 档案已保存；期级口径写入失败只记日志
                log.warning("写入期级口径失败 · %s", self.end_date, exc_info=True)
        self._reclaim_session_copies(self._hosted_rels())
        self.ts_code = code
        self.last_result = result
        self.saved = True
        self._edit_mode = True
        self._baseline = self._state_key()
        self._set_window_title()
        self.accept()
        return True

    def _abandon_confirm_text(self) -> str:
        """脏态放弃确认正文：有会话副本时用 C5（含将删副本数），否则保持 P0 原文。"""
        if self._session_copies:
            n = len(self._session_copies)
            try:
                # 只统计放弃后确实会被删掉的（已无任何登记引用的）会话副本
                n = sum(
                    1
                    for r in self._session_copies
                    if self._store.hosted_ref_count(r) == 0
                )
            except Exception:  # noqa: BLE001 —— 计数失败退化为会话副本总数
                n = len(self._session_copies)
            return (
                f"有未保存的修改，确定放弃并关闭？本次托管的 {n} 份副本将一并删除（原文件不受影响）"
            )
        return "有未保存的修改，确定放弃并关闭？"

    def reject(self) -> None:  # noqa: D401
        if self._eval_running:
            self._request_close_after_eval()
            return
        if self._import_running:
            self._request_close_after_import()
            return
        if not self._force_close and self.is_dirty():
            ans = QMessageBox.question(
                self,
                "放弃未保存的修改",
                self._abandon_confirm_text(),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                return
        self._reclaim_session_copies(set())
        self._force_close = True
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._eval_running:
            self._request_close_after_eval()
            event.ignore()
            return
        if self._import_running:
            self._request_close_after_import()
            event.ignore()
            return
        if not self._force_close and self.is_dirty():
            ans = QMessageBox.question(
                self,
                "放弃未保存的修改",
                self._abandon_confirm_text(),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ans != QMessageBox.Yes:
                event.ignore()
                return
            self._force_close = True
        self._reclaim_session_copies(set())
        super().closeEvent(event)

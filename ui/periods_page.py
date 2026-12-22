"""报告期管理页（docs/42 P0）：期次总览 + 数据集覆盖 + 股票 × 报告期 文件/链接/备注。

页面结构：顶栏 2 行（标题统计 / 筛选与操作）+ 横向主从（左：期次总览表；右：摘要条 +
工具行 + 5 个 Tab【股票档案】【数据集覆盖】【修订日志】【待办】【操作留痕】）+ 单行提示 +
固定页脚说明。

边界（docs/42 §2.4，docs/46 C1 更新）：
* 本页只写自家新表（``period_archive.PeriodArchiveStore``：4 张档案表，C3 再加 ``period_memo``）；
  对 ``dim_report_period`` / ``dim_stock`` **只读**、不写 ``dim_report_period.note``；
* C1（docs/46 P1-7）：右栏新增「本期写操作」一行——封存/重开、拉取/刷新股东户数、回填/刷新十大
  流通·十大股东（复用既有 ``HolderNumStore.set_frozen`` / 两个既有 worker，不直接写旧表 SQL）；
  写操作成功后才经 ``log_period_event`` 独立事务记 1 条留痕（``entity='period'``）；
* 不联网取数之外零网络：链接只存不访问，打开走系统默认浏览器；文件只登记路径、打开走系统默认程序；
* 档案写操作三处：弹窗【保存】、明细【移除】、档案【删除】；后两者二次确认；
  删除档案同时删除登记与磁盘文件（托管副本按引用计数回收、原文件仅删无其它档案引用者；
  共用路径保留），明细【移除】只删登记（托管副本按引用计数回收）；
* 结构化导入（Tushare，``core.period_import``）：新建档案弹窗【自动导入结构化信息】与
  工具行【批量建档…】（CSV 首列股票代码，默认自动导入）；只在用户显式触发时联网；
* B 组（docs/45）：B2 加第 4 个 Tab「待办」（纯派生）、B3 加第 5 个 Tab「操作留痕」
  （只读 ``period_item_log``；档案留痕与业务写同事务，期次写操作留痕在业务成功后独立写）。
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import Callable

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTabWidget,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from core import report_period as rp
from core.applog import get_logger
from core.period_archive import (
    CHECK_BAD,
    CHECK_CHANGED,
    CHECK_COPY_MISSING,
    CHECK_MISSING,
    CHECK_OK,
    CONCLUSION_LABELS,
    DATASET_FLOATHOLDERS,
    DATASET_HOLDERS,
    HOSTED_TIP_PREFIX,
    LINK_TYPE_TEXT,
    LOG_ACTION_LABELS,
    LOG_LIMIT,
    DOC_TYPE_TEXT,
    STORAGE_HOSTED,
    STORAGE_TEXT,
    ArchiveDetail,
    ArchiveRow,
    CheckItem,
    CheckReport,
    HolderStat,
    LogEntry,
    PeriodArchiveError,
    PeriodArchiveStore,
    PeriodOverview,
    PeriodRevision,
    StockOption,
    TagStat,
    TodoRow,
    check_label,
    deadline_text,
    entry_status,
    fmt_size,
    fmt_time_short,
    host_of,
    resolve_open_target,
    todo_of,
)
from ui.period_archive_dialog import ArchiveDialog, open_external_url, open_local_path
from ui.period_batch_dialog import BatchArchiveDialog
from ui.period_check_worker import PeriodCheckWorker
from ui.period_import_worker import PeriodBatchWorker
from ui.table_page import PageSplitter, TablePage, clip, friendly_error

log = get_logger("periods")

HINT_LIMIT = 140

#: 期次写操作的回填口径下拉中文（docs/46 §4.2；与 TOP10 侧 DATASET_LABELS 同口径）
WRITE_DS_LABELS: dict[str, str] = {
    DATASET_FLOATHOLDERS: "十大流通",
    DATASET_HOLDERS: "十大股东",
}

# 颜色（沿用两对话框色板：绿 / 蓝 / 琥珀 / 灰）
GREEN = QColor("#188038")
BLUE = QColor("#1a73e8")
AMBER = QColor("#b06000")
MUTED = QColor("#9aa0a6")
DARK = QColor("#202124")

HOLDER_COLORS = {
    "稳定": GREEN,
    "封存": BLUE,
    "采集": AMBER,
    "未拉取": MUTED,
}
TOP_COLORS = {
    "全市场": GREEN,
    "样本": AMBER,
    "未填": MUTED,
    "窗口外": MUTED,
    "未到期": MUTED,
}
CONCLUSION_COLORS = {
    "未核": MUTED,
    "一致": GREEN,
    "有修订": AMBER,
    "存疑": AMBER,
}

# ---------------------------------------------------------------- 列定义
PERIOD_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("end_date", "报告期", 96),
    ("kind", "类型", 64),
    ("holder", "股东户数", 72),
    ("float", "十大流通", 78),
    ("holders", "十大股东", 78),
    ("attach", "附件", 56),
)

ARCHIVE_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("code", "代码", 62),
    ("name", "名称", 76),
    ("conclusion", "结论", 56),
    ("files", "文件", 40),
    ("links", "链接", 40),
    ("memo", "备注摘要", 140),
    ("updated", "更新时间", 88),
)

DETAIL_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("kind", "类型", 48),
    ("type", "类别", 78),
    ("title", "标题", 180),
    ("pub_date", "日期", 82),
    ("status", "状态", 60),
    ("size", "大小 / 来源", 88),
)

COVERAGE_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("dataset", "数据集", 100),
    ("state", "状态", 64),
    ("coverage", "覆盖", 92),
    ("rows", "原始行数", 62),
    ("multi", "多公告", 52),
    ("dup", "修订/同名重复", 84),
    ("nulls", "空值只数", 58),
    ("max_ann", "最晚公告", 82),
    ("fetched", "最近操作", 92),
    ("pages", "页数", 42),
)

REVISION_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("seq", "序号", 44),
    ("ts_code", "代码", 62),
    ("old_ann_date", "旧公告日", 72),
    ("old_num", "旧户数", 64),
    ("new_ann_date", "新公告日", 72),
    ("new_num", "新户数", 64),
    ("kind", "类型", 64),
    ("detected_at", "发现时间", 118),
)

#: 待办 Tab（docs/45 P1-5）：跨期清单，6 列（末列吞余量）
TODO_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("end_date", "报告期", 88),
    ("kind", "类型", 54),
    ("fill", "待回填", 140),
    ("no_file", "待补附件", 60),
    ("unchecked", "待核对", 54),
    ("deadline", "期限", 130),
)

#: 操作留痕 Tab（docs/45 P1-6）：只读 5 列（固定 368 + 摘要吞余量 ≥ 190 → 558 ≤ 右栏 560）
LOG_COLUMNS: tuple[tuple[str, str, int], ...] = (
    ("at", "时间", 112),
    ("ts_code", "代码", 60),
    ("target", "对象", 140),
    ("action", "动作", 56),
    ("summary", "摘要", 190),
)

#: 留痕动作着色（docs/45 §4.2 + docs/46 §3.2）：写 → 绿 / 删与取消托管 → 琥珀 / 改 → 深灰
#: 期次：拉取 / 回填 = 写数据 → 绿；封存 / 重开 = 改期次状态 → 深灰
LOG_ACTION_COLORS: dict[str, QColor] = {
    "create": GREEN,
    "add": GREEN,
    "host": GREEN,
    "fetch": GREEN,
    "backfill": GREEN,
    "delete": AMBER,
    "remove": AMBER,
    "unhost": AMBER,
    "update": DARK,
    "freeze": DARK,
    "reopen": DARK,
}

#: 筛选下拉选项
STATUS_OPTIONS: tuple[tuple[str, str], ...] = (
    ("", "全部"),
    ("complete", "齐备"),
    ("gap", "有缺口"),
    ("archive", "有档案"),
)
KIND_OPTIONS: tuple[tuple[str, str], ...] = (
    ("", "全部"),
    ("Q1", "一季报"),
    ("H1", "半年报"),
    ("Q3", "三季报"),
    ("FY", "年报"),
    ("PARTIAL", "月度"),
)


# ---------------------------------------------------------------- 自定义表格
class EmptyTableView(QTableView):
    """无数据时在表体居中画一行占位文案（不依赖浮层 QLabel 定位）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.empty_text = ""

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        model = self.model()
        if model is not None and model.rowCount() == 0 and self.empty_text:
            painter = QPainter(self.viewport())
            try:
                painter.setPen(MUTED)
                rect = self.viewport().rect().adjusted(12, 0, -12, 0)
                painter.drawText(rect, int(Qt.AlignCenter | Qt.TextWordWrap), self.empty_text)
            finally:
                painter.end()


class KeyTableView(EmptyTableView):
    """回车 / Delete 快捷键外发（档案表 Enter 编辑 / Delete 删除；明细表 Enter 打开）。"""

    key_pressed = Signal(str)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        if key in (Qt.Key_Return, Qt.Key_Enter):
            self.key_pressed.emit("enter")
            event.accept()
            return
        if key == Qt.Key_Delete:
            self.key_pressed.emit("delete")
            event.accept()
            return
        super().keyPressEvent(event)


def _setup_table(view: QTableView, columns: tuple[tuple[str, str, int], ...]) -> None:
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
    for i, (_key, _label, width) in enumerate(columns):
        view.setColumnWidth(i, width)


# ---------------------------------------------------------------- 表格模型
class PeriodListModel(QAbstractTableModel):
    """左侧期次总览表：6 列，44 行量级，纯只读。"""

    def __init__(self) -> None:
        super().__init__()
        self._rows: list[PeriodOverview] = []

    def set_rows(self, rows: list[PeriodOverview]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def row_at(self, row: int) -> PeriodOverview | None:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(PERIOD_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return PERIOD_COLUMNS[section][1]
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        return None

    @staticmethod
    def _holder_tip(ov: PeriodOverview) -> str:
        h = ov.holder
        if h is None or h.raw_rows <= 0:
            return (
                f"{ov.end_date} · {ov.kind_label} · 股东户数尚未拉取\n"
                "到【股东变化】页 →【报告期管理】拉取该期"
            )
        run_id = "—" if h.run_id is None else str(h.run_id)
        return (
            f"{ov.end_date} · 股东户数 · {h.state_label}\n"
            f"原始 {h.raw_rows} 行 / {h.raw_codes} 只 · 有效 {h.valid_codes}（沪深 {h.valid_shsz}）\n"
            f"北交所 {h.bj_codes} · 空值 {h.null_codes} 只 · 多公告 {h.multi_codes} 只 · 修订 {h.revised_codes} 只\n"
            f"页数 {h.pages} · 最晚公告 {h.max_ann_date or '—'} · 最近拉取 {h.fetched_at or '—'} · 批次 #{run_id}"
        )

    @staticmethod
    def _top_tip(ov: PeriodOverview, stat, text: str, dataset_label: str) -> str:
        if stat is not None and stat.boards > 0:
            state = "全市场" if stat.is_full_market(ov.universe) else "样本"
            run_id = "—" if stat.run_id is None else str(stat.run_id)
            return (
                f"{ov.end_date} · {dataset_label} · {state}\n"
                f"覆盖 沪深 {stat.shsz_stocks} 只（北交所 {stat.bj_stocks} 只）· 原始 {stat.raw_rows} 行\n"
                f"多公告 {stat.multi_ann_codes} 只 · 同名重复 {stat.dup_name_codes} 只 · 页数 {stat.pages}\n"
                f"最晚公告 {stat.max_ann_date or '—'} · 最近回填 {stat.fetched_at or '—'} · 批次 #{run_id}"
            )
        if not ov.in_top10_window:
            if not ov.due:
                return (
                    f"{ov.end_date} · {dataset_label} · 未到期\n"
                    "期次尚未到期，不在十大股东回填窗口内（不是缺口）"
                )
            return (
                f"{ov.end_date} · {dataset_label} · 窗口外\n"
                "十大股东只回填最近 8 个已完成季末；此期已完成但不在窗口内（不是缺口）"
            )
        return (
            f"{ov.end_date} · {dataset_label} · 未填\n"
            "已在最近 8 个已完成季末的窗口内，但尚未回填；到【十大股东】页回填"
        )

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        ov = self._rows[index.row()]
        key = PERIOD_COLUMNS[index.column()][0]
        if role == Qt.DisplayRole:
            if key == "end_date":
                return ov.end_date
            if key == "kind":
                return ov.kind_label
            if key == "holder":
                return ov.holder_text
            if key == "float":
                return ov.float_text
            if key == "holders":
                return ov.holders_text
            if key == "attach":
                return ov.attachment_text
            return ""
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        if role == Qt.ForegroundRole:
            if key == "holder":
                return HOLDER_COLORS.get(ov.holder_text, MUTED)
            if key == "float":
                return TOP_COLORS.get(ov.float_text, MUTED)
            if key == "holders":
                return TOP_COLORS.get(ov.holders_text, MUTED)
            if key == "attach":
                if ov.attachment_text == "—":
                    return MUTED
                if ov.attachment_text == "注":
                    return AMBER
                return BLUE
        if role == Qt.ToolTipRole:
            if key == "holder":
                return self._holder_tip(ov)
            if key == "float":
                return self._top_tip(ov, ov.float_stat, ov.float_text, "十大流通股东")
            if key == "holders":
                return self._top_tip(ov, ov.holders_stat, ov.holders_text, "十大股东")
            if key == "attach":
                scope = f"（仅统计 {ov.counts_scope}）" if ov.counts_scope else ""
                return (
                    f"文件 {ov.file_count} · 链接 {ov.link_count} · 备注 {'有' if ov.has_note else '无'}{scope}\n"
                    "附件 = 本页档案里的文件登记 + 链接登记；仅备注时显示「注」"
                )
            if key == "end_date":
                tail = f"\n待补：{'、'.join(ov.gap_labels)}" if ov.has_gap else ""
                return (
                    f"{ov.end_date} · {ov.kind_label} · 法定截止 {ov.deadline or '—'}\n"
                    f"户数 {ov.holder_text} · 十流 {ov.float_text} · 十股 {ov.holders_text}{tail}"
                )
            if key == "kind":
                return f"{ov.kind_label} · {ov.end_date[:4]} 年 · 法定截止 {ov.deadline or '—'}"
        return None


class ArchiveListModel(QAbstractTableModel):
    """档案表：一行 = 一只在该期有档案的股票（不是全市场）。"""

    def __init__(self) -> None:
        super().__init__()
        self._rows: list[ArchiveRow] = []

    def set_rows(self, rows: list[ArchiveRow]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def row_at(self, row: int) -> ArchiveRow | None:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(ARCHIVE_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return ARCHIVE_COLUMNS[section][1]
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        key = ARCHIVE_COLUMNS[index.column()][0]
        if role == Qt.DisplayRole:
            if key == "code":
                return row.ts_code
            if key == "name":
                return row.name or "—"
            if key == "conclusion":
                return row.conclusion_label
            if key == "files":
                return str(row.file_count)
            if key == "links":
                return str(row.link_count)
            if key == "memo":
                return row.summary_flat or "—"
            if key == "updated":
                return fmt_time_short(row.updated_at)
            return ""
        if role == Qt.TextAlignmentRole:
            if key == "memo":
                return int(Qt.AlignLeft | Qt.AlignVCenter)
            return int(Qt.AlignCenter)
        if role == Qt.ForegroundRole:
            if key == "conclusion":
                return CONCLUSION_COLORS.get(row.conclusion_label, MUTED)
            if key == "name" and not row.name:
                return MUTED
            if key == "memo" and not row.summary_flat:
                return MUTED
            if key in {"files", "links"} and key == "files" and row.file_count == 0:
                return MUTED
            if key == "links" and row.link_count == 0:
                return MUTED
        if role == Qt.ToolTipRole:
            if key == "memo":
                memo_part = row.memo or "（无备注）"
                thesis_part = row.thesis or "（无研报要点）"
                return f"{memo_part}\n研报要点：{thesis_part}"
            if key == "code":
                return f"{row.ts_code} {row.name}".strip()
            if key == "conclusion":
                return f"核对结论：{row.conclusion_label}"
            if key == "updated":
                return f"更新时间：{row.updated_at or '—'}\n标签：{row.tags or '—'}"
        return None


@dataclass
class DetailItem:
    kind: str            # file / link
    ref_id: int
    type_label: str
    title: str
    pub_date: str
    status: str          # 正常 / 缺失 / 已变更 / 副本缺失 / 托管 / 已登记
    size_or_source: str
    path: str = ""
    url: str = ""
    note: str = ""
    missing: bool = False
    mtime: str = ""
    added_at: str = ""
    # ---- docs/44：文件条目扩展（状态 / tooltip / 打开 / 导出共用） ----
    file_id: int = 0
    storage: str = ""            # linked / hosted（链接条目为空）
    hosted_rel: str = ""         # 相对 hosted_root 的托管路径
    sha256: str = ""
    open_state: str = ""         # 实时态：ok / copy_missing / missing（entry_status）
    check_state: str = ""        # 展示态：体检报告优先，无项回退实时
    actual_size: int = 0         # 体检实测大小（字节）
    actual_mtime: str = ""       # 体检实测 mtime 文本
    size_bytes: int = 0          # 登记大小（字节）
    from_report: bool = False    # 是否来自体检报告


def detail_item_state(item: DetailItem) -> str:
    """文件条目的展示态：体检报告态优先；无报告项回退实时态。"""
    if item.check_state:
        return item.check_state
    if item.open_state:
        return item.open_state
    return CHECK_MISSING if item.missing else CHECK_OK


def detail_item_status(item: DetailItem) -> str:
    """明细「状态」列唯一来源：文件走 ``check_label``，链接恒「已登记」。"""
    if item.kind != "file":
        return item.status or "已登记"
    return check_label(detail_item_state(item), item.storage)


class DetailModel(QAbstractTableModel):
    """选中档案的条目明细（文件 + 链接合并展示，只读）。"""

    def __init__(self) -> None:
        super().__init__()
        self._rows: list[DetailItem] = []

    def set_rows(self, rows: list[DetailItem]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def row_at(self, row: int) -> DetailItem | None:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(DETAIL_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return DETAIL_COLUMNS[section][1]
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        item = self._rows[index.row()]
        key = DETAIL_COLUMNS[index.column()][0]
        if role == Qt.DisplayRole:
            if key == "kind":
                return "文件" if item.kind == "file" else "链接"
            if key == "type":
                return item.type_label
            if key == "title":
                return item.title or "—"
            if key == "pub_date":
                return item.pub_date or "—"
            if key == "status":
                return detail_item_status(item)
            if key == "size":
                return item.size_or_source or "—"
            return ""
        if role == Qt.TextAlignmentRole:
            if key == "title":
                return int(Qt.AlignLeft | Qt.AlignVCenter)
            return int(Qt.AlignCenter)
        if role == Qt.ForegroundRole:
            if key == "status":
                if item.kind == "file" and detail_item_state(item) in CHECK_BAD:
                    return AMBER
                if item.missing:
                    return AMBER
            if key == "kind":
                return BLUE if item.kind == "file" else DARK
            if key in {"pub_date", "size"} and item.size_or_source in ("", "—"):
                return MUTED
        if role == Qt.ToolTipRole:
            if item.kind == "file":
                bits = [item.path]
                if item.storage == STORAGE_HOSTED:
                    if item.hosted_rel:
                        bits.append(f"托管副本：{HOSTED_TIP_PREFIX}/{item.hosted_rel}")
                    else:
                        bits.append("托管副本：（未记录路径）")
                if item.sha256:
                    bits.append(f"SHA-256 {item.sha256[:12]}…")
                state = detail_item_state(item)
                if state == CHECK_MISSING:
                    bits.append("文件不存在（可能已移动；记录保留）")
                elif state == CHECK_COPY_MISSING:
                    bits.append("托管副本缺失（打开时回退原文件）")
                else:
                    if state == CHECK_CHANGED:
                        bits.append(f"体检：已变更 · 实测 {fmt_size(item.actual_size)}")
                    if item.storage == STORAGE_HOSTED and state == CHECK_CHANGED:
                        size_show = fmt_size(item.actual_size)
                    else:
                        size_show = item.size_or_source or "—"
                    bits.append(f"大小 {fmt_size_text(size_show)} · 修改 {item.mtime or '—'}")
                if item.note:
                    bits.append(f"说明：{item.note}")
                bits.append("双击打开（系统默认程序）· 右键：打开 / 编辑 / 移除")
                return "\n".join(bits)
            bits = [item.url]
            if item.note:
                bits.append(f"说明：{item.note}")
            bits.append("双击打开（默认浏览器）· 右键：打开 / 编辑 / 移除")
            return "\n".join(bits)
        return None


def fmt_size_text(value: str) -> str:
    return value or "—"


class GridModel(QAbstractTableModel):
    """通用网格（数据集覆盖 Tab / 只读小表）：行 = list[str]，颜色/提示按单元格可选。"""

    def __init__(self, columns: tuple[tuple[str, str, int], ...]) -> None:
        super().__init__()
        self._columns = columns
        self._rows: list[list[str]] = []
        self._fg: list[list[QColor | None]] = []
        self._tip: list[list[str]] = []

    def set_rows(
        self,
        rows: list[list[str]],
        fg: list[list[QColor | None]] | None = None,
        tip: list[list[str]] | None = None,
    ) -> None:
        self.beginResetModel()
        self._rows = [list(r) for r in rows]
        self._fg = [list(r) for r in fg] if fg is not None else []
        self._tip = [list(r) for r in tip] if tip is not None else []
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._columns)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self._columns[section][1]
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        r, c = index.row(), index.column()
        value = self._rows[r][c] if c < len(self._rows[r]) else ""
        if role == Qt.DisplayRole:
            return value
        if role == Qt.TextAlignmentRole:
            if c == 0:
                return int(Qt.AlignLeft | Qt.AlignVCenter)
            return int(Qt.AlignCenter)
        if role == Qt.ForegroundRole:
            if r < len(self._fg) and c < len(self._fg[r]) and self._fg[r][c] is not None:
                return self._fg[r][c]
            if value == "—":
                return MUTED
        if role == Qt.ToolTipRole:
            if r < len(self._tip) and c < len(self._tip[r]) and self._tip[r][c]:
                return self._tip[r][c]
        return None


class RevisionModel(QAbstractTableModel):
    """修订日志（只读，8 列沿用原 holder_period_dialog.REVISION_COLUMNS；该对话框 C 组已退场）。"""

    def __init__(self) -> None:
        super().__init__()
        self._rows: list[PeriodRevision] = []

    def set_rows(self, rows: list[PeriodRevision]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(REVISION_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return REVISION_COLUMNS[section][1]
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        return None

    @staticmethod
    def _value(row: PeriodRevision, key: str):
        if key == "old_num":
            return None if row.old_num is None else int(row.old_num)
        if key == "new_num":
            return None if row.new_num is None else int(row.new_num)
        if key == "kind":
            return row.kind_label
        return getattr(row, key, "")

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        key = REVISION_COLUMNS[index.column()][0]
        value = self._value(row, key)
        if role == Qt.DisplayRole:
            if key in {"old_num", "new_num"}:
                return "—" if value is None else f"{value:,}"
            return value or "—"
        if role == Qt.TextAlignmentRole:
            if key in {"old_num", "new_num"}:
                return int(Qt.AlignRight | Qt.AlignVCenter)
            if key in {"seq", "ts_code", "old_ann_date", "new_ann_date", "kind"}:
                return int(Qt.AlignCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            if key == "ts_code":
                return DARK
            if key == "kind":
                return AMBER if row.kind == "conflict" else BLUE
        if role == Qt.ToolTipRole:
            return (
                f"{row.ts_code} · {row.end_date} · {row.kind_label}\n"
                f"{row.old_ann_date or '—'}：{row.old_num if row.old_num is not None else '空'}"
                f" → {row.new_ann_date or '—'}：{row.new_num if row.new_num is not None else '空'}"
            )
        return None


@dataclass
class TodoItem:
    """待办 Tab 的一行（跨期清单；由 ``_refresh_todo`` 从 ``todo_of`` 派生）。"""

    end_date: str = ""
    kind: str = ""
    fill: str = "—"            # 待回填逐项（或 —）
    no_file: str = "—"         # 待补附件只数（或 —）
    unchecked: str = "—"       # 待核对只数（或 —）
    deadline: str = "—"        # 期限档文案（或 —）
    tip_fill: str = ""
    tip_no_file: str = ""
    tip_unchecked: str = ""
    tip_deadline: str = ""
    #: 需要琥珀着色的列键（fill / no_file / unchecked / deadline）
    amber_keys: tuple[str, ...] = ()

    def value(self, key: str) -> Any:
        return getattr(self, key, "")


class TodoModel(QAbstractTableModel):
    """待办 Tab 表模型（6 列只读；双击跳该期由页面槽处理）。"""

    def __init__(self) -> None:
        super().__init__()
        self._rows: list[TodoItem] = []

    def set_rows(self, rows: list[TodoItem]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def row_at(self, row: int) -> TodoItem | None:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(TODO_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return TODO_COLUMNS[section][1]
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        key = TODO_COLUMNS[index.column()][0]
        value = row.value(key)
        if role == Qt.DisplayRole:
            return value
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        if role == Qt.ForegroundRole:
            if key in row.amber_keys:
                return AMBER
            if value == "—":
                return MUTED
            return None
        if role == Qt.ToolTipRole:
            tip = str(getattr(row, f"tip_{key}", "") or "")
            return tip or None
        return None


class LogModel(QAbstractTableModel):
    """操作留痕 Tab 表模型（5 列只读；docs/45 P1-6）。

    ``set_rows`` 接受 ``LogEntry`` 或同名字典（自检可直测 ``rowCount`` / ``data``）；
    排序由 store 决定（``seq`` 降序 = 最新在前），模型不再排。
    """

    def __init__(self) -> None:
        super().__init__()
        self._rows: list[LogEntry] = []

    @staticmethod
    def _to_entry(raw) -> LogEntry:
        if isinstance(raw, LogEntry):
            return raw
        if isinstance(raw, dict):
            return LogEntry(
                ts_code=str(raw.get("ts_code") or ""),
                end_date=str(raw.get("end_date") or ""),
                entity=str(raw.get("entity") or ""),
                action=str(raw.get("action") or ""),
                target=str(raw.get("target") or ""),
                field=str(raw.get("field") or ""),
                old_value=str(raw.get("old_value") or ""),
                new_value=str(raw.get("new_value") or ""),
                summary=str(raw.get("summary") or ""),
                at=str(raw.get("at") or ""),
            )
        return LogEntry(
            ts_code=str(getattr(raw, "ts_code", "") or ""),
            end_date=str(getattr(raw, "end_date", "") or ""),
            entity=str(getattr(raw, "entity", "") or ""),
            action=str(getattr(raw, "action", "") or ""),
            target=str(getattr(raw, "target", "") or ""),
            field=str(getattr(raw, "field", "") or ""),
            old_value=str(getattr(raw, "old_value", "") or ""),
            new_value=str(getattr(raw, "new_value", "") or ""),
            summary=str(getattr(raw, "summary", "") or ""),
            at=str(getattr(raw, "at", "") or ""),
        )

    def set_rows(self, rows) -> None:
        self.beginResetModel()
        self._rows = [self._to_entry(r) for r in (rows or [])]
        self.endResetModel()

    def row_at(self, row: int) -> LogEntry | None:
        if 0 <= row < len(self._rows):
            return self._rows[row]
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(LOG_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return LOG_COLUMNS[section][1]
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignCenter)
        return None

    @staticmethod
    def _action_label(action: str) -> str:
        """动作中文（未知动作原样显示，为空给 ``—``）。"""
        text = LOG_ACTION_LABELS.get(action, action)
        return text or "—"

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        key = LOG_COLUMNS[index.column()][0]
        if role == Qt.DisplayRole:
            if key == "at":
                return fmt_time_short(row.at) or "—"
            if key == "ts_code":
                return row.ts_code or "—"
            if key == "target":
                return row.target or "—"
            if key == "action":
                return self._action_label(row.action)
            if key == "summary":
                return row.summary or "—"
            return ""
        if role == Qt.TextAlignmentRole:
            if key in {"at", "ts_code", "action"}:
                return int(Qt.AlignCenter)
            return int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole:
            if key == "action":
                return LOG_ACTION_COLORS.get(row.action, DARK)
        if role == Qt.ToolTipRole:
            lines = [f"{self._action_label(row.action)} · {row.target or '—'}"]
            lines.append(row.summary or "—")
            if row.old_value or row.new_value:
                lines.append(f"{row.old_value or '（无）'} → {row.new_value or '（无）'}")
            if row.at:
                lines.append(row.at)
            return "\n".join(lines)
        return None


# ---------------------------------------------------------------- 默认库工厂
def default_store() -> PeriodArchiveStore:
    """页面默认库（自检会替换为临时库，绝不碰真实 data/rating.db）。"""
    return PeriodArchiveStore()


# ---------------------------------------------------------------- 排序键
_ARCHIVE_SORT: dict[str, Callable[[ArchiveRow], object]] = {
    "code": lambda r: r.ts_code,
    "name": lambda r: r.name,
    "conclusion": lambda r: r.conclusion_label,
    "files": lambda r: r.file_count,
    "links": lambda r: r.link_count,
    "memo": lambda r: r.summary_flat,
    "updated": lambda r: r.updated_at,
}

FOOTER_TEXT = (
    "本页管 期次 / 档案 / 写操作（封存·重开·拉取·回填）；"
    f"托管副本存于 {HOSTED_TIP_PREFIX}/，请与 data/rating.db 一起备份"
)


class PeriodsPage(TablePage):
    """报告期管理页（op_id=periods）。"""

    #: 跨页刷新广播（docs/46 C1）：期次写操作成功 / 档案保存删除后发自身 op_id
    data_changed = Signal(str)

    HINT_LIMIT = HINT_LIMIT
    ROW_UNIT = "期"
    EMPTY_STAT = "暂无报告期数据 · 请先在【股东变化】拉取一期以生成期次"

    def __init__(self, store: PeriodArchiveStore | None = None) -> None:
        super().__init__()
        self._init_page_state()
        self._store = store or default_store()
        self._all_overview: list[PeriodOverview] = []
        self._view_periods: list[PeriodOverview] = []
        self._selected_end = ""
        self._selected_code = ""
        self._archives_end = ""
        self._archives: list[ArchiveRow] = []
        self._detail_items: list[DetailItem] = []
        self._detail_meta: ArchiveDetail | None = None
        self._stocks: list[StockOption] = []
        self._stock_filter_code = ""
        self._archive_sort_key = "updated"
        self._archive_sort_desc = True
        self._suspended = False
        # ---- docs/45 B2：标签统计/筛选（零 DDL 派生） ----
        self._tag_filter = ""
        self._tag_stats: list[TagStat] = []
        self._tag_periods: set[str] = set()
        # ---- docs/45 B2：待办 Tab（零 DDL 派生） ----
        self._todo_by_end: dict[str, TodoRow] = {}
        self._todo_items: list[TodoItem] = []
        self._todo_error = False
        self._todo_today = ""
        # ---- docs/45 B3：操作留痕 Tab（只读 period_item_log） ----
        self._log_rows: list[LogEntry] = []
        self._log_error = False
        # ---- docs/46 C1：期次写操作（封存/重开 · 拉取户数 · 回填十大） ----
        self._write_running = False
        self._write_kind = ""       # "" / "fetch" / "backfill"
        self._write_end = ""
        self._write_ds = ""
        self._cancel_requested = False
        self._write_worker: object | None = None
        # ---- docs/44 体检（只读、结果仅存页面内存） ----
        self._check_running = False
        self._check_cancel_requested = False
        self._check_reports: dict[str, CheckReport] = {}
        self._check_worker: PeriodCheckWorker | None = None
        # ---- 批量建档（CSV 清单，默认自动导入结构化信息） ----
        self._batch_running = False
        self._batch_cancel_requested = False
        self._batch_worker: PeriodBatchWorker | None = None
        self._last_batch_result: object | None = None
        self._scope_base = "本期档案 0 只 · 文件 0 · 链接 0"

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(6)
        self._build_top()
        root.addWidget(self.top_panel)
        root.addWidget(self._build_body(), 1)
        self.lb_hint = QLabel("")
        self.lb_hint.setObjectName("hint")
        self.lb_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_hint.setMinimumWidth(1)
        self.lb_hint.setWordWrap(False)
        root.addWidget(self.lb_hint)
        self.lb_footer = QLabel(FOOTER_TEXT)
        self.lb_footer.setObjectName("hint")
        self.lb_footer.setToolTip(FOOTER_TEXT)
        root.addWidget(self.lb_footer)

        self.reload()
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.shutdown)

    # ---------------- 状态信号 ----------------
    def _is_busy(self) -> bool:
        """取数/读库、体检、期次写操作与批量建档共用一根进度条：任一在跑即忙碌。"""
        return self._busy or self._check_running or self._write_running or self._batch_running

    def status_payload(self) -> dict:
        return {
            "label": "报告期",
            "snap_at": "",
            "rows": len(self._all_overview),
            "hits": len(self._view_periods),
            "criteria": self._criteria_label(),
            "unit": "期",
        }

    # ---------------- 提示 ----------------
    def _set_hint(self, text: str, kind: str = "hint", limit: int = HINT_LIMIT) -> None:
        if self.lb_hint.objectName() != kind:
            self.lb_hint.setObjectName(kind)
            style = self.lb_hint.style()
            if style is not None:
                style.unpolish(self.lb_hint)
                style.polish(self.lb_hint)
        self.lb_hint.setText(clip(text, limit))
        self.lb_hint.setToolTip(str(text))

    def _hint(self, text: str) -> None:  # 覆写 TablePage._hint：统一切回 #hint 样式
        self._set_hint(text, "hint")

    def _warn(self, text: str) -> None:
        self._set_hint(text, "warnHint")

    def _error(self, text: str) -> None:
        self._set_hint(text, "errorHint")

    # ---------------- 顶栏 ----------------
    def _build_top(self) -> None:
        self.top_panel = QFrame()
        self.top_panel.setObjectName("panel")
        outer = QVBoxLayout(self.top_panel)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(8)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        title = QLabel("报告期管理")
        title.setObjectName("panelTitle")
        self.lb_stat = QLabel("共 0 期")
        self.lb_stat.setObjectName("hint")
        row1.addWidget(title)
        row1.addSpacing(10)
        row1.addStretch(1)
        row1.addWidget(self.lb_stat)
        outer.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(6)

        def _lbl(text: str) -> QLabel:
            lb = QLabel(text)
            lb.setObjectName("fieldLabel")
            return lb

        row2.addWidget(_lbl("年份"))
        self.cb_year = QComboBox()
        self.cb_year.setMinimumWidth(82)
        self.cb_year.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.cb_year.setToolTip("按报告期年份筛选（作用于已加载的期次列表）")
        self.cb_year.currentIndexChanged.connect(self._on_filters_changed)
        row2.addWidget(self.cb_year)

        row2.addSpacing(2)
        row2.addWidget(_lbl("类型"))
        self.cb_kind = QComboBox()
        for key, label in KIND_OPTIONS:
            self.cb_kind.addItem(label, key)
        self.cb_kind.setMinimumWidth(82)
        self.cb_kind.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.cb_kind.setToolTip("按报告期类型筛选（一季报 / 半年报 / 三季报 / 年报 / 月度）")
        self.cb_kind.currentIndexChanged.connect(self._on_filters_changed)
        row2.addWidget(self.cb_kind)

        row2.addSpacing(2)
        row2.addWidget(_lbl("状态"))
        self.cb_status = QComboBox()
        for key, label in STATUS_OPTIONS:
            self.cb_status.addItem(label, key)
        self.cb_status.setMinimumWidth(86)
        self.cb_status.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.cb_status.setToolTip(
            "齐备：三个数据集都已有数据\n"
            "有缺口：已到期但股东户数未拉取，或十大流通/十大股东在窗口内未回填\n"
            "有档案：本期有 文件 / 链接 / 备注 档案\n"
            "（窗口外、未到期不算缺口）"
        )
        self.cb_status.currentIndexChanged.connect(self._on_filters_changed)
        row2.addWidget(self.cb_status)

        # 标签（docs/45 P1-9：选项 = 全部 + {tag}（n）；同时筛左表期次与右栏档案表）
        row2.addSpacing(2)
        row2.addWidget(_lbl("标签"))
        self.cb_tag = QComboBox()
        self.cb_tag.addItem("全部", "")
        self.cb_tag.setMinimumWidth(100)
        self.cb_tag.setMaximumWidth(160)
        self.cb_tag.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.cb_tag.setToolTip(
            "按档案标签筛选：同时筛左表期次与右栏档案表（与搜索 / 股票 / 状态等条件取交集）\n"
            "选项计数 = 全量档案数；涉及期数与最近使用见各项提示"
        )
        self.cb_tag.currentIndexChanged.connect(self._on_tag_changed)
        row2.addWidget(self.cb_tag)

        row2.addSpacing(2)
        row2.addWidget(_lbl("股票"))
        self.ed_stock = QLineEdit()
        self.ed_stock.setFixedWidth(108)
        self.ed_stock.setPlaceholderText("代码 / 名称")
        self.ed_stock.setToolTip(
            "按股票筛选报告期：只显示该股有档案的期次，左表「附件」列只统计该股条目\n"
            "输入代码（600519）或名称片段（茅台）；留空 = 全部股票"
        )
        self.ed_stock.textChanged.connect(self._on_filters_changed)
        row2.addWidget(self.ed_stock)

        self.chk_archive = QCheckBox("仅有档案")
        self.chk_archive.setToolTip("只显示有 文件 / 链接 / 备注 档案的期次")
        self.chk_archive.toggled.connect(self._on_filters_changed)
        row2.addWidget(self.chk_archive)

        row2.addStretch(1)
        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.setToolTip("重新读取本地期次总览与档案（零请求）")
        self.btn_refresh.clicked.connect(self._on_refresh)
        row2.addWidget(self.btn_refresh)
        self.btn_export = QPushButton("导出清单")
        self.btn_export.setToolTip("本期没有可导出的内容")
        self.btn_export.clicked.connect(self._on_export)
        row2.addWidget(self.btn_export)
        outer.addLayout(row2)

    # ---------------- 主体 ----------------
    def _build_body(self) -> QWidget:
        self.hsplit = QSplitter(Qt.Horizontal)
        self.hsplit.setHandleWidth(8)
        self.hsplit.setChildrenCollapsible(False)

        # 左：期次总览表
        left = QFrame()
        left.setObjectName("panel")
        left.setMinimumWidth(430)
        left.setMaximumWidth(560)
        lv = QVBoxLayout(left)
        lv.setContentsMargins(10, 10, 10, 10)
        lv.setSpacing(6)
        lb_left = QLabel("期次总览 · 点选查看右侧")
        lb_left.setObjectName("fieldLabel")
        lv.addWidget(lb_left)
        self.period_model = PeriodListModel()
        self.period_table = EmptyTableView()
        self.period_table.setModel(self.period_model)
        _setup_table(self.period_table, PERIOD_COLUMNS)
        self.period_table.empty_text = "暂无报告期数据 · 请先在【股东变化】拉取一期以生成期次"
        self.period_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.period_table.customContextMenuRequested.connect(self._period_menu)
        self.period_table.selectionModel().currentRowChanged.connect(self._on_period_row_changed)
        lv.addWidget(self.period_table, 1)

        # 右：详情
        right = QFrame()
        right.setObjectName("panel")
        right.setMinimumWidth(460)
        rv = QVBoxLayout(right)
        rv.setContentsMargins(12, 10, 12, 10)
        rv.setSpacing(8)

        summary_frame = QFrame()
        summary_frame.setObjectName("panelAlt")
        sl = QHBoxLayout(summary_frame)
        sl.setContentsMargins(10, 6, 10, 6)
        self.lb_summary = QLabel("请先在左侧选择一个报告期")
        self.lb_summary.setWordWrap(False)
        sl.addWidget(self.lb_summary, 1)
        rv.addWidget(summary_frame)

        # ---- docs/46 C1：本期写操作行（固定宽 72+96+104+88 + 3×8 = 384 ≤ 右栏最小 436） ----
        write_row = QHBoxLayout()
        write_row.setSpacing(8)
        self.btn_freeze = QPushButton("封存")
        self.btn_freeze.setFixedWidth(72)
        self.btn_freeze.clicked.connect(self._on_toggle_freeze)
        write_row.addWidget(self.btn_freeze)
        self.btn_fetch = QPushButton("拉取户数")
        self.btn_fetch.setFixedWidth(96)
        self.btn_fetch.setToolTip(
            "拉取/刷新本期股东户数（约 1–2 个请求，自动翻页）\n"
            "幂等：原始公告只增不删，当前值自动重建。\n"
            "只读写 holder_* 与 holder_period_stat，不动 top10_*"
        )
        self.btn_fetch.clicked.connect(self._on_fetch_clicked)
        write_row.addWidget(self.btn_fetch)
        self.cb_write_ds = QComboBox()
        self.cb_write_ds.setFixedWidth(104)
        self.cb_write_ds.addItem("十大流通", DATASET_FLOATHOLDERS)
        self.cb_write_ds.addItem("十大股东", DATASET_HOLDERS)
        self.cb_write_ds.setToolTip(
            "回填口径：十大流通股东 / 十大股东\n"
            "只读写 top10_* 表，不动股东户数。默认跟随你在【十大股东】页选的口径"
        )
        self.cb_write_ds.currentIndexChanged.connect(self._on_write_ds_changed)
        write_row.addWidget(self.cb_write_ds)
        self.btn_backfill = QPushButton("回填")
        self.btn_backfill.setFixedWidth(88)
        self.btn_backfill.clicked.connect(self._on_backfill_clicked)
        write_row.addWidget(self.btn_backfill)
        self.lb_write_state = QLabel("写操作只影响本期")
        self.lb_write_state.setObjectName("hint")
        self.lb_write_state.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_write_state.setMinimumWidth(1)
        self.lb_write_state.setToolTip("写操作只影响本期")
        write_row.addWidget(self.lb_write_state, 1)
        rv.addLayout(write_row)

        tool_row = QHBoxLayout()
        tool_row.setSpacing(8)
        self.lb_scope = QLabel("本期档案 0 只 · 文件 0 · 链接 0")
        self.lb_scope.setObjectName("hint")
        self.lb_scope.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lb_scope.setMinimumWidth(1)
        tool_row.addWidget(self.lb_scope, 1)
        self.ed_search = QLineEdit()
        self.ed_search.setFixedWidth(158)
        self.ed_search.setPlaceholderText("搜索 代码/名称/标题")
        self.ed_search.setToolTip(
            "按代码、名称、标签、备注、文件/链接标题搜索本期档案（回车不必要，即时生效）\n"
            "Ctrl+F 聚焦本框"
        )
        self.ed_search.textChanged.connect(self._on_search_changed)
        tool_row.addWidget(self.ed_search)
        # 一键体检：只读扫描本期文件的登记路径（不写库、不删记录）；运行中变【取消】
        self.btn_check = QPushButton("一键体检")
        self.btn_check.setToolTip(
            "只读体检本期文件：逐个核对登记路径是否存在、大小是否变化（不写库、不删记录）"
        )
        self.btn_check.clicked.connect(self._on_check_clicked)
        tool_row.addWidget(self.btn_check)
        self.btn_batch = QPushButton("批量建档…")
        self.btn_batch.setToolTip(
            "按 CSV 清单（首列股票代码，逗号分隔）为当前报告期批量建档；默认自动导入结构化信息"
        )
        self.btn_batch.clicked.connect(self._on_batch_clicked)
        tool_row.addWidget(self.btn_batch)
        self.btn_new = QPushButton("+ 新建档案")
        self.btn_new.setObjectName("primary")
        self.btn_new.setToolTip("为当前报告期新建一份「股票 × 报告期」档案：结论 / 标签 / 备注 / 文件 / 链接")
        self.btn_new.clicked.connect(self._on_new_archive)
        tool_row.addWidget(self.btn_new)
        rv.addLayout(tool_row)

        from PySide6.QtGui import QShortcut, QKeySequence

        find_shortcut = QShortcut(QKeySequence("Ctrl+F"), self)
        find_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        find_shortcut.activated.connect(self._focus_search)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_tab_archives(), "股票档案")
        self.tabs.addTab(self._build_tab_coverage(), "数据集覆盖")
        self.tabs.addTab(self._build_tab_revisions(), "修订日志")
        self.tabs.addTab(self._build_tab_todo(), "待办")
        self.tabs.addTab(self._build_tab_logs(), "操作留痕")
        # 两个只读日志表的分工（不 JOIN、不合并）
        self.tabs.setTabToolTip(
            2,
            "修订日志 = 股东户数披露值被修订（外部数据，只读 holder_num_revision）",
        )
        self.tabs.setTabToolTip(
            4,
            "操作留痕 = 本应用对本期档案与期次的写操作记录（保存 / 删除 / 移除 / 托管 / 封存 / 重开 / 拉取 / 回填，只读 period_item_log）\n"
            "修订日志 = 股东户数披露值被修订（外部数据，只读 holder_num_revision）",
        )
        rv.addWidget(self.tabs, 1)

        self.hsplit.addWidget(left)
        self.hsplit.addWidget(right)
        self.hsplit.setStretchFactor(0, 0)
        self.hsplit.setStretchFactor(1, 1)
        self.hsplit.setSizes([480, 620])
        return self.hsplit

    def _build_tab_archives(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(4)

        self.detail_split = PageSplitter(self)
        self.detail_split.setObjectName("vsplit")
        self.detail_split.setHandleWidth(10)
        self.detail_split.setChildrenCollapsible(False)

        upper = QWidget()
        uv = QVBoxLayout(upper)
        uv.setContentsMargins(0, 0, 0, 0)
        uv.setSpacing(4)
        self.archive_model = ArchiveListModel()
        self.archive_table = KeyTableView()
        self.archive_table.setModel(self.archive_model)
        _setup_table(self.archive_table, ARCHIVE_COLUMNS)
        self.archive_table.empty_text = "本期暂无档案 · 点【+ 新建档案】挂 文件 / 链接 / 备注"
        self.archive_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.archive_table.customContextMenuRequested.connect(self._archive_menu)
        self.archive_table.horizontalHeader().sectionClicked.connect(self._on_archive_header)
        self.archive_table.selectionModel().currentRowChanged.connect(self._on_archive_selected)
        self.archive_table.doubleClicked.connect(self._on_archive_double_clicked)
        self.archive_table.key_pressed.connect(self._on_archive_key)
        uv.addWidget(self.archive_table, 1)

        lower = QWidget()
        dv = QVBoxLayout(lower)
        dv.setContentsMargins(0, 0, 0, 0)
        dv.setSpacing(4)
        self.lb_detail_title = QLabel("条目明细")
        self.lb_detail_title.setObjectName("fieldLabel")
        dv.addWidget(self.lb_detail_title)
        self.detail_model = DetailModel()
        self.detail_table = KeyTableView()
        self.detail_table.setModel(self.detail_model)
        _setup_table(self.detail_table, DETAIL_COLUMNS)
        self.detail_table.empty_text = "选中上方档案查看 文件 / 链接"
        self.detail_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.detail_table.customContextMenuRequested.connect(self._detail_menu)
        self.detail_table.doubleClicked.connect(self._on_detail_double_clicked)
        self.detail_table.key_pressed.connect(self._on_detail_key)
        dv.addWidget(self.detail_table, 1)

        self.detail_split.addWidget(upper)
        self.detail_split.addWidget(lower)
        self.detail_split.setStretchFactor(0, 45)
        self.detail_split.setStretchFactor(1, 55)
        self.detail_split.setSizes([260, 300])
        self.detail_split.handle_double_clicked.connect(self._toggle_detail_fold)
        layout.addWidget(self.detail_split, 1)
        return tab

    def _build_tab_coverage(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(6)
        # 期级备注（docs/46 A2）：独立表 period_memo，不动 dim_report_period.note
        memo_row = QHBoxLayout()
        memo_row.setContentsMargins(0, 0, 0, 0)
        memo_row.setSpacing(8)
        self.lb_period_memo = QLabel("期级备注：—")
        self.lb_period_memo.setObjectName("hint")
        self.lb_period_memo.setWordWrap(True)
        memo_row.addWidget(self.lb_period_memo, 1)
        self.btn_edit_memo = QPushButton("编辑期级备注")
        self.btn_edit_memo.setToolTip(
            "为本期写一条整期说明（≤500 字；存 period_memo 表，不改 dim_report_period.note）"
        )
        self.btn_edit_memo.clicked.connect(self._on_edit_memo_clicked)
        memo_row.addWidget(self.btn_edit_memo)
        layout.addLayout(memo_row)
        self.coverage_model = GridModel(COVERAGE_COLUMNS)
        self.coverage_table = QTableView()
        self.coverage_table.setModel(self.coverage_model)
        _setup_table(self.coverage_table, COVERAGE_COLUMNS)
        self.coverage_table.setSelectionMode(QAbstractItemView.NoSelection)
        layout.addWidget(self.coverage_table, 1)
        self.lb_coverage_note = QLabel(
            "十大股东只回填最近 8 个已完成季末；更早的期次显示「窗口外」，尚未到期的期次显示「未到期」，都不是缺口。"
            "（只读；回填 / 拉取已可在本页上方「本期写操作」进行）"
        )
        self.lb_coverage_note.setObjectName("hint")
        self.lb_coverage_note.setWordWrap(True)
        layout.addWidget(self.lb_coverage_note)
        return tab

    def _build_tab_revisions(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(6)
        self.rev_info = QLabel("本期暂无修订记录（同值重复公告不记修订）")
        self.rev_info.setObjectName("hint")
        layout.addWidget(self.rev_info)
        self.rev_model = RevisionModel()
        self.rev_table = QTableView()
        self.rev_table.setModel(self.rev_model)
        _setup_table(self.rev_table, REVISION_COLUMNS)
        self.rev_table.setSelectionMode(QAbstractItemView.NoSelection)
        layout.addWidget(self.rev_table, 1)
        return tab

    def _build_tab_todo(self) -> QWidget:
        """第 4 个 Tab「待办」（docs/45 P1-5）：跨期清单 6 列 + 表上一行汇总。"""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(6)
        self.lb_todo_info = QLabel("暂无待办 · 当前筛选范围内到期期次均已齐备")
        self.lb_todo_info.setObjectName("hint")
        self.lb_todo_info.setWordWrap(True)
        layout.addWidget(self.lb_todo_info)
        self.todo_model = TodoModel()
        self.todo_table = QTableView()
        self.todo_table.setModel(self.todo_model)
        _setup_table(self.todo_table, TODO_COLUMNS)
        self.todo_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.todo_table.doubleClicked.connect(self._on_todo_double_clicked)
        layout.addWidget(self.todo_table, 1)
        return tab

    def _build_tab_logs(self) -> QWidget:
        """第 5 个 Tab「操作留痕」（docs/45 P1-6）：只读 5 列 + 表上一行汇总。

        不做筛选 / 分页 / 导出 / 跨期 / 清空（→ P2 G2）；行高与 ``rev_table`` 一致（26）。
        """
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(6)
        self.lb_log_info = QLabel("本期暂无操作留痕 · 保存 / 删除档案、封存 / 重开 / 拉取 / 回填后在此留痕")
        self.lb_log_info.setObjectName("hint")
        self.lb_log_info.setWordWrap(True)
        layout.addWidget(self.lb_log_info)
        self.log_model = LogModel()
        self.log_table = QTableView()
        self.log_table.setModel(self.log_model)
        _setup_table(self.log_table, LOG_COLUMNS)
        self.log_table.setSelectionMode(QAbstractItemView.NoSelection)
        layout.addWidget(self.log_table, 1)
        return tab

    def _focus_search(self) -> None:
        if self.ed_search.isEnabled():
            self.ed_search.setFocus()
            self.ed_search.selectAll()

    # ---------------- 读取 / 筛选 ----------------
    def _build_year_options(self) -> None:
        keep = self.cb_year.currentData() or ""
        years = sorted({ov.end_date[:4] for ov in self._all_overview if ov.end_date}, reverse=True)
        self.cb_year.blockSignals(True)
        self.cb_year.clear()
        self.cb_year.addItem("全部", "")
        for y in years:
            self.cb_year.addItem(y, y)
        idx = self.cb_year.findData(keep)
        self.cb_year.setCurrentIndex(max(idx, 0))
        self.cb_year.blockSignals(False)

    def _build_tag_options(self) -> None:
        """重建标签下拉（仿 ``_build_year_options``）：首项「全部」+ ``{tag}（{n}）``。

        保留当前选中；选中标签已不在统计里 → 回到「全部」并清 ``_tag_filter``。
        每项 tooltip：``全量 {n} 只 · 涉及 {k} 期 · 最近 {MM-DD HH:MM}``。
        """
        keep = self._tag_filter or (self.cb_tag.currentData() or "")
        self.cb_tag.blockSignals(True)
        self.cb_tag.clear()
        self.cb_tag.addItem("全部", "")
        self.cb_tag.setItemData(0, "不按标签筛选（显示全部期次与档案）", Qt.ToolTipRole)
        known: set[str] = set()
        for st in self._tag_stats:
            self.cb_tag.addItem(f"{st.tag}（{st.count}）", st.tag)
            known.add(st.tag)
            tip = f"全量 {st.count} 只 · 涉及 {len(st.periods)} 期"
            if st.last_at:
                tip += f" · 最近 {fmt_time_short(st.last_at)}"
            self.cb_tag.setItemData(self.cb_tag.count() - 1, tip, Qt.ToolTipRole)
        if keep and keep in known:
            self.cb_tag.setCurrentIndex(self.cb_tag.findData(keep))
            self._tag_filter = keep
        else:
            self.cb_tag.setCurrentIndex(0)
            self._tag_filter = ""
        self.cb_tag.blockSignals(False)
        self._sync_tag_periods()

    def _sync_tag_periods(self) -> None:
        """按当前 ``_tag_filter`` 从 ``_tag_stats`` 同步含该标签的期次集合。"""
        self._tag_periods = set()
        if not self._tag_filter:
            return
        for st in self._tag_stats:
            if st.tag == self._tag_filter:
                self._tag_periods = set(st.periods)
                return

    def _on_tag_changed(self, *_args) -> None:
        if self._suspended:
            return
        self._tag_filter = str(self.cb_tag.currentData() or "")
        self._sync_tag_periods()
        self._apply_filters(keep_end=self._selected_end)

    def reload(self, keep_end: str | None = None, hint: bool = True) -> None:
        """重读总览 + 股票池，保留当前期/筛选后刷新右侧。

        docs/44 D5：任何 reload（保存 / 删除 / 移除 / 刷新）都作废全部体检报告；
        若体检正在跑，先请求取消并让后续回调失效（体检结果只存页面内存）。
        """
        self._check_reports.clear()
        self._abort_check_state()
        keep = self._selected_end if keep_end is None else keep_end
        try:
            self._stocks = self._store.stocks()
            rows = self._store.overview()
        except Exception as exc:  # noqa: BLE001
            log.exception("读取报告期总览失败")
            self._all_overview = []
            self._view_periods = []
            self.period_model.set_rows([])
            self._selected_end = ""
            self._tag_stats = []
            self._tag_filter = ""
            self._tag_periods = set()
            self._build_tag_options()
            self._todo_by_end = {}
            self._todo_error = False
            self._todo_today = ""
            self._refresh_right_panel()
            self._update_stat_label()
            self._error(f"读取失败 · {clip(str(exc), 60)}")
            self._emit_status()
            return
        self._all_overview = rows
        # 标签统计（docs/45 P1-9）：失败只清空标签下拉，不破整页
        try:
            self._tag_stats = self._store.tag_stats()
        except Exception:  # noqa: BLE001
            log.exception("读取标签统计失败")
            self._tag_stats = []
        # 待办聚合（docs/45 P1-5）：失败只让待办 Tab 显示错误态，不破整页
        self._todo_today = rows[0].today if rows else time.strftime("%Y-%m-%d")
        try:
            todo_rows = self._store.todo_scan()
        except Exception:  # noqa: BLE001
            log.exception("读取待办统计失败")
            self._todo_error = True
            self._todo_by_end = {}
        else:
            self._todo_error = False
            self._todo_by_end = {r.end_date: r for r in todo_rows}
        self._build_year_options()
        self._build_tag_options()
        self._apply_filters(keep_end=keep)
        if hint:
            if rows:
                with_arch = sum(1 for r in rows if r.has_archive)
                self._hint(
                    f"已读取 {len(rows)} 期 · 有档案 {with_arch} 期 · 本期档案 {len(self._archives)} 只"
                )
            else:
                self._hint("暂无报告期数据 · 请先在【股东变化】拉取一期以生成期次")

    def _criteria_label(self) -> str:
        bits: list[str] = []
        year = self.cb_year.currentData() or ""
        if year:
            bits.append(f"年份 {year}")
        kind = self.cb_kind.currentData() or ""
        if kind:
            bits.append(f"类型 {self.cb_kind.currentText()}")
        status = self.cb_status.currentData() or ""
        if status:
            bits.append(f"状态 {self.cb_status.currentText()}")
        stock_text = self.ed_stock.text().strip()
        if stock_text:
            bits.append(f"股票 {self._stock_filter_code or stock_text}")
        if self.chk_archive.isChecked():
            bits.append("仅有档案")
        if self._tag_filter:
            bits.append(f"标签 {self._tag_filter}")
        return " · ".join(bits)

    def _resolve_stock_filter(self) -> tuple[str, str]:
        """股票筛选文案 → (code, state)；state ∈ {'', ok, none, multi}。"""
        text = self.ed_stock.text().strip()
        if not text:
            return "", ""
        tl = text.lower()
        exact = [s for s in self._stocks if s.code == text]
        if len(exact) == 1:
            return exact[0].code, "ok"
        exact_name = [s for s in self._stocks if s.name and s.name.lower() == tl]
        if len(exact_name) == 1:
            return exact_name[0].code, "ok"
        matches = [
            s for s in self._stocks
            if text in s.code or (s.name and tl in s.name.lower())
        ]
        if len(matches) == 1:
            return matches[0].code, "ok"
        if not matches:
            return "", "none"
        return "", "multi"

    def _default_row(self, view: list[PeriodOverview]) -> int:
        for i, ov in enumerate(view):
            if (
                (ov.holder is not None and ov.holder.raw_rows > 0)
                or (ov.float_stat is not None and ov.float_stat.boards > 0)
                or (ov.holders_stat is not None and ov.holders_stat.boards > 0)
                or ov.has_archive
            ):
                return i
        return 0

    def _apply_filters(self, keep_end: str | None = None) -> None:
        start_keep = self._selected_end if keep_end is None else keep_end
        code, state = self._resolve_stock_filter()
        self._stock_filter_code = code if state == "ok" else ""
        if self._stock_filter_code:
            try:
                base = self._store.overview(ts_code=self._stock_filter_code)
            except Exception:  # noqa: BLE001
                log.exception("按股票统计附件失败 · %s", self._stock_filter_code)
                base = list(self._all_overview)
        else:
            base = self._all_overview
        year = self.cb_year.currentData() or ""
        kind = self.cb_kind.currentData() or ""
        status = self.cb_status.currentData() or ""
        only_arch = self.chk_archive.isChecked()
        view: list[PeriodOverview] = []
        for ov in base:
            if year and ov.end_date[:4] != year:
                continue
            if kind and ov.kind != kind:
                continue
            if status == "complete" and not ov.is_complete:
                continue
            if status == "gap" and not ov.has_gap:
                continue
            if status == "archive" and not ov.has_archive:
                continue
            if only_arch and not ov.has_archive:
                continue
            if state == "ok" and not ov.has_archive:
                continue
            if state in {"none", "multi"}:
                continue
            if self._tag_filter and ov.end_date not in self._tag_periods:
                continue
            view.append(ov)
        self._view_periods = view
        self.period_model.set_rows(view)
        self._selected_end = ""
        sm = self.period_table.selectionModel()
        if view:
            target = next((i for i, r in enumerate(view) if r.end_date == start_keep), -1)
            if target < 0:
                target = self._default_row(view)
            sm.blockSignals(True)
            self.period_table.setCurrentIndex(self.period_model.index(target, 0))
            self.period_table.selectRow(target)
            sm.blockSignals(False)
            self._selected_end = view[target].end_date
        else:
            sm.blockSignals(True)
            self.period_table.clearSelection()
            self.period_table.setCurrentIndex(QModelIndex())
            sm.blockSignals(False)
            self._selected_code = ""
            self._archives_end = ""
            text = self.ed_stock.text().strip()
            if not self._all_overview:
                pass
            elif state == "multi":
                self._warn(f"匹配到多只股票（{text}）· 请补全代码或名称")
            elif state == "none":
                self._warn(f"未找到在册股票：{text}")
            elif text and self._stock_filter_code:
                self._hint(f"{self._stock_filter_code} 在当前条件下没有档案期次 · 放宽筛选条件")
            else:
                self._hint("无匹配期次 · 放宽筛选条件")
        self._refresh_right_panel()
        self._update_stat_label()
        self._emit_status()

    def _on_filters_changed(self, *_args) -> None:
        if self._suspended:
            return
        self._apply_filters(keep_end=self._selected_end)

    def _on_refresh(self) -> None:
        self.reload(keep_end=self._selected_end, hint=True)

    def _update_stat_label(self) -> None:
        total = len(self._all_overview)
        with_arch = sum(1 for r in self._all_overview if r.has_archive)
        self.lb_stat.setText(
            f"共 {total} 期 · 有档案 {with_arch} 期 · 本期档案 {len(self._archives)} 只"
        )

    # ---------------- 右侧刷新 ----------------
    def _selected_overview(self) -> PeriodOverview | None:
        if not self._selected_end:
            return None
        for ov in self._view_periods:
            if ov.end_date == self._selected_end:
                return ov
        return None

    @staticmethod
    def _summary_text(ov: PeriodOverview) -> str:
        text = (
            f"{ov.end_date} · {ov.kind_label} · 法定截止 {ov.deadline or '—'} · "
            f"户数 {ov.holder_text} · 十流 {ov.float_text} · 十股 {ov.holders_text}"
        )
        if ov.has_gap:
            text += " · 待补：" + "、".join(ov.gap_labels)
        return text

    def _refresh_right_panel(self) -> None:
        ov = self._selected_overview()
        if ov is None:
            empty_left = not bool(self._all_overview)
            msg = "暂无报告期数据 · 请先在【股东变化】拉取一期以生成期次" if empty_left else "请先在左侧选择一个报告期"
            self.lb_summary.setText(msg)
            self.lb_summary.setToolTip("")
            self._update_scope_text("本期档案 0 只 · 文件 0 · 链接 0")
            self._archives = []
            self._archives_end = ""
            self._selected_code = ""
            self.archive_model.set_rows([])
            self.archive_table.empty_text = msg
            self.archive_table.viewport().update()
            self._detail_items = []
            self._detail_meta = None
            self.detail_model.set_rows([])
            self.lb_detail_title.setText("条目明细")
            self.detail_table.empty_text = "选中上方档案查看 文件 / 链接"
            self.detail_table.viewport().update()
            self.coverage_model.set_rows([], [], [])
            self.lb_period_memo.setText("期级备注：—")
            self.lb_period_memo.setToolTip("")
            self.rev_model.set_rows([])
            self.rev_info.setText("本期暂无修订记录（同值重复公告不记修订）")
            self.ed_search.blockSignals(True)
            self.ed_search.clear()
            self.ed_search.blockSignals(False)
            self.ed_search.setEnabled(False)
            self.btn_new.setEnabled(False)
            self.btn_export.setEnabled(False)
            self.btn_export.setToolTip("本期没有可导出的内容")
            self._apply_check_ui()
            self._sync_write_buttons()
            self._refresh_todo()
            self._refresh_logs()
            return
        self.lb_summary.setText(self._summary_text(ov))
        tip = [
            f"{ov.end_date} · {ov.kind_label}（{ov.fiscal_year} 年）· 法定截止 {ov.deadline or '—'}",
            f"股东户数 {ov.holder_text} · 十大流通 {ov.float_text} · 十大股东 {ov.holders_text}",
        ]
        if ov.has_gap:
            tip.append("待补：" + "、".join(ov.gap_labels))
        if ov.holder is not None and ov.holder.raw_rows > 0:
            tip.append(
                f"户数覆盖 有效 {ov.holder.valid_codes} 只（沪深 {ov.holder.valid_shsz}）· "
                f"多公告 {ov.holder.multi_codes} · 修订 {ov.holder.revised_codes}"
            )
        self.lb_summary.setToolTip("\n".join(tip))
        self.ed_search.setEnabled(True)
        self.btn_new.setEnabled(True)
        self._reload_archives(keep_code=self._selected_code)
        self._refresh_coverage(ov)
        self._refresh_revisions(ov.end_date)
        self._sync_buttons()
        self._refresh_todo()
        self._refresh_logs()

    # ---------------- 操作留痕 Tab（docs/45 P1-6：只读 period_item_log） ----------------
    def _set_log_info(self, text: str, kind: str = "hint") -> None:
        """设置 ``lb_log_info`` 文案与样式（``hint`` / ``errorHint``，重刷样式表）。"""
        if self.lb_log_info.objectName() != kind:
            self.lb_log_info.setObjectName(kind)
            style = self.lb_log_info.style()
            if style is not None:
                style.unpolish(self.lb_log_info)
                style.polish(self.lb_log_info)
        self.lb_log_info.setText(text)

    def _refresh_logs(self) -> None:
        """刷新「操作留痕」Tab：只读 ``store.logs(end_date, limit=LOG_LIMIT)``（最新在前）。

        * 未选中期次 → 同 ``_refresh_right_panel`` 的空态文案、0 行；
        * 读取失败 → ``#errorHint`` 错误文案、0 行（不让整页读失败）；
        * 有行 → 汇总逐字；无行 → 空态逐字。

        刷新时机：保存 / 删除 / 移除后都经 ``reload()`` → ``_refresh_right_panel()`` 走到这里。
        """
        ov = self._selected_overview()
        if ov is None:
            self._log_error = False
            self._log_rows = []
            self.log_model.set_rows([])
            empty_left = not bool(self._all_overview)
            msg = (
                "暂无报告期数据 · 请先在【股东变化】拉取一期以生成期次"
                if empty_left else "请先在左侧选择一个报告期"
            )
            self._set_log_info(msg, "hint")
            return
        try:
            rows = self._store.logs(ov.end_date, limit=LOG_LIMIT)
        except Exception:  # noqa: BLE001
            log.exception("读取操作留痕失败 · %s", ov.end_date)
            self._log_error = True
            self._log_rows = []
            self.log_model.set_rows([])
            self._set_log_info("操作留痕读取失败 · 点【刷新】重试", "errorHint")
            return
        self._log_error = False
        self._log_rows = list(rows)
        self.log_model.set_rows(self._log_rows)
        if self._log_rows:
            self._set_log_info(
                f"本期留痕 {len(self._log_rows)} 条（最多显示 {LOG_LIMIT} 条）"
                "· 保存 / 删除 / 移除 档案、封存 / 重开 / 拉取 / 回填 时自动记录",
                "hint",
            )
        else:
            self._set_log_info(
                "本期暂无操作留痕 · 保存 / 删除档案、封存 / 重开 / 拉取 / 回填后在此留痕", "hint"
            )

    # ---------------- 待办 Tab（docs/45 P1-5：零 DDL 派生） ----------------
    def _set_todo_info(self, text: str, kind: str = "hint") -> None:
        """设置 ``lb_todo_info`` 文案与样式（``hint`` / ``errorHint``，重刷样式表）。"""
        if self.lb_todo_info.objectName() != kind:
            self.lb_todo_info.setObjectName(kind)
            style = self.lb_todo_info.style()
            if style is not None:
                style.unpolish(self.lb_todo_info)
                style.polish(self.lb_todo_info)
        self.lb_todo_info.setText(text)

    def _refresh_todo(self) -> None:
        """刷新「待办」Tab：按当前筛选结果 ``_view_periods`` 派生跨期清单。

        * 读取失败（``_todo_error``）→ ``#errorHint`` 错误文案、0 行；
        * ``_view_periods`` 为空 → 同 ``_refresh_right_panel`` 的空态文案、0 行；
        * 否则逐期 ``todo_of(ov, _todo_by_end.get(end))``，只列 ``has_todo`` 的期次
          （保留左表顺序 = end_date 降序）。
        """
        if self._todo_error:
            self._todo_items = []
            self.todo_model.set_rows([])
            self._set_todo_info("待办统计读取失败 · 点【刷新】重试", "errorHint")
            return
        if not self._view_periods:
            self._todo_items = []
            self.todo_model.set_rows([])
            empty_left = not bool(self._all_overview)
            msg = (
                "暂无报告期数据 · 请先在【股东变化】拉取一期以生成期次"
                if empty_left else "请先在左侧选择一个报告期"
            )
            self._set_todo_info(msg, "hint")
            return
        today = self._todo_today
        items: list[TodoItem] = []
        total_fill = 0
        total_no_file = 0
        total_unchecked = 0
        for ov in self._view_periods:
            row = todo_of(ov, self._todo_by_end.get(ov.end_date))
            if not row.has_todo:
                continue
            dl_text = deadline_text(today, ov.deadline)
            fill_list = list(row.fill_items)
            tip_fill = (
                f"逐项：{'、'.join(fill_list)}（来自 holder_period_stat / top10_period_stat）"
                if fill_list else ""
            )
            tip_deadline = ""
            if ov.deadline:
                tip_deadline = f"法定截止 {ov.deadline}"
                if dl_text:
                    tip_deadline += f" · {dl_text}"
            amber: list[str] = []
            if fill_list:
                amber.append("fill")
            if row.no_file > 0:
                amber.append("no_file")
            if row.unchecked > 0:
                amber.append("unchecked")
            if dl_text.startswith("已过"):
                amber.append("deadline")
            items.append(
                TodoItem(
                    end_date=ov.end_date,
                    kind=ov.kind_label,
                    fill="、".join(fill_list) or "—",
                    no_file=str(row.no_file) if row.no_file else "—",
                    unchecked=str(row.unchecked) if row.unchecked else "—",
                    deadline=dl_text or "—",
                    tip_fill=tip_fill,
                    tip_no_file="有档案但未挂任何文件（链接不计）的只数",
                    tip_unchecked="核对结论 = 未核 的只数",
                    tip_deadline=tip_deadline,
                    amber_keys=tuple(amber),
                )
            )
            total_fill += len(fill_list)
            total_no_file += int(row.no_file)
            total_unchecked += int(row.unchecked)
        self._todo_items = items
        self.todo_model.set_rows(items)
        if items:
            self._set_todo_info(
                f"待办 {len(items)} 期 · 待回填 {total_fill} · 待补附件 {total_no_file}"
                f" · 待核对 {total_unchecked}",
                "hint",
            )
        else:
            self._set_todo_info("暂无待办 · 当前筛选范围内到期期次均已齐备", "hint")

    def _on_todo_double_clicked(self, index: QModelIndex) -> None:
        """双击待办行 → 选中该报告期并跳回「股票档案」Tab。"""
        if self._write_running or self._check_running:
            return
        if not index.isValid():
            return
        row = index.row()
        if not (0 <= row < len(self._todo_items)):
            return
        end = self._todo_items[row].end_date
        if self.select_period(end):
            self.tabs.setCurrentIndex(0)

    def _sorted_archives(self, rows: list[ArchiveRow]) -> list[ArchiveRow]:
        key = _ARCHIVE_SORT.get(self._archive_sort_key)
        if key is None:
            return list(rows)
        return sorted(rows, key=key, reverse=self._archive_sort_desc)

    def _reload_archives(self, keep_code: str = "") -> None:
        if not self._selected_end:
            return
        if self._archives_end != self._selected_end:
            keep_code = ""
        keyword = self.ed_search.text().strip()
        code_filter = self._stock_filter_code
        try:
            rows = self._store.archives(
                self._selected_end,
                keyword=keyword,
                ts_code=code_filter,
                tag=self._tag_filter,
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("读取本期档案失败")
            rows = []
            self._error(f"读取档案失败 · {clip(str(exc), 50)}")
        self._archives_end = self._selected_end
        self._archives = self._sorted_archives(rows)
        self.archive_model.set_rows(self._archives)
        if keyword:
            empty = "无匹配档案 · 清空搜索词"
        elif self._tag_filter and not self._archives:
            empty = f"本期无「{self._tag_filter}」标签的档案 · 清空标签筛选或换期"
        elif not self._archives:
            empty = "本期暂无档案 · 点【+ 新建档案】挂 文件 / 链接 / 备注"
        else:
            empty = ""
        self.archive_table.empty_text = empty
        self.archive_table.viewport().update()
        codes = [r.ts_code for r in self._archives]
        target = keep_code if keep_code in codes else (codes[0] if codes else "")
        sm = self.archive_table.selectionModel()
        sm.blockSignals(True)
        if self._archives:
            idx = codes.index(target)
            self.archive_table.setCurrentIndex(self.archive_model.index(idx, 0))
            self.archive_table.selectRow(idx)
        else:
            self.archive_table.clearSelection()
            self.archive_table.setCurrentIndex(QModelIndex())
        sm.blockSignals(False)
        self._selected_code = target
        self._refresh_detail()
        files = sum(r.file_count for r in self._archives)
        links = sum(r.link_count for r in self._archives)
        prefix = "命中" if (keyword or code_filter or self._tag_filter) else "本期"
        self._update_scope_text(f"{prefix}档案 {len(self._archives)} 只 · 文件 {files} · 链接 {links}")
        self._sync_buttons()

    # ---------------- 范围文案（含体检后缀 P13） ----------------
    def _scope_report(self) -> CheckReport | None:
        """当前期次相关体检报告：本期报告优先，其次全部期报告（``"*"``）。"""
        if not self._selected_end:
            return None
        report = self._check_reports.get(self._selected_end)
        if report is None:
            report = self._check_reports.get("*")
        return report

    def _update_scope_text(self, base: str | None = None) -> None:
        """统一刷新 ``lb_scope``：基础文本 + 体检后缀（P13）+ tooltip 全文。

        无报告时保持 P0 基础文本逐字不变（P0 断言依赖）；有报告时追加
        `` · 体检 正常 {ok}/缺失 {m}[ · 已变更 {c}][ · 副本缺失 {w}]（MM-DD HH:MM）``。
        """
        if base is not None:
            self._scope_base = base
        text = self._scope_base or "本期档案 0 只 · 文件 0 · 链接 0"
        report = self._scope_report()
        if report is None:
            self.lb_scope.setText(text)
            self.lb_scope.setToolTip("")
            return
        suffix = f" · 体检 正常 {report.ok}/缺失 {report.missing}"
        if report.changed:
            suffix += f" · 已变更 {report.changed}"
        if report.copy_missing:
            suffix += f" · 副本缺失 {report.copy_missing}"
        suffix += f"（{fmt_time_short(report.checked_at)}）"
        full = text + suffix
        self.lb_scope.setText(full)
        scope_text = "全部期" if report.scope == "all" else (report.end_date or "本期")
        self.lb_scope.setToolTip(
            f"{full}\n体检：{report.counts_text()} · 范围 {scope_text} · {report.checked_at or '—'}"
        )

    def _refresh_detail(self) -> None:
        code = self._selected_code
        if not code or not self._selected_end:
            self._detail_items = []
            self._detail_meta = None
            self.detail_model.set_rows([])
            self.lb_detail_title.setText("条目明细")
            self.detail_table.empty_text = "选中上方档案查看 文件 / 链接"
            self.detail_table.viewport().update()
            return
        try:
            detail = self._store.archive(code, self._selected_end)
        except Exception:  # noqa: BLE001
            log.exception("读取档案详情失败 · %s · %s", code, self._selected_end)
            detail = None
        self._detail_meta = detail
        items: list[DetailItem] = []
        if detail is not None:
            end = self._selected_end
            report = self._check_reports.get(end)
            report_all = self._check_reports.get("*")
            hosted_root = self._store.hosted_root
            for f in detail.files:
                # 实时态：弹窗/明细/打开判定唯一来源（不信任内存报告）
                live_state, _live_label = entry_status(f, hosted_root)
                f.open_state = live_state
                f.exists = live_state != CHECK_MISSING
                # 报告优先、无项回退实时（D6）
                check_item: CheckItem | None = None
                from_report = False
                if report is not None and f.id in report.items:
                    check_item = report.items[f.id]
                    from_report = True
                elif report_all is not None and f.id in report_all.items:
                    check_item = report_all.items[f.id]
                    from_report = True
                if check_item is not None:
                    state = check_item.state
                    actual_size = int(check_item.actual_size or 0)
                    actual_mtime = check_item.actual_mtime
                else:
                    state = live_state
                    actual_size = 0
                    actual_mtime = ""
                storage = f.storage
                status = check_label(state, storage)
                # 大小列（docs/44 §5 矩阵）
                if state in (CHECK_MISSING, CHECK_COPY_MISSING):
                    size_text = "—"
                elif state == CHECK_CHANGED and storage == STORAGE_HOSTED:
                    size_text = fmt_size(actual_size)
                else:
                    size_text = fmt_size(f.size_bytes)
                items.append(
                    DetailItem(
                        kind="file",
                        ref_id=f.id,
                        type_label=f.doc_type_label,
                        title=f.title,
                        pub_date=f.pub_date,
                        status=status,
                        size_or_source=size_text,
                        path=f.path,
                        note=f.note,
                        missing=state == CHECK_MISSING,
                        mtime=f.mtime,
                        added_at=f.added_at,
                        file_id=f.id,
                        storage=storage,
                        hosted_rel=f.hosted_rel,
                        sha256=f.sha256,
                        open_state=live_state,
                        check_state=state,
                        actual_size=actual_size,
                        actual_mtime=actual_mtime,
                        size_bytes=f.size_bytes,
                        from_report=from_report,
                    )
                )
            for l in detail.links:
                items.append(
                    DetailItem(
                        kind="link",
                        ref_id=l.id,
                        type_label=l.link_type_label,
                        title=l.title,
                        pub_date=l.pub_date,
                        status="已登记",
                        size_or_source=host_of(l.url),
                        url=l.url,
                        note=l.note,
                        missing=False,
                        added_at=l.added_at,
                    )
                )
        self._detail_items = items
        self.detail_model.set_rows(items)
        name = ""
        if detail is not None:
            name = detail.name or ""
        if not name:
            row = next((r for r in self._archives if r.ts_code == code), None)
            name = row.name if row is not None else ""
        label = f"{code} {name}".strip()
        if detail is None:
            self.lb_detail_title.setText("条目明细")
            empty = "选中上方档案查看 文件 / 链接"
        elif not items:
            self.lb_detail_title.setText(f"条目明细 · {label}（无文件 / 链接）")
            empty = "该档案暂无文件或链接（仅结论 / 标签 / 备注）"
        else:
            nf = sum(1 for i in items if i.kind == "file")
            nl = len(items) - nf
            self.lb_detail_title.setText(f"条目明细 · {label}（文件 {nf} · 链接 {nl}）")
            empty = ""
        self.detail_table.empty_text = empty
        self.detail_table.viewport().update()

    def _refresh_coverage(self, ov: PeriodOverview) -> None:
        rows: list[list[str]] = []
        fg: list[list[QColor | None]] = []

        # 1) 股东户数
        h: HolderStat | None = ov.holder
        if h is not None and h.raw_rows > 0:
            state = h.state_label
            color = {
                rp.STATE_STABLE: GREEN,
                rp.STATE_FROZEN: BLUE,
                rp.STATE_COLLECTING: AMBER,
            }.get(h.state, MUTED)
            rows.append([
                "股东户数", state, f"沪深 {h.valid_shsz} 只", str(h.raw_rows),
                str(h.multi_codes), str(h.revised_codes), str(h.null_codes),
                h.max_ann_date or "—", h.fetched_at or "—", str(h.pages),
            ])
            fg.append([None, color, None, None, None, None, None, None, None, None])
        else:
            rows.append(["股东户数", "未拉取", "—", "—", "—", "—", "—", "—", "—", "—"])
            fg.append([None] + [MUTED] * 9)

        def _top_row(label: str, stat, text: str) -> tuple[list[str], list[QColor | None]]:
            if stat is not None and stat.boards > 0:
                state = "全市场" if stat.is_full_market(ov.universe) else "样本"
                cov = f"沪深 {stat.shsz_stocks} 只"
                if stat.bj_stocks:
                    cov += f" · 北交 {stat.bj_stocks}"
                return (
                    [
                        label, state, cov, str(stat.raw_rows), str(stat.multi_ann_codes),
                        str(stat.dup_name_codes), "—", stat.max_ann_date or "—",
                        stat.fetched_at or "—", str(stat.pages),
                    ],
                    [None, TOP_COLORS.get(state, MUTED), None, None, None, None, MUTED, None, None, None],
                )
            return (
                [label, text, "—", "—", "—", "—", "—", "—", "—", "—"],
                [None] + [MUTED] * 9,
            )

        for label, stat, text in (
            ("十大流通股东", ov.float_stat, ov.float_text),
            ("十大股东", ov.holders_stat, ov.holders_text),
        ):
            r, c = _top_row(label, stat, text)
            rows.append(r)
            fg.append(c)
        self.coverage_model.set_rows(rows, fg)
        self._refresh_period_memo(ov.end_date)

    def _refresh_period_memo(self, end_date: str) -> None:
        """覆盖 Tab 顶部「期级备注：…」行（docs/46 A2）：无备注「—」；tooltip 放全文。"""
        memo = ""
        if end_date:
            try:
                memo = self._store.memo_of(end_date)
            except Exception:  # noqa: BLE001
                log.exception("读取期级备注失败 · %s", end_date)
        if memo:
            self.lb_period_memo.setText(f"期级备注：{memo}")
            self.lb_period_memo.setToolTip(memo)
        else:
            self.lb_period_memo.setText("期级备注：—")
            self.lb_period_memo.setToolTip("本期暂无期级备注 · 点右侧【编辑期级备注】填写（≤500 字）")

    def _refresh_revisions(self, end_date: str) -> None:
        try:
            rows = self._store.revisions(end_date)
        except Exception:  # noqa: BLE001
            log.exception("读取修订日志失败 · %s", end_date)
            rows = []
        self.rev_model.set_rows(rows)
        if rows:
            self.rev_info.setText(
                f"{end_date} · 共 {len(rows)} 条值变更记录（空值补数 / 数值修订 / 同日冲突；同值重复公告不记）"
            )
        else:
            self.rev_info.setText(f"{end_date} · 本期暂无修订记录（同值重复公告不记修订）")

    # ---------------- 选择联动 ----------------
    def _on_period_row_changed(self, *_args) -> None:
        idx = self.period_table.currentIndex()
        row = idx.row() if idx.isValid() else -1
        if not (0 <= row < len(self._view_periods)):
            if self._selected_end:
                self._selected_end = ""
                self._refresh_right_panel()
                self._update_stat_label()
            return
        end = self._view_periods[row].end_date
        if end == self._selected_end:
            return
        self._selected_end = end
        if self._archives_end != end:
            self._selected_code = ""
        self._refresh_right_panel()
        self._update_stat_label()

    def select_period(self, end_date: str) -> bool:
        """编程入口：在当前筛选结果里选中某个报告期（不存在返回 False）。"""
        for i, ov in enumerate(self._view_periods):
            if ov.end_date == end_date:
                sm = self.period_table.selectionModel()
                sm.blockSignals(True)
                self.period_table.setCurrentIndex(self.period_model.index(i, 0))
                self.period_table.selectRow(i)
                sm.blockSignals(False)
                self._selected_end = end_date
                if self._archives_end != end_date:
                    self._selected_code = ""
                self._refresh_right_panel()
                self._update_stat_label()
                return True
        return False

    def select_archive(self, ts_code: str) -> bool:
        """编程入口：在当前期档案表里选中某只股票并刷新明细（不存在返回 False）。"""
        for i, row in enumerate(self._archives):
            if row.ts_code == ts_code:
                sm = self.archive_table.selectionModel()
                sm.blockSignals(True)
                self.archive_table.setCurrentIndex(self.archive_model.index(i, 0))
                self.archive_table.selectRow(i)
                sm.blockSignals(False)
                self._selected_code = ts_code
                self._refresh_detail()
                self._sync_buttons()
                return True
        return False

    def _on_archive_selected(self, *_args) -> None:
        idx = self.archive_table.currentIndex()
        row = idx.row() if idx.isValid() else -1
        code = self._archives[row].ts_code if 0 <= row < len(self._archives) else ""
        if code == self._selected_code:
            return
        self._selected_code = code
        self._refresh_detail()
        self._sync_buttons()

    def _on_archive_header(self, section: int) -> None:
        if not (0 <= section < len(ARCHIVE_COLUMNS)):
            return
        key = ARCHIVE_COLUMNS[section][0]
        if key == self._archive_sort_key:
            self._archive_sort_desc = not self._archive_sort_desc
        else:
            self._archive_sort_key = key
            self._archive_sort_desc = key in {"files", "links", "updated"}
        self._reload_archives(keep_code=self._selected_code)

    def _on_search_changed(self, *_args) -> None:
        if self._suspended or not self._selected_end:
            return
        self._reload_archives(keep_code=self._selected_code)
        self._update_stat_label()

    def _sync_buttons(self) -> None:
        has_period = bool(self._selected_end)
        has_archives = bool(self._archives)
        self.btn_new.setEnabled(has_period)
        self.btn_export.setEnabled(has_period and has_archives)
        if has_archives:
            self.btn_export.setToolTip("导出本期档案清单 CSV（含文件 / 链接明细，UTF-8 BOM）")
        else:
            self.btn_export.setToolTip("本期没有可导出的内容")
        if not has_period:
            self.btn_new.setToolTip("请先在左侧选择报告期")
        self._apply_check_ui()
        self._sync_write_buttons()

    # ---------------- 本期写操作（docs/46 C1：封存/重开 · 拉取户数 · 回填十大） ----------------
    def _write_dataset(self) -> str:
        return str(self.cb_write_ds.currentData() or DATASET_FLOATHOLDERS)

    def _on_write_ds_changed(self, *_args) -> None:
        self._sync_write_buttons()

    def _sync_write_buttons(self) -> None:
        """写操作行联动（docs/46 §4.2）：无期次全禁；写/体检运行中禁（回填运行中 = 取消/取消中…）。"""
        ov = self._selected_overview()
        running = self._write_running
        checking = self._check_running
        blocked = running or checking
        holder = ov.holder if ov is not None else None
        has_holder = holder is not None and holder.raw_rows > 0
        frozen = bool(has_holder and (holder.frozen or holder.state == rp.STATE_FROZEN))

        # 封存 / 重开
        self.btn_freeze.setText("重开" if frozen else "封存")
        if running:
            self.btn_freeze.setEnabled(False)
            self.btn_freeze.setToolTip("写操作进行中，完成后再试")
        elif checking:
            self.btn_freeze.setEnabled(False)
            self.btn_freeze.setToolTip("体检进行中，完成后再试")
        elif ov is None:
            self.btn_freeze.setEnabled(False)
            self.btn_freeze.setToolTip("请先在左侧选择报告期")
        elif not has_holder:
            self.btn_freeze.setEnabled(False)
            self.btn_freeze.setToolTip("本期尚未拉取股东户数，无法封存（先点【拉取户数】）")
        else:
            self.btn_freeze.setEnabled(True)
            self.btn_freeze.setToolTip(
                "封存本期：不参与自动刷新；手动刷新发现新修订会标「已封存·有修订」。\n"
                "重开后回到「采集中」并清空无变化计数"
            )

        # 拉取 / 刷新 股东户数
        self.btn_fetch.setText("刷新户数" if has_holder else "拉取户数")
        if running:
            self.btn_fetch.setEnabled(False)
            self.btn_fetch.setToolTip("写操作进行中，完成后再试")
        elif checking:
            self.btn_fetch.setEnabled(False)
            self.btn_fetch.setToolTip("体检进行中，完成后再试")
        elif ov is None:
            self.btn_fetch.setEnabled(False)
            self.btn_fetch.setToolTip("请先在左侧选择报告期")
        else:
            self.btn_fetch.setEnabled(True)
            self.btn_fetch.setToolTip(
                "拉取/刷新本期股东户数（约 1–2 个请求，自动翻页）\n"
                "幂等：原始公告只增不删，当前值自动重建。\n"
                "只读写 holder_* 与 holder_period_stat，不动 top10_*"
            )

        # 回填口径下拉
        self.cb_write_ds.setEnabled(bool(ov is not None) and not blocked)

        # 回填 / 刷新 / 取消 / 取消中…
        if running and self._write_kind == "backfill":
            if self._cancel_requested:
                self.btn_backfill.setText("取消中…")
                self.btn_backfill.setEnabled(False)
                self.btn_backfill.setToolTip("正在取消：当前页返回后停止，本期不写入")
            else:
                self.btn_backfill.setText("取消")
                self.btn_backfill.setEnabled(True)
                self.btn_backfill.setToolTip("点击取消：当前页返回后停止，本期不写入")
        elif running:
            self.btn_backfill.setText("回填")
            self.btn_backfill.setEnabled(False)
            self.btn_backfill.setToolTip("写操作进行中，完成后再试")
        elif checking:
            self.btn_backfill.setText("回填")
            self.btn_backfill.setEnabled(False)
            self.btn_backfill.setToolTip("体检进行中，完成后再试")
        elif ov is None:
            self.btn_backfill.setText("回填")
            self.btn_backfill.setEnabled(False)
            self.btn_backfill.setToolTip("请先在左侧选择报告期")
        else:
            ds = self._write_dataset()
            stat = ov.float_stat if ds == DATASET_FLOATHOLDERS else ov.holders_stat
            has_rows = stat is not None and stat.boards > 0
            self.btn_backfill.setText("刷新" if has_rows else "回填")
            if ov.in_top10_window:
                self.btn_backfill.setEnabled(True)
                self.btn_backfill.setToolTip(
                    "回填本期所选的十大口径（约 8–10 页 / 40–50 秒，可取消）\n"
                    "仅最近 8 个已完成季末窗口内可用（更早显示「窗口外」）"
                )
            else:
                self.btn_backfill.setEnabled(False)
                self.btn_backfill.setToolTip(
                    "不在十大股东回填窗口（最近 8 个已完成季末）内，不可回填"
                )

        # 期级备注编辑（docs/46 A2）：无期次 / 写 / 体检运行中禁用
        if running:
            self.btn_edit_memo.setEnabled(False)
            self.btn_edit_memo.setToolTip("写操作进行中，完成后再试")
        elif checking:
            self.btn_edit_memo.setEnabled(False)
            self.btn_edit_memo.setToolTip("体检进行中，完成后再试")
        elif ov is None:
            self.btn_edit_memo.setEnabled(False)
            self.btn_edit_memo.setToolTip("请先在左侧选择报告期")
        else:
            self.btn_edit_memo.setEnabled(True)
            self.btn_edit_memo.setToolTip(
                "为本期写一条整期说明（≤500 字；存 period_memo 表，不改 dim_report_period.note）"
            )

        # 状态小字
        if running and self._write_kind == "backfill":
            state = "回填中… 可取消"
        elif running:
            state = "拉取中…"
        else:
            state = "写操作只影响本期"
        self.lb_write_state.setText(state)
        self.lb_write_state.setToolTip(state)

        # 批量建档运行中：期次写操作与期级备注一律禁用，避免并发写
        if self._batch_running:
            for w in (
                self.btn_freeze,
                self.btn_fetch,
                self.btn_backfill,
                self.btn_edit_memo,
                self.cb_write_ds,
            ):
                w.setEnabled(False)
                w.setToolTip("批量建档进行中，完成后再试")

        # 写操作 / 批量建档运行中禁用会改期次 / 档案 / 筛选的控件（tabs 只读仍可切）
        locked = running or self._batch_running
        self.btn_refresh.setEnabled(not locked)
        for w in (self.cb_year, self.cb_kind, self.cb_status, self.cb_tag, self.ed_stock, self.chk_archive):
            w.setEnabled(not locked)
        self.period_table.setEnabled(not locked)
        if locked:
            self.btn_new.setEnabled(False)
            self.btn_export.setEnabled(False)
            self.ed_search.setEnabled(False)
        else:
            has_period = bool(self._selected_end)
            self.ed_search.setEnabled(has_period)
            self.btn_new.setEnabled(has_period)
            self.btn_export.setEnabled(has_period and bool(self._archives))
        self._apply_batch_ui()

    def _apply_batch_ui(self) -> None:
        """批量建档按钮三态：空闲「批量建档…」/ 运行中「取消批量建档」/ 取消中禁用。"""
        if not hasattr(self, "btn_batch"):
            return
        if self._batch_running:
            if self._batch_cancel_requested:
                self.btn_batch.setText("取消中…")
                self.btn_batch.setEnabled(False)
            else:
                self.btn_batch.setText("取消批量建档")
                self.btn_batch.setEnabled(True)
            self.btn_batch.setToolTip("正在批量建档：点击请求取消（当前股票完成后停止，已建档保留）")
            return
        self.btn_batch.setText("批量建档…")
        if not self._selected_end:
            self.btn_batch.setEnabled(False)
            self.btn_batch.setToolTip("请先在左侧选择报告期")
        elif self._write_running or self._check_running:
            self.btn_batch.setEnabled(False)
            self.btn_batch.setToolTip("写操作或体检进行中，完成后再试")
        else:
            self.btn_batch.setEnabled(True)
            self.btn_batch.setToolTip(
                "按 CSV 清单（首列股票代码，逗号分隔）为当前报告期批量建档；默认自动导入结构化信息"
            )

    def _apply_write_ui(self) -> None:
        """写操作开始/结束时的统一刷新（体检按钮三态 + 写操作行 + 其余控件）。"""
        self._apply_check_ui()
        self._sync_write_buttons()

    def _log_period_event(
        self,
        end: str,
        action: str,
        *,
        target: str = "",
        summary: str = "",
        field: str = "",
        old_value: str = "",
        new_value: str = "",
    ) -> bool:
        """期次写操作留痕（审计旁路）：失败只 warning，返回 False 由调用方在 hint 尾缀「（留痕未记）」。"""
        try:
            return bool(
                self._store.log_period_event(
                    end,
                    action,
                    target=target,
                    summary=summary,
                    field=field,
                    old_value=old_value,
                    new_value=new_value,
                )
            )
        except Exception:  # noqa: BLE001 —— 留痕失败不回退业务
            log.warning("期次留痕写入失败 · %s · %s", end, action, exc_info=True)
            return False

    def _on_edit_memo_clicked(self) -> None:
        """覆盖 Tab【编辑期级备注】（docs/46 A2）：QInputDialog 多行 → set_memo → 留痕 → reload → hint。"""
        if self._write_running or self._check_running:
            self._hint("写操作进行中，完成后再试")
            return
        end = self._selected_end
        if not end:
            self._hint("请先在左侧选择报告期")
            return
        try:
            old = self._store.memo_of(end)
        except Exception as exc:  # noqa: BLE001
            log.exception("读取期级备注失败 · %s", end)
            self._error(f"{end} 读取期级备注失败 · {friendly_error(str(exc))}")
            return
        text, ok = QInputDialog.getMultiLineText(
            self, "期级备注", f"{end} 整期说明（≤500 字）：", old
        )
        if not ok:
            return
        new = str(text or "").strip()
        if new == old:
            self._hint(f"{end} 期级备注未变化")
            return
        try:
            self._store.set_memo(end, new)
        except PeriodArchiveError as exc:
            self._error(str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            log.exception("保存期级备注失败 · %s", end)
            self._error(f"{end} 期级备注保存失败 · {friendly_error(str(exc))}")
            return
        summary = "修改期级备注" if new else "清除期级备注"
        logged = self._log_period_event(
            end,
            "update",
            target="期级备注",
            summary=summary,
            field="memo",
            old_value=old,
            new_value=new,
        )
        text_out = f"{end} 期级备注已保存" if new else f"{end} 期级备注已清除"
        if not logged:
            text_out += "（留痕未记）"
        self.reload(keep_end=end, hint=False)   # 留痕先落库再 reload，留痕 Tab 才含本次
        self._hint(text_out)

    def _on_toggle_freeze(self) -> None:
        """封存 / 重开 本期股东户数（同步；docs/46 §4.3 文案与旧对话框逐字一致）。"""
        if self._write_running or self._check_running:
            self._hint("写操作进行中，完成后再试")
            return
        end = self._selected_end
        if not end:
            self._hint("请先在左侧选择报告期")
            return
        ov = self._selected_overview()
        holder = ov.holder if ov is not None else None
        if holder is None or holder.raw_rows <= 0:
            self._hint(f"{end} 尚未拉取，无法封存")
            return
        was_frozen = bool(holder.frozen) or holder.state == rp.STATE_FROZEN
        label = "重开" if was_frozen else "封存"
        try:
            from core.holder_num import HolderNumStore  # 懒 import：只在点击时加载

            ok = HolderNumStore(str(self._store.path)).set_frozen(end, not was_frozen)
        except Exception as exc:  # noqa: BLE001 —— 旧对话框未捕获；新页转提示不崩
            log.exception("封存/重开失败 · %s", end)
            self._error(f"{end} {label}失败 · {friendly_error(str(exc))}")
            return
        if not ok:
            self.reload(keep_end=end, hint=False)
            self._hint(f"{end} 没有期次统计记录，无法修改封存状态")
            return
        if was_frozen:
            text = f"{end} 已重开 · 回到采集中，可重新刷新"
            action, summary = "reopen", f"重开 {end}"
        else:
            text = f"{end} 已封存 · 不参与自动刷新；手动刷新发现新修订会标「已封存·有修订」"
            action, summary = "freeze", f"封存 {end}"
        if not self._log_period_event(end, action, target="整期", summary=summary):
            text += "（留痕未记）"
        self.reload(keep_end=end, hint=False)   # 留痕先落库再 reload，留痕 Tab 才含本次
        self._hint(text)
        self.data_changed.emit("periods")

    def _on_fetch_clicked(self) -> None:
        """【拉取户数 / 刷新户数】按钮。"""
        if self._write_running or self._check_running:
            self._hint("写操作进行中，完成后再试")
            return
        end = self._selected_end
        if not end:
            self._hint("请先在左侧选择报告期")
            return
        self._start_fetch(end)

    def _start_fetch(self, end: str = "") -> bool:
        """启动股东户数拉取 worker（复用 ui.holders_page.HolderFetchWorker；无取消）。"""
        if self._check_running or self._write_running:
            return False
        end = str(end or self._selected_end)
        if not end:
            return False
        from ui.holders_page import HolderFetchWorker  # 懒 import 复用既有 worker

        worker = HolderFetchWorker(str(self._store.path), [end])
        self._write_running = True
        self._write_kind = "fetch"
        self._write_end = end
        self._write_ds = ""
        self._cancel_requested = False
        self._write_worker = worker
        self._emit_busy(True)
        self._apply_write_ui()
        self._hint(f"正在拉取 {end} 的股东户数（约 1–2 个请求，自动翻页）…")
        self._say(f"拉取股东户数 · {end}")
        worker.progress.connect(self._on_write_progress)
        self._run_worker(worker, self._on_write_done, self._on_write_failed)
        return True

    def _on_backfill_clicked(self) -> None:
        """【回填 / 刷新】按钮：空闲 → 启动；回填运行中 → 取消（其余运行中不发请求）。"""
        if self._write_running:
            if self._write_kind != "backfill" or self._cancel_requested:
                return
            self._cancel_requested = True
            worker = self._write_worker
            if worker is not None and hasattr(worker, "cancel"):
                try:
                    worker.cancel()
                except Exception as exc:  # noqa: BLE001 —— 取消失败不阻断界面恢复
                    log.warning("回填取消失败：%s", exc)
            self._sync_write_buttons()
            self._hint("正在取消…（当前页返回后停止，本期不写入）")
            self._say("正在取消…（当前页返回后停止，本期不写入）")
            return
        if self._check_running:
            self._hint("写操作进行中，完成后再试")
            return
        self._start_backfill()

    def _start_backfill(self, end: str = "", dataset: str = "", poster=None) -> bool:
        """启动十大股东按期回填 worker（复用 Top10PeriodBackfillWorker；有取消）。"""
        if self._check_running or self._write_running:
            return False
        end = str(end or self._selected_end)
        ds = str(dataset or self._write_dataset())
        if ds not in WRITE_DS_LABELS:
            ds = DATASET_FLOATHOLDERS
        if not end:
            return False
        ov = self._selected_overview()
        if end == self._selected_end and ov is not None and not ov.in_top10_window:
            self._hint(f"{end} 不在十大股东回填窗口内（最近 8 个已完成季末）")
            return False
        dslabel = WRITE_DS_LABELS.get(ds, ds)
        from ui.top10_page import Top10PeriodBackfillWorker  # 懒 import 复用既有 worker

        worker = Top10PeriodBackfillWorker(str(self._store.path), ds, end, poster=poster)
        self._write_running = True
        self._write_kind = "backfill"
        self._write_end = end
        self._write_ds = ds
        self._cancel_requested = False
        self._write_worker = worker
        self._emit_busy(True)
        self._apply_write_ui()
        self._hint(f"正在回填 {end} · {dslabel}（约 9–10 页 / 45–50 秒，可取消）…")
        self._say(f"回填十大股东 · {dslabel} · {end}")
        worker.progress.connect(self._on_write_progress)
        self._run_worker(worker, self._on_write_done, self._on_write_failed)
        return True

    def _write_callback_is_current(self) -> bool:
        """过期 worker 的迟到信号一律忽略（reload / shutdown 后）。"""
        try:
            sender = self.sender()
        except Exception:  # noqa: BLE001
            sender = None
        if sender is None:
            return True
        return sender is self._write_worker

    def _on_write_progress(self, payload) -> None:
        """写操作进度：回填进状态栏（`回填 {t}` 同时进 hint，仿旧对话框）；拉取进 hint。"""
        if not self._write_callback_is_current():
            return
        text = str(payload or "")
        if not text:
            return
        if self._write_kind == "backfill":
            self._hint(f"回填 {text}")
            dslabel = WRITE_DS_LABELS.get(self._write_ds, self._write_ds)
            self._say(f"回填 {dslabel} {self._write_end} · {text}")
        else:
            self._hint(text)
            self._say(text)

    def _reset_write_state(self) -> None:
        """复位写操作状态机（不发信号、不改按钮；调用方随后 reload / 同步）。"""
        self._write_running = False
        self._write_kind = ""
        self._write_end = ""
        self._write_ds = ""
        self._cancel_requested = False
        self._write_worker = None
        self._emit_busy(False)

    def _on_write_done(self, payload) -> None:
        """写操作成功：复位 → 留痕（独立事务）→ reload（留痕 Tab 含本次）→ hint → 广播。"""
        if not self._write_callback_is_current():
            return
        kind = self._write_kind
        end = self._write_end
        ds = self._write_ds
        self._reset_write_state()
        if kind == "fetch":
            results = payload if isinstance(payload, (list, tuple)) else [payload]
            summary = ""
            if results:
                summary = str(getattr(results[0], "summary", "") or "")
            text = summary or f"{end} 拉取完成"
            log_summary = f"拉取 {end} · {summary}" if summary else f"拉取 {end}"
            logged = self._log_period_event(end, "fetch", target="股东户数", summary=log_summary)
        else:
            dslabel = WRITE_DS_LABELS.get(ds, ds)
            pages = int(getattr(payload, "pages", 0) or 0)
            rows = int(getattr(payload, "rows_fetched", 0) or 0)
            try:
                elapsed = float(getattr(payload, "elapsed_s", 0.0) or 0.0)
            except (TypeError, ValueError):
                elapsed = 0.0
            summ = f"{pages} 页 · {rows} 行 · {elapsed:.0f} s"
            text = f"{end} 回填完成 · {summ}"
            logged = self._log_period_event(
                end, "backfill", target=dslabel, summary=f"回填 {end} · {summ}"
            )
        if not logged:
            text += "（留痕未记）"
        self.reload(keep_end=end, hint=False)   # 留痕先落库再 reload，留痕 Tab 才含本次
        self._hint(text)
        self.data_changed.emit("periods")

    def _on_write_failed(self, payload) -> None:
        """写操作失败/取消：复位 → reload → 失败或取消文案（不写留痕、不广播）。"""
        if not self._write_callback_is_current():
            return
        kind = self._write_kind
        end = self._write_end
        cancelled = bool(self._cancel_requested)
        self._reset_write_state()
        self.reload(keep_end=end, hint=False)
        msg = str(payload or "")
        if kind == "backfill" and cancelled:
            text = f"已取消 · {end} 未写入"
            self._hint(text)
            self._say(text)
            return
        if kind == "fetch":
            self._hint(f"{end} 拉取失败 · {friendly_error(msg)}")
        else:
            self._hint(f"回填失败 · {friendly_error(msg)}")

    def _abort_write_state(self) -> None:
        """取消在跑的写操作并复位状态（shutdown 用）；迟到回调按 sender 失效。"""
        worker = self._write_worker
        if worker is not None and hasattr(worker, "cancel"):
            try:
                worker.cancel()
            except Exception:  # noqa: BLE001
                pass
        was_running = self._write_running
        self._write_running = False
        self._write_kind = ""
        self._write_end = ""
        self._write_ds = ""
        self._cancel_requested = False
        self._write_worker = None
        if was_running:
            self._emit_busy(False)

    def refresh_from_peer(self, source: str) -> None:
        """跨页刷新广播的接收端（docs/46 C1）：只读重读本地，绝不反发 data_changed。"""
        if self._write_running or self._check_running:
            return
        self.reload(keep_end=self._selected_end or None, hint=False)

    def apply_preset(self, code: str = "", end_date: str = "", dataset: str = "") -> bool:
        """跳转预选入口（docs/46 §2.1.4）：设口径 → 清筛选 → reload → select_period →（可选）select_archive。"""
        ds = str(dataset or "").strip()
        if ds in WRITE_DS_LABELS:
            idx = self.cb_write_ds.findData(ds)
            if idx >= 0:
                self.cb_write_ds.blockSignals(True)
                self.cb_write_ds.setCurrentIndex(idx)
                self.cb_write_ds.blockSignals(False)
        self._suspended = True
        try:
            for combo in (self.cb_year, self.cb_kind, self.cb_status, self.cb_tag):
                combo.blockSignals(True)
                combo.setCurrentIndex(0)
                combo.blockSignals(False)
            self._tag_filter = ""
            self._tag_periods = set()
            for edit in (self.ed_stock, self.ed_search):
                edit.blockSignals(True)
                edit.clear()
                edit.blockSignals(False)
            self.chk_archive.blockSignals(True)
            self.chk_archive.setChecked(False)
            self.chk_archive.blockSignals(False)
        finally:
            self._suspended = False
        end = str(end_date or "").strip()
        self.reload(keep_end=end or None, hint=False)
        if end and not self.select_period(end):
            self._hint(f"未找到报告期 {end}")
            return False
        if code:
            self.select_archive(code)
        return True

    # ---------------- 一键体检（docs/44 T10：只读、结果仅存内存） ----------------
    def _apply_check_ui(self) -> None:
        """体检按钮三态：空闲「一键体检」/ 运行中「取消」/ 取消中「取消中…」禁用。"""
        if self._check_running:
            if self._check_cancel_requested:
                self.btn_check.setText("取消中…")
                self.btn_check.setEnabled(False)
            else:
                self.btn_check.setText("取消")
                self.btn_check.setEnabled(True)
            self.btn_check.setToolTip("正在体检：点击请求取消（本次结果不会应用）")
            return
        self.btn_check.setText("一键体检")
        self.btn_check.setEnabled(bool(self._selected_end) and not self._write_running)
        self.btn_check.setToolTip(
            "只读体检本期文件：逐个核对登记路径是否存在、大小是否变化（不写库、不删记录）"
        )

    def _abort_check_state(self) -> None:
        """取消在跑的体检并复位状态（reload / 关闭用）；迟到回调按 sender 失效。"""
        worker = self._check_worker
        if worker is not None:
            try:
                worker.cancel()
            except Exception:  # noqa: BLE001
                pass
        self._check_worker = None
        was_running = self._check_running
        self._check_running = False
        self._check_cancel_requested = False
        if was_running:
            self._emit_busy(False)
        if hasattr(self, "btn_check"):
            self._apply_check_ui()

    def _on_check_clicked(self) -> None:
        """【一键体检】按钮：空闲 → 启动本期体检；运行中 → 请求取消。"""
        if self._check_running:
            if self._check_cancel_requested:
                return
            self._check_cancel_requested = True
            worker = self._check_worker
            if worker is not None:
                try:
                    worker.cancel()
                except Exception:  # noqa: BLE001
                    pass
            self._apply_check_ui()
            return
        if not self._selected_end:
            self._hint("请先在左侧选择报告期")
            return
        self._start_check("period")

    def _start_check(self, scope: str = "period") -> bool:
        """启动体检后台任务（scope ∈ {"period", "all"}）。"""
        if self._check_running:
            return False
        if self._write_running:
            self._hint("写操作进行中，完成后再试")
            return False
        if scope == "period" and not self._selected_end:
            self._hint("请先在左侧选择报告期")
            return False
        self._check_running = True
        self._check_cancel_requested = False
        self._apply_check_ui()
        self._emit_busy(True)
        end = self._selected_end if scope == "period" else ""
        worker = PeriodCheckWorker(
            self._store.path,
            end_date=end,
            scope=scope,
            hosted_root=self._store.hosted_root,
        )
        self._check_worker = worker
        worker.progress.connect(self._on_check_progress)
        self._run_worker(worker, self._on_check_done, self._on_check_failed)
        return True

    def _check_callback_is_current(self) -> bool:
        """过期 worker 的迟到信号一律忽略（reload / 关闭后）。"""
        try:
            sender = self.sender()
        except Exception:  # noqa: BLE001
            sender = None
        if sender is None:
            return True
        return sender is self._check_worker

    def _on_check_progress(self, payload) -> None:
        """体检进度只进状态栏（`_say`），不刷 `lb_hint`。"""
        if not self._check_callback_is_current():
            return
        text = ""
        if isinstance(payload, dict):
            text = str(payload.get("text") or "")
            if not text:
                text = f"正在体检 {payload.get('done', 0)}/{payload.get('total', 0)}…"
        elif payload is not None:
            text = str(payload)
        if text:
            self._say(text)

    def _on_check_done(self, report) -> None:
        """体检完成：缓存报告、给出 P1/P2/P5 文案、刷新明细与范围后缀。"""
        if not self._check_callback_is_current():
            return
        if not isinstance(report, CheckReport):
            self._on_check_failed({"code": "E03", "message": "体检结果无效"})
            return
        self._check_reports[report.end_date or "*"] = report
        is_all = report.scope == "all" or not report.end_date
        if report.total == 0:
            self._hint("暂无可体检的文件" if is_all else "本期暂无文件可体检")
        elif report.bad == 0:
            if is_all:
                text = (
                    f"体检完成 · 全部 {report.periods} 期 / 文件 {report.total} 份："
                    f"正常 {report.ok} · 用时 {report.elapsed_s:.1f}s"
                )
            else:
                text = (
                    f"体检完成 · 本期 {report.total} 份：正常 {report.ok} · "
                    f"用时 {report.elapsed_s:.1f}s"
                )
            self._hint(text)
        else:
            parts: list[str] = []
            if report.missing:
                parts.append(f"缺失 {report.missing}")
            if report.changed:
                parts.append(f"已变更 {report.changed}")
            if report.copy_missing:
                parts.append(f"副本缺失 {report.copy_missing}")
            self._warn(
                f"体检发现 {report.bad} 份异常：{' · '.join(parts)}（记录保留，未自动删除）"
            )
        self._check_running = False
        self._check_cancel_requested = False
        self._check_worker = None
        self._emit_busy(False)
        self._apply_check_ui()
        if report.scope == "all" or report.end_date == self._selected_end:
            self._refresh_detail()
        self._update_scope_text()

    def _on_check_failed(self, payload) -> None:
        """体检失败/取消：E04 → P3（不写入报告）；其它 → P4 errorHint。"""
        if not self._check_callback_is_current():
            return
        if isinstance(payload, dict):
            code = str(payload.get("code") or "")
            msg = str(payload.get("message") or "")
        else:
            code = ""
            msg = str(payload or "")
        if code == "E04":
            match = re.search(r"已检查\s*(\d+)\s*/\s*(\d+)", msg)
            if match:
                text = f"已取消体检（已检查 {match.group(1)}/{match.group(2)}），结果未应用"
            elif msg.strip():
                text = f"{msg.strip().rstrip('，')}，结果未应用"
            else:
                text = "已取消体检，结果未应用"
            self._hint(text)
        else:
            raw_msg = msg or "未知错误"
            self._error(f"体检失败 · {clip(raw_msg, 60)}")
            if len(raw_msg) > 60:
                # 提示行按 P4 截到 60 字，tooltip 保留全文
                self.lb_hint.setToolTip(f"体检失败 · {raw_msg}")
        self._check_running = False
        self._check_cancel_requested = False
        self._check_worker = None
        self._emit_busy(False)
        self._apply_check_ui()

    # ---------------- 批量建档（CSV 清单 · 默认自动导入结构化信息） ----------------
    def _on_batch_clicked(self) -> None:
        if self._batch_running:
            if self._batch_cancel_requested:
                return
            self._batch_cancel_requested = True
            worker = self._batch_worker
            if worker is not None:
                try:
                    worker.cancel()
                except Exception:  # noqa: BLE001
                    pass
            self._apply_batch_ui()
            self._say("正在取消批量建档：当前股票完成后停止…")
            return
        if not self._selected_end:
            self._hint("请先在左侧选择报告期")
            return
        if self._write_running or self._check_running:
            self._hint("写操作或体检进行中，完成后再试")
            return
        dlg = BatchArchiveDialog(self._store, self._selected_end, parent=self)
        result = dlg.exec()
        codes = list(dlg.result_codes)
        auto_import = bool(dlg.result_auto_import)
        dlg.deleteLater()
        if result != QDialog.Accepted or not codes:
            return
        self._start_batch(codes, auto_import)

    def _batch_callback_is_current(self) -> bool:
        try:
            sender = self.sender()
        except Exception:  # noqa: BLE001
            sender = None
        if sender is None:
            return True
        return sender is self._batch_worker

    def _start_batch(
        self,
        codes: list[str],
        auto_import: bool = True,
        poster=None,
    ) -> bool:
        """启动批量建档后台任务（``codes`` 为规范化后的股票代码列表）。"""
        if self._batch_running:
            return False
        if self._write_running or self._check_running:
            self._hint("写操作或体检进行中，完成后再试")
            return False
        end = self._selected_end
        if not end:
            self._hint("请先在左侧选择报告期")
            return False
        code_list = [str(c or "").strip() for c in codes if str(c or "").strip()]
        if not code_list:
            self._hint("清单为空，未启动批量建档")
            return False
        self._batch_running = True
        self._batch_cancel_requested = False
        self._apply_batch_ui()
        self._emit_busy(True)
        worker = PeriodBatchWorker(
            self._store,
            end,
            code_list,
            auto_import=bool(auto_import),
            poster=poster,
        )
        self._batch_worker = worker
        worker.progress.connect(self._on_batch_progress)
        self._run_worker(worker, self._on_batch_done, self._on_batch_failed)
        self._say(f"开始批量建档 {len(code_list)} 只（{end}）…")
        return True

    def _on_batch_progress(self, payload) -> None:
        if not self._batch_callback_is_current():
            return
        if isinstance(payload, dict):
            text = str(payload.get("text") or "")
        else:
            text = str(payload or "")
        if text:
            self._say(text)

    def _on_batch_done(self, result) -> None:
        if not self._batch_callback_is_current():
            return
        self._batch_running = False
        self._batch_cancel_requested = False
        self._batch_worker = None
        self._emit_busy(False)
        self._apply_batch_ui()
        if result is None or not hasattr(result, "summary_text"):
            self._error("批量建档结果无效")
            return
        self._last_batch_result = result
        end = str(getattr(result, "end_date", "") or self._selected_end)
        self.reload(keep_end=end, hint=False)
        summary = result.summary_text()
        detail = result.detail_text() if hasattr(result, "detail_text") else summary
        if result.created and not (result.failed or result.empty or result.cancelled):
            self._hint(summary)
        else:
            self._warn(summary)
        self.lb_hint.setToolTip(detail)
        log.info("批量建档 · %s", summary)
        try:
            QMessageBox.information(self, "批量建档完成", detail)
        except Exception:  # noqa: BLE001 —— 弹窗失败不影响结果提示
            pass

    def _on_batch_failed(self, payload) -> None:
        if not self._batch_callback_is_current():
            return
        if isinstance(payload, dict):
            msg = str(payload.get("message") or "")
        else:
            msg = str(payload or "")
        self._batch_running = False
        self._batch_cancel_requested = False
        self._batch_worker = None
        self._emit_busy(False)
        self._apply_batch_ui()
        raw_msg = msg or "未知错误"
        self._error(f"批量建档失败 · {clip(raw_msg, 60)}")
        self.lb_hint.setToolTip(f"批量建档失败 · {raw_msg}")

    def _abort_batch_state(self) -> None:
        """取消在跑的批量建档并复位状态（关闭 / 退出用）；已提交的档案保留。"""
        worker = self._batch_worker
        if worker is not None:
            try:
                worker.cancel()
            except Exception:  # noqa: BLE001
                pass
        self._batch_worker = None
        was_running = self._batch_running
        self._batch_running = False
        self._batch_cancel_requested = False
        if was_running:
            self._emit_busy(False)
        if hasattr(self, "btn_batch"):
            self._apply_batch_ui()

    def shutdown(self) -> None:
        """页面关闭/退出：取消失检、写操作与批量建档并等待后台线程结束（不留悬空 QThread）。"""
        self._abort_check_state()
        self._abort_write_state()
        self._abort_batch_state()
        deadline = time.monotonic() + 5.0
        app = QApplication.instance()
        while self._threads and time.monotonic() < deadline:
            if app is not None:
                app.processEvents()
            time.sleep(0.02)
        for thread in list(self._threads):
            try:
                thread.quit()
                thread.wait(1000)
            except Exception:  # noqa: BLE001
                pass

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    # ---------------- 动作：新建 / 编辑 / 删除 ----------------
    def _on_new_archive(self) -> bool:
        return self.open_archive_dialog("")

    def _on_edit_archive(self, ts_code: str | None = None) -> bool:
        code = ts_code if ts_code is not None else self._selected_code
        if not code:
            self._hint("请先在档案表选择一只股票")
            return False
        return self.open_archive_dialog(code)

    def open_archive_dialog(self, ts_code: str = "") -> bool:
        if not self._selected_end:
            self._hint("请先在左侧选择报告期")
            return False
        dlg = ArchiveDialog(
            self._store, self._selected_end, ts_code=ts_code, stocks=self._stocks, parent=self
        )
        result = dlg.exec()
        res = dlg.last_result
        saved_code = dlg.ts_code
        dlg.deleteLater()
        if result == QDialog.Accepted and res is not None:
            self._selected_code = saved_code
            self.reload(keep_end=self._selected_end, hint=False)
            self._hint(f"已保存 {res.summary}")
            log.info("保存报告期档案与页面同步 · %s", res.summary)
            return True
        return False

    def _hosted_count_for(self, code: str, end: str) -> int:
        """该档托管条目数（删除确认 P7 文案用）：优先 store 计数，失败回退明细/详情。"""
        try:
            count = int(self._store.hosted_count(code, end))
        except Exception:  # noqa: BLE001
            count = 0
        if count > 0:
            return count
        detail = self._detail_meta
        if detail is not None and self._selected_code == code:
            count = sum(1 for f in detail.files if f.storage == STORAGE_HOSTED)
            if count > 0:
                return count
        try:
            detail = self._store.archive(code, end)
        except Exception:  # noqa: BLE001
            detail = None
        if detail is not None:
            count = sum(1 for f in detail.files if f.storage == STORAGE_HOSTED)
        return count

    def delete_archive(self, ts_code: str | None = None) -> bool:
        code = ts_code if ts_code is not None else self._selected_code
        end = self._selected_end
        if not code or not end:
            self._hint("请先在档案表选择一只股票")
            return False
        row = next((r for r in self._archives if r.ts_code == code), None)
        nf = row.file_count if row is not None else 0
        nl = row.link_count if row is not None else 0
        name = row.name if row is not None else ""
        memo_flag = "有" if (row is not None and row.memo) else "无"
        nh = self._hosted_count_for(code, end)
        if nh > 0:
            # 含托管副本：同时删原文件 + 托管副本
            text = (
                f"删除 {code}{(' ' + name) if name else ''} 在 {end} 的档案："
                f"文件 {nf}（其中托管 {nh}）· 链接 {nl} · 备注 {memo_flag}？\n"
                f"将同时删除登记的磁盘文件：原文件 {nf} 个 + 托管副本 {nh} 份"
                f"（位于 {HOSTED_TIP_PREFIX}/）；被其它档案共用引用的文件保留。此操作不可撤销"
            )
        elif nf > 0:
            text = (
                f"删除 {code}{(' ' + name) if name else ''} 在 {end} 的档案："
                f"文件 {nf} · 链接 {nl} · 备注 {memo_flag}？\n"
                f"将同时删除登记的磁盘文件：原文件 {nf} 个；"
                "被其它档案共用引用的文件保留。此操作不可撤销"
            )
        else:
            text = (
                f"删除 {code}{(' ' + name) if name else ''} 在 {end} 的档案："
                f"文件 0 · 链接 {nl} · 备注 {memo_flag}？\n"
                "将删除档案登记（无文件登记，不涉及磁盘文件）。此操作不可撤销"
            )
        ans = QMessageBox.question(
            self, "删除档案", text, QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if ans != QMessageBox.Yes:
            return False
        try:
            res = self._store.delete_archive(code, end)
        except Exception as exc:  # noqa: BLE001
            log.exception("删除报告期档案失败 · %s · %s", code, end)
            self._error(f"删除失败 · {clip(str(exc), 50)}")
            return False
        self._selected_code = ""
        self.reload(keep_end=end, hint=False)
        disk_bits: list[str] = []
        if res.originals_removed:
            disk_bits.append(f"原文件 {res.originals_removed}")
        if res.hosted:
            disk_bits.append(f"托管副本 {res.hosted}")
        disk_extra: list[str] = []
        if res.originals_shared:
            disk_extra.append(f"共用保留 {res.originals_shared} 份")
        if res.originals_missing and not disk_bits:
            disk_extra.append(f"原文件已不存在 {res.originals_missing} 份")
        if res.originals_failed:
            disk_extra.append(f"删除失败 {res.originals_failed} 份")
        tail = f"（{'；'.join(disk_extra)}）" if disk_extra else ""
        if disk_bits:
            disk_text = f"磁盘文件已删 {res.disk_removed} 份：{' + '.join(disk_bits)}{tail}"
        elif res.files == 0:
            disk_text = "无文件登记"
        else:
            disk_text = f"磁盘文件未删{tail}"
        msg = f"已删除 {code} · {end} 的档案（{disk_text}；共 {res.total} 条记录）"
        if res.originals_failed:
            self._warn(msg)
        else:
            self._hint(msg)
        log.info("删除报告期档案 · %s · %s · %s", code, end, res)
        return True

    # ---------------- 动作：打开 / 移除明细 ----------------
    def _on_archive_double_clicked(self, index: QModelIndex) -> None:
        if index.isValid() and 0 <= index.row() < len(self._archives):
            self._on_edit_archive(self._archives[index.row()].ts_code)

    def _on_detail_double_clicked(self, index: QModelIndex) -> None:
        if index.isValid() and 0 <= index.row() < len(self._detail_items):
            self.open_detail_item(self._detail_items[index.row()])

    def _on_archive_key(self, key: str) -> None:
        if key == "enter":
            self._on_edit_archive()
        elif key == "delete":
            self.delete_archive()

    def _on_detail_key(self, key: str) -> None:
        if key == "enter":
            self.open_detail_item()

    def open_detail_item(self, item: DetailItem | None = None) -> bool:
        if item is None:
            idx = self.detail_table.currentIndex()
            row = idx.row() if idx.isValid() else -1
            item = self._detail_items[row] if 0 <= row < len(self._detail_items) else None
        if item is None:
            self._hint("请先在明细表选择一条文件或链接")
            return False
        if item.kind == "file":
            # 打开永远实时判盘，不信任内存体检报告（docs/44 D6）
            target, state = resolve_open_target(item, self._store.hosted_root)
            if state == "missing":
                # P0：只提示不删登记（文案由 open_local_path 给出，含原路径）
                ok, msg = open_local_path(item.path)
                self._warn(msg)
                return False
            if state == "copy_missing":
                ok, msg = open_local_path(item.path)
                if not ok:
                    self._warn(msg)
                    return False
                # P11：托管副本缺失，已打开原文件
                self._warn(
                    f"托管副本缺失，已打开原文件：{os.path.basename(item.path) or item.title}"
                )
                return True
            ok, msg = open_local_path(target)
            if not ok:
                self._warn(msg)
                return False
            self._hint(msg)
            return True
        ok, msg = open_external_url(item.url)
        if not ok:
            self._error(msg)
            return False
        self._hint(msg)
        return True

    def _remove_detail_item(self, item: DetailItem | None = None) -> bool:
        if item is None:
            idx = self.detail_table.currentIndex()
            row = idx.row() if idx.isValid() else -1
            item = self._detail_items[row] if 0 <= row < len(self._detail_items) else None
        if item is None:
            self._hint("请先在明细表选择一条文件或链接")
            return False
        is_hosted = item.kind == "file" and item.storage == STORAGE_HOSTED
        if is_hosted:
            # P9：hosted 条目确认（会删本应用副本，原文件不动）
            title = "移除文件登记"
            base = os.path.basename(item.path) or item.title
            text = (
                "从登记中移除该文件并删除托管副本？\n"
                f"{base}\n"
                f"仅删除登记记录与本应用复制的副本（{HOSTED_TIP_PREFIX}/{item.hosted_rel}）；"
                f"原文件 {item.path} 不受影响。此操作不可撤销"
            )
        elif item.kind == "file":
            title = "移除文件登记"
            text = (
                f"从登记中移除该文件？\n{os.path.basename(item.path) or item.title}\n"
                "只删除登记记录，不删除磁盘文件；保存后生效（本操作即时落库）"
            )
        else:
            title = "移除链接登记"
            text = f"从登记中移除该链接？\n{item.title or item.url}\n只删除登记记录。"
        ans = QMessageBox.question(
            self, title, text, QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if ans != QMessageBox.Yes:
            return False
        code = self._selected_code
        end = self._selected_end
        try:
            if item.kind == "file":
                ok = self._store.remove_file(item.ref_id, code, end)
            else:
                ok = self._store.remove_link(item.ref_id, code, end)
        except Exception as exc:  # noqa: BLE001
            log.exception("移除条目失败 · %s · %s · %s", code, end, item.ref_id)
            self._error(f"移除失败 · {clip(str(exc), 50)}")
            return False
        self.reload(keep_end=end, hint=False)
        if ok:
            if is_hosted:
                # P10：hosted 回执
                self._hint("已移除登记并删除托管副本（原文件不动）")
            else:
                self._hint("已移除登记（只删登记，不删磁盘文件）")
        else:
            self._warn("该登记已不存在 · 已刷新")
        return ok

    def _toggle_detail_fold(self) -> None:
        sizes = self.detail_split.sizes()
        total = sum(sizes) if sum(sizes) > 0 else 1
        if sizes and sizes[1] == 0:
            self.detail_split.setSizes([max(1, int(total * 0.45)), max(1, int(total * 0.55))])
        else:
            self.detail_split.setSizes([max(1, total), 0])

    # ---------------- 右键菜单 / 复制 ----------------
    def _build_period_menu(self) -> QMenu:
        """构建期次右键菜单（可直测；`_period_menu` 只负责 exec）。"""
        menu = QMenu(self)
        act_exp = menu.addAction("导出本期清单")
        act_exp.setEnabled(self.btn_export.isEnabled())
        act_exp.triggered.connect(self._on_export)
        act_copy = menu.addAction("复制报告期")
        act_copy.setEnabled(bool(self._selected_end))
        act_copy.triggered.connect(self._copy_period)
        act_check = menu.addAction("体检全部期（较慢）")
        act_check.setEnabled(not self._check_running)
        act_check.triggered.connect(lambda _checked=False: self._start_check("all"))
        return menu

    def _period_menu(self, pos) -> None:
        menu = self._build_period_menu()
        menu.exec(self.period_table.viewport().mapToGlobal(pos))

    def _archive_menu(self, pos) -> None:
        idx = self.archive_table.indexAt(pos)
        row = idx.row() if idx.isValid() else -1
        code = self._archives[row].ts_code if 0 <= row < len(self._archives) else ""
        menu = QMenu(self)
        act_edit = menu.addAction("编辑档案")
        act_edit.setEnabled(bool(code))
        act_edit.triggered.connect(lambda _c=False, t=code: self._on_edit_archive(t))
        act_copy = menu.addAction("复制代码")
        act_copy.setEnabled(bool(code))
        act_copy.triggered.connect(lambda _c=False, t=code: self._copy_code(t))
        act_del = menu.addAction("删除档案")
        act_del.setEnabled(bool(code))
        act_del.triggered.connect(lambda _c=False, t=code: self.delete_archive(t))
        menu.exec(self.archive_table.viewport().mapToGlobal(pos))

    def _detail_menu(self, pos) -> None:
        idx = self.detail_table.indexAt(pos)
        row = idx.row() if idx.isValid() else -1
        item = self._detail_items[row] if 0 <= row < len(self._detail_items) else None
        menu = QMenu(self)
        act_open = menu.addAction("打开")
        act_open.setEnabled(item is not None)
        act_open.triggered.connect(lambda _c=False, it=item: self.open_detail_item(it))
        act_edit = menu.addAction("编辑档案")
        act_edit.setEnabled(bool(self._selected_code))
        act_edit.triggered.connect(lambda _c=False: self._on_edit_archive())
        act_rm = menu.addAction("移除")
        act_rm.setEnabled(item is not None)
        act_rm.triggered.connect(lambda _c=False, it=item: self._remove_detail_item(it))
        menu.exec(self.detail_table.viewport().mapToGlobal(pos))

    def _copy_period(self) -> bool:
        if not self._selected_end:
            self._hint("请先在左侧选择报告期")
            return False
        QApplication.clipboard().setText(self._selected_end)
        self._hint(f"已复制报告期：{self._selected_end}")
        return True

    def _copy_code(self, code: str | None = None) -> bool:
        target = code if code is not None else self._selected_code
        if not target:
            return False
        QApplication.clipboard().setText(target)
        self._hint(f"已复制代码：{target}")
        return True

    # ---------------- 导出 ----------------
    def _on_export(self) -> str:
        return self.export_csv()

    def export_csv(self, path: str | None = None) -> str:
        """导出本期档案清单（明细级：一文件/链接一行；仅备注/要点的档案占一行；16 列，末列研报要点）。"""
        if not self._selected_end or not self._archives:
            self._hint("本期没有可导出的内容")
            return ""
        if not path:
            default = f"报告期档案_{self._selected_end}_{time.strftime('%Y%m%d')}.csv"
            path, _sel = QFileDialog.getSaveFileName(
                self, "导出本期清单", default, "CSV 文件 (*.csv)"
            )
            if not path:
                return ""
        headers = [
            "报告期", "代码", "名称", "核对结论", "标签", "备注",
            "条目类型", "类别", "标题", "日期", "状态", "路径 / URL", "条目备注",
            "存储方式", "托管路径", "研报要点",
        ]
        rows: list[list[str]] = []
        hosted_root = self._store.hosted_root
        try:
            for ar in self._archives:
                detail = self._store.archive(ar.ts_code, self._selected_end)
                if detail is None:
                    continue
                base = [
                    self._selected_end,
                    ar.ts_code,
                    ar.name or "",
                    CONCLUSION_LABELS.get(detail.conclusion, detail.conclusion),
                    ",".join(detail.tags),
                    detail.memo,
                ]
                # 第 16 列「研报要点」追加在行尾（保持前 15 列的既有列序不变）
                thesis_cell = detail.thesis or ""
                if not detail.files and not detail.links:
                    rows.append(base + ["备注", "—", "—", "—", "—", "—", "", "", "", thesis_cell])
                for f in detail.files:
                    # 导出「状态」= 实时态（体检态不导出），走 check_label 统一口径：
                    # 不带 storage → 正常/缺失/已变更/副本缺失（存储方式独立成列，§5 矩阵）
                    live_state, _live_label = entry_status(f, hosted_root)
                    status = check_label(live_state)
                    is_hosted = f.storage == STORAGE_HOSTED
                    storage_text = STORAGE_TEXT.get(f.storage, f.storage)
                    hosted_path = f.hosted_rel if is_hosted else ""
                    rows.append(
                        base + [
                            "文件", f.doc_type_label, f.title, f.pub_date or "",
                            status, f.path, f.note or "", storage_text, hosted_path,
                        ] + [thesis_cell]
                    )
                for l in detail.links:
                    rows.append(
                        base + [
                            "链接", l.link_type_label, l.title, l.pub_date or "",
                            "已登记", l.url, l.note or "", "", "",
                        ] + [thesis_cell]
                    )
        except Exception as exc:  # noqa: BLE001
            log.exception("导出报告期清单读取失败")
            self._error(f"导出失败 · {clip(str(exc), 40)}")
            return ""
        try:
            self._write_csv(path, headers, rows)
        except OSError as exc:
            log.exception("导出报告期清单 CSV 失败 · %s", path)
            self._error(f"导出失败 · {clip(str(exc), 40)}")
            return ""
        self._hint(f"已导出 {len(rows)} 行 → {path}")
        log.info("已导出报告期清单 CSV · %s · %s 行 · %s", self._selected_end, len(rows), path)
        return path

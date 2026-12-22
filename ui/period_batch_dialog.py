"""报告期管理页 · 批量建档清单弹窗（CSV：首列股票代码，逗号分隔）。

流程：选择 CSV → 本地解析并预览（代码 / 名称 / 状态 / 说明）→ 确认 → 返回代码
清单与「自动导入结构化信息」开关；实际抓取与建档由 ``PeriodBatchWorker`` 在后台执行。

清单规则（见 ``core.period_import.parse_code_csv``）：
* 首列为股票代码：``600519`` / ``600519.SH`` / ``sh600519`` 均可；无后缀按代码段
  推断交易所（6→SH，0/3→SZ，4/8/92→BJ）；
* 逗号分隔（兼容全角逗号）；可带表头；空行忽略；重复代码只保留首个；
* 其它列忽略；不做任何网络请求。
"""
from __future__ import annotations

import os
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core import report_period as rp
from core.applog import get_logger
from core.period_import import (
    CsvCode,
    CsvParseResult,
    PeriodImportError,
    decode_csv_bytes,
    parse_code_csv,
)
from core.period_archive import PeriodArchiveStore

log = get_logger("period_batch_dialog")

BATCH_COLUMNS: tuple[tuple[str, int], ...] = (
    ("code", 92),
    ("name", 96),
    ("status", 108),
    ("note", 260),
)


class BatchArchiveDialog(QDialog):
    """批量建档清单预览弹窗。``exec() == Accepted`` 后读 ``result_codes``。"""

    def __init__(
        self,
        store: PeriodArchiveStore,
        end_date: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._store = store
        self.end_date = rp.to_iso(end_date)
        self._stocks = []
        try:
            self._stocks = store.stocks()
        except Exception:  # noqa: BLE001 —— 名称仅用于预览
            self._stocks = []
        self._name_by_code = {s.code: s.name for s in self._stocks}
        self.path = ""
        self.parse_result = CsvParseResult()
        self.result_codes: list[str] = []
        self.result_auto_import = True
        self._existing: set[str] = set()

        self.setWindowTitle("批量建档")
        self.resize(720, 520)
        self._build_ui()
        self._refresh_table()

    # ---------------- UI ----------------
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        title = QLabel(f"批量建档 · 报告期 {self.end_date}")
        title.setObjectName("groupTitle")
        root.addWidget(title)

        hint = QLabel(
            "清单为 CSV 文件：首列为股票代码（如 600519 或 600519.SH），逗号分隔（兼容全角逗号）；\n"
            "可带表头，空行 / 重复代码自动忽略，其它列忽略。已有档案的股票会跳过。"
        )
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        hint.setToolTip(hint.text())
        root.addWidget(hint)

        pick_row = QHBoxLayout()
        pick_row.setSpacing(6)
        self.ed_path = QLineEdit()
        self.ed_path.setReadOnly(True)
        self.ed_path.setPlaceholderText("选择 CSV 清单…（不联网，仅本地解析预览）")
        pick_row.addWidget(self.ed_path, 1)
        self.btn_pick = QPushButton("选择 CSV…")
        self.btn_pick.setToolTip("选择批量建档清单（UTF-8 / GBK 均可）")
        self.btn_pick.clicked.connect(self._on_pick)
        pick_row.addWidget(self.btn_pick)
        root.addLayout(pick_row)

        self.chk_auto = QCheckBox(
            "自动导入结构化信息（Tushare：披露日程 / 财务指标 / 三张表 / 分红 / 盈利预测 / "
            "公告 / 研报 / 调研 / 股东户数 / 十大股东）"
        )
        self.chk_auto.setChecked(True)
        self.chk_auto.setToolTip(
            "默认开启：逐只抓取并写入备注 / 研报要点 / 链接（公告 / 研报接口无权限或失败自动跳过）；\n"
            "取消勾选：只建档案（标签「待读」），不联网"
        )
        self.chk_auto.toggled.connect(self._on_auto_toggled)
        root.addWidget(self.chk_auto)

        self.table = QTableWidget(0, len(BATCH_COLUMNS))
        self.table.setHorizontalHeaderLabels(["代码", "名称", "状态", "说明"])
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)
        header = self.table.horizontalHeader()
        for i, (_key, width) in enumerate(BATCH_COLUMNS):
            self.table.setColumnWidth(i, width)
        header.setStretchLastSection(True)
        root.addWidget(self.table, 1)

        self.lb_summary = QLabel("尚未选择清单")
        self.lb_summary.setObjectName("hint")
        self.lb_summary.setWordWrap(True)
        root.addWidget(self.lb_summary)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(self.btn_cancel)
        self.btn_start = QPushButton("开始建档")
        self.btn_start.setObjectName("primary")
        self.btn_start.setToolTip("按清单为当前报告期逐只建档（后台执行，可取消）")
        self.btn_start.clicked.connect(self._on_start)
        btn_row.addWidget(self.btn_start)
        root.addLayout(btn_row)

    # ---------------- 清单加载 / 预览 ----------------
    def _on_pick(self) -> None:
        start_dir = os.path.dirname(self.path) if self.path else ""
        path, _filt = QFileDialog.getOpenFileName(
            self, "选择批量建档清单 CSV", start_dir, "CSV 文件 (*.csv);;所有文件 (*.*)"
        )
        if path:
            self.load_file(path)

    def load_file(self, path: str) -> bool:
        """读 CSV 文件并刷新预览；解码 / 读取失败返回 False 并给提示。"""
        text_path = str(path or "").strip()
        if not text_path:
            return False
        try:
            with open(text_path, "rb") as fh:
                raw = fh.read()
        except OSError as exc:
            self._set_summary(f"读取清单失败：{exc}", error=True)
            return False
        try:
            text = decode_csv_bytes(raw)
        except PeriodImportError as exc:
            self._set_summary(str(exc), error=True)
            return False
        self.path = text_path
        self.ed_path.setText(text_path)
        self.ed_path.setToolTip(text_path)
        return self.load_text(text)

    def load_text(self, text: str) -> bool:
        """解析 CSV 文本并刷新预览（不读写文件）。"""
        self.parse_result = parse_code_csv(text)
        self._existing = self._check_existing(self.parse_result.entries)
        self._refresh_table()
        return bool(self.parse_result.entries)

    def _check_existing(self, entries: list[CsvCode]) -> set[str]:
        existing: set[str] = set()
        for e in entries:
            try:
                if self._store.archive(e.ts_code, self.end_date) is not None:
                    existing.add(e.ts_code)
            except Exception:  # noqa: BLE001 —— 预览状态失败不影响后续 worker 判定
                continue
        return existing

    def _refresh_table(self) -> None:
        res = self.parse_result
        rows: list[tuple[str, str, str, str]] = []
        for e in res.entries:
            name = self._name_by_code.get(e.ts_code, "")
            if e.ts_code in self._existing:
                rows.append((e.ts_code, name, "跳过", "该期已有档案"))
            elif self._name_by_code and e.ts_code not in self._name_by_code:
                rows.append((e.ts_code, "", "失败", "不在 dim_stock 在册列表"))
            else:
                rows.append((e.ts_code, name, "待建档", "自动导入结构化信息" if self.chk_auto.isChecked() else "仅建档案（标签：待读）"))
        for e in res.errors:
            rows.append((e.raw or "—", "", "忽略", f"第 {e.line_no} 行：{e.error}"))
        self.table.setRowCount(len(rows))
        for r, (code, name, status, note) in enumerate(rows):
            for c, val in enumerate((code, name, status, note)):
                item = QTableWidgetItem(val)
                if c == 2:
                    item.setTextAlignment(int(Qt.AlignCenter))
                self.table.setItem(r, c, item)
        self.btn_start.setEnabled(bool(res.entries))
        parts: list[str] = []
        if res.entries:
            parts.append(f"可建档 {len(res.entries)} 只")
        if res.duplicates:
            parts.append(f"重复忽略 {res.duplicates} 行")
        if res.errors:
            parts.append(f"无效 {len(res.errors)} 行")
        if res.header_skipped:
            parts.append("已跳过表头")
        if not res.entries and not res.errors:
            self._set_summary("清单为空或没有有效股票代码")
            return
        if not res.entries:
            self._set_summary("无有效股票代码：" + "；".join(parts), error=True)
            return
        self._set_summary(" · ".join(parts))

    def _set_summary(self, text: str, *, error: bool = False) -> None:
        self.lb_summary.setObjectName("errorHint" if error else "hint")
        self.lb_summary.setText(text)
        self.lb_summary.setToolTip(text)
        style = self.lb_summary.style()
        if style is not None:
            style.unpolish(self.lb_summary)
            style.polish(self.lb_summary)

    def _on_auto_toggled(self, _checked: bool = False) -> None:
        if self.parse_result.entries or self.parse_result.errors:
            self._refresh_table()

    # ---------------- 确认 ----------------
    @property
    def codes(self) -> list[str]:
        return [e.ts_code for e in self.parse_result.entries]

    @property
    def auto_import(self) -> bool:
        return bool(self.chk_auto.isChecked())

    def _on_start(self) -> None:
        if not self.parse_result.entries:
            self._set_summary("请先选择有效的 CSV 清单", error=True)
            return
        self.result_codes = self.codes
        self.result_auto_import = self.auto_import
        self.accept()

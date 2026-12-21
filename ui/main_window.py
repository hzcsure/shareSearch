"""主窗口：左侧操作维护列表 / 右侧操作页。"""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core.applog import get_logger
from ui.registry import get_operations
from ui.status_bar import StatusBar

log = get_logger("ui")

STYLE = """
QWidget { background: #f6f7f9; color: #202124; font-family: "Microsoft YaHei UI", "Segoe UI"; font-size: 13px; }
#sidebar { background: #ffffff; border-right: 1px solid #e3e5e8; }
#sidebarTitle { color: #5f6368; font-size: 12px; font-weight: 600; letter-spacing: 1px; }
#opList { background: transparent; border: none; outline: none; }
#opList::item { padding: 10px 12px; border-radius: 6px; margin: 2px 8px; color: #3c4043; }
#opList::item:selected { background: #e8f0fe; color: #1a73e8; font-weight: 600; }
#opList::item:hover { background: #f1f3f4; }
QListWidget::item:selected:hover { background: #e8f0fe; }
#panel { background: #ffffff; border: 1px solid #e3e5e8; border-radius: 8px; }
#panelAlt { background: #fbfcfe; border: 1px solid #d7e3f4; border-radius: 8px; }
#groupTitle { color: #3c4043; font-size: 12px; font-weight: 700; }
QPushButton#chip { background: #e8f0fe; border: 1px solid #c6dafc; color: #1a56b0;
                   border-radius: 11px; padding: 3px 10px; font-size: 12px; }
QPushButton#chip:hover { background: #d2e3fc; border-color: #a8c7fa; }
/* 档位选中态：申万行业页的「一级/二级/三级」，选中档要与未选档一眼分得开 */
QPushButton#chip:checked { background: #1a73e8; border-color: #1a73e8; color: #ffffff; font-weight: 600; }
QPushButton#foldBtn { background: transparent; border: none; color: #1a73e8;
                      padding: 2px 4px; font-size: 12px; }
QPushButton#foldBtn:hover { color: #1765cc; background: #e8f0fe; border-radius: 4px; }
#panelTitle { font-size: 14px; font-weight: 600; color: #202124; }
#fieldLabel { color: #5f6368; }
#hint { color: #80868b; font-size: 12px; }
#dirtyHint { color: #b06000; font-size: 12px; font-weight: 600; }
#warnHint { color: #b06000; font-size: 12px; font-weight: 600; }
/* 红字只用于「整轮刷新失败」：它要求用户做一件事（重试/查网络），
   与橙字「部分失败，仍可继续用」是两种语气，不能共用一种颜色 */
#errorHint { color: #c5221f; font-size: 12px; font-weight: 600; }
QPushButton { background: #ffffff; border: 1px solid #dadce0; border-radius: 5px; padding: 5px 14px; color: #3c4043; }
QPushButton:hover { background: #f1f3f4; }
QPushButton:disabled { color: #bdc1c6; border-color: #eceff1; }
QPushButton#primary { background: #1a73e8; border: 1px solid #1a73e8; color: #ffffff; font-weight: 600; }
QPushButton#primary:hover { background: #1765cc; }
QPushButton#primary:disabled { background: #a8c7fa; border-color: #a8c7fa; }
/* 输入框内缩：文字距外边缘 = border(1) + padding-left，由 9px 收到 4px。
   总高必须仍是 30px（26 + 1px 上下 padding×2 + 1px 边框×2），否则三页的
   过滤行会整体缩水、和 25px 的按钮对不齐 —— 所以 padding 减多少，min-height 就补多少。 */
QComboBox, QLineEdit, QSpinBox {
    background: #ffffff; border: 1px solid #dadce0; border-radius: 4px; padding: 1px 3px; min-height: 26px; }
QComboBox:focus, QLineEdit:focus, QSpinBox:focus { border-color: #1a73e8; }
QComboBox:disabled, QSpinBox:disabled { background: #f1f3f4; color: #9aa0a6; border-color: #eceff1; }
QComboBox::drop-down { border: none; width: 18px; }
QTableView { background: #ffffff; border: 1px solid #e3e5e8; border-radius: 6px;
             gridline-color: #f1f3f4; selection-background-color: #e8f0fe; selection-color: #202124; }
QTableView::item { padding: 2px 6px; }
QHeaderView::section { background: #f8f9fa; border: none; border-bottom: 1px solid #e3e5e8;
                       border-right: 1px solid #f1f3f4; padding: 6px 4px; color: #5f6368; font-weight: 600; }
QTableView QTableCornerButton::section { background: #f8f9fa; border: none; }
QStatusBar { background: #ffffff; border-top: 1px solid #e3e5e8; color: #80868b; }
#statusSeg { color: #5f6368; padding-right: 14px; }
#statusMsg { color: #80868b; }
#statusOp { color: #1a73e8; font-weight: 600; }
QProgressBar#busy { background: #e8eaed; border: none; }
QProgressBar#busy::chunk { background: #1a73e8; }
QSplitter::handle { background: #e3e5e8; width: 1px; }
/* 页面内「面板 / 榜单」之间的横杠：平时透明当成间隙，悬停才显形，
   避免 10px 的实心灰条把上下两个面板压得局促 */
QSplitter#vsplit::handle { background: transparent; }
QSplitter#vsplit::handle:hover { background: #c6dafc; border-radius: 4px; }
"""


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("诊股工作台 · WorkBuddy")
        self.resize(1320, 900)
        self.setStyleSheet(STYLE)
        self._pages: dict[str, QWidget] = {}
        #: 跨页刷新广播重入守卫（docs/46 C1）：扇出期间再收到 data_changed 直接忽略
        self._broadcasting: bool = False

        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        layout = QHBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        splitter = QSplitter(Qt.Horizontal)
        splitter.addWidget(self._build_sidebar())
        splitter.addWidget(self._build_content())
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([210, 1110])
        splitter.setChildrenCollapsible(False)
        layout.addWidget(splitter)
        outer.addLayout(layout, 1)

        # 进度条紧贴状态栏上沿：3px 不定长，只在后台任务期间出现。
        # 用不定长而非百分比，是因为接口不返回总数，只能按「第 N 批」推进。
        self.progress = QProgressBar()
        self.progress.setObjectName("busy")
        self.progress.setFixedHeight(3)
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 0)
        self.progress.setVisible(False)
        outer.addWidget(self.progress)

        self.setCentralWidget(central)

        self.status = StatusBar(self.statusBar())
        self.status.set_message("就绪")
        if self.op_list.count():
            self.op_list.setCurrentRow(0)
        log.info("主窗口初始化完成 · 操作项 %s 个", self.op_list.count())

    # ---------------- 左侧 ----------------
    def _build_sidebar(self) -> QWidget:
        side = QWidget()
        side.setObjectName("sidebar")
        side.setMinimumWidth(170)
        side.setMaximumWidth(320)
        box = QVBoxLayout(side)
        box.setContentsMargins(0, 14, 0, 12)
        box.setSpacing(8)

        title = QLabel("  操作页")
        title.setObjectName("sidebarTitle")
        box.addWidget(title)

        self.op_list = QListWidget()
        self.op_list.setObjectName("opList")
        self.op_list.setIconSize(QSize(16, 16))
        self.op_list.setWordWrap(True)
        for op in get_operations():
            item = QListWidgetItem(op.title)
            item.setData(Qt.UserRole, op.op_id)
            item.setToolTip(op.subtitle)  # 说明文字收进悬停提示，列表只留名称
            item.setSizeHint(QSize(0, 40))
            self.op_list.addItem(item)
        self.op_list.currentRowChanged.connect(self._on_op_changed)
        box.addWidget(self.op_list, 1)

        btn_add = QPushButton("+ 新增操作")
        btn_add.setEnabled(False)
        btn_add.setToolTip("内置「诊股评分」「每日指标」「历史日线」三项，后续按 ui/registry.py 注册扩展")
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(10, 0, 10, 0)
        btn_row.addWidget(btn_add)
        box.addLayout(btn_row)
        return side

    def _build_content(self) -> QWidget:
        self.stack = QStackedWidget()
        return self.stack

    # ---------------- 切换 ----------------
    def _on_op_changed(self, row: int) -> None:
        if row < 0:
            return
        item = self.op_list.item(row)
        op_id = item.data(Qt.UserRole)
        if op_id not in self._pages:
            op = next(o for o in get_operations() if o.op_id == op_id)
            page = op.factory()
            self._pages[op_id] = page
            self.stack.addWidget(page)
            self._wire_page(page)
        page = self._pages[op_id]
        self.stack.setCurrentWidget(page)
        self.status.set_op(item.text())
        # 页面在构造期就走过一次重算，那时信号还没连上，这里补一次首屏同步
        if hasattr(page, "status_payload"):
            self.status.set_page_state(page.status_payload())
        log.debug("切换到操作项 %s", op_id)

    def goto_operation(
        self, op_id: str, code: str = "", *, end_date: str = "", dataset: str = ""
    ) -> bool:
        """切到指定操作项；`code` / `end_date` / `dataset` 透传给页面的预选入口。

        探测顺序（docs/46 C1）：先 `apply_preset(code=, end_date=, dataset=)`（报告期管理页），
        否则沿用 `preset_code(code)`（股票筛选 → 历史日线）。页面按 `hasattr` 探测，所以这里
        不引入对具体页面类型的 import（否则 registry 的懒加载就白做了）。
        """
        for row in range(self.op_list.count()):
            item = self.op_list.item(row)
            if item.data(Qt.UserRole) != op_id:
                continue
            self.op_list.setCurrentRow(row)
            page = self._pages.get(op_id)
            if page is not None:
                apply = getattr(page, "apply_preset", None)
                if callable(apply):
                    apply(code=code, end_date=end_date, dataset=dataset)
                elif code and hasattr(page, "preset_code"):
                    page.preset_code(code)
            return True
        log.warning("未找到操作项 %s，跳转忽略", op_id)
        return False

    def _wire_page(self, page: QWidget) -> None:
        """把页面状态信号接到状态栏/进度条。

        页面只发信号、不碰主窗口：离线自检会单独构造 `RatingPage()`，
        那时 `self.window().statusBar()` 不存在，直接访问会抛 AttributeError。
        """
        if hasattr(page, "status_changed"):
            page.status_changed.connect(self.status.set_page_state)
        if hasattr(page, "progress_text"):
            page.progress_text.connect(self.status.set_message)
        if hasattr(page, "busy_changed"):
            page.busy_changed.connect(self._on_page_busy)
        if hasattr(page, "data_changed"):
            page.data_changed.connect(self._broadcast_data_changed)

    def _broadcast_data_changed(self, source: str) -> None:
        """跨页刷新广播（docs/46 C1）：某页写成功后通知已建的其他页只读重读。

        * 跳过 `source` 自己；只调已实现 `refresh_from_peer` 的页；单页异常不影响其余页；
        * 结构防环：`refresh_from_peer` 绝不 emit `data_changed`，再加 `_broadcasting` 重入守卫。
        """
        if self._broadcasting:
            return
        self._broadcasting = True
        try:
            for op_id, page in list(self._pages.items()):
                if op_id == source:
                    continue
                fn = getattr(page, "refresh_from_peer", None)
                if not callable(fn):
                    continue
                try:
                    fn(source)
                except Exception:  # noqa: BLE001 —— 单页失败不打断广播
                    log.exception("跨页刷新失败：%s ← %s", op_id, source)
        finally:
            self._broadcasting = False

    def _on_page_busy(self, busy: bool) -> None:
        """后台任务开始/结束 → 显示或隐藏 3px 不定长进度条。"""
        self.progress.setVisible(busy)

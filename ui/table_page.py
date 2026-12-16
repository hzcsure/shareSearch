"""两个表格页共用的骨架：状态外发 / 后台线程 / 折叠面板 / 排序分页 / 表格初始化。

抽出来的理由不是"少写代码"，而是**一处修好两页都好**。这些逻辑与业务无关，
原先在两页各写一遍（`rating_page.py` 1617 行 + `tsdaily_page.py` 930 行，
同名方法 37 个、逐字相同 11 个）。实际踩过的坑正出自这份重复：

* 指标页第一版抄线程启动时漏了 worker 保活，表现为「点按钮毫无反应、进度条一直转」；
* 列宽两页各设一次，一个页面把某列设成 `Stretch`，整表看起来就"拖不动"。

约定：子类只提供业务三件套 —— 列定义、筛选条件、取数方式；其余交给本类。
子类 `__init__` 必须**先**调 `self._init_page_state()`，再建面板。
"""
from __future__ import annotations

import csv
from typing import Any

from PySide6.QtCore import QObject, Qt, QThread, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QSplitter,
    QSplitterHandle,
    QTableView,
    QWidget,
)

from core.applog import get_logger

log = get_logger("page")

# 单行提示的字符上限。requests 异常串动辄 300+ 字符（含完整 URL 与 SSL 栈），
# 直接写进 QLabel 会把它的 sizeHint 撑到数千像素，进而抬高整个面板的最小宽度。
HINT_LIMIT = 96

# 异常指纹 → 人话。顺序敏感：具体特征在前，「Max retries exceeded」是所有
# requests 异常共有的外壳，必须放最后，否则会盖住真正的原因。
_ERROR_HINTS: tuple[tuple[str, str], ...] = (
    ("getaddrinfo", "域名解析失败（断网或 DNS 异常）"),
    ("NameResolutionError", "域名解析失败（断网或 DNS 异常）"),
    ("UNEXPECTED_EOF", "连接被中断（SSL 读到一半断开，常见于代理/抓包工具）"),
    ("SSLError", "SSL 握手失败（常见于代理/抓包工具）"),
    ("certificate", "证书校验失败（代理拦截或系统时间异常）"),
    ("timed out", "请求超时（网络慢或被限流）"),
    ("Timeout", "请求超时（网络慢或被限流）"),
    ("ConnectionError", "连接失败（网络不通）"),
    ("Max retries exceeded", "多次重试后仍连接失败"),
)


def clip(text: str, limit: int = HINT_LIMIT) -> str:
    """压成单行并截断。单行是硬约束：提示行不换行，多行会把面板顶高。"""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def friendly_error(msg: str) -> str:
    """把 requests 异常翻成一句人话；认不出就截断原文。"""
    for needle, hint in _ERROR_HINTS:
        if needle in msg:
            return hint
    return clip(msg, 60)


class FoldHandle(QSplitterHandle):
    """面板与榜单之间的分隔条：双击收起/展开上方面板。

    为什么是「双击」而不只是「可拖动」：面板高度恒等于内容的 sizeHint
    （压不下去），窗口变矮时被压缩的全部是表格。也就是说拖动只有
    「把面板拉高」这一个方向可走，多出来的只是留白——纯分隔条等于没用。
    双击收起后表格实打实多拿 162px，这才是这个分隔条存在的理由。
    """

    double_clicked = Signal()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 (Qt 命名)
        self.double_clicked.emit()
        event.accept()


class PageSplitter(QSplitter):
    """纵向分隔器，把双击从分隔条转成页面可见的信号。

    不在页面里给 handle 装事件过滤器：QSplitter 的 handle 是懒创建的，
    `handle(1)` 调用一次才存在，装过滤器要先强制创建，容易在换布局后失联。
    """

    handle_double_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Vertical, parent)

    def createHandle(self) -> QSplitterHandle:  # noqa: N802 (Qt 命名)
        handle = FoldHandle(self.orientation(), self)
        handle.double_clicked.connect(self.handle_double_clicked)
        handle.setToolTip("拖动分隔条调整高度 · 双击收起/展开筛选面板")
        return handle


class TablePage(QWidget):
    """表格页基类：状态栏外发、后台线程、折叠、排序分页、表格初始化。"""

    # 页面不直接改主窗口状态栏：只发信号，由 ui/main_window.py 渲染。
    # 这样离线自检单独构造页面时不会因为没有 QMainWindow 而报错。
    status_changed = Signal(dict)   # {snap_at, rows, hits, criteria}
    progress_text = Signal(str)     # 过程消息：取数进度 / 读取中 / 失败摘要
    busy_changed = Signal(bool)     # 后台任务开合，驱动 3px 不确定进度条

    PAGE_SIZES = ["50", "100", "200", "500", "全部"]
    HINT_LIMIT = HINT_LIMIT

    # 排序：子类给列键 → 行属性 的映射，以及默认排序键与"缺失值排最后"的兜底属性
    DEFAULT_SORT = ""
    DEFAULT_SORT_ATTR = ""
    SORT_ATTR: dict[str, str] = {}

    # 空态统计行文案（两页的名词不同：快照 / 数据）
    EMPTY_STAT = "暂无数据 · 等待取数或读库"

    # 统计行的量词。评分页/指标页数的是"股票"（只），历史日线数的是"行"（一行一个交易日），
    # 同一个数字用错量词会让人误以为统计口径变了。
    ROW_UNIT = "只"

    # ---------------- 状态 ----------------
    def _init_page_state(self) -> None:
        """子类 __init__ 的第一件事。"""
        self._rows_all: list[Any] = []        # 快照（筛运算的唯一基准）
        self._rows_filtered: list[Any] = []   # 条件作用后的集合
        self._rows_view: list[Any] = []       # 排序后的全量（分页从这里切）
        self._criteria: Any = None            # None = 未筛选
        self._page = 0
        self._sort_key = self.DEFAULT_SORT
        self._sort_desc = True
        self._busy = False
        self._threads: list[QThread] = []
        self._workers: list[QObject] = []     # 见 _run_worker：不持有会被 GC 掉
        self._panel_h = 0

    def status_payload(self) -> dict:  # pragma: no cover - 子类实现
        raise NotImplementedError

    def _emit_status(self) -> None:
        self.status_changed.emit(self.status_payload())

    def _is_busy(self) -> bool:
        """是否处于忙碌态。子类有第二类后台任务时覆写（如映射刷新）。"""
        return self._busy

    def _emit_busy(self, busy: bool | None = None) -> None:
        """`busy` 为空时按当前标志位计算，便于子类叠加别的忙碌来源。"""
        if busy is not None:
            self._busy = busy
        self.busy_changed.emit(bool(self._is_busy()))

    def _say(self, text: str) -> None:
        """状态栏中段的过程消息。

        与 `lb_hint` 分工：这里只说「正在做什么 / 刚失败在哪」，
        `lb_hint` 说「结果是什么」。两者都在时不会互相盖掉。
        """
        self.progress_text.emit(clip(text, self.HINT_LIMIT))

    def _on_progress(self, text: str) -> None:
        """取数的细粒度进度（"正在获取第 2 批…"）。只进状态栏，不改面板提示行。"""
        self._say(text)

    def _hint(self, text: str) -> None:
        """面板提示行只说结论/下一步，不承载过程消息。"""
        self.lb_hint.setText(clip(text, self.HINT_LIMIT))
        self.lb_hint.setToolTip(str(text))

    # ---------------- 折叠 ----------------
    def toggle_panel_fold(self) -> None:
        """收起面板，把面板高度全给表格；再操作一次还原。只收起面板，表格恒在。

        还原高度取「收起前实测高度」而非 sizeHint：DPI / 字体变化后两者可能不等，
        用实测值才能原样回到用户看到的样子。
        """
        if not self._is_folded():
            if self.panel.height() > 0:
                self._panel_h = self.panel.height()
            self.split.setSizes([0, 1])
            self._say("筛选面板已收起 · 双击分隔条或点【展开筛选】还原")
        else:
            self.split.setSizes([self._panel_h or self.panel.sizeHint().height(), 1])
            self._say("筛选面板已展开")
        self._sync_fold_btn()

    def _is_folded(self) -> bool:
        """判据取 splitter 的分配尺寸而非 widget 高度：`setSizes` 之后几何要等一次
        布局才更新，尺寸表是立刻生效的，连点两次不会读到上一帧的旧值。"""
        sizes = self.split.sizes()
        return bool(sizes) and sizes[0] == 0

    def _on_split_moved(self, _pos: int, _index: int) -> None:
        """拖动分隔条后同步入口文案与还原高度。

        收起可来自三个入口（双击、按钮、拖到顶），状态只认「面板当前尺寸」，
        不认操作来源——否则拖到顶后面板已隐藏，按钮却还写着「收起筛选」。
        """
        if self.panel.height() > 0:
            self._panel_h = self.panel.height()
        self._sync_fold_btn()

    def _sync_fold_btn(self) -> None:
        self.btn_fold.setText("展开筛选" if self._is_folded() else "收起筛选")

    # ---------------- 后台线程 ----------------
    def _run_worker(self, worker: QObject, on_done, on_failed=None) -> None:
        """在后台线程跑一个 worker。

        **必须持有 worker 的引用**：`moveToThread` 之后若只剩局部变量，
        Python 侧会在 `thread.start()` 返回后把它回收，线程起来时对象已没了，
        表现为「点了按钮毫无反应、进度条一直转」——不报错，最难排查的那种。
        """
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.done.connect(on_done)
        if on_failed is not None:
            worker.failed.connect(on_failed)
        worker.done.connect(thread.quit)
        if on_failed is not None:
            worker.failed.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(worker.deleteLater)
        self._threads.append(thread)
        self._workers.append(worker)

        def _cleanup() -> None:
            if thread in self._threads:
                self._threads.remove(thread)
            if worker in self._workers:
                self._workers.remove(worker)

        thread.finished.connect(_cleanup)
        thread.start()

    # ---------------- 表格 ----------------
    def _make_table(self, model) -> QTableView:
        """按两页一致的策略初始化表格：全列可拖，余量给最后一列。

        不要再对某一列设 `Stretch`——Stretch 的列不接受拖拽，而且拖动其它列时
        多出来的宽度会被它吞掉，用户看到的是"整表都调不了"。
        """
        view = QTableView()
        view.setModel(model)
        view.setAlternatingRowColors(True)
        view.setSelectionBehavior(QAbstractItemView.SelectRows)
        view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        view.setSortingEnabled(False)
        view.verticalHeader().setDefaultSectionSize(26)
        view.verticalHeader().setFixedWidth(48)
        header = view.horizontalHeader()
        header.setHighlightSections(False)
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(True)
        header.sectionClicked.connect(self._on_header_clicked)
        return view

    # ---------------- 排序 / 分页 ----------------
    def _on_sort_changed(self) -> None:
        self._sort_key = self.cb_sort.currentData() or self.DEFAULT_SORT
        self._sort_desc = self.cb_order.currentIndex() == 0
        self._refresh_view(reset_page=True)

    def _default_desc(self, key: str) -> bool:
        """点表头换列时，默认降序还是升序。子类按列类型决定（数值列大在前）。"""
        return True

    def _on_header_clicked(self, section: int) -> None:
        key = self.COL_KEYS[section]
        if key == self._sort_key:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_key = key
            self._sort_desc = self._default_desc(key)
        self.cb_sort.blockSignals(True)
        self.cb_sort.setCurrentIndex(max(self.cb_sort.findData(key), 0))
        self.cb_sort.blockSignals(False)
        self.cb_order.blockSignals(True)
        self.cb_order.setCurrentIndex(0 if self._sort_desc else 1)
        self.cb_order.blockSignals(False)
        self._refresh_view(reset_page=True)

    def _page_size(self) -> int:
        text = self.page_combo.currentText()
        if text == "全部":
            return max(len(self._rows_filtered), 1)
        return int(text)

    def _flip_page(self, delta: int) -> None:
        total_pages = max(1, (len(self._rows_filtered) + self._page_size() - 1) // self._page_size())
        target = min(max(self._page + delta, 0), total_pages - 1)
        if target != self._page:
            self._page = target
            self._render_page()

    def _sorted_rows(self) -> list[Any]:
        attr = self.SORT_ATTR.get(self._sort_key, self.DEFAULT_SORT_ATTR)

        def key(row) -> tuple[int, Any]:
            value = getattr(row, attr, None)
            missing = value is None or value == "" or value == "--"
            return (1, "") if missing else (0, value)

        rows = list(self._rows_filtered)
        rows.sort(key=key, reverse=self._sort_desc)
        rows.sort(key=lambda r: key(r)[0])   # 缺失值恒置底（稳定排序）
        return rows

    def _refresh_view(self, reset_page: bool = False) -> None:
        self._rows_view = self._sorted_rows()
        self._render_page(reset=reset_page)

    def _render_page(self, reset: bool = False) -> None:
        if reset:
            self._page = 0
        size = self._page_size()
        total = len(self._rows_view)
        total_pages = max(1, (total + size - 1) // size)
        self._page = min(self._page, total_pages - 1)
        start = self._page * size
        self.model.set_rows(self._rows_view[start:start + size], start)
        self.lb_page.setText(f"{self._page + 1} / {total_pages}")
        self.btn_prev.setEnabled(self._page > 0)
        self.btn_next.setEnabled(self._page < total_pages - 1)

        # 表标题行只说条数：「哪来的、按什么条件筛的」交给底部状态栏常驻，
        # 表格翻到第 20 行时那行标题已经滚出视野了。
        if self._rows_all:
            self.lb_stat.setText(
                f"命中 {total} / {len(self._rows_all)} {self.ROW_UNIT}"
                if self._criteria is not None else f"共 {len(self._rows_all)} {self.ROW_UNIT}"
            )
        else:  # 空快照时不显示「共 0 只」，那句话看不出下一步该干什么
            self.lb_stat.setText(self.EMPTY_STAT)
        self._emit_status()

    # ---------------- 导出 ----------------
    @staticmethod
    def _write_csv(path: str, headers: list[str], rows: list[list[str]]) -> None:
        """写 CSV。异常交给调用方处理，这里只负责编码与换行口径。"""
        with open(path, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(headers)
            writer.writerows(rows)

"""底部状态栏：把「来源 / 条件 / 过程消息 / 当前操作」拆成四段常驻显示。

为什么需要独立一层：

* 页内的 `lb_stat` 与 `lb_hint` 都在面板里，表格翻到第 20 行就滚出视野；
  而「这批数据是哪天几点取的、按什么条件筛的」是需要随时可见的事实。
* 页内标签同时承担结果与进度两件事，取数时逐字跳动；拆开后
  `lb_hint` 只说结论，过程消息走这里。

页面不直接摸 `QMainWindow.statusBar()`（自检会单独构造 `RatingPage()`，
那时没有主窗口，`self.window().statusBar()` 会抛 `AttributeError`）；
页面发信号，本类由主窗口实例化并订阅。
"""
from __future__ import annotations

from PySide6.QtWidgets import QLabel, QStatusBar

# 筛选条件在状态栏里最多显示这么多字符，超出的部分截断。
# 条件标签最长可含六个评分项 + 关键词，不截会挤掉右侧「当前操作」。
CRITERIA_LIMIT = 42


class StatusBar:
    """封装 `QStatusBar` 的四段式状态显示。

    段位（左 → 右）::

        [快照 11-16 14:20 · 5225 只] [筛选：综合≥8 且 风险≤3] —— 过程消息 —— [诊股评分]
    """

    def __init__(self, bar: QStatusBar) -> None:
        self._bar = bar

        self.snap = QLabel("无快照")
        self.snap.setObjectName("statusSeg")
        self.hits = QLabel("")
        self.hits.setObjectName("statusSeg")
        self.msg = QLabel("就绪")
        self.msg.setObjectName("statusMsg")
        self.op = QLabel("")
        self.op.setObjectName("statusOp")

        bar.addWidget(self.snap)
        bar.addWidget(self.hits)
        bar.addWidget(self.msg, 1)          # 伸缩，占满中间空白
        bar.addPermanentWidget(self.op)     # 靠右常驻

    # ---------------- 页面状态 ----------------
    def set_page_state(self, payload: dict) -> None:
        """更新「快照来源」与「筛选条件」两段。

        Args:
            payload: `{"snap_at": "11-16 14:20", "rows": 5225, "hits": 76,
                "criteria": "综合评分 ≥8 且 风险分析 ≤3"}`；`rows == 0` 视为无快照。
                可选 `label`（默认「快照」）：每日指标页传「交易日」，避免把
                交易日叫成快照；历史日线页传「日线」。
                可选 `unit`（默认「只」）：历史日线数的是行数，传「行」。
        """
        rows = int(payload.get("rows") or 0)
        hits = int(payload.get("hits") or 0)
        snap_at = str(payload.get("snap_at") or "")
        criteria = str(payload.get("criteria") or "")
        label = str(payload.get("label") or "快照")
        unit = str(payload.get("unit") or "只")

        if rows <= 0:
            self.snap.setText(f"无{label}")
            self.hits.setText("")
            return

        self.snap.setText(
            f"{label} {snap_at} · {rows} {unit}" if snap_at else f"{label} · {rows} {unit}"
        )
        if not criteria:
            self.hits.setText("未筛选")
            return
        # 命中数留在表标题行（就近），这里只说「按什么筛的」，避免同一数字出现三处
        label = criteria if len(criteria) <= CRITERIA_LIMIT else criteria[:CRITERIA_LIMIT] + "…"
        self.hits.setText(f"筛选：{label}")
        self.hits.setToolTip(f"筛选：{criteria} · 命中 {hits} / {rows} 只")

    # ---------------- 过程消息 ----------------
    def set_message(self, text: str) -> None:
        """更新中段过程消息（取数进度 / 读取中 / 失败摘要）。"""
        self.msg.setText(text or "")

    # ---------------- 当前操作 ----------------
    def set_op(self, title: str) -> None:
        """更新右端「当前操作」。"""
        self.op.setText(f"当前操作：{title}" if title else "")

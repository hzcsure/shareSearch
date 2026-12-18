"""表格页共用的策略筛选粘合：按钮状态 / 打开维护面板 / 保存后重算 / 重置停链。

诊股评分、每日指标、全市场实时行情、股票筛选四个页面共用同一份实现，避免文案与状态机漂移。
宿主约定：
* 继承 ``TablePage``（提供 ``_busy`` / ``_recompute`` / ``_hint`` / ``_say``）；
* ``__init__`` 中先 ``_init_strategy(target, adapter)``，再创建控件与面板；
* 用 ``_make_strategy_button()`` / ``_make_strategy_state_label()`` 生成控件并挂到任意布局。
"""
from __future__ import annotations

from typing import Any

from PySide6.QtWidgets import QLabel, QPushButton

from core.applog import get_logger
from core.strategy_filter import run_chain
from core.strategy_store import StrategyStore, TargetAdapter, get_strategy_store
from ui.strategy_panel import StrategyPanel

log = get_logger("strategy_ui")


def repolish(widget) -> None:
    """改过 objectName 后重新应用 QSS。"""
    widget.style().unpolish(widget)
    widget.style().polish(widget)


class StrategyPageMixin:
    """策略筛选在页面侧的公共行为（状态标签、按钮、面板、保存回写）。"""

    _strategy: StrategyStore
    _strategy_target: str
    _strategy_adapter: TargetAdapter
    _strategy_label: str
    _chain_result: Any
    _rows_base: list[Any]

    def _init_strategy(
        self,
        target: str,
        adapter: TargetAdapter,
        store: StrategyStore | None = None,
    ) -> None:
        """绑定本页策略存储与适配器；须在创建按钮/状态标签之前调用。"""
        self._strategy_target = target
        self._strategy_adapter = adapter
        self._strategy_label = adapter.label
        self._strategy = store if store is not None else get_strategy_store(target)
        self._chain_result = None
        self._rows_base = []

    def _make_strategy_button(self) -> QPushButton:
        btn = QPushButton("策略筛选")
        btn.setToolTip("打开策略筛选面板：用公共 CSV 文件库对输出列表做交集/排除后置筛选")
        btn.clicked.connect(self.open_strategy_panel)
        self.btn_strategy = btn
        return btn

    def _make_strategy_state_label(self) -> QLabel:
        lb = QLabel()
        lb.setObjectName("hint")
        lb.setVisible(False)
        self.lb_strategy_state = lb
        return lb

    def _apply_strategy(self, base: list[Any]):
        """对面板条件结果套用本页已保存的策略链，并记住结果供界面展示。"""
        result = self._strategy.apply_chain(
            self._strategy_target, base, self._strategy_adapter
        )
        self._chain_result = result
        return result

    def _update_strategy_ui(self) -> None:
        """按钮与状态标签的策略筛选状态（含失效/未生效，始终明示不静默）。"""
        res = self._chain_result
        if res is None:
            chain = self._strategy.chain(self._strategy_target)
            res = run_chain([], chain, self._strategy_adapter, self._strategy.resolve_step)
        steps_n = len(res.steps)
        if steps_n == 0:
            self.btn_strategy.setText("策略筛选")
            self.lb_strategy_state.setVisible(False)
            self.btn_strategy.setToolTip(
                "打开策略筛选面板：用公共 CSV 文件库对输出列表做交集/排除后置筛选"
            )
            return
        obj = "hint"
        if not res.master_enabled:
            btn_text = "策略筛选·未生效"
            label = f"策略筛选：未生效（{steps_n} 步已保存，不作用于列表）"
        elif res.state == "all_invalid":
            btn_text = f"策略筛选·{res.invalid}步失效"
            label = f"策略筛选：{res.invalid} 步失效（已跳过，当前不筛选）"
            obj = "errorHint"
        elif res.state == "empty":
            btn_text = "策略筛选·未生效"
            label = f"策略筛选：无启用步骤（共 {steps_n} 步）"
        elif res.state == "degraded":
            btn_text = f"策略筛选·{res.executed}步生效"
            label = f"策略筛选：生效 {res.executed} 步 · {res.invalid} 步失效已跳过"
            obj = "warnHint"
        else:
            btn_text = f"策略筛选·{res.executed}步生效"
            label = f"策略筛选：生效 {res.executed} 步"
        self.btn_strategy.setText(btn_text)
        self.lb_strategy_state.setText(label)
        self.lb_strategy_state.setObjectName(obj)
        repolish(self.lb_strategy_state)
        self.lb_strategy_state.setVisible(True)
        tips = [
            "打开策略筛选面板（公共 CSV 文件库 → 交集/排除后置筛选）",
            f"状态：{res.state_label()}",
        ]
        for oc in res.steps:
            if oc.status == "ok":
                rule = "保留命中" if oc.op == "include" else "排除命中"
                tips.append(f"{oc.index}. {rule} · {oc.before}→{oc.after} 只")
            elif oc.status == "invalid":
                tips.append(f"{oc.index}. 失效：{oc.reason}")
            else:
                tips.append(f"{oc.index}. 已停用")
        self.btn_strategy.setToolTip("\n".join(tips))

    # ---------------- 策略筛选面板（CSV 名单后置筛选） ----------------
    def open_strategy_panel(self) -> None:
        if self._busy:
            return
        dlg = StrategyPanel(
            self, self._strategy_target, self._strategy_label,
            self._strategy_adapter, self._strategy,
            base_rows=self._rows_base,
        )
        dlg.saved.connect(self._on_strategy_saved)
        dlg.exec()

    def _on_strategy_saved(self) -> None:
        """面板保存后重算，并在提示行给出结果摘要。"""
        self._recompute()
        res = self._chain_result
        if res is None or not res.steps:
            msg = "策略筛选已保存 · 当前无步骤"
        else:
            msg = (
                f"策略筛选已保存 · {res.state_label()} · "
                f"命中 {len(self._rows_filtered)}/{len(self._rows_all)} 只"
            )
        self._hint(msg)
        self._say(
            f"策略筛选已保存 · 命中 {len(self._rows_filtered)}/{len(self._rows_all)} 只"
        )
        log.info(
            "策略筛选已保存并重算 · target=%s · 命中 %s/%s 只 · %s",
            self._strategy_target,
            len(self._rows_filtered), len(self._rows_all),
            res.state if res is not None else "none",
        )

    def _disable_strategy_on_reset(self) -> tuple[int, bool]:
        """【重置】/【清除筛选】时把本页策略链置为未生效（步骤保留）。

        返回 ``(已保存步骤数, 原本是否启用)``，供页面拼提示文案。
        """
        chain = self._strategy.chain(self._strategy_target)
        steps_n = len(chain.get("steps") or [])
        was_enabled = bool(chain.get("enabled"))
        self._strategy.set_chain_enabled(self._strategy_target, False)
        return steps_n, was_enabled

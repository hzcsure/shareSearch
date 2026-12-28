"""离线自检：不依赖外网，验证后置筛选（覆盖式）/排序/分页/导出逻辑。

运行： python scripts/selfcheck.py

覆盖式的核心不变量：结果 == 快照 × 面板上当前全部条件，
因此「改回条件必须放宽」是本文件最关键的一组断言。
"""
from __future__ import annotations

import atexit
import contextlib
import csv
import dataclasses
import io
import logging
import logging.handlers
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QCompleter,
    QFileDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QSizePolicy,
)

import core.store as store_mod  # noqa: E402
import core.basic as basic_mod  # noqa: E402
import core.daily as daily_mod  # noqa: E402
import core.quote_store as quote_store_mod  # noqa: E402
import ui.daily_page as daily_page_mod  # noqa: E402
import ui.stock_quote as stock_quote_mod  # noqa: E402
import ui.swlive_page as swlive_page_mod  # noqa: E402
import ui.swquote_page as swquote_page_mod  # noqa: E402
from core import applog  # noqa: E402
from core.api import COL_KEYS, COLUMNS, RankRow  # noqa: E402
from core.daily import (  # noqa: E402
    DailyRow,
    MarketDay,
    apply_qfq,
    normalize_code,
    rows_from_records as daily_rows_from_records,
    suspension_gap,
)
from core.swmap import get_map  # noqa: E402
from core.tsdaily import (  # noqa: E402
    SIZE_OPTIONS,
    FetchResult,
    TsDailyError,
    TsDailyNotReady,
    TsRow,
    annotate,
    iso_to_ts,
    missing_open_days,
    normalize_date,
    size_bucket,
    today_iso,
    ts_to_iso,
)
import core.tsdaily as tsdaily_mod  # noqa: E402
import ui.tsdaily_page as ts_page_mod  # noqa: E402
import core.top10_holder as top10_mod  # noqa: E402
import ui.top10_detail_dialog as top10_dlg_mod  # noqa: E402
import ui.top10_page as top10_page_mod  # noqa: E402
import core.period_archive as pa_mod  # noqa: E402
import ui.periods_page as periods_page_mod  # noqa: E402
import ui.period_archive_dialog as pa_dlg_mod  # noqa: E402
import core.period_strategy as ps_mod  # noqa: E402
from ui.daily_page import COLUMNS as D_COLUMNS  # noqa: E402
from ui.daily_page import DailyPage, format_cell  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402
from ui.tsdaily_page import TsDailyPage  # noqa: E402
from ui.rating_page import (  # noqa: E402
    HINT_LIMIT,
    NO_DATA_HINT,
    clip,
    friendly_error,
    rows_from_snapshot,
)

SAMPLE = [
    RankRow("600519", "贵州茅台", "SH", 8.0, 7, 5, 7, 6, 9, "559", "食品饮料", "340000"),
    RankRow("000001", "平安银行", "SZ", 9.0, 9, 5, 9, 9, 9, "-4", "银行", "480000"),
    RankRow("688837", "信诺维", "SH", None, None, None, 6, 2, None, "--", "医药生物", "370000"),
    RankRow("002594", "比亚迪", "SZ", 7.0, 3, 8, 3, 9, 7, "1", "汽车", "280000"),
    RankRow("601633", "长城汽车", "SH", 8.0, 3, 4, 7, 10, 10, "--", "汽车", "280000"),
    RankRow("688267", "中触媒", "SH", 10.0, 10, None, 8, 5, 9, "4", "基础化工", "220000"),
]

failures: list[str] = []

#: 本进程的 pid，只为给临时文件名去重算一次（不要在函数里各算一次，收尾删除时两处
#: 必须拿到同一个值，否则自己建的文件自己删不掉，`%TEMP%` 会越积越多）。
_PID = os.getpid()

#: 本进程用过的全部临时路径（库 / csv / 日志目录），由 `_cleanup_temps` 统一清。
_temp_paths: list[str] = []


def _tmp(name: str) -> str:
    """临时文件名统一带 pid：`selfcheck_rating.db` → `<TEMP>/selfcheck_rating_12345.db`。

    **为什么要带 pid**：`%TEMP%` 是共享目录，而本脚本的临时库原先是固定名
    （`selfcheck_rating.db` 等）。开发自查与 QA 回归各跑一份时，两个进程会互相
    清库、互相写、最后互相删不掉 —— 实测表现为一串**假失败**
    （"空库统计 got=2"、"明细行数 got=14 expect=7"）加
    `PermissionError: [WinError 32] 另一个程序正在使用此文件`。
    假警报比没有自检更费时间，所以临时产物一律按 pid 隔离。
    """
    stem, dot, ext = name.partition(".")
    path = os.path.join(tempfile.gettempdir(),
                        f"{stem}_{_PID}{dot}{ext}" if dot else f"{stem}_{_PID}")
    _temp_paths.append(path)
    return path


def _cleanup_temps() -> None:
    """收尾删除本进程用过的全部临时文件/目录（含 sqlite 的 `-wal` / `-shm`）。

    为什么统一在这里删，而不是靠每段末尾的 `os.remove`：

    * 原先有几个临时库（`tmpquote`、`tmp_adj*`、`tmp_hc`、`tmp_dp`）只有**开头**
      的 `if exists: remove`，靠"固定文件名"让下一轮替自己收拾 —— 一旦改成 pid 名，
      就没有下一轮会碰它，`%TEMP%` 里立刻攒出 `selfcheck_adj4_18008.db` 这类残留。
    * 中途抛异常时（早先那次 `WinError 32` 就是）也会走不到清理语句，`atexit`
      能在正常退出与异常退出两种情况下都跑到。

    删除失败一律忽略：这是收尾，不是断言。需要事后检查中间库时，
    临时把文件末尾那行 `atexit.register(_cleanup_temps)` 注释掉即可。
    """
    # 先关日志 handler：`logging.shutdown` 是 logging 模块 import 时注册的 atexit 回调，
    # 注册得比本函数**早**，而 atexit 按注册的逆序执行 —— 也就是说轮到我们删目录时，
    # 日志文件还被自己的 TimedRotatingFileHandler 攥着，Windows 下 rmtree 直接失败
    # （实测：库和 csv 都删掉了，只剩 `selfcheck_logs_<pid>/` 留着）。
    try:
        logging.shutdown()
    except Exception:  # noqa: BLE001 —— 收尾阶段任何异常都不该影响退出码
        pass
    for path in _temp_paths:
        try:
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
                continue
            for ext in ("", "-wal", "-shm"):
                try:
                    os.remove(path + ext)
                except OSError:
                    pass
        except OSError:
            pass
    _temp_paths.clear()


atexit.register(_cleanup_temps)


def check(name: str, got, expect) -> None:
    ok = got == expect
    print(f"{'PASS' if ok else 'FAIL'}  {name}: got={got} expect={expect}")
    if not ok:
        failures.append(name)


def codes(page) -> set[str]:
    return {r.code for r in page._rows_filtered}


def set_score(page, attr: str, op: str, value: int | None = None) -> None:
    """按运算符代号设置某评分项；value 省略则不动阈值。"""
    page.score_ops[attr].setCurrentIndex(page.score_ops[attr].findData(op))
    if value is not None:
        page.score_vals[attr].setValue(value)


def main() -> int:
    # 日志：写临时目录、不开控制台，避免污染项目 logs 与自检输出（同时验证真实落盘）
    logtmp = _tmp("selfcheck_logs")
    shutil.rmtree(logtmp, ignore_errors=True)
    applog.setup_logging(level="DEBUG", log_dir=logtmp, console=False)

    app = QApplication(sys.argv)  # noqa: F841
    QMessageBox.information = staticmethod(lambda *a, **k: None)  # 避免 offscreen 阻塞
    QMessageBox.warning = staticmethod(lambda *a, **k: None)
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)

    # 自检绝不碰真实库：把单例换成临时库，页面里的入库/维表同步都落到这里
    tmpdb = _tmp("selfcheck_rating.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmpdb + ext):
            os.remove(tmpdb + ext)
    store_mod._INSTANCE = store_mod.RatingStore(tmpdb)

    # 全市场行情页的快照库同理换成临时库：自检绝不碰 data/quote.db，
    # 否则「有没有上次快照」这件事会随开发机状态变化，断言就不稳定了。
    tmpquote = _tmp("selfcheck_quote.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmpquote + ext):
            os.remove(tmpquote + ext)
    swquote_page_mod.default_store = lambda: quote_store_mod.QuoteStore(tmpquote)

    # 策略筛选存储同理换成临时根目录：绝不读写真实 data/strategy（公共文件库/链/快照）
    from core import strategy_store as strategy_store_mod  # noqa: E402
    tmp_strategy = _tmp("selfcheck_strategy_root")
    shutil.rmtree(tmp_strategy, ignore_errors=True)
    strategy_store_mod.DEFAULT_ROOT = Path(tmp_strategy)
    strategy_store_mod._stores.clear()

    win = MainWindow()
    win.resize(1400, 900)
    win.show()  # 让布局生效，用于断言按钮排布
    app.processEvents()
    page = win._pages["rating"]
    page._rows_all = list(SAMPLE)
    page._snapshot_at = "11-16 01:10"   # 状态栏统一「月-日 时:分」，页面只存字符串
    page._last_cost = 0.1
    page.cb_size.setCurrentText("全部")
    page._recompute()
    # 取数条件不再有行业下拉；后置筛选的行业选项由本地申万映射填充（启动零请求）
    check("取数条件已无一级行业下拉", hasattr(page, "cb_first"), False)
    check("取数条件已无二级行业下拉", hasattr(page, "cb_second"), False)
    check("无行业树线程（启动零请求）", hasattr(page, "_industry_worker"), False)
    check("行业下拉本地填充（全部 + 31 个一级）", page.cb_scope.count(), 32)
    check("行业下拉含汽车", page.cb_scope.findData("280000") > 0, True)
    check("行业下拉含银行", page.cb_scope.findData("480000") > 0, True)
    check("行业下拉当前为全部", page.cb_scope.currentData(), "")

    # 0) 快照基线
    check("快照命中数", len(page._rows_filtered), 6)
    check("初始无条件", page._criteria, None)
    check("初始不脏", page._is_dirty(), False)

    # 0.5) 状态栏四段 + 进度条：页面只发信号，主窗口渲染
    #      （页面直接访问 statusBar() 会在离线单独构造时抛 AttributeError）
    snap_n = len(page._rows_all)
    check("状态栏·快照段", win.status.snap.text(), f"快照 11-16 01:10 · {snap_n} 只")
    check("状态栏·未筛选段", win.status.hits.text(), "未筛选")
    check("状态栏·当前操作段", win.status.op.text(), "当前操作：诊股评分")
    check("表标题只留条数", page.lb_stat.text(), f"共 {snap_n} 只")
    check("进度条默认隐藏", win.progress.isVisible(), False)
    page.busy_changed.emit(True)
    check("忙时进度条出现", win.progress.isVisible(), True)
    page.busy_changed.emit(False)
    check("忙后进度条消失", win.progress.isVisible(), False)
    page._say("正在获取第 2 批（每批 2000 条）…")
    check("过程消息进状态栏中段", win.status.msg.text(), "正在获取第 2 批（每批 2000 条）…")
    hint_before = page.lb_hint.text()
    page._on_progress("正在获取第 3 批…")
    check("细粒度进度不再改面板提示行", page.lb_hint.text(), hint_before)
    win.status.set_page_state(
        {"snap_at": "11-16 01:10", "rows": 10, "hits": 3, "criteria": "字" * 80}
    )
    check("超长条件在状态栏截断", win.status.hits.text().endswith("…"), True)
    win.status.set_page_state(page.status_payload())  # 还原
    check("状态栏还原", win.status.hits.text(), "未筛选")

    # 1) 综合评分 ≥8 → 4 只（688837 评分缺失被排除）
    set_score(page, "avg_score", ">=", 8)
    check("未应用时标记为脏", page._is_dirty(), True)
    page.apply_filter()
    check("综合评分≥8 命中", len(page._rows_filtered), 4)
    check("状态栏·命中段带条件", win.status.hits.text().startswith("筛选：综合评分 ≥8"), True)
    check("表标题带命中数", page.lb_stat.text(), "命中 4 / 6 只")
    check("综合评分≥8 内容", codes(page), {"600519", "000001", "601633", "688267"})
    check("应用后不再脏", page._is_dirty(), False)
    # 覆盖式关键差异：条件保留在框里，用户看得见生效值
    check("应用后条件仍保留",
          (page.score_ops["avg_score"].currentData(), page.score_vals["avg_score"].value()),
          (">=", 8))

    # 1.5) 整数上 > 与 >= 并不等价：>8 只含 9、10（旧版双区间无法表达这一区别）
    set_score(page, "avg_score", ">", 8)
    page.apply_filter()
    check("综合评分>8 命中", codes(page), {"000001", "688267"})
    set_score(page, "avg_score", ">=", 8)
    page.apply_filter()

    # 2) 追加行业=汽车 → 覆盖式：评分≥8 且 汽车 → 仅长城汽车（比亚迪 7 分被排除）
    page.cb_scope.setCurrentIndex(page.cb_scope.findData("280000"))
    page.apply_filter()
    check("加行业后命中", len(page._rows_filtered), 1)
    check("加行业后内容", codes(page), {"601633"})

    # 3) 覆盖式核心断言：把评分放宽回「不限」→ 必须恢复为汽车行业全量 2 只
    set_score(page, "avg_score", "")
    page.apply_filter()
    check("放宽评分后命中", len(page._rows_filtered), 2)
    check("放宽评分后内容(汽车两只)", codes(page), {"002594", "601633"})

    # 4) 清空关键词 + 行业 → 一路放宽回全量
    page.cb_scope.setCurrentIndex(0)
    page.apply_filter()
    check("全部放宽后命中", len(page._rows_filtered), 6)
    check("全部放宽后无条件", page._criteria, None)

    # 5) 运算符全部为「不限」时点应用 = 合法放宽（不再是 noop 拒绝）
    set_score(page, "avg_score", ">=", 9)
    page.apply_filter()
    check("综合评分≥9 命中", codes(page), {"000001", "688267"})
    set_score(page, "avg_score", "")
    page.apply_filter()
    check("回到全量", len(page._rows_filtered), 6)

    # 6) 关键词 + 清除筛选按钮
    page.ed_keyword.setText("平安")
    page.apply_filter()
    check("关键词命中", codes(page), {"000001"})
    check("dirty 不计入未应用项", page._is_dirty(), False)
    page.clear_filters()
    check("清除关键词后命中全量", len(page._rows_filtered), 6)
    check("清除后无条件", page._criteria, None)
    check("清除后条件框复位", page.ed_keyword.text(), "")

    # 6.5) 六个评分项并列：摊开后每项独立可设，运算符本身决定是否参与
    check("主按钮文案", page.btn_apply.text(), "条件筛选")
    check("评分项控件数", len(page.score_ops), 6)
    check("六项默认不限", {cb.currentData() for cb in page.score_ops.values()}, {""})
    check("不限时阈值框禁用", page.score_vals["fund"].isEnabled(), False)

    set_score(page, "fund", ">=", 9)
    check("设运算符后阈值框启用", page.score_vals["fund"].isEnabled(), True)
    check("已设项标签高亮", "#1a73e8" in page.score_labels["fund"].styleSheet(), True)
    check("未设项保持灰色", page.score_labels["risk"].styleSheet(), "")
    page.apply_filter()
    check("财务分析≥9", codes(page), {"000001"})
    check("单项标签", page._criteria.label(), "财务分析 ≥9")

    # 并列 AND：综合≥8 且 相对估值≤6（两项同时收窄）
    set_score(page, "fund", "")            # 撤掉上一项，避免三条件叠加
    set_score(page, "avg_score", ">=", 8)
    set_score(page, "rv", "<=", 6)
    page.apply_filter()
    check("AND 并列命中", codes(page), {"600519", "688267"})
    check("AND 标签", page._criteria.label(), "综合评分 ≥8 且 相对估值 ≤6")

    # 换成两项互斥的条件：AND 为空集，切 OR 后为并集
    set_score(page, "avg_score", "==", 10)
    set_score(page, "rv", ">=", 9)
    page.apply_filter()
    check("AND 互斥命中为空", codes(page), set())
    check("模式默认为全部满足", page.cb_mode.currentData(), "and")
    page.cb_mode.setCurrentIndex(1)
    page.apply_filter()
    check("OR 并列命中", codes(page), {"688267", "000001", "002594", "601633"})
    check("OR 标签用或连接", page._criteria.label(), "综合评分 =10 或 相对估值 ≥9")

    # 行业恒为「且」：OR 模式下也不会把行业条件放宽
    page.cb_scope.setCurrentIndex(page.cb_scope.findData("280000"))
    page.apply_filter()
    check("OR 下行业仍为且", codes(page), {"002594", "601633"})
    page.cb_scope.setCurrentIndex(0)
    page.cb_mode.setCurrentIndex(0)
    page.apply_filter()

    # 缺失值语义：analyst 为空的两只（688837/688267）在任何收紧下都被排除
    page.clear_filters()
    set_score(page, "analyst", ">=", 1)
    page.apply_filter()
    check("缺失评分项被排除", codes(page), {"600519", "000001", "002594", "601633"})

    # 六项全设：标签折叠成前两项 + 总数，不撑爆状态行
    page.clear_filters()
    for attr, val in (("avg_score", 8), ("tech", 3), ("analyst", 1),
                      ("fund", 7), ("rv", 5), ("risk", 9)):
        set_score(page, attr, ">=", val)
    page.apply_filter()
    check("六项全设标签折叠", "等 6 项" in (page._criteria.label() if page._criteria else ""), True)
    page.clear_filters()
    check("清除后六项复位", {cb.currentData() for cb in page.score_ops.values()}, {""})
    check("清除后高亮清空", page.score_labels["fund"].styleSheet(), "")
    check("清除后模式复位", page.cb_mode.currentData(), "and")
    check("清除六项条件后命中全量", len(page._rows_filtered), 6)

    # 7) 排序 + 缺失置底
    page.cb_order.setCurrentIndex(1)  # 升序
    page._refresh_view(reset_page=True)
    check("升序首行", page._rows_view[0].code, "002594")
    check("缺失置底(升序)", page._rows_view[-1].code, "688837")
    page.cb_order.setCurrentIndex(0)

    # 8) 分页
    page.cb_size.addItem("2")
    page.cb_size.setCurrentText("2")
    page._refresh_view(reset_page=True)
    check("分页数", page.lb_page.text(), "1 / 3")
    page._flip_page(1)
    check("翻页后页码", page.lb_page.text(), "2 / 3")
    page._flip_page(9)
    check("翻页越界钳制", page.lb_page.text(), "3 / 3")

    # 8.5) 申万二级：本地映射表 + 零请求筛选 + 手动刷新入口
    sw = get_map()
    check("映射表行数>5000", sw.rows > 5000, True)
    check("一级行业数", len(sw.l1_options()), 31)
    check("二级行业数", len(sw.l2_options("")), 131)
    check("银行下二级数", len(sw.l2_options("480000")), 4)

    hit, total = sw.annotate(page._rows_all)
    check("二级映射命中(样本6只)", (hit, total), (6, 6))
    check("平安银行二级", page._rows_all[1].l2_name, "股份制银行Ⅱ")
    check("比亚迪二级", page._rows_all[3].l2_name, "乘用车")

    # 一级行业同源：回填后必须等于申万口径，而不是榜单原值
    check("平安银行一级由申万回填",
          (page._rows_all[1].industry, page._rows_all[1].industry_code), ("银行", "480000"))
    # 百度榜单行业与申万口径分歧时，回填必须改判为申万值（而不是保留榜单原值）。
    # 具体归属会随申万分类调整（603336 在 2026-09 已改判为医药生物），断言取自
    # 映射表当前值，避免把口径测试写成硬编码、数据一刷新就误报。
    entry = sw.get("603336")
    dispute = RankRow("603336", "宏辉果蔬", "SH", 3.0, 3, 3, 3, 3, 3, "0", "旧榜单行业", "999999")
    sw.annotate([dispute])
    check("分歧股一级改判为申万",
          (dispute.industry, dispute.industry_code, dispute.l2_name),
          (entry.l1_name, entry.l1_code, entry.l2_name))

    # 只按二级筛选（不选一级）：验证分类码匹配独立于一级条件
    page.cb_scope.setCurrentIndex(0)
    page._rebuild_l2_combo(keep="")
    idx = page.cb_scope_l2.findData("280500")
    check("二级下拉含乘用车", idx > 0, True)
    page.cb_scope_l2.setCurrentIndex(idx)
    page.apply_filter()
    check("仅按二级筛选命中", codes(page), {"002594", "601633"})
    check("仅二级标签", page._criteria.label(), "二级 乘用车")

    # 一级切换 → 二级选项随之收敛，不会残留跨一级的组合
    page.cb_scope.setCurrentIndex(page.cb_scope.findData("280000"))
    check("换一级后二级重置", page.cb_scope_l2.currentData(), "")
    check("汽车下二级已收敛", page.cb_scope_l2.count() > 1, True)
    page.cb_scope_l2.setCurrentIndex(page.cb_scope_l2.findData("280500"))
    set_score(page, "avg_score", ">=", 8)
    page.apply_filter()
    check("汽车+乘用车+评分≥8", codes(page), {"601633"})
    check("组合标签", page._criteria.label(), "行业 汽车 · 二级 乘用车 · 综合评分 ≥8")

    # 二级条件同样受覆盖式约束：放宽评分应回到该二级行业全量
    set_score(page, "avg_score", "")
    page.apply_filter()
    check("放宽回乘用车两只", codes(page), {"002594", "601633"})
    page.clear_filters()
    check("清除后二级复位", page.cb_scope_l2.currentData(), "")
    check("清除后回到全量", len(page._rows_filtered), 6)

    # 新股未进映射表：二级降级为空串，表格渲染为破折号，不参与二级筛选
    orphan = RankRow("999999", "新股示例", "SH", 9.0, 9, 9, 9, 9, 9, "0", "未知行业", "999999")
    check("未映射股票标注", sw.annotate([orphan]), (0, 1))
    check("未映射二级为空", orphan.l2_name, "")
    # 一级行业不做降级：未命中映射时保留榜单原值（招港B 这类 B 股才有行业可显示）
    check("未映射保留榜单一级",
          (orphan.industry, orphan.industry_code), ("未知行业", "999999"))
    page.model.set_rows([orphan])
    cell = page.model.index(0, COL_KEYS.index("secondIndustryName"))
    check("未映射渲染为破折号", page.model.data(cell), "—")

    # 市场不再是数据维度：不出现在列定义、表头、数据模型与取数条件里
    check("表格列数（无市场列）", page.model.columnCount(), 12)
    check("列定义不含市场", [k for k, _ in COLUMNS if k == "market"], [])
    check("数据模型不含市场字段", hasattr(RankRow("0", "", "", None, None, None, None, None, None, "", "", ""), "market"), False)
    check("表头无市场列", any(page.model.headerData(i, Qt.Horizontal) == "市场"
                          for i in range(page.model.columnCount())), False)
    check("取数条件无市场标签", any(
        getattr(w, "text", lambda: "")() == "市场" for w in page.findChildren(QLabel)), False)

    # 手动刷新入口（不联网，只验状态与文案）
    check("刷新按钮文案", page.btn_map.text(), "刷新申万数据")
    check("拉取按钮文案", page.btn_query.text(), "拉取数据")
    check("读取按钮文案", page.btn_read.text(), "读取数据")
    check("清除按钮文案", page.btn_clear_db.text(), "清除数据")
    check("清空缓存按钮文案", page.btn_clear_cache.text(), "清空缓存")
    check("清空缓存与读取同组",
          page.btn_clear_cache.parent() is page.btn_read.parent(), True)
    check("刷新/拉取按钮同一父容器", page.btn_map.parent() is page.btn_query.parent(), True)
    check("刷新/拉取按钮同一行", page.btn_map.geometry().y(), page.btn_query.geometry().y())
    check("拉取按钮在刷新按钮右侧",
          page.btn_query.geometry().x() > page.btn_map.geometry().x(), True)
    check("读取/清除按钮与拉取同行",
          page.btn_read.geometry().y(), page.btn_query.geometry().y())
    check("映射状态标签不在按钮行", page.lb_map.parent() is not page.btn_query.parent(), True)
    check("映射状态显示行数", str(sw.rows) in page.lb_map.text(), True)
    check("默认不在刷新中", page._map_busy, False)

    # 面板已合并为一个：数据按钮与筛选按钮同属一个 QFrame，且六项评分实打实排在一行
    def panel_of(widget):
        node = widget
        while node is not None and node.objectName() not in ("panel", "panelAlt"):
            node = node.parent()
        return node

    check("取数条件面板已删除", hasattr(page, "_build_query_panel"), False)
    check("数据按钮与筛选按钮同面板",
          panel_of(page.btn_query) is panel_of(page.btn_apply), True)
    check("六项评分格同一行",
          len({page.score_labels[a].parent().geometry().y() for a in page.score_labels}), 1)
    check("六项评分无横向重叠", all(
        page.score_labels[a].parent().geometry().x()
        + page.score_labels[a].parent().width()
        <= page.score_labels[b].parent().geometry().x()
        for a, b in zip(list(page.score_labels)[:-1], list(page.score_labels)[1:])
    ), True)

    # 9.0) 纵向分权：面板与榜单之间一条可拖可收的横杠
    #      面板高度恒等于内容 sizeHint（162px），窗口变矮时被压缩的全是表格；
    #      所以拖动只有一个方向可走，真正的价值在「双击收起」——表格立刻多拿 162px。
    check("页面为纵向分隔", page.split.orientation(), Qt.Vertical)
    check("分隔器两段=面板+榜单",
          (page.split.widget(0) is page.panel, page.split.widget(1) is page.output), (True, True))
    check("面板可收起", page.split.isCollapsible(0), True)
    check("榜单不可收起", page.split.isCollapsible(1), False)
    check("分隔条宽度=原间隙", page.split.handleWidth(), 10)
    check("分隔条提示双击", "双击" in page.split.handle(1).toolTip(), True)
    win.resize(1400, 780)
    app.processEvents()
    h_small, t_small = page.panel.height(), page.table.height()
    win.resize(1400, 900)
    app.processEvents()
    check("窗口变高面板不长高", page.panel.height(), h_small)
    check("窗口变高只长表格", page.table.height() > t_small, True)
    t_big = page.table.height()
    handle = page.split.handle(1)
    QTest.mouseDClick(handle, Qt.LeftButton, pos=handle.rect().center())  # 真双击，不是 emit
    app.processEvents()
    check("双击收起后面板隐藏", page.panel.height(), 0)
    check("收起后表格变高", page.table.height() > t_big, True)
    check("收起动作进状态栏", "已收起" in win.status.msg.text(), True)
    check("收起后按钮改为展开", page.btn_fold.text(), "展开筛选")
    page.btn_fold.click()      # 常驻入口：分隔条缩到顶部且透明，全靠这个按钮找回面板
    app.processEvents()
    check("按钮可还原面板", page.panel.height(), h_small)
    check("还原后按钮改为收起", page.btn_fold.text(), "收起筛选")
    check("还原后表格回位", page.table.height(), t_big)

    # 拖到顶同样会收起（Qt 对可折叠子控件直接归 0）：三个入口共用一份状态，
    # 「面板是否可见」只认分配尺寸，不认操作来源，否则会出现「已隐藏却写着收起」。
    center = handle.rect().center()
    QTest.mousePress(handle, Qt.LeftButton, pos=center)
    QTest.mouseMove(handle, QPoint(center.x(), center.y() - 260))
    QTest.mouseRelease(handle, Qt.LeftButton, pos=QPoint(center.x(), center.y() - 260))
    app.processEvents()
    check("拖到顶即收起", page.panel.height(), 0)
    check("拖动收起后按钮同步", page.btn_fold.text(), "展开筛选")
    page.btn_fold.click()
    app.processEvents()
    check("按钮展开后面板回来", page.panel.height() > 0, True)

    # 9.1) 长异常串不得改变布局：提示行必须隔离 sizeHint，否则面板最小宽度暴涨 → 横向溢出
    panel = page.lb_hint.parent()
    app.processEvents()   # 先让布局 stabilize，否则基准值取到的是未 activate 的几何
    base_min_w = panel.minimumSizeHint().width()
    too_long = (
        "请求失败: HTTPSConnectionPool(host='finance.pae.baidu.com', port=443): Max retries "
        "exceeded with url: /vapi/v1/analysisrank?product=analysis&isNew=1&market=ab&pn=0&rn=2000"
        "&sortKey=stockCode&sortType=asc (Caused by SSLError(SSLEOFError(8, '[SSL: "
        "UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1010)')))"
    )
    check("异常串长度足以撑爆布局", len(too_long) > 300, True)
    check("提示行不参与最小宽度", page.lb_hint.sizePolicy().horizontalPolicy(), QSizePolicy.Ignored)

    page._on_failed(too_long)
    app.processEvents()
    check("长异常后面板最小宽度不变", panel.minimumSizeHint().width(), base_min_w)
    check("长异常后提示行仍单行", "\n" not in page.lb_hint.text(), True)
    check("长异常后提示行已截断", len(page.lb_hint.text()) <= HINT_LIMIT + 24, True)
    check("提示行给出人话而非原始栈", "HTTPSConnectionPool" in page.lb_hint.text(), False)
    check("原始错误保留在 tooltip", too_long in page.lb_hint.toolTip(), True)
    widths = [page.score_labels[a].parent().width() for a in page.score_labels]
    check("长异常后六格仍均分", max(widths) - min(widths) <= 1, True)
    check("长异常后评分行未溢出",
          max(page.score_labels[a].parent().geometry().right() for a in page.score_labels)
          <= panel.width(), True)

    check("异常翻译 · 域名解析",
          friendly_error("Failed to resolve 'x' ([Errno 11001] getaddrinfo failed)"),
          "域名解析失败（断网或 DNS 异常）")
    check("异常翻译 · SSL 读中断",
          friendly_error("SSLError(SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING]'))"),
          "连接被中断（SSL 读到一半断开，常见于代理/抓包工具）")
    check("异常翻译 · 超时", friendly_error("Read timed out. (read timeout=15)"),
          "请求超时（网络慢或被限流）")
    check("异常翻译 · 外壳不被误判",
          friendly_error("Max retries exceeded with url: /vapi/x"), "多次重试后仍连接失败")
    check("异常翻译 · 认不出则截断原文", len(friendly_error("x" * 300)), 60)
    check("clip 压平换行", clip("a\nb\r\nc"), "a b c")
    check("clip 按上限截断", len(clip("字" * 500)), HINT_LIMIT)

    # 关键词再长也只截断呈现，不影响匹配
    long_kw = "超长关键词" * 10
    page.ed_keyword.setText(long_kw)
    crit = page._inputs_as_criteria()
    check("超长关键词仍完整参与匹配", crit.keyword, long_kw)
    check("超长关键词在标签里被截断", len(crit.label()) <= 60, True)
    page.ed_keyword.clear()

    # 9) 导出 CSV
    page.cb_size.setCurrentText("全部")
    page._refresh_view(reset_page=True)
    tmp = _tmp("selfcheck_export.csv")
    original = QFileDialog.getSaveFileName
    QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (tmp, "CSV 文件 (*.csv)"))
    try:
        page.export_csv()
    finally:
        QFileDialog.getSaveFileName = original
    with open(tmp, encoding="utf-8-sig") as fh:
        lines = fh.read().strip().splitlines()
    check("CSV 行数(表头+数据)", len(lines), 7)
    check("CSV 表头", lines[0].split(",")[0], "代码")
    check("CSV 含二级行业列", "二级行业" in lines[0], True)
    check("CSV 不含市场列", "市场" in lines[0], False)
    check("CSV 列数", len(lines[0].split(",")), 12)
    check("CSV 每行列数与表头一致", {len(x.split(",")) for x in lines}, {12})
    check("CSV 缺失值保留", any(",--," in line for line in lines), True)
    os.remove(tmp)

    # 9.5) 刷新按钮状态机：不联网，直接驱动内部回调，验证文案不会卡在「刷新中…」
    def _enter_busy() -> None:
        page._map_busy = True
        page.btn_map.setEnabled(False)
        page.btn_map.setText("刷新中…")

    _enter_busy()
    page._on_map_refreshed({"rows": sw.rows, "l2": 131, "elapsed": 0.1})
    check("刷新成功后按钮文案", page.btn_map.text(), "刷新申万数据")
    check("刷新成功后按钮可用", page.btn_map.isEnabled(), True)
    check("刷新成功后 busy 复位", page._map_busy, False)

    _enter_busy()
    page._on_map_failed("模拟失败")
    check("刷新失败后按钮文案", page.btn_map.text(), "刷新申万数据")
    check("刷新失败后按钮可用", page.btn_map.isEnabled(), True)

    # 10) 快照存储层（临时库）
    st = store_mod.get_store()
    st.ensure_schema()
    st.ensure_schema()  # 幂等：重复建表不应报错
    check("建表幂等 · schema 版本", st.db_version(), 1)
    check("空库统计", st.stats()["snapshots"], 0)

    day1 = [dataclasses.replace(r) for r in SAMPLE]
    day1.append(RankRow("999999", "未映射股", "SH", 5.0, 5, 5, 5, 5, 5, "0", "未知行业", "999999"))
    sw.annotate(day1)
    res = st.save_snapshot(day1, "2026-11-02 15:00:00", 8.0, *sw.annotate(day1), dim_l2=sw.catalog())
    check("落库一天 · 行数", res["rows"], 7)
    check("落库一天 · 未跳过", res["skipped"], False)
    check("落库后快照数", st.stats()["snapshots"], 1)
    check("落库后明细行数", st.stats()["facts"], 7)
    check("最新快照日期", st.latest_date(), "2026-11-02")

    # 同日覆盖：重写不应产生第二份
    st.save_snapshot(day1, "2026-11-02 20:00:00", 9.0, *sw.annotate(day1), dim_l2=sw.catalog())
    check("同日覆盖不重复", st.stats()["facts"], 7)

    # 行业裁剪快照必须拒收（否则与全市场快照重复计数）
    skip = st.save_snapshot(day1, "2026-11-02 21:00:00", 1.0, 1, 1, scope_l1="280000")
    check("行业快照被拒收", skip["skipped"], True)

    # 第二天整体 +1，用于差分
    day2 = [
        dataclasses.replace(r, avg_score=(None if r.avg_score is None else min(10.0, r.avg_score + 1)))
        for r in day1
    ]
    sw.annotate(day2)
    st.save_snapshot(day2, "2026-11-03 15:00:00", 7.0, *sw.annotate(day2), dim_l2=sw.catalog())
    check("两天快照", st.stats()["snapshots"], 2)

    mv = st.movers(top=5)
    check("异动榜前一日", mv["prev"], "2026-11-02")
    check("异动榜上升非空", len(mv["up"]) > 0, True)
    check("异动榜上升均为正", all(x["diff"] > 0 for x in mv["up"]), True)
    check("异动榜下降为空(全市场同向上涨)", mv["down"], [])
    check("异动榜不含缺失值股票", any(x["code"] == "688837" for x in mv["up"]), False)

    hist = st.code_history("600519")
    check("单股历史条数", len(hist), 2)
    check("单股历史按日期降序", hist[0]["snap_date"], "2026-11-03")
    check("单股历史含二级名", hist[0]["l2_name"] not in (None, ""), True)
    unmapped = st.code_history("999999")
    check("未映射二级落 NULL", unmapped[0]["l2_name"], None)

    check("按名称查股票", st.code_history("茅台")[0]["code"], "600519")
    check("行业均值非空", len(st.industry_avg()) > 0, True)

    pruned = st.prune(keep_from="2026-11-03")
    check("清理旧快照", pruned["removed"], 1)
    check("清理后只剩一天", st.stats()["snapshots"], 1)

    # 历史看板操作项已移除；改为验证「读取最新快照」与「清空入库」两个新接口
    latest = st.read_latest_snapshot()
    check("读取最新快照日期", latest["snap_date"], "2026-11-03")
    check("读取最新快照行数", len(latest["rows"]), 7)
    row600519 = next(r for r in latest["rows"] if r["code"] == "600519")
    check("读取快照 · 二级名还原", row600519["l2_name"] not in (None, ""), True)
    check("读取快照 · 一级行业还原", row600519["l1_name"] not in (None, ""), True)

    # 清空界面缓存：只清内存快照与条件，库不动，再点【读取数据】能原样回到界面
    page._rows_all = list(day2)
    page._snapshot_at = "15:00"
    page._l2_hit = sw.annotate(day2)
    page.cb_scope.setCurrentIndex(1)          # 留一个生效条件，验证清空时一并撤掉
    live = page._inputs_as_criteria()
    check("清空前确有生效条件", live.is_noop(), False)
    page._criteria = live
    page._recompute()
    check("清空前界面有快照", len(page._rows_all), 7)

    page.clear_cache()
    check("清空缓存后快照为空", page._rows_all, [])
    check("清空缓存后筛选结果为空", page._rows_filtered, [])
    check("清空缓存后当前页为空", page._rows_view, [])
    check("清空缓存后表格无行", page.model.rowCount(), 0)
    check("清空缓存后生效条件撤掉", page._criteria, None)
    check("清空缓存后条件框复位",
          (page.cb_scope.currentIndex(), page.ed_keyword.text()), (0, ""))
    check("清空缓存后快照时间清零", (page._snapshot_at, page._l2_hit), ("", (0, 0)))
    check("清空缓存后提示指向读取数据", "读取数据" in page.lb_hint.text(), True)
    check("清空缓存后统计行提示无数据", page.lb_stat.text(), "暂无快照 · 等待取数或读库")
    check("清空缓存后状态栏无快照", win.status.snap.text(), "无快照")
    check("清空缓存后状态栏无条件段", win.status.hits.text(), "")
    check("清空缓存后条件行提示无数据", page.lb_state_idle.text(), NO_DATA_HINT)
    check("清空缓存不动本地库", st.stats()["snapshots"], 1)

    # 空缓存再点一次：不报错、只提示已空
    page.clear_cache()
    check("空缓存重复清空不报错", page.lb_hint.text(), "界面缓存已是空的 · 无需清空")

    # 读回：走与 worker 相同的还原路径，避开线程
    snap = st.read_latest_snapshot()
    page._on_read_done({
        "snap_date": snap["snap_date"],
        "fetched_at": snap["fetched_at"],
        "rows": rows_from_snapshot(snap),
    })
    check("清空后读库恢复行数", len(page._rows_all), 7)
    check("恢复后统计行有快照", "共 7 只" in page.lb_stat.text(), True)
    check("恢复后状态栏有快照", "快照 " in win.status.snap.text() and "7 只" in win.status.snap.text(), True)
    check("恢复后表格有行", page.model.rowCount(), 7)
    # 读库路径没有榜单原值可兜底：未映射的股票一级行业为空串（实时路径才保留原值）
    check("恢复后已映射行有行业",
          all(r.industry for r in page._rows_all if r.code != "999999"), True)
    check("恢复后未映射行行业为空",
          next(r.industry for r in page._rows_all if r.code == "999999"), "")

    cleared = st.clear_all()
    check("清空入库 · 快照数", cleared["removed_snapshots"], 1)
    check("清空入库 · 事实行数", cleared["removed_facts"], 7)
    check("清空后无快照", st.stats()["snapshots"], 0)
    check("清空后无事实", st.stats()["facts"], 0)
    check("清空后读库为空", st.read_latest_snapshot()["rows"], [])
    check("清空后表结构仍在", st.db_version(), 1)

    # 11) 每日指标页：市值分档边界 / 申万回填 / 覆盖式筛选 / 排序 / 分页 / 收起 / 读写库
    # 分档口径取自 core.tsdaily.SIZE_BUCKETS（左闭右开，单位万元）。
    # 逐档验证边界值：错一档时界面上数字对、标签错，不测根本看不出来。
    for mv, want in (
        (None, ""), (0.0, "微盘"), (299999.99, "微盘"), (300000.0, "小盘"),
        (999999.0, "小盘"), (1000000.0, "中盘"), (2999999.0, "中盘"),
        (3000000.0, "大盘"), (9999999.0, "大盘"), (10000000.0, "超大盘"),
        (-1.0, ""),
    ):
        check(f"市值分档 {mv}", size_bucket(mv), want)
    check("规模档位数量", len(SIZE_OPTIONS), 5)
    check("规模档位首尾", f"{SIZE_OPTIONS[0]}/{SIZE_OPTIONS[-1]}", "微盘/超大盘")

    check("日期转紧凑", iso_to_ts("2026-11-16"), "20261116")
    check("日期转 ISO", ts_to_iso("20261116"), "2026-11-16")
    check("紧凑格式二次转换不变", ts_to_iso(iso_to_ts("2026-11-16")), "2026-11-16")

    # 市值单位：Tushare 给万元，界面显示亿元
    check("市值万元转亿元", TsRow(code="600519", total_mv=181749363.824).total_mv_yi, 18174.9363824)

    trows = [
        # 18175 亿 / 超大盘；PE 22.7
        TsRow(code="600519", total_mv=181749363.824, pe_ttm=22.7, turnover_rate=0.32, close=1453.9),
        # 650 亿 / 大盘；模拟亏损股（PE 为空，不是 0）
        TsRow(code="000002", total_mv=6500000.0, pe_ttm=None, turnover_rate=1.10, close=8.10),
        # 150 亿 / 中盘
        TsRow(code="000001", total_mv=1500000.0, pe_ttm=5.5, turnover_rate=1.20, close=12.30),
        # 60 亿 / 小盘
        TsRow(code="002594", total_mv=600000.0, pe_ttm=30.0, turnover_rate=2.40, close=250.0),
        # 20 亿 / 微盘
        TsRow(code="600036", total_mv=200000.0, pe_ttm=8.0, turnover_rate=0.90, close=40.0),
        # 不在映射表里：申万留空，不编造
        TsRow(code="999999", total_mv=500000.0, pe_ttm=12.0, turnover_rate=0.50, close=9.9),
    ]
    hit, total = annotate(trows)
    check("申万回填命中数", (hit, total), (5, 6))
    check("回填名称", trows[0].name, "贵州茅台")
    check("回填一级行业", trows[0].l1_name, "食品饮料")
    check("回填二级行业", trows[0].l2_name, "白酒Ⅱ")
    check("回填交易所", trows[0].exchange, "SH")
    check("未映射不编造行业", trows[-1].l1_name, "")
    check("未映射不编造名称", trows[-1].name, "")
    check("分档随市值落地", [r.size for r in trows[:5]],
          ["超大盘", "大盘", "中盘", "小盘", "微盘"])

    tpage = TsDailyPage()
    tpage.resize(1150, 800)
    tpage.show()
    app.processEvents()
    check("指标页列数", tpage.model.columnCount(), 14)
    check("指标页首列是交易日", tpage.model.headerData(0, Qt.Horizontal), "交易日")
    check("交易日列在表头按钮上", tpage.cb_sort.itemText(0), "交易日")

    # 日期输入：四种写法都认，非法输入只出人话、不抛异常
    check("日期斜杠写法", normalize_date("2026/11/16"), ("2026-11-16", ""))
    check("日期紧凑写法", normalize_date("20261116"), ("2026-11-16", ""))
    check("日期空串取今天", normalize_date("  "), (today_iso(), ""))
    bad_month = normalize_date("2026-13-01")
    check("非法月份被拒", (bad_month[0], "不存在" in bad_month[1]), ("", True))
    ok_short = normalize_date("261116")
    check("短日期被拒且给写法", (ok_short[0], "看不懂" in ok_short[1]), ("", True))
    check("_shift 不因非法日期抛异常", tsdaily_mod._shift("2026/11/16", -1)[:4], "2026")
    check("日期框可编辑", tpage.cb_date.isEditable(), True)
    tpage.cb_date.setEditText("2026-13-01")
    tpage.run_fetch()   # 非法日期必须直接返回：不进忙碌态、不发请求
    check("每日指标·非法日期不启动取数", (tpage._busy, tpage.btn_fetch.isEnabled()), (False, True))
    check("非法日期提示落在提示行", "不存在" in tpage.lb_hint.text(), True)
    tpage.cb_date.setEditText(today_iso())
    tpage._hint(NO_DATA_HINT)   # 复位提示行，后面的「初始提示」断言接着验
    check("指标页初始无数据", len(tpage._rows_all), 0)
    check("指标页初始提示含取数入口", "拉取数据" in tpage.lb_hint.text(), True)
    check("指标页一级行业选项", tpage.cb_l1.count() > 30, True)
    check("指标页状态栏用交易日标签", tpage.status_payload()["label"], "交易日")
    check("指标页空态统计行", tpage.lb_stat.text(), "暂无数据 · 等待取数或读库")

    tpage._rows_all = list(trows)
    tpage._trade_date = "2026-11-16"
    tpage._criteria = None
    tpage._recompute()
    app.processEvents()
    check("指标页渲染行数", tpage.model.rowCount(), 6)
    check("指标页统计行", tpage.lb_stat.text(), "共 6 只")
    check("指标页状态栏日期", tpage.status_payload()["snap_at"], "11-16")

    # 覆盖式筛选：改条件必须能放宽，且与「删条件」等价
    tpage.cb_size_scope.setCurrentIndex(tpage.cb_size_scope.findData("大盘"))
    tpage.apply_filter()
    check("规模筛选命中", len(tpage._rows_filtered), 1)
    check("规模筛选代码", tpage._rows_filtered[0].code, "000002")
    check("规模筛选提示", tpage.lb_hint.text().startswith("命中 1 / 6 只"), True)
    tpage.cb_size_scope.setCurrentIndex(0)
    tpage.apply_filter()
    check("规模条件放宽回全部", len(tpage._rows_filtered), 6)

    # 行业筛选：下拉必须是「中文名显示 / 代码作 userData」。
    # 2026-11-16 的 bug 是 `for _code, name in l1_options()` 解包反了——选项文本成了
    # `110000` 这类数字，选中后拿数字去比行上的中文名，`!=` 恒成立，整表筛空。
    check("一级选项显示中文名", tpage.cb_l1.itemText(1).isdigit(), False)
    check("一级选项数据是申万代码", tpage.cb_l1.itemData(1).isdigit(), True)
    all_l2 = tpage.cb_l2.count() - 1
    check("二级选项初始为全量", all_l2 > 100, True)
    tpage.cb_l1.setCurrentIndex(tpage.cb_l1.findText("银行"))
    tpage.apply_filter()
    check("一级行业筛选命中", len(tpage._rows_filtered), 2)
    check("一级筛选提示含行业名", "银行" in tpage.lb_hint.text(), True)
    check("二级随一级收敛", 0 < tpage.cb_l2.count() - 1 < all_l2, True)
    tpage.cb_l2.setCurrentIndex(tpage.cb_l2.findText("股份制银行Ⅱ"))
    tpage.apply_filter()
    check("二级行业筛选命中", len(tpage._rows_filtered), 2)
    check("条件文案含行业两级", tpage.lb_hint.text().endswith("银行 · 股份制银行Ⅱ"), True)
    # 换一级后旧二级不属于新一级：必须自动回「全部」，不留下跨级组合
    tpage.cb_l1.setCurrentIndex(tpage.cb_l1.findText("食品饮料"))
    check("换一级后二级自动复位", tpage.cb_l2.currentData(), "")
    tpage.apply_filter()
    check("换一级后按新一级筛", len(tpage._rows_filtered), 1)
    check("条件筛选按钮文案", tpage.btn_apply.text(), "条件筛选")
    tpage.reset_filter()
    check("重置后二级恢复全量", tpage.cb_l2.count() - 1, all_l2)

    # PE 上限：亏损股（PE 空）不入选，与「PE=0」区分
    tpage.ed_pe_max.setText("20")
    tpage.apply_filter()
    check("PE 上限排除空值", codes(tpage), {"000001", "600036", "999999"})
    tpage.ed_pe_max.clear()
    tpage.apply_filter()
    check("PE 条件清空后放宽", len(tpage._rows_filtered), 6)

    # PE 下限：与上限同构，亏损股（PE 空）两端都不入选 ——
    # 否则「PE ≥ 0」会把空值当 0 一并放进来
    tpage.ed_pe_min.setText("10")
    tpage.apply_filter()
    check("PE 下限命中", codes(tpage), {"600519", "002594", "999999"})
    check("PE 下限排除空值", "000002" in codes(tpage), False)
    check("PE 下限文案", tpage.lb_hint.text().endswith("PE_TTM ≥10"), True)
    tpage.ed_pe_min.setText("6")
    tpage.ed_pe_max.setText("12")
    tpage.apply_filter()
    check("PE 区间命中", codes(tpage), {"600036", "999999"})   # 8.0 / 12.0
    check("PE 区间文案", tpage.lb_hint.text().endswith("PE_TTM 6–12"), True)
    tpage.ed_pe_min.clear()
    tpage.ed_pe_max.clear()
    tpage.apply_filter()

    # 换手率上限 + 区间：早先只有下限，想找「换手低于 1%」的票只能倒序人工看
    tpage.ed_to_max.setText("1")
    tpage.apply_filter()
    check("换手上限命中", codes(tpage), {"600519", "600036", "999999"})  # 0.32/0.90/0.50
    check("换手上限文案", tpage.lb_hint.text().endswith("换手 ≤1%"), True)
    tpage.ed_to_min.setText("1")
    tpage.ed_to_max.setText("1.5")
    tpage.apply_filter()
    check("换手区间命中", codes(tpage), {"000002", "000001"})   # 1.10 / 1.20
    check("换手区间文案", tpage.lb_hint.text().endswith("换手 1–1.5%"), True)
    tpage.ed_to_min.clear()
    tpage.ed_to_max.clear()
    tpage.apply_filter()
    check("换手条件清空后放宽", len(tpage._rows_filtered), 6)

    # 重置要把新增的四个框一起清掉，否则「重置」后条件还残留在界面上
    tpage.ed_pe_min.setText("5")
    tpage.ed_to_max.setText("9")
    tpage.reset_filter()
    check("重置清空 PE/换手 上下限",
          [tpage.ed_pe_min.text(), tpage.ed_pe_max.text(),
           tpage.ed_to_min.text(), tpage.ed_to_max.text()], ["", "", "", ""])
    tpage.apply_filter()
    check("重置后回到全量", len(tpage._rows_filtered), 6)

    tpage.ed_kw.setText("600")
    tpage.apply_filter()
    check("关键词命中", codes(tpage), {"600519", "600036"})
    tpage.ed_kw.clear()
    tpage.apply_filter()

    tpage.ed_mv_min.setText("100")
    tpage.apply_filter()
    check("市值下限命中", len(tpage._rows_filtered), 3)   # 18175 / 650 / 150 亿
    tpage.ed_mv_min.clear()
    tpage.ed_mv_max.setText("100")
    tpage.apply_filter()
    check("市值上限命中", codes(tpage), {"002594", "600036", "999999"})   # 60 / 20 / 50 亿
    tpage.reset_filter()
    check("重置条件后全量", len(tpage._rows_filtered), 6)

    # 排序：规模列按市值排，不按「微盘/小盘」的字面
    tpage.cb_sort.setCurrentIndex(tpage.cb_sort.findData("size"))
    tpage.cb_order.setCurrentIndex(0)
    tpage._on_sort_changed()
    check("规模降序前两位", [r.code for r in tpage._rows_view][:2], ["600519", "000002"])
    tpage.cb_order.setCurrentIndex(1)
    tpage._on_sort_changed()
    check("规模升序首位", tpage._rows_view[0].code, "600036")
    tpage.cb_sort.setCurrentIndex(tpage.cb_sort.findData("pe_ttm"))
    tpage.cb_order.setCurrentIndex(0)
    tpage._on_sort_changed()
    check("PE 空值恒置底", tpage._rows_view[-1].code, "000002")

    check("指标页分页", tpage.lb_page.text(), "1 / 1")
    h_before = tpage.panel.height()
    tpage.toggle_panel_fold()
    app.processEvents()
    check("指标页收起面板", tpage.panel.height(), 0)
    check("指标页收起后按钮文案", tpage.btn_fold.text(), "展开筛选")
    tpage.toggle_panel_fold()
    app.processEvents()
    check("指标页还原面板高度", tpage.panel.height(), h_before)
    check("指标页还原后按钮文案", tpage.btn_fold.text(), "收起筛选")

    # 落库 → 读回：派生列（申万 / 规模）不入库，读回后必须重新算出来
    saved = st.save_ts_daily("2026-11-16", trows[:3])
    check("指标入库行数", saved["rows"], 3)
    check("库内交易日", st.ts_dates(), ["2026-11-16"])
    tpage._reload_dates()
    check("每日指标·日期下拉含库内交易日", tpage.cb_date.findText("2026-11-16") >= 0, True)
    check("库内有每日指标", st.has_ts_daily(), True)
    back = st.read_ts_daily()
    check("读回行数与日期", (len(back["rows"]), back["trade_date"]), (3, "2026-11-16"))
    check("读回列完整", sorted(back["rows"][0].keys()), [
        "circ_mv", "close", "code", "dv_ttm", "pb", "pe", "pe_ttm",
        "total_mv", "trade_date", "turnover_rate", "turnover_rate_f", "volume_ratio",
    ])
    st.save_ts_daily("2026-11-16", trows[:1])
    check("同日重取覆盖不叠加", len(st.read_ts_daily()["rows"]), 1)

    tpage._rows_all = []
    tpage._trade_date = ""
    tpage._criteria = None
    tpage._recompute()
    st.save_ts_daily("2026-11-16", trows[:3])
    tpage._on_read_done(st.read_ts_daily("2026-11-16"))
    app.processEvents()
    check("读库后行数", len(tpage._rows_all), 3)
    check("读库后申万已回填", tpage._rows_all[0].l1_name, "银行")
    # 行业筛选按代码匹配，读库路径（库里不存派生列）也必须把码算出来
    check("读库后申万码已回填",
          (tpage._rows_all[0].l1_code, tpage._rows_all[0].l2_code) != ("", ""), True)
    check("读库后规模已重算", tpage._rows_all[0].size, "中盘")
    check("读库后表格有行", tpage.model.rowCount(), 3)
    check("交易日列显示日期", tpage.model.data(tpage.model.index(0, 0)), "2026-11-16")
    check("导出与表格同口径", tpage._export_cell(tpage._rows_all[0], "trade_date"), "2026-11-16")

    cleared2 = st.clear_all()
    check("清库含每日指标", cleared2["removed_ts"], 3)
    check("清库后无每日指标", st.has_ts_daily(), False)

    # ---- 补数（B 级）：只补库里缺的交易日；单日失败不中断整批；交易日历只认开市日 ----
    days = ["2026-11-12", "2026-11-13", "2026-11-16"]
    check("待补只含缺的日期", missing_open_days(days, ["2026-11-16"]),
          ["2026-11-12", "2026-11-13"])
    check("全都已入库则无需补", missing_open_days(days, days), [])
    check("空库则全要补", missing_open_days(days, []), days)

    class _CalClient(tsdaily_mod.TsDailyClient):
        """只替掉 HTTP：直接用现成的交易日历行验证筛选与截断。"""

        def __init__(self, rows):  # noqa: D107 - 不调父类，避免读 token
            self._rows = rows
            self.calls = 0

        def _post(self, api_name, params):  # noqa: ARG002
            return self._rows

    cal = _CalClient([
        {"cal_date": "20261113", "is_open": "1"},
        {"cal_date": "20261114", "is_open": "0"},
        {"cal_date": "20261115", "is_open": "0"},
        {"cal_date": "20261116", "is_open": "1"},
    ])
    check("交易日历只留开市日", cal.recent_open_days(5, "2026-11-16"),
          ["2026-11-13", "2026-11-16"])
    check("交易日历按档位截断", cal.recent_open_days(1, "2026-11-16"), ["2026-11-16"])

    check("补数档位选项", [tpage.cb_fill.itemText(i) for i in range(tpage.cb_fill.count())],
          ["最近 1 天", "最近 3 天", "最近 5 天", "最近 10 天", "最近 20 天"])
    check("补数默认档位", tpage.cb_fill.currentData(), 5)
    threads_before = len(tpage._threads)
    tpage._busy = True
    tpage.run_backfill()
    check("忙碌时不重复补数", len(tpage._threads), threads_before)
    tpage._busy = False

    st.save_ts_daily("2026-11-16", trows[:1])   # 先种一天，供"只补缺"判定
    real_client = ts_page_mod.TsDailyClient

    class _FakeClient:
        calls = 3

        def recent_open_days(self, count, end=""):  # noqa: ARG002
            return list(days)

        def fetch(self, day, allow_fallback=True):  # noqa: ARG002
            if day == "2026-11-13":
                raise RuntimeError("模拟失败")
            return FetchResult(trade_date=day, wanted=day, calls=1,
                               rows=[TsRow(code="000001", trade_date=day, total_mv=1e6)])

    ts_page_mod.TsDailyClient = _FakeClient
    try:
        worker = ts_page_mod.BackfillWorker(3, "2026-11-16")
        box = []
        worker.done.connect(box.append)
        worker.run()
    finally:
        ts_page_mod.TsDailyClient = real_client
    info = box[0]
    check("补数待补天数", info["todo"], 2)              # 11-16 已在库
    check("补数跳过已有天数", info["skipped"], 1)
    check("补数成功日期", info["filled"], ["2026-11-12"])
    check("补数单日失败不中断", [f["day"] for f in info["failed"]], ["2026-11-13"])
    check("补数入库行数", info["rows"], 1)
    check("补数后库里多一天", st.ts_dates()[:2], ["2026-11-16", "2026-11-12"])

    # ---- 当日数据尚未生成（2026-12-15 09:48 实测：12-15 是交易日但 0 行，12-14 有 5578 行） ----
    # 回退到「严格早于目标日」的最近开市日；不能拿目标日自己当回退结果，否则等于没回退。
    class _FakeTsClient(tsdaily_mod.TsDailyClient):
        """只替掉 HTTP：交易日历与哪些日期有数据可控，不读 token。"""

        def __init__(self, data_days, open_days):
            self._data_days = set(data_days)
            self._open_days = list(open_days)
            self.calls = 0
            self.cal_params: list[dict] = []

        def _post(self, api_name, params):
            self.calls += 1
            if api_name == "trade_cal":
                self.cal_params.append(dict(params))
                days = sorted(set(self._open_days) | {params["start_date"], params["end_date"]})
                return [{"cal_date": d, "is_open": "1" if d in self._open_days else "0"}
                        for d in days]
            if api_name == "daily_basic":
                day = params.get("trade_date")
                if day in self._data_days:
                    return [{"ts_code": "000001.SZ", "close": 12.34, "total_mv": 1e6,
                             "trade_date": day}]
                return []
            return []

    opens = ["20261211", "20261214", "20261215"]
    cal_c = _FakeTsClient([], opens)
    check("回退日严格早于目标日(交易日)", cal_c.prev_open_day("20261215"), "20261214")
    check("回退日历窗口不含目标日", cal_c.cal_params[0]["end_date"], "20261214")
    check("回退日跨过非交易日", cal_c.prev_open_day("20261213"), "20261211")

    c_fb = _FakeTsClient({"20261214"}, opens)
    res_fb = c_fb.fetch("2026-12-15")
    check("当日未生成·回退到上一交易日", (res_fb.wanted, res_fb.trade_date),
          ("2026-12-15", "2026-12-14"))
    check("当日未生成·回退有明确提示", "已回退到 2026-12-14" in res_fb.note, True)
    check("当日未生成·回退行数与请求次数", (len(res_fb.rows), res_fb.calls), (1, 3))

    c_hit = _FakeTsClient({"20261214"}, opens)
    res_hit = c_hit.fetch("2026-12-14")
    check("有数据日直接取不回退", (res_hit.trade_date, res_hit.note, res_hit.calls),
          ("2026-12-14", "", 1))

    try:
        _FakeTsClient({"20261214"}, opens).fetch("2026-12-15", allow_fallback=False)
        not_ready_ok = False
    except TsDailyNotReady as exc:
        not_ready_ok = "2026-12-15" in str(exc)
    check("补数口径·当日未生成抛 TsDailyNotReady", not_ready_ok, True)

    try:
        _FakeTsClient(set(), opens).fetch("2026-12-15")
        msg_both = ""
    except TsDailyError as exc:
        msg_both = str(exc)
    check("两天都无数据·文案点名前一日且不谎报 15 天",
          ("及前一交易日 2026-12-14" in msg_both, "15 天" in msg_both), (True, False))

    class _TodayFakeClient:
        """补数遇到当日未生成：只能单列未就绪，不能回退顶替。"""

        calls = 2

        def recent_open_days(self, count, end=""):  # noqa: ARG002
            return ["2026-12-14", "2026-12-15"]

        def fetch(self, day, allow_fallback=True):
            if day == "2026-12-15":
                if allow_fallback:
                    raise AssertionError("补数不应允许回退")
                raise TsDailyNotReady(day)
            return FetchResult(trade_date=day, wanted=day, calls=1,
                               rows=[TsRow(code="000001", trade_date=day, total_mv=1e6)])

    ts_page_mod.TsDailyClient = _TodayFakeClient
    try:
        w2 = ts_page_mod.BackfillWorker(2, "2026-12-15")
        box2 = []
        w2.done.connect(box2.append)
        w2.run()
    finally:
        ts_page_mod.TsDailyClient = real_client
    info2 = box2[0]
    check("补数·未生成日单列未就绪",
          (info2["filled"], info2["not_ready"], info2["failed"]),
          (["2026-12-14"], ["2026-12-15"], []))
    check("补数·不拿前一天顶替目标日", "2026-12-15" in st.ts_dates(400), False)
    tpage._on_backfill_done(info2)
    app.processEvents()
    check("补数·未就绪提示不是失败",
          ("未就绪跳过 1 天" in tpage.lb_hint.text(),
           "失败" in tpage.lb_hint.text()), (True, False))

    # ==== 11.5) 历史日线：复权公式 / 派生列 / 单位 / 6000 触顶 / 台账 / 裁剪 / 缺口 / 页面 ====
    # 全部离线：复权用 docs/12 §3.2 的茅台真实数字，取数用只替掉 HTTP 的假 client。

    # ---- 复权公式（docs/12 §3.2 实测数字） ----
    moutai = [
        DailyRow(code="600519", trade_date="2024-06-18", close=1521.50, adj_factor=7.8576),
        DailyRow(code="600519", trade_date="2024-06-19", close=1501.00, adj_factor=8.02),
    ]
    qinfo = apply_qfq(moutai)
    check("前复权基准取最后一个有因子的行", qinfo["base_date"], "2024-06-19")
    check("前复权基准因子", qinfo["base_factor"], 8.02)
    # 1521.50 × 7.8576 / 8.02 = 1490.69；交易所口径的 pre_close 是 1490.62，
    # 差 0.07 来自"接口价格保留两位小数 + 因子四位小数"的舍入，不是公式错。
    # 所以断言用 ±0.1：写 ±0.01 会误报，那等于把一个舍入差当成 bug。
    check("前复权公式(茅台 2024-06-18)", round(moutai[0].qfq_close, 2), 1490.69)
    check("前复权与交易所 pre_close 差 <0.1", abs(moutai[0].qfq_close - 1490.62) < 0.1, True)
    check("前复权最新一行等于原值", round(moutai[1].qfq_close, 6), 1501.0)
    check("前复权涨跌幅对齐 pct_chg(+0.70)", round(moutai[1].qfq_pct, 2), 0.69)
    check("首行前复权涨跌幅留空", moutai[0].qfq_pct, None)
    # 后复权连续性：close×factor 的比值必须等于接口 pct_chg（未复权 close 做不到）
    post = moutai[1].close * moutai[1].adj_factor / (moutai[0].close * moutai[0].adj_factor)
    check("后复权序列连续(比值=1.0069)", round(post, 4), 1.0069)
    check("未复权 close 在除权日假跳空", round(moutai[1].close / moutai[0].close - 1, 4) < -0.01, True)

    # 基准切换到 2024-06-18：同一段 K 线的前复权价整体变化，但涨跌幅不变
    switched = [DailyRow(code="600519", trade_date="2024-06-18", close=1521.50, adj_factor=7.8576),
                DailyRow(code="600519", trade_date="2024-06-19", close=1501.00, adj_factor=8.02)]
    apply_qfq(switched, "2024-06-18")
    check("指定基准后最新行不再是原值", round(switched[1].qfq_close, 2), 1532.02)
    check("基准切换不改变涨跌幅", round(switched[1].qfq_pct, 2), 0.69)
    check("基准行自身等于原值", round(switched[0].qfq_close, 6), 1521.5)

    # 因子缺失：前复权留空、计数上报，且不在缺口上做跨日比较
    gap_rows = [
        DailyRow(code="600519", trade_date="2026-11-17", close=1450.0, adj_factor=9.0),
        DailyRow(code="600519", trade_date="2026-11-18", close=1450.0, adj_factor=None),
        DailyRow(code="600519", trade_date="2026-11-19", close=1460.0, adj_factor=9.1),
    ]
    ginfo = apply_qfq(gap_rows)
    check("缺因子行数上报", ginfo["missing"], 1)
    check("缺因子行前复权留空", gap_rows[1].qfq_close, None)
    check("缺口后一行不跨日比较", gap_rows[2].qfq_pct, None)
    check("缺口后再往下可继续算", round(gap_rows[2].qfq_close, 6), 1460.0)
    check("全无因子时 applied=False",
          apply_qfq([DailyRow(code="1", close=1.0)])["applied"], False)

    # ---- 派生列与单位换算（000001 20261119 实测值） ----
    pa = DailyRow(code="000001", trade_date="2026-11-19", high=12.20, low=11.95,
                  close=12.04, pre_close=12.10, vol=1555055.2, amount=1879247.0)
    check("振幅派生", round(pa.amp, 2), 2.07)
    check("均价派生(实测 12.085)", round(pa.avg_price, 3), 12.085)
    check("均价公式=amount*10/vol", pa.avg_price, pa.amount * 10.0 / pa.vol)
    check("成交额千元→亿元", round(pa.amount_yi, 5), 18.79247)
    check("空数据不拿 0 冒充", (DailyRow().amp, DailyRow().avg_price, DailyRow().amount_yi),
          (None, None, None))
    check("昨收为 0 时振幅留空", DailyRow(high=10.0, low=9.0, pre_close=0.0).amp, None)
    mv_row = DailyRow(code="600519", total_mv=1000000.0)
    check("总市值万元→亿元", mv_row.total_mv_yi, 100.0)
    check("日线规模复用 size_bucket", mv_row.size, size_bucket(1000000.0))
    check("市值空时规模留空", DailyRow().size, "")

    # ---- 代码归一化 ----
    check("代码去后缀", normalize_code("600519.SH"), "600519")
    check("代码吃掉名称", normalize_code("600519 贵州茅台"), "600519")
    check("代码非法返空", normalize_code("茅台"), "")

    # ---- 6000 行封顶：触顶必须留痕，不能静默（走仍在用的 fetch_all 路径） ----
    class _FakeMarketClient(daily_mod.DailyClient):
        """只替掉 HTTP：不调父类 __init__，避免读 token。"""

        def __init__(self, raw):
            self._raw = raw
            self.calls = 0
            self.raw_calls = []
            self._retries = 0
            self._timeout = 5.0
            self._token = ""

        def _post(self, api_name, params):  # noqa: ARG002
            self.calls += 1
            self.raw_calls.append(api_name)
            return self._raw.get(api_name, [])

    check("日线复用 6000 上限常量", daily_mod.MAX_ROWS, 6000)
    big_rows = [
        {"ts_code": f"{600000 + i}.SH", "trade_date": "20261119", "open": 10.0,
         "high": 10.1, "low": 9.9, "close": 10.0, "pre_close": 10.0, "change": 0.0,
         "pct_chg": 0.0, "vol": 1.0, "amount": 10.0}
        for i in range(6000)
    ]
    big = _FakeMarketClient({"daily": big_rows})
    bday = big.fetch_all("2026-11-19")
    check("触顶置 truncated 标志", bday.truncated, True)
    check("触顶行数仍然返回", len(bday.rows), 6000)
    check("触顶提示写进 note", "上限" in bday.note, True)
    check("每日 5 件套固定 5 请求", big.raw_calls,
          ["daily", "adj_factor", "daily_basic", "stk_limit", "suspend_d"])
    check("5 件套按请求数计费", big.calls, 5)

    # ---- 补列接口失败只降级、不阻断（权限缺失时整批入库不该全废） ----
    class _MissingLimitClient(_FakeMarketClient):
        """模拟 stk_limit / suspend_d 无权限：抛异常。"""

        def _post(self, api_name, params):  # noqa: ARG002
            self.calls += 1
            self.raw_calls.append(api_name)
            if api_name in ("stk_limit", "suspend_d"):
                raise daily_mod.DailyError(f"{api_name} 调用失败：权限不足")
            return self._raw.get(api_name, [])

    one_day = {
        "daily": [{"ts_code": "600519.SH", "trade_date": "20261119", "open": 1450.0,
                   "high": 1470.0, "low": 1445.0, "close": 1460.0, "pre_close": 1440.0,
                   "change": 20.0, "pct_chg": 1.2, "vol": 900.0, "amount": 131400.0}],
        "adj_factor": [{"ts_code": "600519.SH", "trade_date": "20261119",
                        "adj_factor": 8.02}],
        "daily_basic": [{"ts_code": "600519.SH", "trade_date": "20261119",
                         "total_mv": 18000000.0}],
    }
    deg = _MissingLimitClient(one_day).fetch_all("2026-11-19")
    check("涨跌停接口失败仍出结果", len(deg.rows), 1)
    check("失败原因记进 warnings", len(deg.warnings), 2)
    check("warnings 提到可成交性", any("可成交" in w for w in deg.warnings), True)
    check("warnings 提到停牌", any("停牌" in w for w in deg.warnings), True)
    check("降级后涨跌停价留空", deg.rows[0].up_limit, None)
    check("降级后封板判定为空", deg.rows[0].limit_state, "")
    check("降级后 note 带上失败原因", "失败" in deg.note, True)
    # 关键：接口挂了必须给 None（"不知道"），不能给 []（"确定没人停牌"）。
    # 给 [] 会让 save_daily 记 has_suspend=1，等于把一次网络故障写成"全市场无停牌"。
    check("停牌接口失败时 suspended 为 None", deg.suspended, None)

    # ---- 因子/市值两份字典按 code 归集（fetch_market_day 的对外契约） ----
    # 假响应故意"错位"：adj_factor 比 daily 多一只（停牌股有因子无行情），
    # daily_basic 里又是另一只 —— 若按下标 zip 归集会立刻在这里暴露。
    market_day_raw = {
        "daily": [
            {"ts_code": "600519.SH", "trade_date": "20261119", "open": 1450.0,
             "high": 1470.0, "low": 1445.0, "close": 1460.0, "pre_close": 1440.0,
             "change": 20.0, "pct_chg": 1.2, "vol": 900.0, "amount": 131400.0},
            {"ts_code": "000001.SZ", "trade_date": "20261119", "open": 12.0,
             "high": 12.2, "low": 11.95, "close": 12.04, "pre_close": 12.10,
             "change": -0.06, "pct_chg": -0.5, "vol": 1555055.2, "amount": 1879247.0},
        ],
        "adj_factor": [
            {"ts_code": "600519.SH", "trade_date": "20261119", "adj_factor": 8.02},
            {"ts_code": "999999.SH", "trade_date": "20261119", "adj_factor": 5.5},
        ],
        "daily_basic": [
            {"ts_code": "000001.SZ", "trade_date": "20261119", "total_mv": 1500000.0},
            {"ts_code": "888888.SH", "trade_date": "20261119", "total_mv": 999.0},
        ],
        # stk_limit 会多返回一只 600185（当日停牌，daily 里没有它）：
        # 这类多余行必须按 code 匹配被丢掉，不能凭空造出一行行情。
        "stk_limit": [
            {"ts_code": "600519.SH", "trade_date": "20261119",
             "up_limit": 1586.93, "down_limit": 1298.39},
            {"ts_code": "000001.SZ", "trade_date": "20261119",
             "up_limit": 13.24, "down_limit": 10.84},
            {"ts_code": "600185.SH", "trade_date": "20261119",
             "up_limit": 7.00, "down_limit": 5.72},
        ],
        "suspend_d": [
            {"ts_code": "600185.SH", "trade_date": "20261119",
             "suspend_type": "S", "suspend_timing": None},
            {"ts_code": "605255.SH", "trade_date": "20261119",
             "suspend_type": "R", "suspend_timing": None},
        ],
    }
    md_rows, md_factors, md_mv = _FakeMarketClient(market_day_raw).fetch_market_day("2026-11-19")
    check("单日行情行数(多出的因子不产生行)", len(md_rows), 2)
    check("因子字典按 code 归集", md_factors, {"600519": 8.02, "999999": 5.5})
    check("市值字典按 code 归集", md_mv, {"000001": 1500000.0, "888888": 999.0})
    check("因子并进对应行", md_rows[0].adj_factor, 8.02)
    check("该股无市值时留空", md_rows[0].total_mv, None)
    check("该股无因子时留空", md_rows[1].adj_factor, None)
    check("市值并进对应行", md_rows[1].total_mv, 1500000.0)

    # ---- 涨跌停价（可成交性）：多出的停牌股行不能造出行情 ----
    check("涨跌停并进行（多出的停牌股不产生行）", len(md_rows), 2)
    check("涨停价并进对应行", md_rows[0].up_limit, 1586.93)
    check("跌停价并进对应行", md_rows[0].down_limit, 1298.39)
    check("未封板时 limit_state 为空", md_rows[0].limit_state, "")
    # 收盘 12.04 vs 涨停 13.24 / 跌停 10.84，都没碰到
    check("第二只也未封板", md_rows[1].limit_state, "")

    hit = daily_mod.DailyRow(close=1586.93, up_limit=1586.93, down_limit=1298.39)
    check("收在涨停价判为 up", hit.limit_state, "up")
    hit_dn = daily_mod.DailyRow(close=10.84, up_limit=13.24, down_limit=10.84)
    check("收在跌停价判为 down", hit_dn.limit_state, "down")
    check("差一分不算封板", daily_mod.DailyRow(
        close=1586.92, up_limit=1586.93).limit_state, "")
    check("缺涨停价不猜方向", daily_mod.DailyRow(close=10.0).limit_state, "")

    # ---- 停复牌：fetch_all 顺手带出，供 save_daily 写 fact_suspend ----
    md_full = _FakeMarketClient(market_day_raw).fetch_all("2026-11-19")
    check("停复牌记录带出", len(md_full.suspended), 2)
    check("停牌记录类型 S", md_full.suspended[0]["suspend_type"], "S")
    check("复牌记录类型 R", md_full.suspended[1]["suspend_type"], "R")
    check("停牌记录去后缀", md_full.suspended[0]["code"], "600185")
    check("全量拉取不报 warnings", md_full.warnings, [])
    check("全量拉取 5 请求", md_full.calls, 5)

    # ---- 停牌缺口（离线口径） ----
    gap_calc = suspension_gap("2026-11-12", "2026-11-16", ["2026-11-12", "2026-11-16"],
                              ["2026-11-12", "2026-11-13", "2026-11-16"])
    check("停牌缺口天数", gap_calc["gap"], 1)
    check("停牌缺口日期", gap_calc["missing"], ["2026-11-13"])
    check("台账覆盖标志", gap_calc["covered"], True)
    check("台账未覆盖时不猜缺口",
          suspension_gap("2026-11-12", "2026-11-16", ["2026-11-12"], [])["gap"], None)
    check("台账未覆盖时 covered=False",
          suspension_gap("2026-11-12", "2026-11-16", ["2026-11-12"], [])["covered"], False)
    check("无停牌时缺口为 0",
          suspension_gap("2026-11-12", "2026-11-16",
                         ["2026-11-12", "2026-11-16"],
                         ["2026-11-12", "2026-11-16"])["gap"], 0)

    # ---- 页面：列 / 默认排序 / 着色 / 分页 / 提示行 ----
    dpage = DailyPage()
    dpage.resize(1150, 800)
    dpage.show()
    app.processEvents()
    check("日线页列数", dpage.model.columnCount(), 21)
    check("日线页首列是股票代码", dpage.model.headerData(0, Qt.Horizontal), "股票代码")
    check("日线页第二列是股票名称", dpage.model.headerData(1, Qt.Horizontal), "股票名称")
    check("日线页第三列是交易日", dpage.model.headerData(2, Qt.Horizontal), "交易日")
    check("日线页末列是申万二级", dpage.model.headerData(20, Qt.Horizontal), "申万二级")
    check("日线页列定义与表头一致", len(D_COLUMNS), 21)
    check("日线页表头无重名", len({c[1] for c in D_COLUMNS}), 21)
    # 默认视图是横截面 → 默认排序是涨跌幅降序（交易日整列同一天，按它排等于没排）
    check("日线页默认排序键", dpage._sort_key, "pct_chg")
    check("日线页默认降序", dpage._sort_desc, True)
    check("日线页量词为行", dpage.ROW_UNIT, "行")
    check("日线页空态统计行", dpage.lb_stat.text(), "暂无日线 · 等待取数或读库")
    check("日线页初始提示指向批量入库", "点【批量入库】" in dpage.lb_hint.text(), True)
    check("日线页初始提示不再提联网", "联网" in dpage.lb_hint.text(), False)
    check("日线页标的可编辑", dpage.cb_stock.isEditable(), True)
    check("标的下拉来自申万映射(>5000)", dpage.cb_stock.count() > 5000, True)
    # 默认视图是"最近交易日的全市场横截面" → 标的框留空
    check("标的下拉默认为空(全市场)", dpage.cb_stock.currentText(), "")
    check("默认不指定标的", dpage._want_code(), "")
    check("标的留空算横截面", dpage._cross, True)
    check("横截面时起框置灰", dpage.cb_start.isEnabled(), False)
    check("库空时止默认今天", dpage.cb_end.currentText(), today_iso())
    check("库空时起与止对齐", dpage.cb_start.currentText(), dpage.cb_end.currentText())
    # 2026-11-20 步骤3：档位加了 5 年 / 3 年（回测要跨牛熊），排在前面是因为
    # 下拉按窗口由大到小读起来顺；但**默认值仍是近 1 年**，见下一条。
    check("批量入库档位", [dpage.cb_range.itemText(i) for i in range(dpage.cb_range.count())],
          ["近 5 年全量", "近 3 年全量", "近 1 年全量", "最近 250 个交易日",
           "最近 60 个交易日", "最近 20 个交易日", "最近 5 个交易日", "最近 1 个交易日"])
    # 默认档位刻意不是第一项：第一项是近 5 年（≈6000 请求 / 5.5 小时），
    # 让几小时的任务成为默认值等于给用户埋坑。`-1` = 近 1 个自然年。
    check("批量范围默认近一年", dpage.cb_range.currentData(), -1)
    check("日线页有清除数据按钮", dpage.btn_clear.text(), "清除数据")
    check("清除按钮提示写明不动每日指标", "每日指标" in dpage.btn_clear.toolTip(), True)

    # ---- 筛选面板的**显示顺序**（2026-11-20 调整：入库三件套上移为第一行，
    #      标的行顺移为第二行，【查询本地】并入条件行与【条件筛选】【重置】同行）。
    #      断言的是「谁和谁同一行、哪一行在上」，不是像素坐标：
    #      坐标系会随字体/DPI 变，行归属不会。----
    dpan = dpage.btn_batch.parent()
    while dpan is not None and dpan.objectName() != "panel":
        dpan = dpan.parent()
    dout = dpan.layout()

    def row_index(widget):
        """控件所在的横向行在面板纵向布局中的索引；不在面板内返回 -1。"""
        for i in range(dout.count()):
            lay = dout.itemAt(i).layout()
            if lay is None:
                continue
            for j in range(lay.count()):
                if lay.itemAt(j).widget() is widget:
                    return i
        return -1

    check("面板·入库三件套同行",
          len({row_index(dpage.cb_range), row_index(dpage.btn_batch),
               row_index(dpage.btn_clear)}), 1)
    check("面板·入库行是第一个数据行",
          row_index(dpage.btn_batch) - row_index(dpage.cb_stock), -1)
    check("面板·查询本地与条件筛选同行",
          row_index(dpage.btn_read) == row_index(dpage.btn_apply), True)
    check("面板·查询本地与重置同行（三按钮一组）",
          row_index(dpage.btn_read) == row_index(dpage.btn_reset), True)
    check("面板·条件行不再混入标的框",
          row_index(dpage.cb_stock) != row_index(dpage.btn_read), True)


    dsp = [
        DailyRow(code="600519", trade_date="2025-11-19", open=1490.0, high=1510.0,
                 low=1480.0, close=1500.0, pre_close=1490.0, change=10.0, pct_chg=0.67,
                 vol=1000.0, amount=150000.0, adj_factor=8.0, total_mv=190000000.0,
                 l1_code="340000", l2_code="340500"),
        DailyRow(code="600519", trade_date="2026-06-26", open=1420.0, high=1430.0,
                 low=1390.0, close=1400.0, pre_close=1410.0, change=-10.0, pct_chg=-1.30,
                 vol=1200.0, amount=168000.0, adj_factor=8.5, total_mv=180000000.0,
                 l1_code="340000", l2_code="340500"),
        DailyRow(code="600519", trade_date="2026-11-18", close=1450.0, pre_close=1440.0,
                 vol=800.0, amount=116000.0),
        DailyRow(code="600519", trade_date="2026-11-19", open=1450.0, high=1470.0,
                 low=1445.0, close=1460.0, pre_close=1440.0, change=20.0, pct_chg=1.20,
                 vol=900.0, amount=131400.0, adj_factor=9.1, total_mv=185000000.0,
                 l1_code="340000", l2_code="340500"),
    ]
    dq = apply_qfq(dsp)
    daily_mod.annotate(dsp)      # 库里只存码 → 反查名称，下面两条断言依赖它
    check("日线复权基准", dq["base_date"], "2026-11-19")
    check("日线缺因子行数", dq["missing"], 1)   # 只有 2026-11-18 这一天没有 adj_factor
    check("库里只存码时名称反查一级", dsp[0].l1_name, "食品饮料")
    check("库里只存码时名称反查二级", dsp[0].l2_name, "白酒Ⅱ")
    check("股票名称由映射表回填", dsp[0].name, "贵州茅台")
    check("申万码已有也照样补名称", dsp[3].name, "贵州茅台")
    check("只补名称不算申万命中",
          daily_mod.annotate([DailyRow(code="600519", l1_code="340000", l2_code="340500")]),
          (0, 1))
    check("申万未命中不编造", daily_mod.annotate([DailyRow(code="999999")]), (0, 1))
    check("申万未命中时名称也留空", DailyRow(code="999999", name="").name, "")

    dpage._on_data({"code": "600519", "start": "2025-11-19",
                    "end": "2026-11-19", "rows": dsp, "base_date": "2026-11-19",
                    "missing_factor": 1, "gap": {"gap": 0, "expect": 4, "covered": True}})
    app.processEvents()
    check("日线页渲染行数", dpage.model.rowCount(), 4)
    check("日线页统计行用行", dpage.lb_stat.text(), "共 4 行")
    check("提示行含前复权基准", "前复权（基准 2026-11-19）" in dpage.lb_hint.text(), True)
    check("提示行含停牌缺口", "停牌缺口 0 日" in dpage.lb_hint.text(), True)
    check("首行为最新交易日(默认降序)", dpage._rows_view[0].trade_date, "2026-11-19")
    check("状态栏日线标签", dpage.status_payload()["label"], "日线")
    check("状态栏量词为行", dpage.status_payload()["unit"], "行")
    check("状态栏单股区间用 ~ 连接", dpage.status_payload()["snap_at"],
          "2025-11-19~2026-11-19")
    code_col = [k for k, _l, _w in D_COLUMNS].index("code")
    name_col = [k for k, _l, _w in D_COLUMNS].index("name")
    check("代码列有值", dpage.model.data(dpage.model.index(0, code_col)), "600519")
    check("名称列由映射表补上", dpage.model.data(dpage.model.index(0, name_col)), "贵州茅台")
    check("提示行带代码与名称", "600519 贵州茅台" in dpage.lb_hint.text(), True)

    # 涨跌幅列：红涨绿跌（A 股习惯，绿=跌），空值置灰
    pct_col = [k for k, _l, _w in D_COLUMNS].index("pct_chg")
    up_color = dpage.model.data(dpage.model.index(0, pct_col), Qt.ForegroundRole)
    check("涨跌幅为正显红", up_color.name(), "#c62828")
    down_row = [i for i, r in enumerate(dpage._rows_view) if r.pct_chg == -1.30][0]
    check("涨跌幅为负显绿",
          dpage.model.data(dpage.model.index(down_row, pct_col), Qt.ForegroundRole).name(),
          "#2e7d32")
    qfq_col = [k for k, _l, _w in D_COLUMNS].index("qfq_close")
    missing_row = [i for i, r in enumerate(dpage._rows_view) if r.qfq_close is None][0]
    check("复权列为空渲染破折号",
          dpage.model.data(dpage.model.index(missing_row, qfq_col)), "—")
    check("复权列为空显灰",
          dpage.model.data(dpage.model.index(missing_row, qfq_col), Qt.ForegroundRole).name(),
          "#9aa0a6")
    size_col = [k for k, _l, _w in D_COLUMNS].index("size")
    check("规模列显档位字", dpage.model.data(dpage.model.index(0, size_col)), "超大盘")

    # 排序：涨跌幅降序 → 最大在前，空值恒置底
    dpage.cb_sort.setCurrentIndex(dpage.cb_sort.findData("pct_chg"))
    dpage.cb_order.setCurrentIndex(0)
    dpage._on_sort_changed()
    check("涨跌幅降序首位", round(dpage._rows_view[0].pct_chg, 2), 1.2)
    check("空涨跌幅恒置底", dpage._rows_view[-1].pct_chg, None)
    dpage.cb_order.setCurrentIndex(1)
    dpage._on_sort_changed()
    check("涨跌幅升序首位", round(dpage._rows_view[0].pct_chg, 2), -1.3)
    dpage.cb_sort.setCurrentIndex(dpage.cb_sort.findData("trade_date"))
    dpage.cb_order.setCurrentIndex(0)
    dpage._on_sort_changed()

    # 条件筛选：覆盖式，改回条件即放宽
    dpage.ed_pct_min.setText("0")
    dpage.apply_filter()
    check("涨跌幅 ≥0 命中", len(dpage._rows_filtered), 2)
    check("筛选提示用行", dpage.lb_hint.text().startswith("命中 2 / 4 行"), True)
    dpage.ed_amt_min.setText("20")
    dpage.apply_filter()
    check("叠加成交额下限命中为空", len(dpage._rows_filtered), 0)
    dpage.reset_filter()
    check("重置后全量", len(dpage._rows_filtered), 4)
    check("重置后条件框复位", dpage.ed_pct_min.text(), "")
    check("重置后成交额上限也复位", dpage.ed_amt_max.text(), "")

    # 成交额/振幅的上下限（本轮新增：原来只有 ≥ 下限）
    # 四行成交额(亿)：1.5 / 1.68 / 1.16 / 1.314
    dpage.ed_amt_max.setText("1.2")
    dpage.apply_filter()
    check("只填成交额上限即 ≤", len(dpage._rows_filtered), 1)
    check("成交额上限 label", dpage._criteria.label(), "成交额 ≤1.2 亿")
    dpage.ed_amt_min.setText("1.1")
    dpage.apply_filter()
    check("成交额上下限区间命中", len(dpage._rows_filtered), 1)
    check("成交额区间 label", dpage._criteria.label(), "成交额 1.1–1.2 亿")
    dpage.ed_amt_min.setText("1.5")
    dpage.apply_filter()
    check("下限高于上限时命中为空", len(dpage._rows_filtered), 0)
    dpage.reset_filter()

    # 振幅(%，=(high-low)/pre_close*100)：2.013 / 2.837 / None / 1.736
    dpage.ed_amp_max.setText("2")
    dpage.apply_filter()
    check("只填振幅上限即 ≤", len(dpage._rows_filtered), 1)
    check("振幅为空的行被排除", all(r.amp is not None for r in dpage._rows_filtered), True)
    dpage.ed_amp_min.setText("1.9")
    dpage.ed_amp_max.setText("2.1")
    dpage.apply_filter()
    check("振幅上下限区间命中", len(dpage._rows_filtered), 1)
    check("振幅区间 label", dpage._criteria.label(), "振幅 1.9–2.1%")
    dpage.reset_filter()
    check("重置后振幅上限也复位", (dpage.ed_amp_min.text(), dpage.ed_amp_max.text()), ("", ""))

    # 分页
    dpage.cb_page.addItem("2")
    dpage.cb_page.setCurrentText("2")
    dpage._refresh_view(reset_page=True)
    check("日线分页数", dpage.lb_page.text(), "1 / 2")
    dpage._flip_page(1)
    check("日线翻页", dpage.lb_page.text(), "2 / 2")
    dpage.cb_page.setCurrentText("100")
    dpage._refresh_view(reset_page=True)
    check("日线分页复位", dpage.lb_page.text(), "1 / 1")

    # 导出：列数必须等于表头数（19 列，派生列全带上）
    dtmppath = _tmp("selfcheck_daily.csv")
    doriginal = QFileDialog.getSaveFileName
    QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (dtmppath, "CSV 文件 (*.csv)"))
    try:
        dpage.export_csv()
    finally:
        QFileDialog.getSaveFileName = doriginal
    with open(dtmppath, encoding="utf-8-sig") as fh:
        dlines = fh.read().strip().splitlines()
    os.remove(dtmppath)
    check("日线 CSV 行数(表头+4)", len(dlines), 5)
    check("日线 CSV 列数", len(dlines[0].split(",")), 21)
    check("日线 CSV 每行列数与表头一致", {len(x.split(",")) for x in dlines}, {21})
    check("日线 CSV 表头首列", dlines[0].split(",")[0], "股票代码")
    check("日线 CSV 含代码列", "股票代码" in dlines[0], True)
    check("日线 CSV 含名称列", "股票名称" in dlines[0], True)
    check("日线 CSV 含前复权列", "前复权收盘" in dlines[0], True)
    check("日线 CSV 缺失值保留破折号", any("—" in line for line in dlines), True)

    # ---- apply_qfq_cross：横截面 = 全市场共用一个基准日 ----
    # 三只票同一天、因子各不相同。若误用 apply_qfq()，会拿最后一只的因子当基准，
    # 前复权变成"收盘 × 自己的因子 / 别人的因子"，数字看着正常、含义全错。
    # 正确做法是每行除以**它自己**在基准日的因子。
    hist_rows = [
        DailyRow(code="600519", trade_date="2025-11-19", close=1471.01, pct_chg=-0.34,
                 adj_factor=8.305),
        DailyRow(code="000001", trade_date="2025-11-19", close=11.80, pct_chg=1.81,
                 adj_factor=134.5794),
        DailyRow(code="300750", trade_date="2025-11-19", close=391.10, pct_chg=1.58,
                 adj_factor=1.9194),
        # 第 4 只：基准日（最新交易日）没有它的行 → 退市/长期停牌，无基准因子
        DailyRow(code="999999", trade_date="2025-11-19", close=10.0, pct_chg=0.0,
                 adj_factor=2.0),
    ]
    hist_base = {"600519": 8.6463, "000001": 142.0699, "300750": 1.9566}
    xres = daily_mod.apply_qfq_cross(hist_rows, hist_base, "2026-11-19")
    check("横截面前复权基准日回传", xres["base_date"], "2026-11-19")
    check("横截面前复权填充/缺失数", (xres["filled"], xres["missing"]), (3, 1))
    check("横截面前复权用各自基准因子",
          round(hist_rows[0].qfq_close, 2), round(1471.01 * 8.305 / 8.6463, 2))
    check("横截面前复权与单股同口径（茅台 2025-11-19）",
          round(hist_rows[0].qfq_close, 2), 1412.94)
    check("横截面涨跌% 取当日 pct_chg", hist_rows[1].qfq_pct, 1.81)
    check("横截面缺基准不猜（不用 1.0 顶替）",
          (hist_rows[3].qfq_close, hist_rows[3].qfq_pct), (None, None))
    check("横截面不改写收盘价", hist_rows[0].close, 1471.01)
    check("横截面基准因子缺失时 applied 仍为真", xres["applied"], True)
    check("横截面全缺基准时 applied 为假",
          daily_mod.apply_qfq_cross(
              [DailyRow(code="999999", trade_date="2025-11-19", close=1.0,
                        adj_factor=2.0)], {}, "")["applied"], False)

    # ---- 横截面视图：标的留空 = 该交易日全市场 ----
    cross_rows = [
        DailyRow(code="600519", trade_date="2026-11-19", open=1450.0, high=1470.0,
                 low=1445.0, close=1460.0, pre_close=1440.0, change=20.0, pct_chg=1.39,
                 vol=900.0, amount=131400.0, adj_factor=9.1, total_mv=185000000.0,
                 l1_code="340000", l2_code="340500"),
        DailyRow(code="000001", trade_date="2026-11-19", open=12.0, high=12.1,
                 low=11.9, close=12.04, pre_close=11.96, change=0.08, pct_chg=0.67,
                 vol=1555055.2, amount=1879247.0, adj_factor=5.1, total_mv=23000000.0),
        DailyRow(code="300750", trade_date="2026-11-19", open=195.0, high=205.0,
                 low=194.0, close=200.0, pre_close=190.0, change=10.0, pct_chg=5.26,
                 vol=200000.0, amount=4000000.0, adj_factor=1.2, total_mv=880000000.0),
    ]
    daily_mod.annotate(cross_rows)
    # 展示层：先按 worker 的方式算前复权。基准因子取各自当日因子 =
    # 「查询日就是基准日」这一最常见情形，此时前复权应等于原收盘。
    daily_mod.apply_qfq_cross(cross_rows, {r.code: r.adj_factor for r in cross_rows},
                              "2026-11-19")
    dpage.cb_stock.setEditText("")
    check("清空标的即横截面", dpage._cross, True)
    check("横截面时起框又置灰", dpage.cb_start.isEnabled(), False)
    dpage._on_data({"code": "", "cross": True, "start": "2026-11-19",
                    "end": "2026-11-19", "rows": cross_rows, "base_date": "2026-11-19",
                    "missing_factor": 0, "gap": {}, "ledger_rows": 3})
    app.processEvents()
    check("横截面渲染行数", dpage.model.rowCount(), 3)
    check("横截面默认按涨跌幅排序", dpage._sort_key, "pct_chg")
    check("横截面首位涨幅最大", dpage._rows_view[0].code, "300750")
    check("横截面提示写全市场", "全市场 3 行" in dpage.lb_hint.text(), True)
    check("横截面提示写前复权基准", "前复权（基准 2026-11-19）" in dpage.lb_hint.text(), True)
    check("横截面提示台账一致", "台账该日 3 行 · 一致" in dpage.lb_hint.text(), True)
    check("横截面已算出前复权（基准=查询日时等于收盘）",
          [round(r.qfq_close, 2) for r in cross_rows], [1460.0, 12.04, 200.0])
    check("横截面涨跌%已填（首位 300750 涨 5.26%）", dpage._rows_view[0].qfq_pct, 5.26)
    check("横截面不改写收盘", cross_rows[0].close, 1460.0)
    qfq_col = [k for k, _l, _w in D_COLUMNS].index("qfq_close")
    check("横截面前复权列不再显示破折号",
          dpage.model.data(dpage.model.index(0, qfq_col)), "200.00")
    check("横截面有值时 tooltip 不再报空",
          dpage.model.data(dpage.model.index(0, qfq_col), Qt.ToolTipRole), None)
    check("横截面状态栏只有一个交易日", dpage.status_payload()["snap_at"], "2026-11-19")
    check("横截面在状态栏仍报行数", dpage.status_payload()["rows"], 3)

    # 横截面下的空结果：不能把"这天没入库"说成"这只票没有"
    dpage._on_data({"code": "", "cross": True, "start": "2026-11-20",
                    "end": "2026-11-20", "rows": [], "base_date": "",
                    "missing_factor": 0, "gap": {}, "ledger_rows": 0})
    check("横截面空结果按日提示",
          "本地无 2026-11-20 的全市场日线" in dpage.lb_hint.text(), True)
    check("横截面空结果指向批量入库", "点【批量入库】" in dpage.lb_hint.text(), True)

    # 台账行数与实际不符时必须说出来（事实表与台账不一致 = 该日入库不完整）
    dpage._on_data({"code": "", "cross": True, "start": "2026-11-19",
                    "end": "2026-11-19", "rows": cross_rows, "base_date": "",
                    "missing_factor": 0, "gap": {}, "ledger_rows": 5573})
    check("横截面台账不符时告警", "不一致" in dpage.lb_hint.text(), True)

    # 缺基准因子（退市 / 长期停牌：最新交易日没有该股的行）：留空，但必须说明原因。
    # 「留空」是对的（不猜、不用 1.0 顶替），「只留空不说」才是缺陷 —— 用户会当成数据缺失。
    orphan = [DailyRow(code="999999", trade_date="2026-11-19", close=10.0,
                       pct_chg=0.0, adj_factor=2.0)]
    daily_mod.apply_qfq_cross(orphan, {}, "2026-11-19")
    dpage._on_data({"code": "", "cross": True, "start": "2026-11-19",
                    "end": "2026-11-19", "rows": orphan, "base_date": "2026-11-19",
                    "missing_factor": 1, "gap": {}, "ledger_rows": 1})
    check("缺基准时前复权留空", (orphan[0].qfq_close, orphan[0].qfq_pct), (None, None))
    check("缺基准时列显示破折号",
          dpage.model.data(dpage.model.index(0, qfq_col)), "—")
    check("缺基准 tooltip 写明是基准日缺因子",
          "基准日没有复权因子" in dpage.model.data(
              dpage.model.index(0, qfq_col), Qt.ToolTipRole), True)
    check("缺基准时提示行报只数", "1 只无基准因子" in dpage.lb_hint.text(), True)

    # 单元格格式化口径
    check("涨跌幅带符号", format_cell("pct_chg", 0.67), "+0.67")
    check("跌用负号", format_cell("pct_chg", -1.3), "-1.30")
    check("复权因子四位", format_cell("adj_factor", 8.02), "8.0200")
    check("价格千分位", format_cell("close", 1521.5), "1,521.50")
    check("均价三位", format_cell("avg_price", 12.0848), "12.085")
    check("空值统一破折号", format_cell("qfq_close", None), "—")

    # 空态与非法输入：只提示、不弹窗、不进忙碌态
    dpage._on_data({"code": "600519", "start": "2026-11-01",
                    "end": "2026-11-19", "rows": [], "base_date": "", "missing_factor": 0,
                    "gap": {"gap": None, "expect": 0, "covered": False}})
    app.processEvents()
    empty_hint = dpage.lb_hint.text()
    # 本页只剩本地一个来源：0 行的下一步只能是【批量入库】，不能指向已删掉的按钮
    check("空结果提示指向批量入库", "点【批量入库】" in empty_hint, True)
    check("空结果提示不再提联网", "联网" in empty_hint, False)
    check("空结果统计行回空态", dpage.lb_stat.text(), "暂无日线 · 等待取数或读库")
    dpage.cb_stock.setEditText("abc")
    dpage.read_local()
    check("非法标的不启动读取", (dpage._busy, dpage.btn_read.isEnabled()), (False, True))
    check("非法标的提示", "不是 6 位" in dpage.lb_hint.text(), True)
    dpage.cb_stock.setEditText("600519 贵州茅台")
    check("带名称的标的能取到代码", dpage._want_code(), "600519")
    dpage.cb_start.setEditText("2026-13-01")
    dpage.read_local()
    check("历史日线·非法日期不启动读取", (dpage._busy, dpage.btn_read.isEnabled()), (False, True))
    check("非法日期提示", "不存在" in dpage.lb_hint.text(), True)
    dpage.cb_start.setEditText("2026-11-19")
    dpage.cb_end.setEditText("2025-11-19")
    dpage.read_local()
    check("起止倒置被拒", "晚于" in dpage.lb_hint.text(), True)
    dpage.cb_end.setEditText("2026-11-19")

    # ---- 存储层：save_daily / read_daily / 台账 / 裁剪 ----
    def daily_of(day, code, close, factor=1.0, mv=None, up=None, down=None):
        return DailyRow(code=code, trade_date=day, open=close - 0.1, high=close + 0.2,
                        low=close - 0.2, close=close, pre_close=close - 0.05,
                        change=0.05, pct_chg=0.4, vol=100.0, amount=close * 1000.0,
                        adj_factor=factor, total_mv=mv, l1_code="340000", l2_code="340500",
                        up_limit=up, down_limit=down)

    dsave = st.save_daily("2026-11-12", [daily_of("2026-11-12", "600519", 1500.0, 8.0)])
    check("日线入库行数", dsave["rows"], 1)
    check("日线入库写台账", st.has_daily("2026-11-12"), True)
    check("台账行数", st.daily_ingest_map()["2026-11-12"]["row_count"], 1)
    check("台账含因子标志", st.daily_ingest_map()["2026-11-12"]["has_factor"], 1)
    check("台账无市值标志", st.daily_ingest_map()["2026-11-12"]["has_basic"], 0)

    # 往返：NULL 列必须原样回来（不能用 0 代替）
    st.save_daily("2026-11-19", [daily_of("2026-11-19", "600519", 1460.0, 9.1, 185000000.0),
                                 DailyRow(code="999999", trade_date="2026-11-19", close=9.9)])
    rt = st.read_daily("999999", "2026-11-19", "2026-11-19")
    check("往返行数", len(rt), 1)
    check("往返 NULL 因子", rt[0]["adj_factor"], None)
    check("往返 NULL 市值", rt[0]["total_mv"], None)
    check("往返 NULL 申万码", rt[0]["l1_code"], None)
    back_row = daily_rows_from_records(rt)[0]
    check("读回行申万码转空串", (back_row.l1_code, back_row.l2_code), ("", ""))
    rt519 = daily_rows_from_records(st.read_daily("600519", "2026-11-19", "2026-11-19"))
    check("读回行派生列可用", rt519[0].amount_yi, 14.6)
    check("读回行无因子时前复权为空", apply_qfq([back_row])["applied"], False)

    check("空行不入库", st.save_daily("", [])["written"], False)
    check("空行不写台账", "" in st.daily_ingest_map(), False)
    check("同日重写不叠加",
          st.save_daily("2026-11-19", [daily_of("2026-11-19", "600519", 1461.0)])["rows"], 1)
    check("同日重写覆盖旧行", len(st.read_daily("600519", "2026-11-19", "2026-11-19")), 1)
    check("按日期的升序返回", st.read_daily("600519")[0]["trade_date"], "2026-11-12")

    # 台账与数据同事务 + 裁剪只留最新 N 天（整日删）
    st.save_daily("2026-11-13", [daily_of("2026-11-13", "600519", 1510.0)])
    st.save_daily("2026-11-16", [daily_of("2026-11-16", "600519", 1520.0),
                                 daily_of("2026-11-16", "000001", 12.0)])
    check("裁剪前天数", len(st.daily_dates()), 4)
    pruned_daily = st.prune_daily(2)
    check("裁剪删除天数", pruned_daily["removed_days"], 2)
    check("裁剪删除行数", pruned_daily["removed_rows"], 2)
    check("裁剪保留天数", pruned_daily["kept_days"], 2)
    check("裁剪后只剩最新两天", st.daily_dates(), ["2026-11-16", "2026-11-19"])
    check("刚落的那天不被裁掉", "2026-11-19" in st.daily_dates(), True)
    check("裁剪同步台账", len(st.daily_ingest_map()), 2)
    check("不够 250 天时不动",
          st.prune_daily(250)["removed_days"], 0)

    # ---- 涨跌停价与停复牌（步骤1）：独立临时库，避免干扰上面的日期断言 ----
    tmp_lim = _tmp("selfcheck_limit.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_lim + ext):
            os.remove(tmp_lim + ext)
    stl = store_mod.RatingStore(tmp_lim)
    stl.ensure_schema()

    lim_row = DailyRow(code="600519", trade_date="2026-11-20", close=1586.93,
                       pre_close=1442.66, pct_chg=10.0, up_limit=1586.93,
                       down_limit=1298.39, adj_factor=8.6463)
    lim_info = stl.save_daily("2026-11-20", [lim_row], suspended=[
        {"code": "600185", "suspend_type": "S", "suspend_timing": None},
        {"code": "605255", "suspend_type": "R", "suspend_timing": None},
        {"code": "000001", "suspend_type": "S", "suspend_timing": "09:30-10:30"},
    ])
    check("台账记上涨跌停标志", lim_info["has_limit"], 1)
    check("台账记上停牌标志", lim_info["has_suspend"], 1)
    lim_back = stl.read_daily("600519", "2026-11-20", "2026-11-20")[0]
    check("往返涨停价", lim_back["up_limit"], 1586.93)
    check("往返跌停价", lim_back["down_limit"], 1298.39)
    check("收在涨停判为 up",
          daily_rows_from_records([lim_back])[0].limit_state, "up")
    check("停复牌全部入库", len(stl.read_suspend("2026-11-20", "2026-11-20")), 3)
    check("停牌映射只收 S（复牌不算停牌）",
          sorted(stl.suspend_map("2026-11-20")), ["000001", "600185"])
    check("盘中停牌带时段", stl.suspend_map("2026-11-20")["000001"], "09:30-10:30")

    # 三种 suspended 语义必须分开，混用会让"停牌"误判：
    #   None = 该日没取到这张表（不能清旧记录，台账记 0）
    #   []   = 取到了、当天没人停牌（必须清空，否则残留的 S 会被当成还在停牌）
    none_info = stl.save_daily("2026-11-20", [lim_row], suspended=None)
    check("未取到停复牌时台账记 0", none_info["has_suspend"], 0)
    check("未取到停复牌时保留旧记录",
          len(stl.read_suspend("2026-11-20", "2026-11-20")), 3)
    empty_info = stl.save_daily("2026-11-20", [lim_row], suspended=[])
    check("取到空停复牌时台账记 1", empty_info["has_suspend"], 1)
    check("取到空停复牌时清空旧记录", stl.read_suspend("2026-11-20", "2026-11-20"), [])

    # 涨跌停/停牌必须跟着 prune 与 clear 一起走，否则会留下"有停牌记录但没有该日"
    stl.save_daily("2026-11-20", [lim_row], suspended=[
        {"code": "600185", "suspend_type": "S", "suspend_timing": None}])
    stl.save_daily("2026-11-21", [DailyRow(code="600519", trade_date="2026-11-21",
                                          close=1500.0, up_limit=1700.0)],
                   suspended=[{"code": "600186", "suspend_type": "S"}])
    check("裁剪前停牌 2 天", len(stl.read_suspend()), 2)
    stl.prune_daily(1)
    check("裁剪连带删停牌", len(stl.read_suspend()), 1)
    check("裁剪后剩最新一天的停牌",
          stl.read_suspend()[0]["trade_date"], "2026-11-21")
    stl.clear_daily()
    check("清日线连带清停牌", stl.read_suspend(), [])
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_lim + ext):
            os.remove(tmp_lim + ext)

    # ---- 股票主数据（步骤2）：上市/退市日期、按日股票池、快照不复活退市股 ----
    # 解决的问题是**幸存者偏差**：`fact_daily` 里只有"当天有成交的票"，退市股退市后
    # 就再也没有行；只按日线取样本 = 只用"活到今天"的票做回测，收益率天然虚高。
    # 这一组断言锁的是"能不能正确回答：某个历史交易日，市面上共有哪些票可以买"。
    check("上市日转 ISO", basic_mod._date("20211115"), "2021-11-15")
    check("退市日 None 转空串（不能落成 'None'）", basic_mod._date(None), "")
    check("退市日 '0' 转空串", basic_mod._date("0"), "")
    check("退市日残缺串转空串", basic_mod._date("2021"), "")
    # 交易所口径：Tushare 给 SSE/SZSE/BSE，库内一直是 SH/SZ（百度榜单口径）。
    # 不统一的话北交所会被写成第三种值，任何按交易所分组的地方都会裂成两套。
    check("SSE → SH", basic_mod.exchange_of("600519", "SSE"), "SH")
    check("SZSE → SZ", basic_mod.exchange_of("000001", "SZSE"), "SZ")
    check("BSE → BJ", basic_mod.exchange_of("920309", "BSE"), "BJ")
    check("缺 exchange 字段时北交所按代码段兜底",
          basic_mod.exchange_of("920309", ""), "BJ")
    check("已是统一口径时原样返回", basic_mod.exchange_of("600519", "SH"), "SH")
    # `delist_date` / `list_status` / `exchange` 不在接口默认返回里，必须显式点名。
    check("请求字段点名了退市日",
          set(basic_mod.FIELDS) >= {"delist_date", "list_status", "exchange"}, True)

    braw = basic_mod.build_rows([
        {"ts_code": "600519.SH", "name": "贵州茅台", "list_date": "20010827",
         "delist_date": None, "list_status": "L", "exchange": "SSE"},
        {"ts_code": "600519.SH", "name": "重复行", "list_status": "L"},
        {"ts_code": "", "name": "无代码", "list_status": "L"},
        {"ts_code": "000003.SZ", "name": "PT金田A", "list_date": "19910703",
         "delist_date": "20020614", "list_status": "d", "exchange": "SZSE"},
    ])
    check("build_rows 去重并丢弃无代码行", len(braw), 2)
    check("build_rows 去后缀", braw[0].code, "600519")
    check("build_rows 状态转大写", braw[1].list_status, "D")
    check("build_rows 交易所映射", braw[1].exchange, "SZ")
    check("退市股不在市", (braw[0].active, braw[1].active), (1, 0))
    # P（暂停上市）**算在市**：把它当退市，会让"停牌后复牌"的票从历史池子里消失，
    # 那是另一种幸存者偏差。G（过会未交易）才算不在市。
    check("P 暂停上市仍算在市",
          basic_mod.StockBasicRow(code="000688", list_status="P").active, 1)
    check("G 过会未交易不算在市",
          basic_mod.StockBasicRow(code="000001", list_status="G").active, 0)

    # ---- 客户端：3 个状态各 1 次请求（不联网，替换 HTTP 层） ----
    class _FakeBasicHttp:
        def __init__(self, data):
            self.data = data
            self.calls = 0
            self.seen: list[tuple] = []

        def fetch_api(self, api_name, params, fields=""):
            self.calls += 1
            self.seen.append((api_name, dict(params), fields))
            return self.data.get(params.get("list_status"), [])

    fake_http = _FakeBasicHttp({
        "L": [{"ts_code": "600519.SH", "name": "贵州茅台", "list_date": "20010827",
               "delist_date": None, "list_status": "L", "exchange": "SSE"}],
        "D": [{"ts_code": "000003.SZ", "name": "PT金田A", "list_date": "19910703",
               "delist_date": "20020614", "list_status": "D", "exchange": "SZSE"}],
    })
    bcli = basic_mod.StockBasicClient()
    bcli._http = fake_http
    bsnap = bcli.fetch_all()
    check("主数据按 L/D/P 三个状态请求", [s[1].get("list_status") for s in fake_http.seen],
          ["L", "D", "P"])
    check("主数据 3 请求", (fake_http.calls, bsnap.calls), (3, 3))
    check("主数据随请求带上字段清单（含 delist_date）",
          "delist_date" in fake_http.seen[0][2], True)
    check("主数据按状态计数", bsnap.counts, {"L": 1, "D": 1, "P": 0})
    check("主数据行数", len(bsnap.rows), 2)
    check("退市名单为空时留痕",
          any("退市" in w for w in bsnap.warnings), False)

    only_listed = _FakeBasicHttp({"L": [{"ts_code": "600519.SH", "name": "贵州茅台",
                                         "list_date": "20010827", "list_status": "L"}]})
    bcli2 = basic_mod.StockBasicClient()
    bcli2._http = only_listed
    bsnap2 = bcli2.fetch_all()
    # 退市名单为空不是错误（可能当天接口就是这样），但**必须留痕** ——
    # 悄悄成功会让人以为"退市日期已经补上了"，那比明说没补更危险。
    check("在市有、退市空时照常返回", bsnap2.counts.get("L", 0), 1)
    check("退市名单为空必须留痕",
          any("退市" in w for w in bsnap2.warnings), True)

    class _BlankHttp(_FakeBasicHttp):
        def fetch_api(self, api_name, params, fields=""):
            return []

    bcli3 = basic_mod.StockBasicClient()
    bcli3._http = _BlankHttp({})
    raised = ""
    try:
        bcli3.fetch_all()
    except basic_mod.BasicError as exc:
        raised = str(exc)
    # 一次接口异常若被当成"全部退市"，会把 5000 多只票写成 active=0，且看不出来
    check("在市名单为空必须抛错", "上市" in raised, True)

    # ---- 存储：老库（6 列 dim_stock）迁移 + 同步 + 按日切片 ----
    tmp_bas = _tmp("selfcheck_basic.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_bas + ext):
            os.remove(tmp_bas + ext)
    old_conn = sqlite3.connect(tmp_bas)
    old_conn.executescript(
        "CREATE TABLE dim_stock (code TEXT PRIMARY KEY, name TEXT NOT NULL,"
        " exchange TEXT NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,"
        " active INTEGER NOT NULL DEFAULT 1);"
    )
    old_conn.execute(
        "INSERT INTO dim_stock VALUES ('600519','贵州茅台','SH','2026-11-16','2026-11-16',1)")
    old_conn.commit()
    old_conn.close()
    stb = store_mod.RatingStore(tmp_bas)
    stb.ensure_schema()
    with stb._conn() as c:
        bcols = [r[1] for r in c.execute("PRAGMA table_info(dim_stock)")]
    check("老库 dim_stock 补出 3 列", len(bcols), 9)
    check("补列含上市/退市/状态",
          set(bcols) >= {"list_date", "delist_date", "list_status"}, True)
    check("补列后旧行仍在", stb.read_stock_basic()["600519"]["name"], "贵州茅台")
    check("补列后旧行状态未知", stb.read_stock_basic()["600519"]["list_status"], "")

    binfo = stb.sync_stock_basic([
        basic_mod.StockBasicRow(code="600519", name="贵州茅台", exchange="SH",
                                list_date="2001-08-27", list_status="L"),
        basic_mod.StockBasicRow(code="000003", name="PT金田A", exchange="SZ",
                                list_date="1991-07-03", delist_date="2002-06-14",
                                list_status="D"),
        basic_mod.StockBasicRow(code="920309", name="菊乐股份", exchange="BJ",
                                list_date="2026-11-17", list_status="L"),
    ], synced_at="2026-11-20 14:00:00")
    check("主数据新增 2 只（600519 已存在）", binfo["inserted"], 2)
    check("主数据更新 1 只", binfo["updated"], 1)
    check("主数据退市计数", binfo["delisted"], 1)
    check("主数据 sync 总量", binfo["total"], 3)
    check("同步时间写进 meta", stb.stock_basic_at(), "2026-11-20 14:00:00")
    bmap = stb.read_stock_basic()
    check("上市日入库", bmap["600519"]["list_date"], "2001-08-27")
    check("退市日入库", bmap["000003"]["delist_date"], "2002-06-14")
    check("退市股 active=0", bmap["000003"]["active"], 0)
    check("北交所按 BJ 入库", bmap["920309"]["exchange"], "BJ")
    check("只取指定代码", sorted(stb.read_stock_basic(["920309"])), ["920309"])
    with stb._conn() as c:
        bseen = c.execute(
            "SELECT first_seen,last_seen FROM dim_stock WHERE code='600519'").fetchone()
    # first_seen 是"本程序第一次看到这只票"的事实记录，主数据同步不许改写它
    check("主数据不改写 first_seen", bseen["first_seen"], "2026-11-16")
    check("主数据只把 last_seen 往后推", bseen["last_seen"], "2026-11-20")

    bstat = stb.stock_basic_stats()
    check("主数据统计·总数", bstat["total"], 3)
    check("主数据统计·在市", bstat["listed"], 2)
    check("主数据统计·退市", bstat["delisted"], 1)
    # with_list_date 是体检指标：总数好看不代表有用，日期全空等于没同步
    check("主数据统计·带上市日行数", bstat["with_list_date"], 3)
    check("主数据统计·带退市日行数", bstat["with_delist_date"], 1)

    check("空快照不清库", stb.sync_stock_basic([])["skipped"], True)
    check("空快照后主数据仍在", stb.stock_basic_stats()["total"], 3)

    # 按交易日切股票池：这才是回测该用的样本口径
    with stb._conn() as c:
        with c:
            for bday in ("1995-01-03", "2005-06-01", "2026-11-18"):
                c.execute("INSERT INTO fact_daily (trade_date, code, close) VALUES (?,?,?)",
                          (bday, "600519", 1500.0))
    check("股票池：1995 年只有早已上市的那只",
          stb.stock_universe("1995-01-03"), ["000003"])
    check("股票池：上市日之前不算在池",
          "600519" in stb.stock_universe("2001-08-26"), False)
    check("股票池：上市日当天算在池",
          "600519" in stb.stock_universe("2001-08-27"), True)
    check("股票池：退市日当天仍在池（当日通常还有行情）",
          stb.stock_universe("2002-06-14"), ["000003", "600519"])
    check("股票池：退市次日起剔除",
          stb.stock_universe("2002-06-17"), ["600519"])
    check("股票池：留空取库内最新交易日",
          stb.stock_universe(), ["600519", "920309"])

    # 榜单（`save_snapshot`）与主数据的相互作用，两处都必须锁住：
    class _BR:
        def __init__(self, code, name, ex):
            self.code, self.name, self.exchange = code, name, ex
            self.avg_score = self.tech = self.analyst = None
            self.fund = self.rv = self.risk = None
            self.go_up, self.l2_code = "", ""

    stb.save_snapshot([_BR("000003", "PT金田A", "SZ"), _BR("600519", "贵州茅台", "SH")],
                      fetched_at="2026-11-21 15:00:00", cost_s=0.5, l2_hit=0, l2_total=0)
    bafter = stb.read_stock_basic()
    check("榜单里出现也不复活退市股", bafter["000003"]["active"], 0)
    # 北交所（358 只）根本不在百度榜单里。若还用"今天榜单没出现"推活跃，
    # 它们会被每天标一次不活跃 —— 这是接主数据之后最容易踩的坑。
    check("主数据覆盖的票不被榜单缺席判为不活跃", bafter["920309"]["active"], 1)

    stb.clear_all()
    check("清库连带清主数据同步时间", stb.stock_basic_at(), "")
    check("清库后主数据为空", stb.stock_basic_stats()["total"], 0)
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_bas + ext):
            os.remove(tmp_bas + ext)

    # ---- 历史时长扩到 3/5 年（步骤3）：档位编码 / 自然年起点 / 保留窗口 ----
    # 243 天只够看一个季度级行情，不足一个完整牛熊，任何"择时"结论都站不住。
    # 但扩窗口有两个必踩的坑：档位怎么表达"年"、以及**末尾裁剪会不会把刚取的数据删掉**。
    check("往前 3 年的起点", daily_mod.years_ago(3, "2026-11-20"), "2023-11-20")
    check("往前 5 年的起点", daily_mod.years_ago(5, "2026-11-20"), "2021-11-20")
    check("2/29 落不到闰年时退到 2/28",
          daily_mod.years_ago(1, "2024-02-29"), "2023-02-28")
    check("跨闰年不按 365 天算（2024-03-01 往前 4 年）",
          daily_mod.years_ago(4, "2024-03-01"), "2020-03-01")

    class _CalClient:
        """只记录被调用的是哪条口径：交易日个数 / 自然年区间。"""

        def __init__(self):
            self.recent: int | None = None
            self.span: tuple[str, str] | None = None

        def recent_open_days(self, count, end=""):  # noqa: ARG002
            self.recent = count
            return [f"D{i:03d}" for i in range(count)]

        def open_days_between(self, start, end):
            self.span = (start, end)
            return ["X"]

    calc = _CalClient()
    check("档位正数=交易日个数", len(daily_mod.ingest_target_days(calc, 5)), 5)
    check("正数走 recent_open_days", calc.recent, 5)
    calc3 = _CalClient()
    check("档位 -3 = 近 3 年（自然年窗口）",
          daily_mod.ingest_target_days(calc3, -3), ["X"])
    check("-3 的起点是 3 年前的同一天",
          calc3.span[0], daily_mod.years_ago(3))
    check("-3 的终点是今天", calc3.span[1], today_iso())
    check("-3 没有走交易日个数口径", calc3.recent, None)
    calc0 = _CalClient()
    daily_mod.ingest_target_days(calc0, 0)
    check("档位 0 兼容旧语义=近 1 年", calc0.span[0], daily_mod.years_ago(1))

    # 保留窗口：三条必须同时满足，缺一条都会真的删用户数据
    check("保留窗口·只要 5 天也保底 250", daily_page_mod.retain_days_for(5, 0), 250)
    check("保留窗口·取 3 年则留够 730 天", daily_page_mod.retain_days_for(730, 0), 730)
    # 库里已有 3 年、这次只补 5 天：绝不能按 max(250, 5) 把 3 年删光
    check("保留窗口·已有 730 天时至少留 730",
          daily_page_mod.retain_days_for(5, 730), 730)
    check("保留窗口·目标与已有取大", daily_page_mod.retain_days_for(1215, 730), 1215)
    # 【增量入库】上线时用户**已确认接受**「补 N 天会删最老 N 天」这个副作用
    # （docs/26），所以这里不改公式、不动 `ui/daily_page.py:769` 的调用点，
    # 只用断言把这个决定钉住：不能有人"顺手"把它改成 `len(want) + have`。
    # 证据：本次只补 2 天、库里已有 726 天 → 保留窗口仍是 726（补的 2 天落在
    # 库尾之后，库里一天的既有数据都不会被删）；反过来若公式被改成 want+have，
    # 这里会得到 728，本断言立刻变红。
    check("保留窗口·增量补 2 天不因增量而扩窗（已拍板）",
          daily_page_mod.retain_days_for(2, 726), 726)

    rtexts = [t for t, _ in daily_page_mod.RANGE_CHOICES]
    check("档位含 3 年与 5 年", ("近 3 年全量" in rtexts, "近 5 年全量" in rtexts),
          (True, True))
    check("档位 5 年排在 3 年之前（窗口由大到小）",
          rtexts.index("近 5 年全量") < rtexts.index("近 3 年全量"), True)
    # 默认档位**刻意不是第一项**：第一项是近 5 年（约 6000 请求 / 5.5 小时），
    # 让几小时的任务成为默认值等于埋坑。
    check("默认档位是近 1 年而不是第一项",
          dpage.cb_range.currentText(), "近 1 年全量")
    check("默认档位数据是 -1", dpage.cb_range.currentData(), -1)

    # 末尾裁剪的行为：窗口写死 250 时确实会删；按 retain_days_for 算则不删
    tmp_keep = _tmp("selfcheck_keep.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_keep + ext):
            os.remove(tmp_keep + ext)
    stk = store_mod.RatingStore(tmp_keep)
    stk.ensure_schema()
    base = sqlite3.connect(tmp_keep)
    with base:
        for i in range(300):
            d = f"2025-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}"
            base.execute("INSERT OR REPLACE INTO fact_daily (trade_date, code, close) "
                         "VALUES (?,?,?)", (d, "600519", 1500.0))
    base.close()
    check("造了 300 个交易日", len(stk.daily_dates()), 300)
    # 这就是"写死 250"的老行为：取 3 年后末尾一刀删掉 50 天
    check("写死 250 会删掉 50 天", stk.prune_daily(250)["removed_days"], 50)
    # 新行为：目标 730 天 → 保留窗口 730 → 一天都不删
    check("按目标算的窗口不删任何一天",
          stk.prune_daily(daily_page_mod.retain_days_for(730, 300))["removed_days"], 0)
    check("裁剪后仍在 250 天以上", len(stk.daily_dates()) >= 250, True)
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_keep + ext):
            os.remove(tmp_keep + ext)

    # ---- 除权事件（步骤4）：从因子序列反推，**零请求** ----
    # 因子是阶跃函数：不除权不变，除权当天跳一次。所以"相邻交易日因子不等"就是
    # 除权事件的完整定义 —— 不用 `dividend` 接口（要多发请求，且漏配股/缩股）。
    tmp_adj = _tmp("selfcheck_adj.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_adj + ext):
            os.remove(tmp_adj + ext)
    sta = store_mod.RatingStore(tmp_adj)
    sta.ensure_schema()
    # 三天：11-18 因子 1.0 → 2.0（10 送 10），11-19 不变
    sta.save_daily("2026-11-17", [daily_of("2026-11-17", "000001", 10.0, 1.0)], suspended=[])
    sta.save_daily("2026-11-18", [daily_of("2026-11-18", "000001", 5.0, 2.0)], suspended=[])
    sta.save_daily("2026-11-19", [daily_of("2026-11-19", "000001", 5.1, 2.0)], suspended=[])
    check("事件表初始为空", sta.adj_event_count(), 0)
    check("全量重建出 1 条除权事件", sta.rebuild_adj_events()["events"], 1)
    aev = sta.read_adj_events()
    check("事件落在因子跳变那天", aev[0]["ex_date"], "2026-11-18")
    check("ratio = 2.0（10 送 10）", aev[0]["ratio"], 2.0)
    check("按日取事件", sta.adj_events_on("2026-11-18"), {"000001": 2.0})
    check("非除权日没有事件", sta.adj_events_on("2026-11-19"), {})
    check("按股票过滤", len(sta.read_adj_events("000001")), 1)
    check("按区间过滤（不含）", len(sta.read_adj_events("", "2026-11-19", "")), 0)
    check("重建幂等", sta.rebuild_adj_events()["events"], 1)

    # 增量：逐日推，且**必须从旧到新**（批量入库本身是新到旧，所以要 sorted）
    tmp_adj2 = _tmp("selfcheck_adj2.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_adj2 + ext):
            os.remove(tmp_adj2 + ext)
    stb2 = store_mod.RatingStore(tmp_adj2)
    stb2.ensure_schema()
    stb2.save_daily("2026-11-17", [daily_of("2026-11-17", "000001", 10.0, 1.0)], suspended=[])
    check("首日没有前一日，不算除权", stb2.sync_adj_events("2026-11-17"), 0)
    stb2.save_daily("2026-11-18", [daily_of("2026-11-18", "000001", 5.0, 2.0)], suspended=[])
    check("增量推出 1 条", stb2.sync_adj_events("2026-11-18"), 1)
    check("重复推不重复计", stb2.sync_adj_events("2026-11-18"), 1)
    check("推两次总数仍是 1", stb2.adj_event_count(), 1)
    check("没有行情的日期推 0 条", stb2.sync_adj_events("2026-11-25"), 0)

    # 缩股/反向拆股：ratio < 1 也要如实记（不假设"只有送股"）
    stb2.save_daily("2026-11-19", [daily_of("2026-11-19", "000001", 20.0, 0.5)], suspended=[])
    check("缩股也产事件", stb2.sync_adj_events("2026-11-19"), 1)
    check("缩股 ratio = 0.25", stb2.adj_events_on("2026-11-19"), {"000001": 0.25})
    # 因子缺失行不产事件：`adj_factor` 为空时无法判断是不是除权，宁可不记也不猜
    stb2.save_daily("2026-11-20", [daily_of("2026-11-20", "000001", 20.5, None)], suspended=[])
    check("复权因子缺失的那天不产事件", stb2.sync_adj_events("2026-11-20"), 0)
    check("事件总数仍是 2", stb2.adj_event_count(), 2)

    # **这个坑必须锁住**：从新到旧推进会漏事件 —— 前一日还没入库，ratio 无从算起，
    # 结果是"有值、但少了一条"，不报错。所以 worker 里是 `sorted(filled)`。
    tmp_adj3 = _tmp("selfcheck_adj3.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_adj3 + ext):
            os.remove(tmp_adj3 + ext)
    stc = store_mod.RatingStore(tmp_adj3)
    stc.ensure_schema()
    stc.save_daily("2026-11-18", [daily_of("2026-11-18", "000001", 5.0, 2.0)], suspended=[])
    check("先推新日期会漏掉事件（前一日不在库）", stc.sync_adj_events("2026-11-18"), 0)
    stc.save_daily("2026-11-17", [daily_of("2026-11-17", "000001", 10.0, 1.0)], suspended=[])
    check("补上旧日期后重推才正确", stc.sync_adj_events("2026-11-18"), 1)

    # **缺口重推**（docs/14 §9.7 的修复）：批量入库先灌最近几天、之后才往前补更早的
    # 一段时，缺口之后第一个已入库日必须重推一次，否则它的前一日还停在"缺口前那天"。
    # 两个场景都要锁住 —— 它们都**不报错、行数正常**，只有回测时表现为收益率突变。
    tmp_adj4 = _tmp("selfcheck_adj4.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_adj4 + ext):
            os.remove(tmp_adj4 + ext)
    std = store_mod.RatingStore(tmp_adj4)
    std.ensure_schema()

    # 场景 B：除权落在首批最早那天 → 当时无前一日可比而漏记
    std.save_daily("2026-11-18", [daily_of("2026-11-18", "000001", 5.0, 2.0)], suspended=[])
    std.save_daily("2026-11-19", [daily_of("2026-11-19", "000001", 5.0, 2.0)], suspended=[])
    for d in sorted(["2026-11-18", "2026-11-19"]):
        std.sync_adj_events(d)
    check("场景B · 首批边界那天漏记（修复前的固有问题）", std.adj_event_count(), 0)
    check("场景B · 后面没有已入库日，无处重推", std.next_trade_day_after("2026-11-19"), "")
    # 往前补更早的三天，再按 daily_page 的做法重推缺口后第一天
    for d, f in (("2026-11-12", 1.0), ("2026-11-13", 1.0), ("2026-11-16", 1.0)):
        std.save_daily(d, [daily_of(d, "000001", 10.0, f)], suspended=[])
    for d in sorted(["2026-11-12", "2026-11-13", "2026-11-16"]):
        std.sync_adj_events(d)
    check("场景B · 缺口后第一个已入库日 = 2026-11-18",
          std.next_trade_day_after("2026-11-16"), "2026-11-18")
    check("场景B · 重推后补回那天除权", std.sync_adj_events("2026-11-18"), 1)
    check("场景B · ratio = 2.0/1.0", std.adj_events_on("2026-11-18"), {"000001": 2.0})

    # 场景 A：跨缺口 → ratio 记成累积值，补中间数据后必须重算
    tmp_adj5 = _tmp("selfcheck_adj5.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_adj5 + ext):
            os.remove(tmp_adj5 + ext)
    ste = store_mod.RatingStore(tmp_adj5)
    ste.ensure_schema()
    ste.save_daily("2026-11-02", [daily_of("2026-11-02", "000001", 10.0, 1.0)], suspended=[])
    ste.save_daily("2026-11-09", [daily_of("2026-11-09", "000001", 6.0, 1.5)], suspended=[])
    ste.sync_adj_events("2026-11-02")
    check("场景A · 跨缺口先记成累积值 1.5", ste.sync_adj_events("2026-11-09"), 1)
    check("场景A · 累积值确实是 1.5", ste.adj_events_on("2026-11-09"), {"000001": 1.5})
    for d, f in (("2026-11-04", 1.0), ("2026-11-05", 1.25), ("2026-11-06", 1.25)):
        ste.save_daily(d, [daily_of(d, "000001", 12.0, f)], suspended=[])
    for d in sorted(["2026-11-04", "2026-11-05", "2026-11-06"]):
        ste.sync_adj_events(d)
    check("场景A · 缺口后第一天是 2026-11-09", ste.next_trade_day_after("2026-11-06"), "2026-11-09")
    check("场景A · 重推后 ratio 被修正", ste.sync_adj_events("2026-11-09"), 1)
    check("场景A · 修正为 1.5/1.25 = 1.2", ste.adj_events_on("2026-11-09"), {"000001": 1.2})
    check("场景A · 中间那天的事件也推出来了",
          ste.adj_events_on("2026-11-05"), {"000001": 1.25})

    # 限流识别与退避（纯函数，无副作用，直接断言）
    # 为什么必须锁住：限流被误判成"权限错误"时不会报错、只会让批量里连续几十天
    # 全落 failed，界面上看不出真实原因（docs/15 §3）。
    check("识别「每分钟」限流",
          daily_mod.is_rate_limit_msg("每分钟最多访问该接口200次"), True)
    check("识别「超过访问频率」", daily_mod.is_rate_limit_msg("超过访问频率"), True)
    check("识别「太频繁」", daily_mod.is_rate_limit_msg("接口调用太频繁"), True)
    check("识别英文 rate limit", daily_mod.is_rate_limit_msg("Too Many Requests"), True)
    check("权限错误不算限流",
          daily_mod.is_rate_limit_msg("抱歉，您没有访问该接口的权限"), False)
    check("空消息不算限流", daily_mod.is_rate_limit_msg(""), False)
    check("退避有抖动但不破封顶",
          daily_mod.backoff_seconds(10) <= 8.0, True)
    check("退避随尝试次数增大",
          daily_mod.backoff_seconds(2) > daily_mod.backoff_seconds(0), True)
    check("限流是 DailyError 的子类（可被上层统一兜住）",
          issubclass(daily_mod.RateLimitError, daily_mod.DailyError), True)

    # 事件表是 fact_daily 的派生数据，必须跟着 prune / clear 一起走
    check("裁剪连带删除权事件", sta.prune_daily(1)["removed_days"], 2)
    check("裁剪后事件清空", sta.adj_event_count(), 0)
    stb2.clear_daily()
    check("清日线连带清除权事件", stb2.adj_event_count(), 0)
    for base in (tmp_adj, tmp_adj2, tmp_adj3):
        for ext in ("", "-wal", "-shm"):
            if os.path.exists(base + ext):
                os.remove(base + ext)

    # 删除天数按**事实表**的真实日期数统计，不按台账行数：
    # 构造一条"事实表有日、台账无日"的脏数据（只直插 fact_daily），
    # 旧口径（数台账）会报 0 天，新口径必须报 1 天 —— 两者语义不同，必须锁住。
    dirty_conn = sqlite3.connect(tmpdb)
    try:
        with dirty_conn:
            dirty_conn.execute(
                "INSERT INTO fact_daily (trade_date, code, close) VALUES (?,?,?)",
                ("2026-11-02", "600519", 1480.0),
            )
    finally:
        dirty_conn.close()
    check("脏数据日只在事实表", st.has_daily("2026-11-02"), False)
    dirty_prune = st.prune_daily(2)
    check("脏数据的删除天数按事实表计", dirty_prune["removed_days"], 1)
    check("脏数据行也被删", dirty_prune["removed_rows"], 1)
    check("脏数据裁剪后只剩两天", st.daily_dates(), ["2026-11-16", "2026-11-19"])

    # 集成：用台账当"应有交易日"算缺口（000001 只在 11-16 有行）
    ledger_days = list(st.daily_ingest_map())
    ig = suspension_gap("2026-11-16", "2026-11-19",
                        [r["trade_date"] for r in st.read_daily("000001")], ledger_days)
    check("集成缺口=台账有而个股无", ig["gap"], 1)
    check("集成缺口具体日期", ig["missing"], ["2026-11-19"])

    dpage._reload_dates()
    check("历史日线·日期下拉含库内交易日", dpage.cb_start.findText("2026-11-19") >= 0, True)
    check("日期下拉止默认最新", dpage.cb_end.currentText(), "2026-11-19")

    # ---- 批量入库 worker：只补缺日 / 单日失败不中断 / 末尾裁剪 ----
    real_dclient = daily_page_mod.DailyClient

    # 主数据同步发生在 `run()` 的最前面，且会真的发 3 个请求。自检里必须换成假客户端，
    # 否则每跑一次自检都要联网；断网时会白等 3 状态 × 3 次 × 30s 超时。
    class _FakeBasicClient:
        """假主数据客户端：2 只在市（含 1 只北交所）+ 1 只退市。"""

        def __init__(self):
            self.calls = 3

        def fetch_all(self):
            return basic_mod.StockBasicSnapshot(
                rows=[
                    basic_mod.StockBasicRow(code="600519", name="贵州茅台", exchange="SH",
                                            list_date="2001-08-27", list_status="L"),
                    basic_mod.StockBasicRow(code="000003", name="PT金田A", exchange="SZ",
                                            list_date="1991-07-03", delist_date="2002-06-14",
                                            list_status="D"),
                    basic_mod.StockBasicRow(code="920309", name="菊乐股份", exchange="BJ",
                                            list_date="2026-11-17", list_status="L"),
                ],
                counts={"L": 2, "D": 1, "P": 0}, calls=3, cost_s=0.2,
            )

    real_bclient = daily_page_mod.StockBasicClient
    daily_page_mod.StockBasicClient = _FakeBasicClient

    # ---- 遍历方向：从新到旧（中断时优先保住近期数据）+ 触顶日整日跳过 ----
    # 真实库的教训：正序取一个近 1 年任务被打断后，留下的是"最老的 23 天"。
    # 这里的 11-24 假装触顶：必须整日跳过 —— 台账不写、库里查不到、其余日照常入库。
    class _OrderClient:
        """按日期返回假三件套，并记下实际取数顺序。"""

        def __init__(self):
            self.calls = 0
            self.order: list[str] = []

        def recent_open_days(self, count, end=""):  # noqa: ARG002
            return ["2026-11-23", "2026-11-24", "2026-11-26"]

        def fetch_all(self, day):
            self.order.append(day)
            self.calls += 3
            if day == "2026-11-24":
                return MarketDay(
                    trade_date=day, calls=3, cost_s=0.1, truncated=True,
                    note=f"返回行数触及单次上限 {tsdaily_mod.MAX_ROWS}，该日可能残缺",
                    rows=[daily_of(day, "600519", 1500.0)],
                )
            return MarketDay(trade_date=day, calls=3, cost_s=0.1,
                             rows=[daily_of(day, "600519", 1510.0, 8.0, 1500000.0)])

    order_client = _OrderClient()
    daily_page_mod.DailyClient = lambda: order_client
    try:
        oworker = daily_page_mod.BatchIngestWorker(3)
        obox: list[dict] = []
        oprogress: list[str] = []
        oworker.done.connect(obox.append)
        oworker.progress.connect(oprogress.append)
        oworker.run()
    finally:
        daily_page_mod.DailyClient = real_dclient
    oinfo = obox[0]
    check("批量入库从新到旧遍历", order_client.order,
          ["2026-11-26", "2026-11-24", "2026-11-23"])
    # 进度第一条必须是主数据同步：用户看到的顺序要与真实请求顺序一致，
    # 否则"第 1/3 天"先跳出来、随后又卡在 3 个看不见的请求上，会以为程序卡死
    check("进度先报主数据同步", oprogress[0], "同步股票主数据（上市日 / 退市日）…")
    check("进度文案跟着实际顺序", oprogress[1], "入库 第 1/3 天 · 正在取 2026-11-26")
    check("触顶日记入 truncated", oinfo["truncated"], ["2026-11-24"])
    check("触顶日不写台账", "2026-11-24" in st.daily_ingest_map(), False)
    check("触顶日库里查不到", st.read_daily("600519", "2026-11-24", "2026-11-24"), [])
    check("其余日正常入库", oinfo["filled"], ["2026-11-26", "2026-11-23"])
    check("其余日台账有记录",
          ("2026-11-26" in st.daily_ingest_map(), "2026-11-23" in st.daily_ingest_map()),
          (True, True))
    check("触顶日不算失败", [f["day"] for f in oinfo["failed"]], [])
    check("触顶日行数不计入总数", oinfo["rows"], 2)
    # 主数据单独汇报、单独计数：它跟"入库几天"无关，混进日线计数会让人以为多入了一天
    check("入库前先同步主数据", oinfo["basic"].get("total"), 3)
    check("主数据补进退市股", oinfo["basic"].get("delisted"), 1)
    check("主数据请求数计入总请求数", oinfo["calls"], order_client.calls + 3)
    check("同步后按日在市池不含退市股",
          "000003" in st.stock_universe("2026-11-26"), False)
    check("同步后北交所在市池", "920309" in st.stock_universe("2026-11-26"), True)

    class _FakeIngestClient:
        calls = 0

        def __init__(self):
            self.calls = 0

        def recent_open_days(self, count, end=""):  # noqa: ARG002
            return ["2026-11-12", "2026-11-13", "2026-11-16"]

        def fetch_all(self, day):
            self.calls += 5
            if day == "2026-11-13":
                raise RuntimeError("模拟失败")
            return MarketDay(
                trade_date=day, calls=5, cost_s=0.1,
                rows=[daily_of(day, "000001", 12.0, 1.0, 1500000.0,
                               up=13.2, down=10.8)],
                suspended=[],
            )

    daily_page_mod.DailyClient = _FakeIngestClient
    try:
        worker = daily_page_mod.BatchIngestWorker(3)
        dbox = []
        worker.done.connect(dbox.append)
        worker.run()
    finally:
        daily_page_mod.DailyClient = real_dclient
    dinfo = dbox[0]
    check("批量入库目标天数", dinfo["wanted"], 3)
    # 11-16 库里有数据、但缺涨跌停/停牌（扩接口前入库的）→ 也要重取
    check("缺涨跌停/停牌的日也算待补", dinfo["todo"], 3)
    check("批量入库无跳过", dinfo["skipped"], 0)
    check("批量入库成功日期", dinfo["filled"], ["2026-11-16", "2026-11-12"])
    check("补齐日单独报出来", dinfo["refilled"], ["2026-11-16"])
    check("批量入库单日失败不中断", [f["day"] for f in dinfo["failed"]], ["2026-11-13"])
    check("批量入库写行数", dinfo["rows"], 2)
    check("补齐后该日记上涨跌停", st.daily_ingest_map()["2026-11-16"]["has_limit"], 1)
    check("补齐后该日不再待补", st.daily_ingest_map()["2026-11-16"]["has_suspend"], 1)
    check("批量入库后台账多一天", "2026-11-12" in st.daily_ingest_map(), True)
    check("批量入库带裁剪结果", dinfo["pruned_days"] >= 0, True)
    # 主数据一天只需一次：同一天再点【批量入库】必须跳过，省下 3 个请求
    check("同一天第二次入库不再同步主数据",
          dinfo["basic"].get("reason"), "今天已同步")
    dpage._on_batch_done(dinfo)
    app.processEvents()
    check("批量入库提示不误导", "入库" in dpage.lb_hint.text(), True)
    check("批量入库后按钮恢复", (dpage.btn_batch.isEnabled(), dpage._busy), (True, False))

    # ---- 补列接口不可用时不能白跑：一天失败后，剩余"只为补列"的日子要跳过 ----
    # 场景：账号没有 stk_limit 权限。若不做保护，每次点【批量入库】都会把几百天
    # 重取一遍，却永远补不上（has_limit 永远是 0），白耗十几分钟。
    class _NoPermClient:
        def __init__(self):
            self.calls = 0
            self.days: list[str] = []

        def recent_open_days(self, count, end=""):  # noqa: ARG002
            return ["2026-11-23", "2026-11-26"]

        def fetch_all(self, day):
            self.calls += 5
            self.days.append(day)
            return MarketDay(
                trade_date=day, calls=5, cost_s=0.1,
                rows=[daily_of(day, "000001", 12.0)],
                suspended=None,
                warnings=["stk_limit 失败（涨跌停价将为空）：权限不足"],
            )

    nclient = _NoPermClient()
    daily_page_mod.DailyClient = lambda: nclient
    try:
        nworker = daily_page_mod.BatchIngestWorker(2)
        nbox: list[dict] = []
        nworker.done.connect(nbox.append)
        nworker.run()
    finally:
        daily_page_mod.DailyClient = real_dclient
    ninfo = nbox[0]
    check("接口不可用时两天都算待补", ninfo["todo"], 2)
    check("接口不可用时只试一天就停", nclient.days, ["2026-11-26"])
    check("接口不可用时不白跑剩余天", ninfo["filled"], ["2026-11-26"])
    check("接口不可用时请求数只有 5", nclient.calls, 5)

    # 当日数据未就绪（返回 0 行）：不能报成"新补 1 天"，必须落到失败列表且不写台账
    class _EmptyDayClient:
        calls = 3

        def __init__(self):
            self.calls = 0

        def recent_open_days(self, count, end=""):  # noqa: ARG002
            return ["2026-11-20"]

        def fetch_all(self, day):
            self.calls += 3
            return MarketDay(trade_date=day, rows=[], calls=3, cost_s=0.1)

    daily_page_mod.DailyClient = _EmptyDayClient
    try:
        eworker = daily_page_mod.BatchIngestWorker(1)
        ebox = []
        eworker.done.connect(ebox.append)
        eworker.run()
    finally:
        daily_page_mod.DailyClient = real_dclient
    einfo = ebox[0]
    check("空数据日不计成功", einfo["filled"], [])
    check("空数据日进失败列表", [f["day"] for f in einfo["failed"]], ["2026-11-20"])
    check("空数据日提示未就绪", "未就绪" in einfo["failed"][0]["error"], True)
    check("空数据日不写台账", "2026-11-20" in st.daily_ingest_map(), False)
    daily_page_mod.StockBasicClient = real_bclient

    # ---- 增量入库（docs/26）：缺口推导 0 请求 + 0 行归「未就绪」 ----
    # 口径（用户已拍板，不要在这些断言上放宽）：
    #   · 目标 = 库尾之后 ~ 今天（**含今天**），只算库尾，不算中间洞；
    #   · 今天盘中 0 行 = 「未就绪 · 跳过」，不记失败（批量入库的 0 行语义不变，
    #     见上面「空数据日进失败列表」）；
    #   · 保留裁剪沿用老公式，不因增量而扩窗（见前面「保留窗口」那组）。
    # 全部用临时库 + fake client，**不联网**。
    tmp_gap = _tmp("selfcheck_gap.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_gap + ext):
            os.remove(tmp_gap + ext)
    sg = store_mod.RatingStore(tmp_gap)
    sg.ensure_schema()

    def _cal(days: list[str]) -> None:
        """写入"全部开市"的本地日历（`gap_days` 的唯一外部输入）。"""
        with sg._conn() as cc:
            with cc:
                cc.executemany("INSERT OR REPLACE INTO dim_trade_cal "
                               "(cal_date,is_open,exchange) VALUES (?,1,'SSE')",
                               [(d,) for d in days])

    def _day(d: str, code: str = "600519") -> list:
        return [daily_of(d, code, 1500.0, 1.0)]

    # 场景 1（正常）：日历铺到 D，台账只到 D-2 → 缺口恰好 [D-1, D]
    _cal(["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"])
    for _d in ("2026-12-07", "2026-12-08", "2026-12-09"):
        sg.save_daily(_d, _day(_d), suspended=[])
    check("增量缺口·台账到 D-2 则返回 D-1 与 D（含今天）",
          sg.gap_days("2026-12-11"), ["2026-12-10", "2026-12-11"])

    # 场景 2（空库）：没有 fact_daily 就没有"库尾"，缺口无定义 → []。
    # 必须返回 [] 而不是把整个日历当缺口，否则空库点【增量入库】会去拉 700 天。
    tmp_gap0 = _tmp("selfcheck_gap0.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_gap0 + ext):
            os.remove(tmp_gap0 + ext)
    sg0 = store_mod.RatingStore(tmp_gap0)
    sg0.ensure_schema()
    with sg0._conn() as c0:
        with c0:
            c0.executemany("INSERT OR REPLACE INTO dim_trade_cal "
                           "(cal_date,is_open,exchange) VALUES (?,1,'SSE')",
                           [("2026-12-09",), ("2026-12-10",), ("2026-12-11",)])
    check("增量缺口·空库返回空清单（提示先批量入库）", sg0.gap_days("2026-12-11"), [])

    # 场景 3（已最新）：台账到 D 且 until=D → 0 天。这是"每天点一下"最常见的结果，
    # 必须真是 0 请求 0 动作，而不是每天重取一天。
    sg.save_daily("2026-12-10", _day("2026-12-10"), suspended=[])
    sg.save_daily("2026-12-11", _day("2026-12-11"), suspended=[])
    check("增量缺口·已最新则返回空清单", sg.gap_days("2026-12-11"), [])

    # 场景 4（中间洞）：**必须在库里做出一个真的洞**（QA F3 修正）。
    # 首版 fixture 是连续台账（12-07~12-11 一天不缺），断言名说"不返回中间洞"却根本
    # 没有洞可返回 —— 那是名实不符的假绿：即使 `gap_days` 哪天真的开始补中间洞，
    # 这条断言也照样 PASS。现在造洞：日历 12-07~12-11 全开市，台账**只存 12-08、
    # 12-10**，于是 12-09 是库中间的洞（12-07 是库头之前的，也不该管）。
    # 期望：只返回库尾之后的 12-11，且 12-09 绝不在返回值里 ——
    # 否则【增量入库】就悄悄干起了【数据体检】的活。
    tmp_gap4 = _tmp("selfcheck_gap4.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_gap4 + ext):
            os.remove(tmp_gap4 + ext)
    sg4 = store_mod.RatingStore(tmp_gap4)
    sg4.ensure_schema()
    with sg4._conn() as c4:
        with c4:
            c4.executemany("INSERT OR REPLACE INTO dim_trade_cal "
                           "(cal_date,is_open,exchange) VALUES (?,1,'SSE')",
                           [(d,) for d in ("2026-12-07", "2026-12-08", "2026-12-09",
                                           "2026-12-10", "2026-12-11")])
    sg4.save_daily("2026-12-08", _day("2026-12-08"), suspended=[])
    sg4.save_daily("2026-12-10", _day("2026-12-10"), suspended=[])
    check("增量缺口·不返回中间洞（中间洞归数据体检）",
          (sg4.gap_days("2026-12-11"), "2026-12-09" in sg4.gap_days("2026-12-11")),
          (["2026-12-11"], False))

    # 场景 5（worker）：mode="incremental" 遇 0 行 → not_ready，failed 必须为空。
    # 与批量入库刻意不对称：批量 0 行是失败（源端可能真出问题了），增量的目标集合
    # 含今天，盘中 0 行是**预期状态**，报成失败会让用户以为功能坏了。
    class _EmptyIncrClient:
        def __init__(self) -> None:
            self.calls = 0

        def fetch_all(self, day: str) -> MarketDay:
            self.calls += 5
            return MarketDay(trade_date=day, rows=[], calls=5, cost_s=0.1)

    class _IncBasicClient:
        """假主数据客户端：含 12-23 上市的新股 301639（复现名称空白场景）。"""

        def __init__(self) -> None:
            self.calls = 3

        def fetch_all(self):
            return basic_mod.StockBasicSnapshot(
                rows=[
                    basic_mod.StockBasicRow(code="600519", name="贵州茅台", exchange="SH",
                                            list_date="2001-08-27", list_status="L"),
                    basic_mod.StockBasicRow(code="301639", name="优邦科技", exchange="SZ",
                                            list_date="2026-12-23", list_status="L"),
                ],
                counts={"L": 2, "D": 0, "P": 0}, calls=3, cost_s=0.2,
            )

    tmp_inc = _tmp("selfcheck_incr.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_inc + ext):
            os.remove(tmp_inc + ext)
    sinc = store_mod.RatingStore(tmp_inc)
    sinc.ensure_schema()
    _prev_inc_inst = store_mod._INSTANCE
    store_mod._INSTANCE = sinc          # worker 里 get_store() 必须拿到这个临时库
    daily_page_mod.DailyClient = _EmptyIncrClient
    daily_page_mod.StockBasicClient = _IncBasicClient
    try:
        iworker = daily_page_mod.BatchIngestWorker(days=["2026-12-11"],
                                                   mode="incremental")
        ibox: list[dict] = []
        iworker.done.connect(ibox.append)
        iworker.run()
    finally:
        daily_page_mod.DailyClient = real_dclient
        daily_page_mod.StockBasicClient = real_bclient
        store_mod._INSTANCE = _prev_inc_inst
    iinfo = ibox[0]
    check("增量入库·0 行记「未就绪」且不算失败",
          (iinfo["mode"], iinfo["not_ready"], iinfo["failed"], iinfo["filled"]),
          ("incremental", ["2026-12-11"], [], []))
    # 2026-12-24 修复：增量入库此前沿用 days 通道跳过主数据，dim_stock 停在最后
    # 一次批量入库那天，12-23 上市的新股在股票筛选页名称空白。现在增量也同步
    # （当天首次 3 请求）；定向补缺仍跳过。
    check("增量入库·首次同步股票主数据（3 请求计入 calls）",
          (iinfo["basic"].get("total"), iinfo["calls"]), (2, 8))
    check("增量入库·新上市股票名称写进 dim_stock",
          sinc.read_stock_basic(["301639"])["301639"]["name"], "优邦科技")
    check("增量入库·主数据同步时间写进 meta",
          sinc.stock_basic_at()[:10], today_iso())
    # 同一天第二次点：主数据跳过（0 请求），只打日线本身 5 请求。
    daily_page_mod.DailyClient = _EmptyIncrClient
    daily_page_mod.StockBasicClient = _IncBasicClient
    try:
        iworker2 = daily_page_mod.BatchIngestWorker(days=["2026-12-11"],
                                                    mode="incremental")
        ibox2: list[dict] = []
        iworker2.done.connect(ibox2.append)
        iworker2.run()
    finally:
        daily_page_mod.DailyClient = real_dclient
        daily_page_mod.StockBasicClient = real_bclient
        store_mod._INSTANCE = _prev_inc_inst
    check("增量入库·当天第二次不再同步主数据（0 请求）",
          (ibox2[0]["basic"].get("skipped"), ibox2[0]["basic"].get("reason"),
           ibox2[0]["calls"]),
          (True, "今天已同步", 5))
    check("增量入库·未就绪不写台账（下次再点仍会重试）",
          "2026-12-11" in sinc.daily_ingest_map(), False)
    # 文案路径也要过一遍：三种 mode 的提示必须能共存，且「未就绪」不能出现在
    # "失败"的位置上（用户看的是这一行字，不是日志）。
    dpage._report_incremental(iinfo, 6.0)
    app.processEvents()
    check("增量入库提示含「未就绪跳过」且不含「失败 1 天」",
          ("未就绪跳过 1 天" in dpage.lb_hint.text(),
           "失败" in dpage.lb_hint.text()), (True, False))
    # 报的是**哪一天**（QA F1）：`todo` 是新→旧（`reversed(want)`），所以 `not_ready`
    # 也是新→旧 —— 用 `[-1]` 会报出最老那天。这条锁住"报最新那天"。
    dpage._report_incremental({"mode": "incremental",
                               "not_ready": ["2026-12-11", "2026-12-10"],
                               "calls": 10, "cost_s": 12.0}, 12.0)
    app.processEvents()
    check("增量入库提示报最新那天的未就绪日期（不是最老）",
          ("2026-12-11 当日数据尚未生成" in dpage.lb_hint.text(),
           "2026-12-10 当日数据尚未生成" in dpage.lb_hint.text()), (True, False))

    # 场景 6（QA F2）：`daily_missing_basic(days)` 只扫给定区间，且结果只含给定天数。
    # 为什么要这条：全量对账在 394 万行库上是 1.4 s（冷 1.9 s），【增量入库】只补
    # 1~3 天却付这个账，就是"点一下要等一秒"。收窄后 5~11 ms。但收窄必须**不改
    # 语义** —— 区间比清单宽的部分（这里是 12-08）和区间外的天（11-20）都不能混进来。
    tmp_half = _tmp("selfcheck_half.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_half + ext):
            os.remove(tmp_half + ext)
    shf = store_mod.RatingStore(tmp_half)
    shf.ensure_schema()
    # 三天都是"日线入库了（has_basic=1）、fact_ts_daily 没写" = 半完成日。
    # 刻意**不调** save_ts_daily —— 半完成日的定义就是这样来的。
    for _d in ("2026-11-20", "2026-12-08", "2026-12-10"):
        shf.save_daily(_d, [daily_of(_d, "600519", 1500.0, 1.0, mv=1e6)], suspended=[])
    check("对账收窄·全量仍返回全部半完成日",
          shf.daily_missing_basic(),
          ["2026-11-20", "2026-12-08", "2026-12-10"])
    check("对账收窄·只扫区间且结果只含给定天",
          shf.daily_missing_basic(["2026-12-10"]), ["2026-12-10"])
    # 真正的"过滤"场景：清单首尾跨 11-20 ~ 12-10，区间里夹着的 12-08 不在清单 → 必须滤掉。
    # 不滤的话【增量入库】会把 want 之外的半完成日也塞进 todo，多打无关请求。
    check("对账收窄·区间比清单宽时，区间内的清单外天数被过滤掉",
          shf.daily_missing_basic(["2026-11-20", "2026-12-10"]),
          ["2026-11-20", "2026-12-10"])

    # 场景 7（QA F4）：日历没覆盖到今天时**不能报「已是最新」**。
    # 假绿场景：库尾就是今天（gap 为空）但 `dim_trade_cal` 上界早于今天 —— 此时
    # "今天开不开市"根本无从判断，只能说日历不够长。刻意**不自动联网**补日历：
    # 这个按钮承诺 0 请求，悄悄发请求会破坏它。
    tmp_cal = _tmp("selfcheck_calcov.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_cal + ext):
            os.remove(tmp_cal + ext)
    scal = store_mod.RatingStore(tmp_cal)
    scal.ensure_schema()
    _today = today_iso()
    scal.save_daily(_today, [daily_of(_today, "600519", 1500.0, 1.0)], suspended=[])
    with scal._conn() as ccal:
        with ccal:
            # 上界取一个**永远早于今天**的固定日期：不依赖系统时钟的细节。
            ccal.execute("INSERT OR REPLACE INTO dim_trade_cal "
                         "(cal_date,is_open,exchange) VALUES (?,1,'SSE')",
                         ("2020-01-02",))
    _real_get = daily_page_mod.get_store
    # 安全网：把 `_run_worker` 换成记录器。万一防线失效（分支写错），这里也**不会**
    # 真的启动 worker 去发联网请求 —— 测试绝不能因为断言失败而漏出真实 HTTP 调用。
    _real_run_worker = dpage._run_worker
    _started: list = []
    daily_page_mod.get_store = lambda: scal
    dpage._run_worker = lambda w, d, f=None: _started.append(w)
    try:
        dpage.run_incremental()
        app.processEvents()
        _cal_hint = dpage.lb_hint.text()
        _cal_busy = dpage._busy
    finally:
        daily_page_mod.get_store = _real_get
        dpage._run_worker = _real_run_worker
    check("日历未覆盖今天时不报「已最新」（指向数据体检，且 0 请求不起 worker）",
          ("本地交易日历止于" in _cal_hint, "已是最新" in _cal_hint,
           _started, _cal_busy), (True, False, [], False))

    # 反向保护（防过度收紧）：日历**已覆盖今天**时必须恢复老行为「已最新 · 0 请求」。
    # 没有这条，一个 `if hi < today` 写成 `if hi <= today` 之类的笔误会让每个正常的
    # 日常点击都变成"去点数据体检"，而上面那条断言照样 PASS。
    with scal._conn() as ccal2:
        with ccal2:
            ccal2.execute("INSERT OR REPLACE INTO dim_trade_cal "
                          "(cal_date,is_open,exchange) VALUES (?,1,'SSE')", (_today,))
    _started2: list = []
    daily_page_mod.get_store = lambda: scal
    dpage._run_worker = lambda w, d, f=None: _started2.append(w)
    try:
        dpage.run_incremental()
        app.processEvents()
        _ok_hint = dpage.lb_hint.text()
    finally:
        daily_page_mod.get_store = _real_get
        dpage._run_worker = _real_run_worker
    check("日历已覆盖今天时仍报「已最新」（0 请求、不起 worker）",
          ("已是最新" in _ok_hint, "本地交易日历止于" in _ok_hint, _started2),
          (True, False, []))

    for _p in (tmp_gap, tmp_gap0, tmp_gap4, tmp_inc, tmp_half, tmp_cal):
        for ext in ("", "-wal", "-shm"):
            if os.path.exists(_p + ext):
                os.remove(_p + ext)

    # ---- 定向补缺：体检清单 → 强制重取，不再问台账 ----
    # 为什么必须单测：常规 `_need()` 会把"台账完整但行数不对"的天跳过，而体检是按
    # 事实表判的 —— 两条路径判据不同，不测就发现不了"点了补缺、0 请求 0 变化"。
    tmp_rep = _tmp("selfcheck_repair.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_rep + ext):
            os.remove(tmp_rep + ext)
    srp = store_mod.RatingStore(tmp_rep)
    srp.ensure_schema()
    with srp._conn() as crp:
        with crp:   # `_conn()` 只管开关连接，写操作要自己 commit
            crp.executemany(
                "INSERT INTO dim_stock (code,name,exchange,first_seen,last_seen,active,"
                "list_date,delist_date,list_status) VALUES (?,?,?,?,?,?,?,?,?)",
                [("600519", "贵州茅台", "SH", "2026-11-01", "2026-11-20", 1,
                  "2020-01-01", "", "L"),
                 ("000001", "平安银行", "SZ", "2026-11-01", "2026-11-20", 1,
                  "2020-01-01", "", "L")],
            )
            # 体检的"应有行数"要先有交易日历（没有 open_days 就退化成按已有日期算）
            crp.executemany("INSERT INTO dim_trade_cal (cal_date,is_open) VALUES (?,1)",
                            [(f"2026-11-{d}",) for d in (16, 17, 18, 19)])

    def _rrow(day, code, close, f):
        """带涨跌停价的日线行：没有它台账 `has_limit=0`，会被判成"字段缺失"。"""
        return daily_of(day, code, close, f, mv=1e6,
                        up=close * 1.1, down=close * 0.9)

    srp.save_daily("2026-11-16", [_rrow("2026-11-16", "600519", 1500.0, 1.0)],
                   suspended=[])
    for _d, _f in (("2026-11-17", 2.2), ("2026-11-18", 3.0), ("2026-11-19", 4.0)):
        srp.save_daily(_d, [_rrow(_d, "600519", 1500.0, _f),
                            _rrow(_d, "000001", 12.0, _f)], suspended=[])
    for _d in ("2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19"):
        srp.save_ts_daily(_d, [TsRow(code="600519"), TsRow(code="000001")])
        srp.sync_adj_events(_d)
    _rep_led = srp.daily_ingest_map()
    check("补缺前 · 台账已完整（常规路径会跳过它）",
          (_rep_led["2026-11-16"]["has_limit"], _rep_led["2026-11-16"]["has_suspend"]),
          (1, 1))
    check("补缺前 · 体检判该日缺行",
          [(b["day"], b["flags"]) for b in srp.daily_health("2026-11-16", "2026-11-19")["bad"]],
          [("2026-11-16", ["缺行"])])
    # 单日口径必须与批量口径同源，否则补缺的"仍不符"判定会与体检互相矛盾
    check("单日应有行数与体检口径一致",
          (srp.expected_rows("2026-11-16"),
           {c["day"]: c["expect"]
            for c in srp.daily_completeness("2026-11-16", "2026-11-19")}["2026-11-16"]),
          (2, 2))

    class _RepairClient:
        def __init__(self, n16=2):
            self.calls = 0
            self.days = []
            self.n16 = n16

        def fetch_all(self, day):
            self.calls += 5
            self.days.append(day)
            f = {"2026-11-16": 2.0, "2026-11-18": 3.5}.get(day, 1.0)
            rows = [_rrow(day, "600519", 1500.0, f)]
            if not (day == "2026-11-16" and self.n16 == 1):
                rows.append(_rrow(day, "000001", 12.0, f))
            return MarketDay(trade_date=day, calls=5, cost_s=0.1, rows=rows,
                             suspended=[], basic_rows=[])

    _prev_inst = store_mod._INSTANCE
    store_mod._INSTANCE = srp          # worker 里 get_store() 必须拿到这个临时库
    rc = _RepairClient()
    daily_page_mod.DailyClient = lambda: rc
    try:
        rw = daily_page_mod.BatchIngestWorker(0, days=["2026-11-16", "2026-11-18"],
                                             force=True)
        rbox: list[dict] = []
        rw.done.connect(rbox.append)
        rw.run()
    finally:
        daily_page_mod.DailyClient = real_dclient
    rinfo = rbox[0]
    check("补缺模式标记", rinfo["mode"], "repair")
    check("补缺从新到旧", rc.days, ["2026-11-18", "2026-11-16"])
    # 只打 2×5：既不同步主数据（3 请求）也不查交易日历（1 请求）
    check("补缺只打 5 请求/天", rinfo["calls"], 10)
    check("补缺仍不同步主数据",
          (rinfo["basic"].get("skipped"), rinfo["basic"].get("reason")),
          (True, "定向补缺不同步主数据"))
    check("台账完整的天也被强制重取", rinfo["filled"], ["2026-11-18", "2026-11-16"])
    check("补缺后与应有行数一致", rinfo["mismatch"], [])
    # 稀疏清单的关键：11-16 被补后，**11-17** 的前一日因子变了，必须重推
    check("稀疏补缺 · 被补日的后一天重推除权",
          round(srp.adj_events_on("2026-11-17")["600519"], 4), round(2.2 / 2.0, 4))
    check("稀疏补缺 · 清单末尾的后一天也重推",
          round(srp.adj_events_on("2026-11-19")["600519"], 4), round(4.0 / 3.5, 4))
    dpage._report_repair(rinfo, 12.0)
    app.processEvents()
    check("补缺提示用补缺口径", "补缺完成" in dpage.lb_hint.text(), True)

    rc2 = _RepairClient(n16=1)
    daily_page_mod.DailyClient = lambda: rc2
    try:
        rw2 = daily_page_mod.BatchIngestWorker(0, days=["2026-11-16"], force=True)
        rbox2: list[dict] = []
        rw2.done.connect(rbox2.append)
        rw2.run()
    finally:
        daily_page_mod.DailyClient = real_dclient
        store_mod._INSTANCE = _prev_inst
    check("重取后仍不符被识别",
          [(m["day"], m["diff"]) for m in rbox2[0]["mismatch"]],
          [("2026-11-16", -1)])
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_rep + ext):
            os.remove(tmp_rep + ext)


    # 清库必须包含新表（漏登记会让「清除数据」后页面还读得到旧行）
    dcleared = st.clear_all()
    check("清库含日线行", dcleared["removed_daily"] > 0, True)
    check("清库含日线台账", dcleared["removed_daily_days"] > 0, True)
    check("清库后无日线", st.daily_dates(), [])
    check("清库后台账为空", st.daily_ingest_map(), {})
    check("清库后日线表结构仍在", st.daily_dates(limit=1), [])

    # ---- clear_daily：只清日线两张表，**不动**每日指标 ----
    # 上面 clear_all 把所有表都清了，这里重造一小批，专测 clear_daily 的**范围**：
    # 按钮长在「历史日线」页上，就不能顺手把每日指标和评分一起清掉（不可撤销）。
    st.save_daily("2026-11-19", [daily_of("2026-11-19", "600519", 1460.0, 9.1, 185000000.0),
                                 daily_of("2026-11-19", "000001", 12.0)])
    st.save_daily("2026-11-18", [daily_of("2026-11-18", "600519", 1450.0, 9.1)])
    st.save_ts_daily("2026-11-19", trows[:2])
    check("重造日线两天", len(st.daily_dates()), 2)
    check("重造每日指标两行", len(st.read_ts_daily()["rows"]), 2)
    dclr = st.clear_daily()
    check("清日线返回行数", dclr["removed_rows"], 3)
    check("清日线返回天数", dclr["removed_days"], 2)
    check("清日线后事实表空", st.daily_dates(), [])
    check("清日线后台账空", st.daily_ingest_map(), {})
    check("清日线后按股也查不到", st.read_daily("600519"), [])
    check("清日线不动每日指标行数", len(st.read_ts_daily()["rows"]), 2)
    check("清日线后每日指标仍在库", st.has_ts_daily(), True)
    check("清日线后 has_daily 为假", st.has_daily("2026-11-19"), False)
    check("重复清日线返回 0", st.clear_daily(), {"removed_rows": 0, "removed_days": 0})

    # 清日线 worker 走真 store（临时库）：它是按钮背后真正执行 DELETE 的东西
    st.save_daily("2026-11-19", [daily_of("2026-11-19", "600519", 1460.0)])
    cbox: list[dict] = []
    cworker = daily_page_mod.ClearDailyWorker()
    cworker.done.connect(cbox.append)
    cworker.run()
    check("清日线 worker 返回行数", cbox[0]["removed_rows"], 1)
    check("清日线 worker 后台账空", st.daily_ingest_map(), {})
    check("清日线 worker 后库里查不到", st.read_daily("600519"), [])

    # ---- clear_rating：只清评分两张表，**不动**日线 / 指标 / 主数据 ----
    # 2026-12-14 实测（logs/app.log）：评分页的【清除数据】当时复用全库清空，一次删掉
    # 10451 行评分之外还有 3967256 行每日指标 + 3935351 行日线（726 天）。
    # 按钮长在哪一页就只能清那一页的表 —— 这一组断言守的就是这条**范围边界**。
    tmp_cr = _tmp("selfcheck_clearrating.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_cr + ext):
            os.remove(tmp_cr + ext)
    scr = store_mod.RatingStore(tmp_cr)

    def _cnt(dbp, sql: str) -> int:
        """独立连接直接数行（只读）：绕过 store 的封装，验的是库里真实的剩余行。"""
        conn = sqlite3.connect(dbp)
        try:
            return int(conn.execute(sql).fetchone()[0])
        finally:
            conn.close()

    class _BasicRow:
        """假的主数据行：`sync_stock_basic` 只按属性取，不做类型检查。"""

        def __init__(self, code: str, name: str, exchange: str, list_date: str = "",
                     delist_date: str = "", list_status: str = "L") -> None:
            self.code = code
            self.name = name
            self.exchange = exchange
            self.list_date = list_date
            self.delist_date = delist_date
            self.list_status = list_status

    # 造齐全：2 行评分 + 1 份快照 + 1 天日线 + 1 天指标 + 主数据与同步时间
    cr_rows = [
        RankRow("600519", "贵州茅台", "SH", 8.0, 8, 8, 8, 8, 8, "1", "白酒Ⅱ", "340500"),
        RankRow("000001", "平安银行", "SZ", 6.0, 6, 6, 6, 6, 6, "0", "银行", "480100"),
    ]
    sw.annotate(cr_rows)
    scr.save_snapshot(cr_rows, "2026-12-14 15:00:00", 1.0, *sw.annotate(cr_rows),
                      dim_l2=sw.catalog())
    scr.save_daily("2026-12-14", [daily_of("2026-12-14", "600519", 1460.0)])
    scr.save_ts_daily("2026-12-14", trows[:2])
    scr.sync_stock_basic([_BasicRow("600000", "浦发银行", "SH", "1999-11-10")],
                         synced_at="2026-12-14 09:00:00")

    _d0 = _cnt(tmp_cr, "SELECT COUNT(*) FROM fact_daily")
    _t0 = _cnt(tmp_cr, "SELECT COUNT(*) FROM fact_ts_daily")
    _s0 = _cnt(tmp_cr, "SELECT COUNT(*) FROM dim_stock")
    _l20 = _cnt(tmp_cr, "SELECT COUNT(*) FROM dim_sw_l2")
    _meta0 = scr.stock_basic_at()
    check("清评分前 · 评分已入库", scr.stats()["facts"], 2)
    check("清评分前 · 日线在库", _d0, 1)
    check("清评分前 · 每日指标在库", _t0, 2)
    check("清评分前 · 主数据在库", _s0 >= 2, True)
    check("清评分前 · 主数据同步时间有值", _meta0 != "", True)

    crres = scr.clear_rating()
    check("清评分返回评分行数", crres["removed_facts"], 2)
    check("清评分返回快照份数", crres["removed_snapshots"], 1)
    check("清评分后 · 事实表空", scr.stats()["facts"], 0)
    check("清评分后 · 快照表空", scr.has_snapshot(), False)
    # 核心：范围隔离。日线/指标/主数据/申万维表一行都不能少
    check("清评分不动日线行数", _cnt(tmp_cr, "SELECT COUNT(*) FROM fact_daily"), _d0)
    check("清评分不动每日指标行数",
          _cnt(tmp_cr, "SELECT COUNT(*) FROM fact_ts_daily"), _t0)
    check("清评分不动股票主数据行数",
          _cnt(tmp_cr, "SELECT COUNT(*) FROM dim_stock"), _s0)
    check("清评分不动申万维表行数",
          _cnt(tmp_cr, "SELECT COUNT(*) FROM dim_sw_l2"), _l20)
    check("清评分不动主数据同步时间", scr.stock_basic_at(), _meta0)
    # snap 清了之后 `MAX(snap_date)` 取不到，读库直接早退 —— 不会走到 JOIN dim_stock
    check("清评分后读库返回空快照",
          scr.read_latest_snapshot(), {"snap_date": "", "fetched_at": "", "rows": []})
    check("重复清评分返回 0", scr.clear_rating(),
          {"removed_facts": 0, "removed_snapshots": 0})


    # 10.x) 名称回退（申万快照收录不到的代码）+ 映射状态标签
    # 申万映射表是**在市快照**：快照后上市的新股与已退市股都不在里面，
    # 名称会空成 `—`（实测 2026-12-08 横截面 5579 行里 301661、920319 两行）。
    # dim_stock 由 stock_basic 每日同步，是权威名称源，也是筛选页取名的口径。
    # 别名导入：本函数上文已有一批 `DailyRow(...)` 调用，直接 `import DailyRow`
    # 会让那个名字变成局部变量，前面的引用全部 UnboundLocalError。
    from core.daily import DailyRow as _DRow
    from core.daily import patch_names as _patch_names

    _nr = [_DRow(code="301661"), _DRow(code="920319"),
           _DRow(code="000004", name="国华退")]
    _filled = _patch_names(_nr, {"301661": "C猎奇", "920319": "天广实"})
    check("名称回退·只补缺名的行", _filled, 2)
    check("名称回退·新股补到名称", (_nr[0].name, _nr[1].name), ("C猎奇", "天广实"))
    check("名称回退·不覆盖已有名称", _nr[2].name, "国华退")
    check("名称回退·映射也没有就留空", _patch_names([_DRow(code="300114")], {}), 0)

    from core.swmap import get_map as _get_map

    _mp = _get_map()
    check("日线页·映射状态显示快照只数", str(_mp.rows) in dpage.lb_map.text(), True)
    check("日线页·映射状态着色与过期一致", dpage.lb_map.objectName(),
          "warnHint" if (_mp.is_stale() or not _mp.rows) else "hint")
    check("日线页·映射状态 tooltip 说明同源", "同源" in dpage.lb_map.toolTip(), True)
    check("日线页·映射状态就地挂在提示行右侧",
          dpage.lb_map.parent() is dpage.lb_hint.parent(), True)
    _click_ok = True
    try:
        dpage.lb_map.clicked.emit()      # 单页运行没有主窗口：必须只提示、不抛异常
    except Exception:                    # noqa: BLE001
        _click_ok = False
    check("日线页·无主窗口时点击不崩", _click_ok, True)
    _dpan = dpage.lb_hint.parent()
    app.processEvents()
    _base_w = _dpan.minimumSizeHint().width()
    _keep = dpage.lb_map.text()
    dpage.lb_map.setText("映射 5581 只 · 2026-12-06 · 已 999 天未更新 · 二级命中 5000/9999")
    app.processEvents()
    check("日线页·状态文案不顶宽面板", _dpan.minimumSizeHint().width(), _base_w)
    dpage.lb_map.setText(_keep)
    dpage.deleteLater()

    # 状态栏 label：同一套四段式，两个页面用各自的名词
    win.status.set_page_state({"label": "交易日", "snap_at": "11-16", "rows": 6,
                               "hits": 2, "criteria": "大盘"})
    check("状态栏交易日标签", win.status.snap.text().startswith("交易日 11-16"), True)
    win.status.set_page_state({"label": "交易日", "rows": 0})
    check("状态栏无数据标签", win.status.snap.text(), "无交易日")
    win.status.set_page_state({"snap_at": "11-16 14:20", "rows": 7, "hits": 0, "criteria": ""})
    check("默认标签仍是快照", win.status.snap.text().startswith("快照 11-16"), True)
    win.status.set_page_state({"label": "日线", "unit": "行", "snap_at": "2026-11-19",
                               "rows": 243, "hits": 0, "criteria": ""})
    check("状态栏日线用行作量词", win.status.snap.text(), "日线 2026-11-19 · 243 行")
    win.status.set_page_state({"label": "日线", "unit": "行", "rows": 0})
    check("状态栏无日线文案", win.status.snap.text(), "无日线")

    # 11.5) 十大股东（docs/33）：数据层 + 单股视图 + 跨股视图 + 明细弹窗 + 手工合并
    #      全离线（fake poster）、独立临时库、冻结 now_fn 让季末窗口不随系统日期漂移。
    from core import report_period as _t10rp  # noqa: E402

    _t10q = ["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31"]
    _t10ann = {e: _t10rp.add_days(e, 30).replace("-", "") for e in _t10q}

    def t10_row(ts, end, name, amt, typ="机构"):
        return [ts, _t10ann.get(end) or _t10rp.add_days(end, 30).replace("-", ""),
                end.replace("-", ""), name, amt, 1.0, 0.5, 0.0, typ]

    def t10_payload(items):
        return {"code": 0, "data": {"fields": list(top10_mod.TOP10_FIELDS), "items": items}}

    t10_items = []
    for _e in _t10q:
        if _e == "2026-09-30":
            _r519 = [("股东1", 12000000, "机构"), ("股东2", 9000000, "机构"), ("股东3", 9000000, "机构"),
                     ("股东4", 8000000, "机构"), ("股东5", 7000000, "机构"), ("股东6", 6000000, "机构"),
                     ("股东7", 5000000, "机构"), ("股东8", 3000000, "机构"), ("新进股东", 4000000, "自然人"),
                     ("股东10", 1000000, "机构")]
            _r600 = [("股东1", 6000000, "机构"), ("地方国企", 1000000, "国资局"), ("新人", 500000, "自然人")]
        else:
            _r519 = [(f"股东{i}", 10000000 - i * 1000, "机构") for i in range(1, 11)]
            _r600 = [("股东1", 5000000, "机构"), ("退出股东", 2000000, "机构"), ("地方国企", 1000000, "国资局")]
        for _n, _a, _t in _r519:
            t10_items.append(t10_row("600519.SH", _e, _n, _a, _t))
        for _n, _a, _t in _r600:
            t10_items.append(t10_row("600000.SH", _e, _n, _a, _t))
        _r817 = [(n, 50000000 - i * 1000000, "机构") for i, n in enumerate("甲乙丙丁戊己庚辛壬癸")]
        _r817 += [("重复人", 8000000, "自然人"), ("重复人", 3000000, "自然人"), ("张戈", 10050000, "自然人")]
        for _n, _a, _t in _r817:
            t10_items.append(t10_row("600817.SH", _e, _n, _a, _t))

    t10_calls = []

    def t10_poster(api, params):
        t10_calls.append((api, dict(params)))
        _ts = params.get("ts_code", "")
        return t10_payload([x for x in t10_items if x[0] == _ts])

    t10db = _tmp("selfcheck_top10.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(t10db + _ext):
            os.remove(t10db + _ext)
    t10store = top10_mod.Top10Store(t10db, now_fn=lambda: "2026-12-18 10:00:00")
    t10store.ensure_schema()
    with contextlib.closing(sqlite3.connect(t10db)) as _c:
        _t10tabs = {r[0] for r in _c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        _t10idx = [r[0] for r in _c.execute("SELECT name FROM sqlite_master WHERE type='index'")]
    check("十大股东·6 张表齐备",
          {"raw_top10_holder", "top10_board", "cur_top10_holder", "top10_period_stat",
           "top10_ingest_run", "top10_manual_merge"} <= _t10tabs, True)
    check("十大股东·索引 7 个",
          len([i for i in _t10idx if "top10" in i and not i.startswith("sqlite_autoindex")]), 7)
    check("十大股东·复用报告期表", "dim_report_period" in _t10tabs, True)
    check("十大股东·默认口径", top10_mod.DATASET_FLOATHOLDERS, "floatholders")
    check("十大股东·接口名", top10_mod.API_NAMES[top10_mod.DATASET_HOLDERS], "top10_holders")
    check("十大股东·默认窗口 4 期",
          (top10_mod.STOCK_QUARTERS_DEFAULT, top10_mod.STOCK_WINDOW_RECENT), (4, "近 4 期"))
    check("十大股东·全部历史起点", top10_mod.HISTORY_START, "19900101")
    check("十大股东·状态集", list(top10_mod.CHANGE_STATES),
          ["新进前十", "增持", "减持", "不变", "退出前十", "未对比"])
    check("十大股东·代码补后缀", top10_mod.normalize_ts_code("600519"), "600519.SH")
    check("十大股东·深市补后缀", top10_mod.normalize_ts_code("000001"), "000001.SZ")
    _t10rej = 0
    for _bad in ("830799.BJ", "830799", "600519.XX", "abc"):
        try:
            top10_mod.normalize_ts_code(_bad)
        except top10_mod.Top10Error:
            _t10rej += 1
    check("十大股东·北交所/非法代码拒绝", _t10rej, 4)
    check("十大股东·季末判定",
          (top10_mod.is_quarter_end("2026-09-30"), top10_mod.is_quarter_end("2025-11-05")),
          (True, False))

    # ---- 入库：近 4 期 × 3 只（幂等）----
    t10r519 = t10store.ingest_stock("floatholders", "600519", quarters=4, poster=t10_poster)
    check("十大股东·600519 新增 40 行", t10r519.rows_new, 40)
    check("十大股东·600519 覆盖 4 期", (t10r519.boards, len(t10r519.periods)), (4, 4))
    check("十大股东·600519 窗口文案", t10r519.window, "近 4 期")
    check("十大股东·默认走流通股东接口", t10_calls[-1][0], "top10_floatholders")
    check("十大股东·区间起点=4 季前", t10_calls[-1][1]["start_date"], "20251231")
    check("十大股东·区间终点=基准日", t10_calls[-1][1]["end_date"], "20261218")
    t10r519b = t10store.ingest_stock("floatholders", "600519", quarters=4, poster=t10_poster)
    check("十大股东·重复拉取不新增", t10r519b.rows_new, 0)
    check("十大股东·重复拉取只刷新", t10r519b.rows_refreshed, 40)
    check("十大股东·重复拉取榜单不变", t10r519b.boards_changed, 0)
    t10r600 = t10store.ingest_stock("floatholders", "600000.SH", quarters=4, poster=t10_poster)
    check("十大股东·600000 入库 12 行", (t10r600.rows_new, t10r600.boards), (12, 4))
    t10r817 = t10store.ingest_stock("floatholders", "600817.SH", quarters=4, poster=t10_poster)
    check("十大股东·600817 入库 52 行", (t10r817.rows_new, t10r817.boards), (52, 4))
    t10sp = t10store.stock_periods("floatholders", "600519.SH")
    check("十大股东·单股期次 4 期", [b.end_date for b in t10sp], _t10q)
    check("十大股东·榜单头信息",
          (t10sp[0].board_size, t10sp[0].ann_date, t10sp[0].versions), (10, "2026-10-30", 1))
    t10cov = t10store.list_periods("floatholders")
    check("十大股东·期次覆盖 4 期", [p.end_date for p in t10cov], _t10q)
    check("十大股东·覆盖统计·上榜只数", (t10cov[0].boards, t10cov[0].shsz_stocks), (3, 3))
    check("十大股东·未回填不算全市场", t10cov[0].is_full_market(5582), False)
    check("十大股东·覆盖标签", (t10cov[0].kind, t10cov[0].kind_label), ("Q3", "三季报"))
    check("十大股东·默认期次对", t10store.latest_pair("floatholders"), ("2026-09-30", "2026-06-30"))
    check("十大股东·沪深股票池 > 5000", t10store.universe_shsz() > 5000, True)

    # ---- 全部历史 + 口径隔离 + 异常 ----
    t10r_all = t10store.ingest_stock("floatholders", "600519", quarters=None, poster=t10_poster)
    check("十大股东·全部历史起点 19900101", t10_calls[-1][1]["start_date"], "19900101")
    check("十大股东·全部历史窗口文案", t10r_all.window, "全部历史")
    check("十大股东·全部历史刷新不新增",
          (t10r_all.rows_new, t10r_all.rows_refreshed), (0, 40))
    t10r_hold = t10store.ingest_stock("holders", "600519", quarters=4, poster=t10_poster)
    check("十大股东·十大股东口径走另一接口", t10_calls[-1][0], "top10_holders")
    check("十大股东·两口径独立入库", t10r_hold.rows_new, 40)
    check("十大股东·两口径各自成榜",
          (len(t10store.stock_periods("floatholders", "600519.SH")),
           len(t10store.stock_periods("holders", "600519.SH"))), (4, 4))
    _t10err = ""
    try:
        t10store.ingest_stock("bogus", "600519", quarters=4, poster=t10_poster)
    except top10_mod.Top10Error as _exc:
        _t10err = str(_exc)
    check("十大股东·未知口径拒绝", "未知口径" in _t10err, True)
    _t10badsig = t10store.board("floatholders", "600519.SH", "2026-09-30").signature

    def t10_bad_poster(api, params):
        raise top10_mod.Top10Error("boom")

    _t10raised = ""
    try:
        t10store.ingest_stock("floatholders", "600519", quarters=4, poster=t10_bad_poster)
    except top10_mod.Top10Error as _exc:
        _t10raised = str(_exc)
    check("十大股东·拉取异常抛 Top10Error", "boom" in _t10raised, True)
    check("十大股东·失败不动旧榜单",
          t10store.board("floatholders", "600519.SH", "2026-09-30").signature, _t10badsig)
    _t10run = t10store.runs(1)[0]
    check("十大股东·失败批次状态", (_t10run.status, "boom" in _t10run.error), ("failed", True))

    # ---- 纯函数：去重 / 规范排序 / 并列 / 同名 / 签名 ----
    _t10raw = [
        top10_mod.RawTop10Row("floatholders", "600000.SH", "2026-09-30", "20261030", "丙", "机构", 100.0, 1.0, 0.5, 0.0),
        top10_mod.RawTop10Row("floatholders", "600000.SH", "2026-09-30", "20261030", "甲", "机构", 300.0, 3.0, 1.0, -5.0),
        top10_mod.RawTop10Row("floatholders", "600000.SH", "2026-09-30", "20261030", "乙", "机构", 100.0, 2.0, 0.8, 0.0),
        top10_mod.RawTop10Row("floatholders", "600000.SH", "2026-09-30", "20261030", "丙", "机构", 100.0, 1.0, 0.5, 0.0),
        top10_mod.RawTop10Row("floatholders", "600000.SH", "2026-09-30", "20261030", "乙", "机构", 90.0, 0.9, 0.4, 0.0),
        top10_mod.RawTop10Row("floatholders", "600000.SH", "2026-09-30", "20261030", "缺数", "机构", None, None, None, None),
    ]
    check("十大股东·9 字段全同去重", len(top10_mod.dedupe_rows(_t10raw)), 5)
    check("十大股东·按公告分组", len(top10_mod.group_announcements(_t10raw)), 1)
    _canon = top10_mod.canonical_board(_t10raw)
    check("十大股东·规范榜排序（额降序·同额按名·缺失垫底）",
          [r.holder_name for r in _canon], ["甲", "丙", "乙", "乙", "缺数"])
    check("十大股东·规范榜 seq", [r.seq for r in _canon], [1, 2, 3, 4, 5])
    check("十大股东·同额相邻标并列（丙乙）",
          [r.tie for r in _canon], [False, True, True, False, False])
    check("十大股东·同名行标 dup_name",
          [r.dup_name for r in _canon], [False, False, True, True, False])
    check("十大股东·并列组数", top10_mod.count_tie_groups(_canon), 1)
    check("十大股东·多公告取最新",
          top10_mod.pick_latest_announcement(_t10raw + [
              top10_mod.RawTop10Row("floatholders", "600000.SH", "2026-09-30", "20261105", "新人", "机构", 50.0),
          ])[0], "20261105")
    _t10sig_a = [top10_mod.Top10Row(1, "甲", "机构", 300.0, 1.0, 0.5, 0.0),
                 top10_mod.Top10Row(2, "乙", "机构", 100.0, 1.0, 0.5, 0.0)]
    _t10sig_b = [top10_mod.Top10Row(1, "甲", "机构", 300.0, 1.0, 0.5, 0.0),
                 top10_mod.Top10Row(2, "乙", "机构", 101.0, 1.0, 0.5, 0.0)]
    check("十大股东·签名长度 16", len(top10_mod.board_signature(_t10sig_a)), 16)
    check("十大股东·签名对行内容敏感",
          top10_mod.board_signature(_t10sig_a) != top10_mod.board_signature(_t10sig_b), True)
    check("十大股东·空榜签名稳定", top10_mod.board_signature([]), top10_mod.board_signature([]))

    # ---- 纯函数：两期对比 / 同名合计 / 手工合并折叠 / 跨股聚合 ----
    def t10_mkboard(rows, end="2026-09-30", ann="20261030"):
        return top10_mod.StockBoard(
            dataset="floatholders", ts_code="600000.SH", end_date=end, ann_date=ann,
            rows=tuple(rows),
        )

    _prev = t10_mkboard([
        top10_mod.Top10Row(1, "增持者", "机构", 100.0, 1.0, 0.5, 0.0),
        top10_mod.Top10Row(2, "减持者", "机构", 200.0, 1.0, 0.5, 0.0),
        top10_mod.Top10Row(3, "不变者", "机构", 300.0, 1.0, 0.5, 0.0),
        top10_mod.Top10Row(4, "退出者", "机构", 400.0, 1.0, 0.5, 0.0),
        top10_mod.Top10Row(5, "缺数者", "机构", None, None, None, None),
    ], end="2026-06-30", ann="20260830")
    _cur = t10_mkboard([
        top10_mod.Top10Row(1, "增持者", "机构", 110.0, 1.0, 0.5, 0.0),
        top10_mod.Top10Row(2, "减持者", "机构", 150.0, 1.0, 0.5, 0.0),
        top10_mod.Top10Row(3, "不变者", "机构", 300.0, 1.0, 0.5, 0.0),
        top10_mod.Top10Row(4, "新进者", "机构", 50.0, 1.0, 0.5, 0.0),
        top10_mod.Top10Row(5, "缺数者", "机构", 20.0, None, None, None),
        top10_mod.Top10Row(6, "无对比", "机构", 10.0, 1.0, 0.5, 0.0),
    ])
    _cmp = {r.holder_name: r for r in top10_mod.compare_boards(_cur, _prev)}
    check("十大股东·对比·增持", (_cmp["增持者"].change_state, _cmp["增持者"].change_amount), ("增持", 10.0))
    check("十大股东·对比·减持", (_cmp["减持者"].change_state, _cmp["减持者"].change_amount), ("减持", -50.0))
    check("十大股东·对比·不变", (_cmp["不变者"].change_state, _cmp["不变者"].change_amount), ("不变", 0.0))
    check("十大股东·对比·新进", (_cmp["新进者"].change_state, _cmp["新进者"].change_amount), ("新进前十", None))
    check("十大股东·对比·退出",
          (_cmp["退出者"].change_state, _cmp["退出者"].prev_amount, _cmp["退出者"].cur_amount),
          ("退出前十", 400.0, None))
    check("十大股东·对比·缺数不填 0",
          (_cmp["缺数者"].change_state, _cmp["缺数者"].change_amount), ("未对比", None))
    check("十大股东·对比·缺数备注", "比例缺失" in _cmp["缺数者"].note, True)
    _cmp_none = top10_mod.compare_boards(_cur, None)
    check("十大股东·无对比期全部未对比",
          (len(_cmp_none), all(r.change_state == "未对比" for r in _cmp_none),
           all(r.prev_amount is None for r in _cmp_none)), (6, True, True))
    _cmp_exit = top10_mod.compare_boards(None, _prev)
    check("十大股东·仅上期在榜算退出",
          (len(_cmp_exit), all(r.change_state == "退出前十" for r in _cmp_exit),
           all(r.cur_amount is None for r in _cmp_exit)), (5, True, True))
    # 同名合计：本期两行 60 + 40 vs 上期单行 90 → 增持 +10，两行各自保留且显示同一份判定
    _cur_dup = t10_mkboard([
        top10_mod.Top10Row(1, "同名", "机构", 60.0, 1.0, 0.5, 0.0, dup_name=True),
        top10_mod.Top10Row(2, "同名", "自然人", 40.0, 1.0, 0.5, 0.0, dup_name=True),
    ])
    _prev_dup = t10_mkboard([top10_mod.Top10Row(1, "同名", "机构", 90.0, 1.0, 0.5, 0.0)], end="2026-06-30")
    _cmp_dup = top10_mod.compare_boards(_cur_dup, _prev_dup)
    check("十大股东·同名合计比较（两行各显示同一判定）",
          (len(_cmp_dup), [r.change_state for r in _cmp_dup], [r.change_amount for r in _cmp_dup]),
          (2, ["增持", "增持"], [10.0, 10.0]))
    check("十大股东·未合并同名两行备注", [r.note for r in _cmp_dup], ["同名重复", "同名重复"])
    check("十大股东·compare_boards 回填 prev_rank（同名合并行同取上期名次）",
          [r.prev_rank for r in _cmp_dup], [1, 1])
    _folded = top10_mod.merge_board_rows(_cur_dup.rows, {"同名"})
    check("十大股东·手工合并折叠为一行",
          (len(_folded), _folded[0].hold_amount, _folded[0].merged_rows, _folded[0].holder_type),
          (1, 100.0, 2, "机构"))
    check("十大股东·合并行不再标 dup_name/并列", (_folded[0].dup_name, _folded[0].tie), (False, False))
    check("十大股东·合并行重排名次 1..N", [r.rank_no for r in _folded], [1])
    _cur_dup_merged = t10_mkboard(_folded)
    _cmp_merged = top10_mod.compare_boards(_cur_dup_merged, _prev_dup)
    check("十大股东·合并后对比为一行",
          (len(_cmp_merged), _cmp_merged[0].change_state, "手工合并（2 行）" in _cmp_merged[0].note),
          (1, "增持", True))
    _holders_cur = {
        "甲": {"600001.SH": top10_mod.HolderStock(100.0, "机构"),
               "600002.SH": top10_mod.HolderStock(200.0, "机构"),
               "600003.SH": top10_mod.HolderStock(300.0, "机构")},
        "乙": {"600001.SH": top10_mod.HolderStock(50.0, "自然人"),
               "600004.SH": top10_mod.HolderStock(10.0, "自然人")},
    }
    _holders_prev = {
        "甲": {"600001.SH": top10_mod.HolderStock(80.0, "机构"),
               "600002.SH": top10_mod.HolderStock(220.0, "机构"),
               "600005.SH": top10_mod.HolderStock(10.0, "机构")},
        "乙": {"600001.SH": top10_mod.HolderStock(50.0, "自然人")},
        "退出人": {"600001.SH": top10_mod.HolderStock(5.0, "机构")},
    }
    _aggp = {r.holder_name: r for r in top10_mod.aggregate_holders(
        _holders_cur, _holders_prev, {"600001.SH", "600002.SH"})}
    check("十大股东·聚合·甲只数与合计",
          (_aggp["甲"].stock_count, _aggp["甲"].total_amount), (3, 600.0))
    check("十大股东·聚合·甲变动只数",
          (_aggp["甲"].new_count, _aggp["甲"].add_count, _aggp["甲"].cut_count, _aggp["甲"].exit_count),
          (0, 1, 1, 0))
    check("十大股东·聚合·甲可比变动为 0（不可比 2 只不计）",
          (_aggp["甲"].total_change, _aggp["甲"].incomparable, "含不可比 2 只" in _aggp["甲"].note),
          (0.0, 2, True))
    check("十大股东·聚合·乙无可比变动", (_aggp["乙"].total_change, _aggp["乙"].incomparable), (0.0, 1))
    check("十大股东·聚合·默认不含退出股东", "退出人" in _aggp, False)
    _aggpx = {r.holder_name: r for r in top10_mod.aggregate_holders(
        _holders_cur, _holders_prev, {"600001.SH", "600002.SH"}, include_exited=True)}
    _agg_ex = _aggpx.get("退出人")
    check("十大股东·聚合·含退出只",
          (_agg_ex is not None, _agg_ex.stock_count if _agg_ex else -1,
           _agg_ex.exit_count if _agg_ex else -1, bool(_agg_ex and _agg_ex.exited_only),
           _agg_ex.total_amount if _agg_ex else 1.0, "已退出" in (_agg_ex.note if _agg_ex else "")),
          (True, 0, 1, True, None, True))
    _agg_np = top10_mod.aggregate_holders(_holders_cur, {}, set())
    check("十大股东·聚合·无对比期四类只数全 0 且不标不可比",
          (all((r.new_count, r.add_count, r.cut_count, r.exit_count) == (0, 0, 0, 0) for r in _agg_np),
           all(r.total_change is None for r in _agg_np), all(r.incomparable == 0 for r in _agg_np)),
          (True, True, True))
    _parsed = top10_mod.parse_top10_items(
        [["600519.SH", "20261030", "20260930", "张三", 1000, 1.0, 0.5, 0, "自然人"],
         ["600519.SH", "20261030", "2025-11-05", "非季末", 900, 1.0, 0.5, 0, "自然人"],
         ["600519.SH", "20261030", "20260930", "  ", 800, 1.0, 0.5, 0, "自然人"],
         ["600519.SH", "", "20260930", "无公告", 700, 1.0, 0.5, 0, "自然人"]],
        top10_mod.TOP10_FIELDS, dataset="floatholders", default_ts_code="600519.SH")
    check("十大股东·解析丢弃缺关键字段行", [r.holder_name for r in _parsed], ["张三", "非季末"])
    check("十大股东·解析日期归 ISO", _parsed[0].end_date, "2026-09-30")
    check("十大股东·解析持股为数值", _parsed[0].hold_amount, 1000.0)

    # ---- 存储层：手工合并规则 + 聚合/明细/重建 ----
    t10st_600817 = t10store.board("floatholders", "600817.SH", "2026-09-30")
    check("十大股东·600817 同名 13 行",
          (len(t10st_600817.rows), t10st_600817.dup_names), (13, 2))
    check("十大股东·600817 张戈按金额排第 11",
          (t10st_600817.rows[10].holder_name, t10st_600817.rows[10].rank_no), ("张戈", 11))
    check("十大股东·600817 并列组数 0", t10st_600817.tie_groups, 0)
    _cmp817 = t10store.stock_compare_rows("floatholders", "600817.SH", "2026-09-30", "2026-06-30")
    _dup827 = [r for r in _cmp817 if r.holder_name == "重复人"]
    check("十大股东·未合并同名两行并列显示",
          (len(_dup827), [r.cur_amount for r in _dup827], all("同名重复" in r.note for r in _dup827)),
          (2, [11000000.0, 11000000.0], True))
    check("十大股东·合并规则·不存在的名拒绝",
          t10store.set_merge("floatholders", "600817.SH", "2026-09-30", "不存在"), False)
    check("十大股东·合并规则·登记成功",
          t10store.set_merge("floatholders", "600817.SH", "2026-09-30", "重复人"), True)
    _b817m = t10store.board("floatholders", "600817.SH", "2026-09-30")
    _m827 = [r for r in _b817m.rows if r.holder_name == "重复人"]
    check("十大股东·合并后 12 行",
          (len(_b817m.rows), len(_m827), _m827[0].merged_rows, _m827[0].hold_amount),
          (12, 1, 2, 11000000.0))
    check("十大股东·合并后重排名次 1..12", [r.rank_no for r in _b817m.rows], list(range(1, 13)))
    check("十大股东·合并后名次：张戈 12 / 重复人 11",
          ([r.rank_no for r in _b817m.rows if r.holder_name == "张戈"],
           [r.rank_no for r in _b817m.rows if r.holder_name == "重复人"]), ([12], [11]))
    with contextlib.closing(sqlite3.connect(t10db)) as _c:
        _cur817 = _c.execute(
            "SELECT COUNT(*) FROM cur_top10_holder WHERE ts_code='600817.SH' "
            "AND end_date='2026-09-30'").fetchone()[0]
        _raw817 = _c.execute(
            "SELECT COUNT(*) FROM raw_top10_holder WHERE ts_code='600817.SH'").fetchone()[0]
    check("十大股东·合并只改读取层（cur/raw 不删）", (_cur817, _raw817), (13, 52))
    _cmp817m = t10store.stock_compare_rows("floatholders", "600817.SH", "2026-09-30", "2026-06-30")
    _m827c = [r for r in _cmp817m if r.holder_name == "重复人"]
    check("十大股东·合并后对比备注",
          (len(_m827c), "手工合并（2 行）" in _m827c[0].note, _m827c[0].cur_amount),
          (1, True, 11000000.0))
    check("十大股东·合并规则·撤销成功",
          t10store.clear_merge("floatholders", "600817.SH", "2026-09-30", "重复人"), True)
    check("十大股东·撤销后恢复 13 行",
          len(t10store.board("floatholders", "600817.SH", "2026-09-30").rows), 13)
    check("十大股东·撤销不存在的规则返回 False",
          t10store.clear_merge("floatholders", "600817.SH", "2026-09-30", "重复人"), False)

    def t10_poster_817_new(api, params):
        _its = []
        for _i, _nm in enumerate("甲乙丙丁戊己庚辛壬癸"):
            _its.append(["600817.SH", "20261105", "20260930", _nm, 50000000 - _i * 1000000,
                         1.0, 0.5, 0.0, "机构"])
        _its.append(["600817.SH", "20261105", "20260930", "重复人", 8000000, 1.0, 0.5, 0.0, "自然人"])
        _its.append(["600817.SH", "20261105", "20260930", "重复人", 3000000, 1.0, 0.5, 0.0, "自然人"])
        _its.append(["600817.SH", "20261105", "20260930", "张戈", 10050000, 1.0, 0.5, 0.0, "自然人"])
        return t10_payload(_its)

    check("十大股东·新公告前重新登记合并规则",
          t10store.set_merge("floatholders", "600817.SH", "2026-09-30", "重复人"), True)
    t10r817n = t10store.ingest_stock("floatholders", "600817.SH", quarters=4, poster=t10_poster_817_new)
    _b817n = t10store.board("floatholders", "600817.SH", "2026-09-30")
    check("十大股东·新公告占 2 个版本",
          (_b817n.ann_date, _b817n.versions, _b817n.raw_rows), ("2026-11-05", 2, 26))
    check("十大股东·新公告后旧公告的合并规则不生效", len(_b817n.rows), 13)
    check("十大股东·新公告批量计算变更期数", t10r817n.boards_changed, 1)
    with contextlib.closing(sqlite3.connect(t10db)) as _c:
        _rule_n = _c.execute(
            "SELECT COUNT(*) FROM top10_manual_merge WHERE ts_code='600817.SH'").fetchone()[0]
    check("十大股东·旧公告合并规则仍留档", _rule_n, 1)
    check("十大股东·新旧公告 raw 都保留 26 行",
          t10store.board("floatholders", "600817.SH", "2026-09-30").raw_rows, 26)

    # 聚合（store 层）+ 缓存身份 + 明细
    t10ag = t10store.aggregate("floatholders", "2026-09-30", "2026-06-30")
    check("十大股东·跨股聚合口径数字",
          (t10ag.stocks_cur, t10ag.stocks_prev, t10ag.comparable_stocks, t10ag.only_cur_stocks),
          (3, 3, 3, 0))
    check("十大股东·聚合按缓存返回同一对象",
          t10store.aggregate("floatholders", "2026-09-30", "2026-06-30") is t10ag, True)
    t10store.invalidate()
    check("十大股东·清缓存后重建聚合对象",
          t10store.aggregate("floatholders", "2026-09-30", "2026-06-30") is t10ag, False)
    _detail1 = t10store.holder_detail("floatholders", "股东1", "2026-09-30", "2026-06-30")
    check("十大股东·明细命中 2 只",
          [d.ts_code for d in _detail1], ["600519.SH", "600000.SH"])
    _d_mt = [d for d in _detail1 if d.ts_code == "600519.SH"][0]
    check("十大股东·明细名称/行业来自申万映射",
          (_d_mt.code, _d_mt.name, _d_mt.l1_name, _d_mt.l2_name),
          ("600519", "贵州茅台", "食品饮料", "白酒Ⅱ"))
    check("十大股东·明细变动与对比一致",
          (_d_mt.state, _d_mt.cur_amount, _d_mt.prev_amount, _d_mt.change_amount),
          ("增持", 12000000.0, 9999000.0, 2001000.0))
    check("十大股东·明细另一只行业", [d.l1_name for d in _detail1 if d.code == "600000"], ["银行"])
    _detail_dup = t10store.holder_detail("floatholders", "重复人", "2026-09-30", "2026-06-30")
    check("十大股东·明细·同名重复提示",
          (len(_detail_dup), "同名重复" in _detail_dup[0].note, _detail_dup[0].cur_amount),
          (1, True, 11000000.0))
    _detail_np = t10store.holder_detail("floatholders", "重复人", "2026-09-30", None)
    check("十大股东·明细·无对比期全部未对比",
          (len(_detail_np), _detail_np[0].state, _detail_np[0].prev_amount), (1, "未对比", None))
    check("十大股东·明细·查无此人返回空",
          t10store.holder_detail("floatholders", "查无此人", "2026-09-30", "2026-06-30"), [])
    _rebuilt = t10store.rebuild_cur()
    with contextlib.closing(sqlite3.connect(t10db)) as _c:
        _cur519 = _c.execute(
            "SELECT COUNT(*) FROM cur_top10_holder WHERE ts_code='600519.SH' "
            "AND dataset='floatholders'").fetchone()[0]
        _cur_all = _c.execute("SELECT COUNT(*) FROM cur_top10_holder").fetchone()[0]
    check("十大股东·重建 cur 覆盖全部 (股,期)", _rebuilt, 16)
    check("十大股东·重建后 600519 四期 40 行", _cur519, 40)
    check("十大股东·重建后 cur 总行数（600519 40 + 600000 12 + 600817 52 + holders 40）", _cur_all, 144)

    # ---- 单股视图（Top10Page，直连临时库）----
    t10p = top10_page_mod.Top10Page(store=t10store)
    t10p._last_activate = 0.0
    check("十大股东页·初始视角为单股", t10p._view, "stock")
    check("十大股东页·单股 12 列", t10p.model.columnCount(), 12)
    check("十大股东页·单股列键", t10p.COL_KEYS, top10_page_mod.STOCK_COL_KEYS)
    check("十大股东页·单股列键顺序（排名/名次变化/名称/类型/本期/上期/变动/变动比例%/持股比例%/流通% /状态/备注）",
          tuple(t10p.COL_KEYS),
          ("rank", "rank_change", "holder_name", "holder_type", "cur_amount", "prev_amount",
           "change_amount", "change_pct", "hold_ratio", "hold_float_ratio",
           "change_state", "note"))
    check("十大股东页·单股列宽合计 1004 ≤ 面板内宽 1006",
          sum(t10p.table.columnWidth(i) for i in range(12)), 1004)
    check("十大股东页·单股初始档案条=未选股提示 / KPI 空 / 均可见",
          (t10p.lb_profile.text(), t10p.lb_kpi.text(),
           t10p.lb_profile.isHidden(), t10p.lb_kpi.isHidden()),
          (top10_page_mod.NO_STOCK_TEXT, "", False, False))
    check("十大股东页·初始空态提示", t10p.lb_hint.text(), top10_page_mod.NO_STOCK_TEXT)
    check("十大股东页·初始空态标题", t10p.lb_stat.text(), "本地暂无数据 · 等待拉取或读库")
    check("十大股东页·初始状态载荷",
          (t10p.status_payload()["label"], t10p.status_payload()["unit"],
           t10p.status_payload()["rows"], t10p.status_payload()["hits"],
           t10p.status_payload()["criteria"]), ("十大股东", "名", 0, 0, ""))

    # 股票选择框：输入文本实时过滤下拉（PopupCompletion + MatchContains）+ 右侧箭头明显化
    t10c = top10_page_mod.Top10Page(store=t10store)
    app.processEvents()
    _comp10 = t10c.cb_stock.completer()
    _arrow10 = t10c.lb_stock_arrow
    check("股票框·对象名/可编辑/占位提示",
          (t10c.cb_stock.objectName(), t10c.cb_stock.isEditable(),
           t10c.cb_stock.lineEdit().placeholderText()),
          ("stockPicker", True, "代码 / 名称 · 可筛选"))
    check("股票框·补全器（弹窗/子串匹配/忽略大小写/最多 12 行）",
          (_comp10.completionMode(), _comp10.filterMode(), _comp10.caseSensitivity(),
           _comp10.maxVisibleItems()),
          (QCompleter.PopupCompletion, Qt.MatchContains, Qt.CaseInsensitive, 12))
    check("股票框·样式与普通输入框区分（淡蓝底/常亮蓝边/输入区右侧让出 16px）",
          ("#f8fbff" in t10c.cb_stock.styleSheet(),
           "#a8c7fa" in t10c.cb_stock.styleSheet(),
           t10c.cb_stock.lineEdit().textMargins().right()),
          (True, True, 16))
    check("股票框·右侧箭头贴边且鼠标穿透",
          (_arrow10.parent() is t10c.cb_stock, _arrow10.text(),
           _arrow10.objectName(), _arrow10.testAttribute(Qt.WA_TransparentForMouseEvents),
           _arrow10.x(), _arrow10.width(), _arrow10.height() >= 18),
          (True, "▾", "stockPickerArrow", True,
           max(1, t10c.cb_stock.width() - 19), 18, True))
    check("股票框·输入子串匹配（茅台→唯一 / 600519→代码 / 银行→多只 / zzz→0）",
          (t10c._match_stock_text("茅台"), t10c._match_stock_text("600519"),
           t10c._match_stock_text("银行")[0], t10c._match_stock_text("银行")[1] > 1,
           t10c._match_stock_text("zzz")),
          (("600519", 1), ("600519", 1), "", True, ("", 0)))
    _n_bank10 = t10c._match_stock_text("银行")[1]
    _le10 = t10c.cb_stock.lineEdit()
    _le10.setText("银行")
    t10c._on_stock_changed()
    check("股票框·多只候选不误选且提示从下拉选",
          (t10c._ts_code, t10c.lb_hint.text()),
          ("", f"匹配到 {_n_bank10} 只 · 请从下拉候选里选择一只（↑↓ 回车）"))
    _le10.setText("zzz")
    t10c._on_stock_changed()
    check("股票框·无效输入提示（代码或名称）",
          (t10c._ts_code, t10c.lb_hint.text()),
          ("", "请输入正确代码或名称（如 600519 / 茅台）· 或从下拉选择"))
    _le10.setText("茅台")
    t10c._on_stock_changed()
    app.processEvents()
    check("股票框·唯一名称片段回车自动选中并同步下拉/加载",
          (t10c._ts_code, t10c.cb_stock.currentText(), t10c.cb_stock.currentIndex() >= 0,
           len(t10c._rows_all)),
          ("600519.SH", "600519 贵州茅台", True, 11))
    check("十大股东页·排序下拉 12 项且默认本期持股", (t10p.cb_sort.count(), t10p.cb_sort.currentData()),
          (12, "cur_amount"))
    check("十大股东页·默认筛选栈为单股", t10p.stack_filters.currentIndex(), 0)
    # S4 起回填有真实行为：两枚回填按钮只在跨股/多股出现（单股隐藏）；
    # 【报告期管理】三视角恒显（docs/45 P1-8）
    check("十大股东页·单股视角回填按钮隐藏 · 报告期管理可见",
          (t10p.btn_backfill_cur.isHidden(), t10p.btn_backfill_prev.isHidden(),
           t10p.btn_periods.isHidden()), (True, True, False))
    check("十大股东页·回填按钮 primary 样式", t10p.btn_backfill_cur.objectName(), "primary")
    check("十大股东页·口径下拉 2 项默认流通股东",
          (t10p.cb_dataset.count(), t10p.cb_dataset.currentData()), (2, "floatholders"))
    check("十大股东页·范围下拉默认近 4 期", t10p.cb_scope.currentText(), "近 4 期")
    check("十大股东页·变动状态下拉 7 项", t10p.cb_state.count(), 7)
    check("十大股东页·分页下拉 5 档", t10p.cb_page.count(), 5)
    check("十大股东页·股东类型初始仅全部", t10p.cb_type_stock.count(), 1)
    check("十大股东页·跨股勾选默认：≥2 只开 / 含退出关",
          (t10p.chk_min2.isChecked(), t10p.chk_exited.isChecked()), (True, False))
    # S4：回填按钮已有真实行为 —— 单股视角不提供回填（直接调也只会早退，不启后台任务、不改提示）；
    # 【报告期管理】点击会弹模态（dlg.exec() 会阻塞），自检不点它：对话框的行为在下面的
    # 「11.6) S4 回填」段直接构造 Top10PeriodDialog 实例验证。
    check("十大股东页·单股视角点回填不启动任务",
          (t10p._on_backfill_clicked("cur"), t10p._backfill, t10p._busy, t10p.lb_hint.text()),
          (None, None, False, top10_page_mod.NO_STOCK_TEXT))
    check("十大股东页·报告期管理入口（文案/提示/三视角可见）",
          (t10p.btn_periods.text(), "报告期" in t10p.btn_periods.toolTip(),
           t10p.btn_periods.isHidden()), ("报告期管理", True, False))

    # 选中 600519 → 默认 2026-09-30 vs 2026-06-30
    t10p.preset_code("600519.SH")
    app.processEvents()
    check("十大股东页·带入后当前股", t10p._ts_code, "600519.SH")
    check("十大股东页·默认期次对",
          (t10p._cur_end, t10p._prev_end, t10p.cb_cur.currentData(), t10p.cb_prev.currentData()),
          ("2026-09-30", "2026-06-30", "2026-09-30", "2026-06-30"))
    check("十大股东页·期次下拉选项", [t10p.cb_cur.itemText(i) for i in range(t10p.cb_cur.count())], _t10q)
    check("十大股东页·对比期不含本期",
          [t10p.cb_prev.itemData(i) for i in range(t10p.cb_prev.count())],
          ["", "2026-06-30", "2026-03-31", "2025-12-31"])
    check("十大股东页·两期对比 11 行（10 本期 + 1 退出）", len(t10p._rows_all), 11)
    check("十大股东页·统计：共 11 名",
          (t10p.lb_stat.text(), t10p.status_payload()["unit"], t10p.status_payload()["rows"]),
          ("共 11 名", "名", 11))
    check("十大股东页·统计栏文案", t10p.lb_hint.text(),
          "11 名 · 十大流通股东 · 2026-09-30（公告 2026-10-30） vs 2026-06-30（公告 2026-07-30） · "
          "新进 1 / 增持 1 / 减持 8 / 不变 0 / 退出 1")
    _by_name = {r.holder_name: r for r in t10p._rows_all}
    check("十大股东页·股东1 增持 +2,001,000",
          (_by_name["股东1"].rank, _by_name["股东1"].change_state, _by_name["股东1"].cur_amount,
           _by_name["股东1"].prev_amount, _by_name["股东1"].change_amount),
          (1, "增持", 12000000.0, 9999000.0, 2001000.0))
    check("十大股东页·新进股东不填 0",
          (_by_name["新进股东"].change_state, _by_name["新进股东"].prev_amount,
           _by_name["新进股东"].change_amount, _by_name["新进股东"].rank),
          ("新进前十", None, None, 8))
    check("十大股东页·退出股东无本期数无名次",
          (_by_name["股东9"].change_state, _by_name["股东9"].rank, _by_name["股东9"].cur_amount,
           _by_name["股东9"].prev_amount), ("退出前十", None, None, 9991000.0))
    check("十大股东页·同额并列备注", (_by_name["股东2"].note, _by_name["股东3"].note),
          ("名次并列", "名次并列"))
    # P1：prev_rank 回填 + 名次变化 / 变动比例派生
    check("十大股东页·prev_rank 回填（股东1=1 / 新进=None / 退出股东=9）",
          (_by_name["股东1"].prev_rank, _by_name["新进股东"].prev_rank,
           _by_name["股东9"].prev_rank), (1, None, 9))
    check("十大股东页·名次变化（持平 / 新进 / 退出 / ↓1）",
          (_by_name["股东1"].rank_change, _by_name["新进股东"].rank_change,
           _by_name["股东9"].rank_change, _by_name["股东8"].rank_change),
          ("持平", "新进", "退出", "↓1"))
    check("十大股东页·名次变化显示 / 导出（缺失导出留空）",
          (top10_page_mod.display_text(_by_name["股东8"], "rank_change"),
           top10_page_mod.export_cell(_by_name["股东8"], "rank_change"),
           top10_page_mod.export_cell(_by_name["股东9"], "rank_change"),
           top10_page_mod.export_cell(_by_name["新进股东"], "change_pct")),
          ("↓1", "↓1", "退出", ""))
    check("十大股东页·变动比例%（+20.01 / -9.98 / 新进— / 退出—）",
          (top10_page_mod.display_text(_by_name["股东1"], "change_pct"),
           top10_page_mod.display_text(_by_name["股东2"], "change_pct"),
           top10_page_mod.display_text(_by_name["新进股东"], "change_pct"),
           top10_page_mod.display_text(_by_name["股东9"], "change_pct")),
          ("+20.01%", "-9.98%", "—", "—"))
    check("十大股东页·变动比例导出两位小数值（无 % 无 +）",
          (top10_page_mod.export_cell(_by_name["股东1"], "change_pct"),
           top10_page_mod.export_cell(_by_name["股东2"], "change_pct")),
          ("20.01", "-9.98"))
    check("十大股东页·名次变化着色（↓1 绿 / 新进 红 / 退出 绿）",
          (top10_page_mod.foreground(_by_name["股东8"], "rank_change") is top10_page_mod.GREEN,
           top10_page_mod.foreground(_by_name["新进股东"], "rank_change") is top10_page_mod.RED,
           top10_page_mod.foreground(_by_name["股东9"], "rank_change") is top10_page_mod.GREEN),
          (True, True, True))
    check("十大股东页·变动比例着色（增持红 / 减持绿 / 新进缺失浅灰）",
          (top10_page_mod.foreground(_by_name["股东1"], "change_pct") is top10_page_mod.RED,
           top10_page_mod.foreground(_by_name["股东2"], "change_pct") is top10_page_mod.GREEN,
           top10_page_mod.foreground(_by_name["新进股东"], "change_pct") is top10_page_mod.MUTED),
          (True, True, True))
    check("十大股东页·单股无多公告警示", t10p.lb_warn.isHidden(), True)
    check("十大股东页·默认排序本期持股降序",
          (t10p._sort_key, t10p._sort_desc, t10p.cb_sort.currentData()), ("cur_amount", True, "cur_amount"))
    check("十大股东页·排序缺失置底",
          [r.holder_name for r in t10p._rows_view][-1], "股东9")
    check("十大股东页·排序金额非增",
          [r.cur_amount for r in t10p._rows_view if r.cur_amount is not None],
          sorted([r.cur_amount for r in t10p._rows_view if r.cur_amount is not None], reverse=True))

    # 展示 / 导出纯函数
    check("十大股东页·持股千分位", top10_page_mod.display_text(_by_name["股东1"], "cur_amount"), "12,000,000")
    check("十大股东页·变动带正号", top10_page_mod.display_text(_by_name["股东1"], "change_amount"), "+2,001,000")
    check("十大股东页·缺失显示破折号",
          (top10_page_mod.display_text(_by_name["新进股东"], "prev_amount"),
           top10_page_mod.display_text(_by_name["股东9"], "rank"),
           top10_page_mod.display_text(_by_name["股东9"], "cur_amount")), ("—", "—", "—"))
    check("十大股东页·比例两位小数", top10_page_mod.display_text(_by_name["股东1"], "hold_ratio"), "1.00")
    check("十大股东页·导出无千分位无加号",
          (top10_page_mod.export_cell(_by_name["股东1"], "cur_amount"),
           top10_page_mod.export_cell(_by_name["股东1"], "change_amount"),
           top10_page_mod.export_cell(_by_name["新进股东"], "prev_amount")), ("12000000", "2001000", ""))
    check("十大股东页·着色：新进/增持红",
          (top10_page_mod.foreground(_by_name["新进股东"], "change_state") is top10_page_mod.RED,
           top10_page_mod.foreground(_by_name["股东1"], "change_state") is top10_page_mod.RED), (True, True))
    check("十大股东页·着色：减持/退出绿",
          (top10_page_mod.foreground(_by_name["股东2"], "change_state") is top10_page_mod.GREEN,
           top10_page_mod.foreground(_by_name["股东9"], "change_state") is top10_page_mod.GREEN), (True, True))
    check("十大股东页·着色：备注琥珀/缺失浅灰",
          (top10_page_mod.foreground(_by_name["股东2"], "note") is top10_page_mod.WARN,
           top10_page_mod.foreground(_by_name["股东9"], "cur_amount") is top10_page_mod.MUTED), (True, True))
    _COL_CUR = t10p.COL_KEYS.index("cur_amount")
    check("十大股东页·显示文本透传模型", t10p.model.data(t10p.model.index(0, _COL_CUR), Qt.DisplayRole), "12,000,000")
    check("十大股东页·模型表头", t10p.model.headerData(_COL_CUR, Qt.Horizontal), "本期持股(股)")

    # ---- P0：单股档案条 / KPI 摘要条 / 表头与全列 tooltip ----
    _prof_exp = (
        "600519 贵州茅台 · 行业 食品饮料 / 白酒Ⅱ · 十大流通股东 · "
        "本期 2026-09-30（公告 2026-10-30） vs 对比期 2026-06-30（公告 2026-07-30） · "
        "本地 4 期 · 本期覆盖 样本 3 只"
    )
    check("单股档案条·股名/行业/口径/两期+公告日/本地期数/覆盖",
          t10p.lb_profile.text(), _prof_exp)
    check("单股档案条·tooltip 与文本一致", t10p.lb_profile.toolTip(), _prof_exp)
    _kpi_exp = (
        "本期合计 64,000,000 股 · 占比合计 10.00% · 流通合计 5.00% · "
        "较上期 -35,945,000（-35.96%） · 集中度 前3 3.00% / 前5 5.00% · "
        "前十机构 9.00%（9 家） · "
        "新进 1 / 增持 1 / 减持 8 / 不变 0 / 退出 1"
    )
    check("单股 KPI 摘要条·合计/较上期/集中度/状态计数", t10p.lb_kpi.text(), _kpi_exp)
    check("单股 KPI·tooltip 含口径声明（不受筛选影响）",
          "不受关键词 / 类型 / 状态筛选影响" in t10p.lb_kpi.toolTip(), True)
    t10p.ed_kw.setText("新进")
    app.processEvents()
    check("单股 KPI·筛选后仍按全榜计算", t10p.lb_kpi.text(), _kpi_exp)
    t10p.ed_kw.setText("")
    app.processEvents()
    _tip_pct = t10p.model.headerData(
        t10p.COL_KEYS.index("change_pct"), Qt.Horizontal, Qt.ToolTipRole) or ""
    _tip_rc = t10p.model.headerData(
        t10p.COL_KEYS.index("rank_change"), Qt.Horizontal, Qt.ToolTipRole) or ""
    _tip_note = t10p.model.headerData(
        t10p.COL_KEYS.index("note"), Qt.Horizontal, Qt.ToolTipRole) or ""
    check("单股表头 tooltip·12 列全有且含口径关键（变动比例∩上期∩±100% / 名次变化∩对比期 / 备注∩标注）",
          ([bool(t10p.model.headerData(_c, Qt.Horizontal, Qt.ToolTipRole)) for _c in range(12)],
           "上期" in _tip_pct, "±100%" in _tip_pct, "对比期" in _tip_rc, "名次并列" in _tip_note),
          ([True] * 12, True, True, True, True))
    _tip0 = t10p.model.data(t10p.model.index(0, 0), Qt.ToolTipRole) or ""
    check("单股行 tooltip·全列非空且含名次/两期变动/公告日/比例",
          ([bool(t10p.model.data(t10p.model.index(0, _c), Qt.ToolTipRole)) for _c in range(12)],
           "本期第 1 名" in _tip0, "对比期第 1 名" in _tip0, "持平" in _tip0,
           "本期公告 2026-10-30" in _tip0, "对比期公告 2026-07-30" in _tip0,
           "较上期 +2,001,000（+20.01%）" in _tip0),
          ([True] * 12, True, True, True, True, True, True))
    check("单股行 tooltip·新进行无名次变化比例 / 退出行标退出",
          ("新进" in (t10p.model.data(t10p.model.index(
              next(_i for _i, _r in enumerate(t10p._rows_view)
                   if _r.holder_name == "新进股东"), 0), Qt.ToolTipRole) or ""),
           "退出" in (t10p.model.data(t10p.model.index(
               next(_i for _i, _r in enumerate(t10p._rows_view)
                    if _r.holder_name == "股东9"), 0), Qt.ToolTipRole) or "")),
          (True, True))
    # KPI / 派生字段边界（合成行）
    _syn_up = top10_mod.StockCompareRow(
        holder_name="上移", rank=2, prev_rank=5, cur_amount=120.0, prev_amount=100.0,
        change_amount=20.0, change_state="增持")
    _syn_np = top10_mod.StockCompareRow(
        holder_name="无对比", rank=3, cur_amount=50.0, change_state="未对比")
    _syn_zero = top10_mod.StockCompareRow(
        holder_name="上期零", rank=4, prev_rank=4, cur_amount=10.0, prev_amount=0.0,
        change_amount=10.0, change_state="增持")
    check("StockCompareRow·名次上升 ↑3 / 未对比 — / 零基数不算比例",
          (_syn_up.rank_change, _syn_up.change_pct, _syn_np.rank_change,
           _syn_np.change_pct, _syn_zero.rank_change, _syn_zero.change_pct),
          ("↑3", 20.0, "—", None, "持平", None))
    _kpi_np = top10_page_mod.stock_kpi([_syn_np])
    _kpi_np_txt = top10_page_mod.stock_kpi_text(_kpi_np)
    check("单股 KPI·未对比：较上期 — / 无比例 / 计数未对比 1",
          (_kpi_np.change_total, _kpi_np.change_pct, _kpi_np.none_count,
           "较上期 —" in _kpi_np_txt, "未对比 1" in _kpi_np_txt),
          (None, None, 1, True, True))
    check("单股 KPI·空榜零值 / 文案空串",
          (top10_page_mod.stock_kpi([]).names,
           top10_page_mod.stock_kpi_text(top10_page_mod.stock_kpi([]))), (0, ""))
    _kpi_dup = top10_page_mod.stock_kpi([
        top10_mod.StockCompareRow(holder_name="同名", cur_amount=100.0, hold_ratio=1.0,
                                  prev_amount=90.0, change_amount=10.0, change_state="增持"),
        top10_mod.StockCompareRow(holder_name="同名", cur_amount=100.0, hold_ratio=1.0,
                                  prev_amount=90.0, change_amount=10.0, change_state="增持"),
        top10_mod.StockCompareRow(holder_name="乙", cur_amount=50.0, hold_ratio=0.5,
                                  prev_amount=50.0, change_amount=0.0, change_state="不变"),
    ])
    check("单股 KPI·同名重复行只计一次（合计 150 非 250 / 计数仍按行）",
          (_kpi_dup.names, _kpi_dup.cur_total, _kpi_dup.ratio_total,
           _kpi_dup.add_count, _kpi_dup.flat_count, _kpi_dup.change_pct),
          (2, 150.0, 1.5, 2, 1, 10.0 / 140.0 * 100.0))
    check("前十机构口径·类型判定（自然人/法人/国资/院校/工会→否；基金/保险/社保/产品→是）",
          [top10_page_mod.is_institution(_x) for _x in
           ("自然人", "一般企业", "国资局", "院校—研究院", "院校—高校", "职工工会", "", None,
            "机构", "开放式投资基金", "社保基金、社保机构", "保险投资组合", "其他金融产品",
            "金融机构—证券公司", "投资公司")],
          [False, False, False, False, False, False, False, False,
           True, True, True, True, True, True, True])
    check("户均持股·总市值×10000÷收盘÷户数（茅台样例 4,490.82→4,491 股/户）",
          (round(top10_page_mod.per_holder_shares(157337770.3392, 1258.62, 278364), 2),
           top10_page_mod.per_holder_shares(None, 1258.62, 278364),
           top10_page_mod.per_holder_shares(100.0, 0, 10),
           top10_page_mod.per_holder_shares(100.0, 10.0, 0),
           top10_page_mod.per_holder_shares(100.0, 10.0, -5)),
          (4490.82, None, None, None, None))
    _kpi_inst = top10_page_mod.stock_kpi([
        top10_mod.StockCompareRow(holder_name="基金A", holder_type="开放式投资基金",
                                  cur_amount=500.0, hold_ratio=5.0, change_state="不变"),
        top10_mod.StockCompareRow(holder_name="自然人甲", holder_type="自然人",
                                  cur_amount=300.0, hold_ratio=3.0, change_state="不变"),
        top10_mod.StockCompareRow(holder_name="国企", holder_type="一般企业",
                                  cur_amount=200.0, hold_ratio=2.0, change_state="不变"),
        top10_mod.StockCompareRow(holder_name="社保", holder_type="社保基金、社保机构",
                                  cur_amount=100.0, hold_ratio=1.0, change_state="新进"),
    ])
    _kpi_inst_txt = top10_page_mod.stock_kpi_text(_kpi_inst)
    check("单股 KPI·前十机构占比（剔除自然人/一般企业，2 家 6.00%）",
          (_kpi_inst.inst_count, _kpi_inst.inst_ratio, _kpi_inst.ratio_total,
           "前十机构 6.00%（2 家）" in _kpi_inst_txt),
          (2, 6.0, 11.0, True))
    _kpi_all_np = top10_page_mod.stock_kpi([
        top10_mod.StockCompareRow(holder_name="自然人甲", holder_type="自然人",
                                  cur_amount=300.0, hold_ratio=3.0, change_state="不变"),
    ])
    check("单股 KPI·全自然人 → 前十机构 0 家 / —%",
          (_kpi_all_np.inst_count, _kpi_all_np.inst_ratio,
           "前十机构 0 家" in top10_page_mod.stock_kpi_text(_kpi_all_np)),
          (0, None, True))

    # stock_context：跨表上下文（股东户数 + 期末总市值/收盘；trade_date 必须等于 end_date）
    _ctxdb = _tmp("selfcheck_top10_ctx.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_ctxdb + _ext):
            os.remove(_ctxdb + _ext)
    with contextlib.closing(sqlite3.connect(_ctxdb)) as _c:
        _c.execute("CREATE TABLE cur_holder_num (ts_code TEXT, end_date TEXT, "
                   "holder_num INTEGER, status TEXT)")
        _c.execute("CREATE TABLE fact_ts_daily (trade_date TEXT, code TEXT, "
                   "close REAL, total_mv REAL)")
        _c.execute("INSERT INTO cur_holder_num VALUES ('600519.SH','2026-09-30',278364,'ok')")
        _c.execute("INSERT INTO cur_holder_num VALUES ('600000.SH','2026-09-30',123,'null')")
        _c.execute("INSERT INTO fact_ts_daily VALUES ('2026-09-30','600519',1258.62,157337770.3392)")
        _c.execute("INSERT INTO fact_ts_daily VALUES ('2026-09-29','600000',10.0,100.0)")
        _c.commit()
    _ctxstore = top10_mod.Top10Store(_ctxdb)
    _ctx519 = _ctxstore.stock_context("600519", "2026-09-30")
    _ctx600 = _ctxstore.stock_context("600000.SH", "2026-09-30")
    check("stock_context·600519 户数/status/收盘/总市值/交易日（同 end_date）",
          (_ctx519["holder_num"], _ctx519["holder_status"], _ctx519["close"],
           round(_ctx519["total_mv"]), _ctx519["trade_date"]),
          (278364, "ok", 1258.62, 157337770, "2026-09-30"))
    check("stock_context·status=null 不采信户数 / 不取邻近交易日市值",
          (_ctx600["holder_num"], _ctx600["holder_status"], _ctx600["total_mv"],
           _ctx600["close"], _ctx600["trade_date"]),
          (None, "null", None, None, ""))
    check("stock_context·非法代码返回空上下文不抛异常",
          (_ctxstore.stock_context("bad", "2026-09-30")["holder_num"],
           _ctxstore.stock_context("bad", "2026-09-30")["total_mv"]), (None, None))

    # 排序切换
    t10p.cb_sort.setCurrentIndex(t10p.cb_sort.findData("prev_amount"))
    app.processEvents()
    check("十大股东页·切排序字段", (t10p._sort_key, t10p._sort_desc), ("prev_amount", True))
    t10p._on_header_clicked(t10p.COL_KEYS.index("holder_name"))
    check("十大股东页·点表头名称列默认升序", (t10p._sort_key, t10p._sort_desc), ("holder_name", False))
    t10p._on_header_clicked(t10p.COL_KEYS.index("holder_name"))
    check("十大股东页·再点同列翻转降序", (t10p._sort_key, t10p._sort_desc), ("holder_name", True))
    t10p._on_header_clicked(t10p.COL_KEYS.index("change_pct"))
    check("十大股东页·点变动比例列默认降序", (t10p._sort_key, t10p._sort_desc), ("change_pct", True))
    check("十大股东页·按变动比例排序缺失置底",
          (t10p._rows_view[0].holder_name, t10p._rows_view[-1].change_pct is None),
          ("股东1", True))
    t10p._on_header_clicked(t10p.COL_KEYS.index("rank_change"))
    check("十大股东页·点名次变化列默认降序", (t10p._sort_key, t10p._sort_desc), ("rank_change", True))
    t10p._on_header_clicked(t10p.COL_KEYS.index("cur_amount"))
    check("十大股东页·点金额列回默认降序", (t10p._sort_key, t10p._sort_desc), ("cur_amount", True))

    # 筛选：关键词 / 状态 / 类型 / 无匹配 / 重置
    t10p.ed_kw.setText("新进")
    app.processEvents()
    check("十大股东页·关键词筛选命中 1 行",
          [r.holder_name for r in t10p._rows_filtered], ["新进股东"])
    check("十大股东页·关键词命中提示", "命中 1 / 11 名" in t10p.lb_hint.text(), True)
    check("十大股东页·筛选后统计栏", (t10p.lb_stat.text(), t10p.status_payload()["hits"]),
          ("命中 1 / 11 名", 1))
    t10p.ed_kw.setText("")
    t10p.cb_state.setCurrentIndex(t10p.cb_state.findData("减持"))
    app.processEvents()
    check("十大股东页·按减持状态筛选 8 行", len(t10p._rows_filtered), 8)
    t10p.cb_state.setCurrentIndex(t10p.cb_state.findData("新进前十"))
    app.processEvents()
    check("十大股东页·按新进状态筛选 1 行", len(t10p._rows_filtered), 1)
    t10p.cb_state.setCurrentIndex(0)
    t10p.cb_type_stock.setCurrentIndex(t10p.cb_type_stock.findData("自然人"))
    app.processEvents()
    check("十大股东页·股东类型选项现取", [t10p.cb_type_stock.itemData(i) for i in range(t10p.cb_type_stock.count())],
          ["", "机构", "自然人"])
    check("十大股东页·类型=自然人命中 1 行", [r.holder_name for r in t10p._rows_filtered], ["新进股东"])
    check("十大股东页·条件进状态栏",
          (t10p.status_payload()["criteria"], t10p.status_payload()["hits"]), ("自然人", 1))
    t10p.ed_kw.setText("查无此股东")
    app.processEvents()
    check("十大股东页·无匹配 0 行及提示",
          (len(t10p._rows_filtered), t10p.lb_hint.text()),
          (0, "无匹配股东 · 放宽条件或点【重置】 · 11 名中命中 0"))
    t10p.reset_filters()
    app.processEvents()
    check("十大股东页·重置清空三条件",
          (t10p.ed_kw.text(), t10p.cb_type_stock.currentData(), t10p.cb_state.currentData()), ("", "", ""))
    check("十大股东页·重置后 11 行且提示",
          (len(t10p._rows_filtered), t10p.lb_hint.text()), (11, "条件已重置 · 共 11 名"))

    # P1 回归（单股同路径）：所选类型在新期次不存在 → 下拉归「全部」+ 条件丢类型 + 重新过滤
    t10p.cb_type_stock.setCurrentIndex(t10p.cb_type_stock.findData("自然人"))
    app.processEvents()
    t10p.cb_cur.setCurrentIndex(t10p.cb_cur.findData("2026-06-30"))
    app.processEvents()
    check("十大股东页·类型失效自动归「全部」（切 2026-06-30 仅机构 → 10 行 / 非「无匹配」）",
          (t10p._cur_end, t10p.cb_type_stock.currentData(), t10p.cb_type_stock.currentText(),
           t10p._criteria, len(t10p._rows_all), len(t10p._rows_filtered),
           "无匹配" in t10p.lb_hint.text()),
          ("2026-06-30", "", "全部", None, 10, 10, False))
    t10p.cb_cur.setCurrentIndex(t10p.cb_cur.findData("2026-09-30"))
    app.processEvents()
    t10p.cb_prev.setCurrentIndex(t10p.cb_prev.findData("2026-06-30"))
    app.processEvents()
    check("十大股东页·类型失效回归后恢复（2026-09-30 vs 2026-06-30 共 11 行）",
          (t10p._cur_end, t10p._prev_end, t10p._criteria, len(t10p._rows_all),
           t10p.cb_type_stock.currentData(), "无匹配" in t10p.lb_hint.text()),
          ("2026-09-30", "2026-06-30", None, 11, "", False))

    # 不对比期 → 全部未对比
    t10p.cb_prev.setCurrentIndex(t10p.cb_prev.findData(""))
    app.processEvents()
    check("十大股东页·不对比期时无退出行", len(t10p._rows_all), 10)
    check("十大股东页·不对比期全部未对比",
          (all(r.change_state == "未对比" for r in t10p._rows_all),
           all(r.prev_amount is None for r in t10p._rows_all)), (True, True))
    check("十大股东页·不对比期提示", t10p.lb_hint.text().endswith("未对比 10"), True)
    check("十大股东页·未对比着浅灰",
          top10_page_mod.foreground(t10p._rows_all[0], "change_state") is top10_page_mod.MUTED, True)
    check("十大股东页·未对比变动显示破折号",
          top10_page_mod.display_text(t10p._rows_all[0], "change_amount"), "—")
    t10p.cb_prev.setCurrentIndex(t10p.cb_prev.findData("2026-06-30"))
    app.processEvents()
    check("十大股东页·恢复对比期 11 行", (t10p._prev_end, len(t10p._rows_all)), ("2026-06-30", 11))

    # 换本期到 2026-03-31：与本身上一期同额 → 10 行全不变
    t10p.cb_cur.setCurrentIndex(t10p.cb_cur.findData("2026-03-31"))
    app.processEvents()
    check("十大股东页·换本期后对比期自动让开",
          (t10p._cur_end, t10p._prev_end), ("2026-03-31", "2026-06-30"))
    check("十大股东页·对比期下拉不含本期", t10p.cb_prev.findData("2026-03-31"), -1)
    check("十大股东页·同额期全不变",
          (len(t10p._rows_all), [r.change_state for r in t10p._rows_all]), (10, ["不变"] * 10))
    check("十大股东页·不变着灰", top10_page_mod.foreground(t10p._rows_all[0], "change_state")
          is top10_page_mod.FLAT, True)
    t10p.cb_cur.setCurrentIndex(t10p.cb_cur.findData("2026-09-30"))
    app.processEvents()
    check("十大股东页·换回本期", (t10p._cur_end, t10p._prev_end, len(t10p._rows_all)),
          ("2026-09-30", "2026-06-30", 11))

    # 读取本地按钮 / 口径切换
    t10p.btn_read.click()
    app.processEvents()
    check("十大股东页·读取本地按钮（单股）", t10p.lb_hint.text().startswith("已读取本地 · 600519"), True)
    t10p.cb_dataset.setCurrentIndex(t10p.cb_dataset.findData("holders"))
    app.processEvents()
    check("十大股东页·切到十大股东口径",
          (t10p._dataset, t10p._ts_code, len(t10p._rows_all)),
          ("holders", "600519.SH", 11))
    check("十大股东页·口径切换后文案", "十大股东 · 2026-09-30" in t10p.lb_hint.text(), True)
    t10p.cb_dataset.setCurrentIndex(t10p.cb_dataset.findData("floatholders"))
    app.processEvents()
    check("十大股东页·切回流通股东口径",
          (t10p._dataset, "十大流通股东 · 2026-09-30" in t10p.lb_hint.text()), ("floatholders", True))

    # CSV 导出（单股）
    t10csv = _tmp("selfcheck_top10_stock.csv")
    check("十大股东页·单股导出路径返回", t10p.export_csv(t10csv), t10csv)
    with open(t10csv, "r", encoding="utf-8-sig") as _fh:
        _t10lines = _fh.read().splitlines()
    check("十大股东页·单股 CSV 行数（表头 + 11）", len(_t10lines), 12)
    check("十大股东页·单股 CSV 表头（自包含 8 列 + 12 列）",
          _t10lines[0],
          "ts_code,stock_name,industry,dataset,cur_end,prev_end,cur_ann_date,prev_ann_date,"
          "排名,名次变化,股东名称,股东类型,本期持股(股),上期持股(股),较上期变动(股),"
          "变动比例%,持股比例%,流通持股%,变动状态,备注")
    check("十大股东页·单股 CSV 首行（自包含元信息 + 名次变化/两期/变动比例/状态）",
          _t10lines[1].startswith(
              "600519.SH,贵州茅台,食品饮料 / 白酒Ⅱ,十大流通股东,2026-09-30,2026-06-30,"
              "2026-10-30,2026-07-30,1,持平,股东1,机构,12000000,9999000,2001000,20.01,"
              "1.00,0.50,增持"), True)
    check("十大股东页·导出提示", "已导出 11 行" in t10p.lb_hint.text(), True)
    t10p.ed_kw.setText("新进")
    app.processEvents()
    check("十大股东页·导出按当前筛选 1 行",
          (t10p.export_csv(t10csv), len(open(t10csv, "r", encoding="utf-8-sig").read().splitlines())),
          (t10csv, 2))
    t10p.reset_filters()
    app.processEvents()

    # ---- 手动合并（UI 流程，600817 新公告 2026-11-05）----
    t10p.preset_code("600817")
    app.processEvents()
    check("十大股东页·600817 带入", t10p._ts_code, "600817.SH")
    check("十大股东页·600817 当前 13 行", len(t10p._rows_all), 13)
    check("十大股东页·多公告警示文案",
          "本期共 2 份公告 · 取最新 2026-11-05" in t10p.lb_warn.text(), True)
    check("十大股东页·多公告警示可见", t10p.lb_warn.isHidden(), False)
    _cr817 = [r for r in t10p._rows_all if r.holder_name == "重复人"]
    check("十大股东页·同名重复两行并列",
          (len(_cr817), [r.rank for r in _cr817], all("同名重复" in r.note for r in _cr817),
           [r.cur_amount for r in _cr817]),
          (2, [12, 13], True, [11000000.0, 11000000.0]))
    check("十大股东页·同名合并按合计判定不变",
          ([r.change_state for r in _cr817], [r.change_amount for r in _cr817]),
          (["不变", "不变"], [0.0, 0.0]))
    _idx_cr = t10p._rows_view.index(_cr817[0])
    t10p.table.setCurrentIndex(t10p.model.index(_idx_cr, 0))
    t10p._update_merge_btn()
    check("十大股东页·选中同名重复行可合并",
          (t10p.btn_merge.text(), t10p.btn_merge.isEnabled()), ("合并同名", True))
    _idx_jia = next(i for i, r in enumerate(t10p._rows_view) if r.holder_name == "甲")
    t10p.table.setCurrentIndex(t10p.model.index(_idx_jia, 0))
    t10p._update_merge_btn()
    check("十大股东页·选中唯一名行不可合并",
          (t10p.btn_merge.text(), t10p.btn_merge.isEnabled()), ("合并同名", False))
    t10p._on_merge_clicked()
    app.processEvents()
    check("十大股东页·唯一名点合并只提示", t10p.lb_hint.text(), "该股东在当前榜不足 2 行 · 无需合并")
    t10p.table.clearSelection()
    t10p.table.setCurrentIndex(t10p.model.index(_idx_cr, 0))
    t10p._update_merge_btn()
    t10p._confirm_merge = lambda _n, _rows: True
    t10p._on_merge_clicked()
    app.processEvents()
    check("十大股东页·合并后 12 行", len(t10p._rows_all), 12)
    _m817 = [r for r in t10p._rows_all if r.holder_name == "重复人"]
    check("十大股东页·合并行内容",
          (len(_m817), _m817[0].cur_amount, _m817[0].rank, _m817[0].change_state, _m817[0].note),
          (1, 11000000.0, 11, "不变", "手工合并（2 行）"))
    check("十大股东页·合并后重排名次 1..12", [r.rank for r in t10p._rows_all], list(range(1, 13)))
    check("十大股东页·合并后提示", t10p.lb_hint.text(), "已合并同名 · 重复人（2 行 → 1 行）")
    check("十大股东页·合并名单已记录", t10p._merged_names, {"重复人"})
    _idx_m = t10p._rows_view.index(_m817[0])
    t10p.table.setCurrentIndex(t10p.model.index(_idx_m, 0))
    t10p._update_merge_btn()
    check("十大股东页·选中合并行可取消合并",
          (t10p.btn_merge.text(), t10p.btn_merge.isEnabled()), ("取消合并", True))
    t10p._on_merge_clicked()
    app.processEvents()
    check("十大股东页·取消合并恢复 13 行", len(t10p._rows_all), 13)
    check("十大股东页·取消合并提示", t10p.lb_hint.text(), "已取消合并 · 重复人 恢复逐行展示")
    check("十大股东页·取消后合并名单清空", t10p._merged_names, set())
    check("十大股东页·取消后选中行清空按钮禁用", t10p.btn_merge.isEnabled(), False)

    # ---- 跨股视图（S3）----
    t10p.preset_code("600519")
    app.processEvents()
    t10p.btn_view_cross.click()
    app.processEvents()
    check("十大股东页·切到跨股视角", t10p._view, "cross")
    check("十大股东页·跨股 10 列", t10p.model.columnCount(), 10)
    check("十大股东页·跨股列键", t10p.COL_KEYS, top10_page_mod.HOLDER_COL_KEYS)
    check("十大股东页·跨股列宽合计 960",
          sum(t10p.table.columnWidth(i) for i in range(10)), 960)
    check("十大股东页·跨股默认排序合计持股降序",
          (t10p.cb_sort.currentData(), t10p._sort_key, t10p._sort_desc), ("total_amount", "total_amount", True))
    check("十大股东页·跨股筛选栈", t10p.stack_filters.currentIndex(), 1)
    check("十大股东页·跨股隐藏单股控件",
          (t10p.cb_stock.isHidden(), t10p.cb_scope.isHidden(), t10p.btn_fetch.isHidden()), (True, True, True))
    check("十大股东页·跨股读取本地可见", t10p.btn_read.isHidden(), False)
    check("十大股东页·切视角沿用期次",
          (t10p._cur_end, t10p._prev_end), ("2026-09-30", "2026-06-30"))
    check("十大股东页·样本视图警示",
          ("样本视图" in t10p.lb_warn.text(),
           str(t10p._universe) in t10p.lb_warn.text(),
           t10p.lb_warn.isHidden()), (True, True, False))
    check("十大股东页·跨股默认仅 ≥2 只命中 1 位",
          (len(t10p._rows_all), len(t10p._rows_filtered), t10p._rows_filtered[0].holder_name),
          (24, 1, "股东1"))
    check("十大股东页·跨股统计栏（位）",
          (t10p.lb_stat.text(), t10p.status_payload()["unit"]), ("命中 1 / 24 位", "位"))
    check("十大股东页·跨股提示", t10p.lb_hint.text(),
          "命中 1 / 24 位股东（持股 ≥2 只）· 2026-09-30 vs 2026-06-30 · "
          "新进 0 / 增持 2 / 减持 0 / 退出 0 · 可比 3 只（缺上期 0 只未参与对比）")
    _agg1 = t10p._rows_filtered[0]
    check("十大股东页·股东1 跨股合计",
          (_agg1.stock_count, _agg1.total_amount, _agg1.total_change, _agg1.add_count, _agg1.cut_count),
          (2, 18000000.0, 3001000.0, 2, 0))
    check("十大股东页·跨股聚合对象数字",
          (t10p._agg.stocks_cur, t10p._agg.comparable_stocks, t10p._agg.only_cur_stocks),
          (3, 3, 0))
    check("十大股东页·跨股着色（合计变动红/计数红）",
          (top10_page_mod.foreground(_agg1, "total_change") is top10_page_mod.RED,
           top10_page_mod.foreground(_agg1, "add_count") is top10_page_mod.RED,
           top10_page_mod.foreground(_agg1, "cut_count")), (True, True, None))
    check("十大股东页·跨股显示格式",
          (top10_page_mod.display_text(_agg1, "total_amount"),
           top10_page_mod.display_text(_agg1, "total_change"),
           top10_page_mod.export_cell(_agg1, "total_change")), ("18,000,000", "+3,001,000", "3001000"))
    check("十大股东页·跨股导出表头无 ts_code 列",
          top10_page_mod.HOLDER_COLUMNS[0][1], "股东名称")

    # 放开 ≥2 只
    t10p.chk_min2.setChecked(False)
    app.processEvents()
    check("十大股东页·放开 ≥2 只后全部 24 位",
          (len(t10p._rows_filtered), t10p.lb_hint.text().startswith("共 24 位股东（全部）")), (24, True))
    check("十大股东页·放开后含单股股东",
          any(r.stock_count == 1 for r in t10p._rows_filtered), True)
    check("十大股东页·统计栏去筛选后为共 N 位",
          (t10p.lb_stat.text(), t10p.status_payload()["criteria"]), ("共 24 位", ""))
    # 含本期已退出
    t10p.chk_exited.setChecked(True)
    app.processEvents()
    check("十大股东页·含本期已退出后 26 位", len(t10p._rows_filtered), 26)
    _ex_rows = [r for r in t10p._rows_filtered if r.holder_name == "退出股东"]
    check("十大股东页·退出股东 0 只 / 1 次退出",
          (_ex_rows[0].stock_count, _ex_rows[0].exit_count, _ex_rows[0].exited_only,
           _ex_rows[0].total_amount, _ex_rows[0].total_change, _ex_rows[0].note),
          (0, 1, True, None, None, "已退出"))
    check("十大股东页·退出股东着浅灰/绿",
          (top10_page_mod.foreground(_ex_rows[0], "total_amount") is top10_page_mod.MUTED,
           top10_page_mod.foreground(_ex_rows[0], "exit_count") is top10_page_mod.GREEN,
           top10_page_mod.display_text(_ex_rows[0], "total_amount") == "—"), (True, True, True))
    check("十大股东页·含退出口径提示",
          (t10p.lb_hint.text().startswith("共 26 位股东（含本期已退出）"), "退出 2" in t10p.lb_hint.text()),
          (True, True))
    # 关键词（大小写不敏感 / 子串）
    t10p.ed_kw_agg.setText("股东1")
    app.processEvents()
    check("十大股东页·跨股关键词命中 2 / 26",
          ([r.holder_name for r in t10p._rows_filtered], t10p.lb_hint.text().startswith("命中 2 / 26 位股东（含「股东1」 · 含本期已退出）")),
          (["股东1", "股东10"], True))
    t10p.ed_kw_agg.setText("")
    t10p.reset_filters()
    app.processEvents()
    check("十大股东页·跨股重置回默认",
          (t10p.chk_min2.isChecked(), t10p.chk_exited.isChecked(), t10p.ed_kw_agg.text(),
           len(t10p._rows_filtered), len(t10p._rows_all)),
          (True, False, "", 1, 24))
    check("十大股东页·跨股重置提示", t10p.lb_hint.text(), "条件已重置 · 共 24 位股东")
    # 跨股类型筛选
    check("十大股东页·跨股类型下拉现取",
          [t10p.cb_type_agg.itemData(i) for i in range(t10p.cb_type_agg.count())],
          ["", "国资局", "机构", "自然人"])
    t10p.chk_min2.setChecked(False)
    app.processEvents()
    t10p.cb_type_agg.setCurrentIndex(t10p.cb_type_agg.findData("自然人"))
    app.processEvents()
    check("十大股东页·跨股类型=自然人 4 位",
          sorted(r.holder_name for r in t10p._rows_filtered),
          sorted(["新进股东", "新人", "重复人", "张戈"]))
    t10p.cb_type_agg.setCurrentIndex(0)
    t10p.chk_min2.setChecked(True)
    app.processEvents()
    check("十大股东页·跨股收窄到 ≥2 只且全部类型", len(t10p._rows_filtered), 1)

    # 明细弹窗
    t10dlg = t10p.build_detail_dialog("股东1")
    check("十大股东页·明细标题", t10dlg.windowTitle(), "股东持仓明细 · 股东1 · 2026-09-30 vs 2026-06-30")
    check("十大股东页·明细 10 列 2 行",
          (t10dlg.model.columnCount(), t10dlg.model.rowCount()), (10, 2))
    check("十大股东页·明细列宽合计 908",
          sum(top10_dlg_mod.DETAIL_COLUMNS[i][2] for i in range(10)), 908)
    check("十大股东页·明细表头首尾",
          (t10dlg.model.headerData(0, Qt.Horizontal), t10dlg.model.headerData(9, Qt.Horizontal)),
          ("代码", "二级行业"))
    _d0 = t10dlg.model.row_at(0)
    _d1 = t10dlg.model.row_at(1)
    check("十大股东页·明细首行（本期持股降序）",
          (_d0.code, _d0.name, _d0.state, _d0.cur_amount, _d0.prev_amount, _d0.change_amount,
           _d0.l1_name, _d0.l2_name),
          ("600519", "贵州茅台", "增持", 12000000.0, 9999000.0, 2001000.0, "食品饮料", "白酒Ⅱ"))
    check("十大股东页·明细次行",
          (_d1.code, _d1.name, _d1.state, _d1.cur_amount, _d1.l1_name),
          ("600000", "浦发银行", "增持", 6000000.0, "银行"))
    check("十大股东页·明细顶部汇总",
          ("样本 3 只" in t10dlg.lb_hint.text(), "共 2 只" in t10dlg.lb_hint.text(),
           "合计持股 18,000,000 股" in t10dlg.lb_hint.text(),
           "较上期 +3,001,000" in t10dlg.lb_hint.text()),
          (True, True, True, True))
    check("十大股东页·明细单元格显示", t10dlg.model.data(t10dlg.model.index(0, 3), Qt.DisplayRole), "12,000,000")
    check("十大股东页·明细着色相同",
          (top10_dlg_mod.detail_foreground(_d0, "state") is top10_dlg_mod.RED,
           top10_dlg_mod.detail_foreground(_d0, "change_amount") is top10_dlg_mod.RED,
           top10_dlg_mod.detail_foreground(_d0, "l2_name")), (True, True, None))
    check("十大股东页·明细导出格式",
          (top10_dlg_mod.detail_export_cell(_d0, "cur_amount"),
           top10_dlg_mod.detail_display_text(_d0, "change_amount"),
           top10_dlg_mod.detail_code_tip(_d0)), ("12000000", "+2,001,000", "600519.SH · 增持"))
    check("十大股东页·明细空样本提示",
          top10_dlg_mod.summary_text([]), "该股东在所选期次没有明细数据")
    check("十大股东页·明细汇总无对比期",
          top10_dlg_mod.summary_text([_d0], cur_end="2026-09-30"), "2026-09-30 · 共 1 只 · 合计持股 12,000,000 股")
    check("十大股东页·明细关闭按钮", t10dlg.btn_close.text(), "关闭")
    t10dlg.deleteLater()

    # 跨股 CSV
    t10csv2 = _tmp("selfcheck_top10_cross.csv")
    check("十大股东页·跨股导出路径", t10p.export_csv(t10csv2), t10csv2)
    with open(t10csv2, "r", encoding="utf-8-sig") as _fh:
        _t10lines2 = _fh.read().splitlines()
    check("十大股东页·跨股 CSV 行数（表头 + 1）", len(_t10lines2), 2)
    check("十大股东页·跨股 CSV 表头",
          _t10lines2[0], "股东名称,股东类型,持股只数,合计持股(股),合计变动(股),新进只数,增持只数,减持只数,退出只数,备注")
    check("十大股东页·跨股 CSV 首行",
          _t10lines2[1], "股东1,机构,2,18000000,3001000,0,2,0,0,")

    # 跨股读取本地
    t10p.btn_read.click()
    app.processEvents()
    check("十大股东页·读取本地按钮（跨股）", t10p.lb_hint.text().startswith("已读取本地 · 跨股聚合"), True)

    # 单股双击 → 跨股跳转；再切回单股不串状态
    t10p.btn_view_stock.click()
    app.processEvents()
    check("十大股东页·切回单股列与排序复原",
          (t10p._view, t10p.COL_KEYS == top10_page_mod.STOCK_COL_KEYS, t10p.cb_sort.currentData(),
           t10p._sort_key, t10p.ROW_UNIT), ("stock", True, "cur_amount", "cur_amount", "名"))
    check("十大股东页·切回单股 11 行无残留筛选", len(t10p._rows_filtered), 11)
    _idx_s1 = next(i for i, r in enumerate(t10p._rows_view) if r.holder_name == "股东1")
    t10p._last_activate = 0.0
    t10p._on_table_double_clicked(t10p.model.index(_idx_s1, 0))
    app.processEvents()
    check("十大股东页·双击股东行跳到跨股", (t10p._view, t10p.ed_kw_agg.text(), t10p.chk_min2.isChecked()),
          ("cross", "股东1", False))
    check("十大股东页·跳转保留期次", (t10p._cur_end, t10p._prev_end), ("2026-09-30", "2026-06-30"))
    check("十大股东页·跳转提示前缀",
          t10p.lb_hint.text().startswith("来自单股 600519 的跳转 · 当前样本 3 只 · 命中 2 / 24 位股东（含「股东1」）"), True)
    check("十大股东页·跳转后命中列表",
          sorted(r.holder_name for r in t10p._rows_filtered), ["股东1", "股东10"])
    t10p.btn_view_stock.click()
    app.processEvents()
    check("十大股东页·切回单股清掉跳转说明",
          (t10p._jump_note, t10p._view, len(t10p._rows_filtered)), ("", "stock", 11))

    # ---- 异步【拉取数据】：近 4 期 / 全部历史 / 失败保留旧数据 ----
    t10_fake2 = []
    for _e in _t10q:
        for _i in (1, 2, 3):
            t10_fake2.append(t10_row("000002.SZ", _e, f"平安股东{_i}", 1000000 * _i, "机构"))

    def t10_poster2(api, params):
        t10_calls.append((api, dict(params)))
        return t10_payload(t10_fake2)

    t10p.preset_code("000002")
    app.processEvents()
    check("十大股东页·000002 本地无数据", t10p._ts_code, "000002.SZ")
    check("十大股东页·空数据提示引导拉取",
          (t10p._rows_all == [], t10p.lb_hint.text()),
          (True, "000002 本地暂无十大流通股东数据 · 点【拉取数据】获取（1 请求）"))
    t10p.run_fetch(poster=t10_poster2)
    _dl = time.time() + 15.0
    while t10p._busy and time.time() < _dl:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()
    check("十大股东页·异步拉取已结束", t10p._busy, False)
    check("十大股东页·异步拉取后 3 行且默认期次",
          (len(t10p._rows_all), t10p._cur_end, t10p._prev_end, t10p._cur_board.ann_date),
          (3, "2026-09-30", "2026-06-30", "2026-10-30"))
    check("十大股东页·近 4 期拉取提示", t10p.lb_hint.text(),
          "拉取完成 · 000002 近 4 期 · 新增 12 行 / 覆盖 4 期 / 变更 4 期")
    # 区间起点取冻结时钟的季末窗口（20251231）；终点是 worker 独立连接里的「今天」→ 不写死日期
    check("十大股东页·近 4 期请求参数",
          (t10_calls[-1][0], t10_calls[-1][1]["start_date"], t10_calls[-1][1]["end_date"]),
          ("top10_floatholders", "20251231", time.strftime("%Y%m%d")))
    check("十大股东页·拉取后按钮恢复",
          (t10p.btn_fetch.isEnabled(), t10p.btn_read.isEnabled(), t10p.btn_view_stock.isEnabled()),
          (True, True, True))
    t10p.cb_scope.setCurrentText("全部历史")
    t10p.run_fetch(poster=t10_poster2)
    _dl = time.time() + 15.0
    while t10p._busy and time.time() < _dl:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()
    check("十大股东页·全部历史请求起点 19900101", t10_calls[-1][1]["start_date"], "19900101")
    check("十大股东页·全部历史拉取提示", t10p.lb_hint.text(),
          "拉取完成 · 000002 全部历史 · 新增 0 行 / 覆盖 4 期 / 刷新 12 行")
    check("十大股东页·全部历史窗口仍 3 行", len(t10p._rows_all), 3)
    _sig2 = t10p._cur_board.signature
    t10p.run_fetch(poster=t10_bad_poster)
    _dl = time.time() + 15.0
    while t10p._busy and time.time() < _dl:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()
    check("十大股东页·拉取失败提示", (t10p._busy, t10p.lb_hint.text()), (False, "拉取失败 · boom"))
    check("十大股东页·拉取失败保留旧数据",
          (len(t10p._rows_all), t10p._cur_board.signature, t10p.btn_fetch.isEnabled()),
          (3, _sig2, True))

    # 跨股视角能看到刚拉取的 000002（worker 独立连接 → 页面缓存必须失效）
    t10p.btn_view_cross.click()
    app.processEvents()
    t10p.reset_filters()
    app.processEvents()
    check("十大股东页·跨股覆盖新增股票后 27 位",
          (len(t10p._rows_all), t10p._agg.stocks_cur, t10p._agg.comparable_stocks), (27, 4, 4))
    check("十大股东页·跨股重置后 ≥2 只命中 1 位", len(t10p._rows_filtered), 1)
    t10p.chk_min2.setChecked(False)
    app.processEvents()
    t10p.ed_kw_agg.setText("平安")
    app.processEvents()
    check("十大股东页·跨股按名命中 000002 的 3 位",
          (sorted(r.holder_name for r in t10p._rows_filtered), [r.stock_count for r in t10p._rows_filtered]),
          (["平安股东1", "平安股东2", "平安股东3"], [1, 1, 1]))
    check("十大股东页·跨股更新后提示样本 4 只",
          (t10p._agg.stocks_cur, t10p._agg.stocks_prev, t10p.lb_hint.text().startswith("命中 3 / 27 位股东")),
          (4, 4, True))
    t10p.reset_filters()
    app.processEvents()
    check("十大股东页·跨股重置回 27 位中 ≥2 只 1 位",
          (len(t10p._rows_all), len(t10p._rows_filtered)), (27, 1))
    t10p.deleteLater()
    app.processEvents()

    # ==== 11.6) 十大股东 S4 回填（docs/33 §11.5）：按期回填 + 两枚回填按钮 + 报告期管理对话框 ====
    # 全离线：fake poster（page_limit=5 / sleep_fn 空转）+ 独立临时库，不碰 data/rating.db、不联网。
    # A 数据层 ingest_period / top10_period_stat / period_catalog；B 页面三按钮与两枚回填；
    # C 对话框（期次表 / 纯函数 / 回填 / 取消 / 失败 / 关闭 / 不 import 股东户数模块）。
    from ui import top10_period_dialog as s4dlg_mod  # noqa: E402
    # contextlib 已在模块顶部 import（第 11 行）：此处不做函数内重复导入，否则会遮蔽模块级名字

    def s4_row(ts, name, amt, ann="20261030", end="20260930"):
        """S4 fake 的一行（字段序同 TOP10_FIELDS）；9 个字段任一不同即为不同行。"""
        return [ts, ann, end, name, amt, 1.0, 0.5, 0.0, "机构"]

    def s4_poster_of(items):
        """「只回这一页」的 fake poster（配合 page_limit > len(items) 一发收尾）。"""
        def _post(api, params):
            return t10_payload(list(items))
        return _post

    s4_sleeps = []

    def s4_sleep(sec):
        """``sleep_fn``：空转，只记录页间节流调用过几次 / 值是多少。"""
        s4_sleeps.append(sec)

    def s4_wait_done(obj, timeout=20.0):
        """轮询到 ``obj._busy`` 变 False（后台 worker 结束）；返回残留的忙碌标记。"""
        _dl = time.time() + timeout
        while obj._busy and time.time() < _dl:
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()
        return obj._busy

    @contextlib.contextmanager
    def s4_db(path):
        """只读查询用连接：``with sqlite3.connect(...)`` 只提交、**不关**连接，
        不显式 close 会让收尾删不掉临时库（%TEMP% 里那些 selfcheck_top10_*.db 残留）。
        这里一定关。"""
        _conn = sqlite3.connect(path)
        try:
            yield _conn
        finally:
            _conn.close()

    # ---- A1. 数据层：3 页 fake（5/5/3 行），埋 4 个陷阱 ----
    # 跨页重叠 1 行（600003 戊 600）、一只两公告（600003 第二份 20261105）、
    # 一只 .BJ（830001）、一只同公告同名两行（600004 庚 500 / 庚 400）。
    s4_page1 = [
        s4_row("600001.SH", "甲", 1000.0),
        s4_row("600001.SH", "乙", 900.0),
        s4_row("600002.SH", "丙", 800.0),
        s4_row("830001.BJ", "丁", 700.0),
        s4_row("600003.SH", "戊", 600.0),
    ]
    s4_page2 = [
        s4_row("600003.SH", "戊", 600.0),                   # 跨页重叠：与第 1 页末行 9 字段全同
        s4_row("600003.SH", "戊", 650.0, ann="20261105"),   # 同一只股票的第二份公告（更新）
        s4_row("600003.SH", "己", 550.0, ann="20261105"),
        s4_row("600004.SH", "庚", 500.0),
        s4_row("600004.SH", "庚", 400.0),                   # 同公告同名重复（金额不同 → 不去重）
    ]
    s4_page3 = [
        s4_row("600004.SH", "辛", 300.0),
        s4_row("600005.SH", "壬", 200.0),
        s4_row("600005.SH", "癸", 100.0),
    ]
    s4_pages = [s4_page1, s4_page2, s4_page3]
    s4_calls = []

    def s4_poster(api, params):
        """按 ``offset // 5`` 取页的 3 页 fake（page_limit=5 时正好 5/5/3，末页不满 → 收尾）。"""
        s4_calls.append((api, dict(params)))
        _idx = int(params.get("offset", 0)) // 5
        return t10_payload(s4_pages[_idx] if _idx < len(s4_pages) else [])

    S4_END = "2026-09-30"
    s4db = _tmp("selfcheck_top10_s4.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(s4db + _ext):
            os.remove(s4db + _ext)
    s4clk = ["2026-12-18 10:00:00"]
    s4store = top10_mod.Top10Store(s4db, now_fn=lambda: s4clk[0])
    s4store.ensure_schema()

    s4r = s4store.ingest_period(
        "floatholders", S4_END, poster=s4_poster, page_limit=5, sleep_fn=s4_sleep,
    )
    check("十大股东S4·分页 3 页（kind/scope/pages）",
          (s4r.kind, s4r.dataset, s4r.scope, s4r.pages), ("period", "floatholders", S4_END, 3))
    check("十大股东S4·rows_fetched=接口行数 13 / 去重后入库 12 行（rows_new）",
          (s4r.rows_fetched, s4r.rows_new, s4r.rows_refreshed), (13, 12, 0))
    check("十大股东S4·complete 与 periods",
          (s4r.complete, s4r.periods, s4r.ignored_non_quarter), (True, [S4_END], 0))
    check("十大股东S4·6 只股票全部落榜（boards/boards_changed）",
          (s4r.boards, s4r.boards_changed), (6, 6))
    check("十大股东S4·请求逐页参数（period + offset，不传 limit）", s4_calls, [
        ("top10_floatholders", {"period": "20260930"}),
        ("top10_floatholders", {"period": "20260930", "offset": 5}),
        ("top10_floatholders", {"period": "20260930", "offset": 10}),
    ])
    check("十大股东S4·请求里始终没有 limit 键",
          any("limit" in _p for _api, _p in s4_calls), False)
    check("十大股东S4·页间节流 2 次 PAGE_INTERVAL", s4_sleeps, [top10_mod.PAGE_INTERVAL] * 2)

    # ---- A2. top10_period_stat 字段 + 与 coverage / list_periods 对齐 ----
    with s4_db(s4db) as _c:
        _c.row_factory = sqlite3.Row
        _s4stat = dict(_c.execute(
            "SELECT * FROM top10_period_stat WHERE dataset='floatholders' AND end_date=?",
            (S4_END,)).fetchone())
    check("十大股东S4·stat 计数（boards/shhsz/bj/raw_rows/raw_codes/multi/dup/max_ann）",
          (_s4stat["boards"], _s4stat["shsz_codes"], _s4stat["bj_codes"],
           _s4stat["raw_rows"], _s4stat["raw_codes"], _s4stat["multi_ann_codes"],
           _s4stat["dup_name_codes"], _s4stat["max_ann_date"]),
          (6, 5, 1, 12, 6, 1, 1, "2026-11-05"))
    check("十大股东S4·stat 完成态（complete/pages/run_id/fetched_at/updated_at）",
          (_s4stat["complete"], _s4stat["pages"], _s4stat["run_id"],
           _s4stat["fetched_at"], _s4stat["updated_at"]),
          (1, 3, s4r.run_id, "2026-12-18 10:00:00", "2026-12-18 10:00:00"))
    _s4run = s4store.runs(1)[0]
    check("十大股东S4·批次 run=ok，run_id 与 stat 对齐",
          (_s4run.run_id, _s4run.kind, _s4run.dataset, _s4run.scope, _s4run.status,
           _s4run.pages, _s4run.rows_fetched, _s4run.rows_inserted, _s4run.boards_changed),
          (s4r.run_id, "period", "floatholders", S4_END, "ok", 3, 13, 12, 6))
    _s4cov = s4store.coverage("floatholders", S4_END)
    check("十大股东S4·coverage 字段与 stat 一致",
          (_s4cov.boards, _s4cov.shsz_stocks, _s4cov.bj_stocks, _s4cov.raw_rows,
           _s4cov.complete, _s4cov.pages, _s4cov.max_ann_date, _s4cov.multi_ann_codes,
           _s4cov.dup_name_codes, _s4cov.fetched_at),
          (6, 5, 1, 12, True, 3, "2026-11-05", 1, 1, "2026-12-18 10:00:00"))
    check("十大股东S4·全市场判定看 80% 覆盖（5/5 真、5/10 假）",
          (_s4cov.is_full_market(5), _s4cov.is_full_market(10),
           _s4cov.is_full_market(0)), (True, False, True))
    _s4lp = s4store.list_periods("floatholders")
    check("十大股东S4·list_periods 与 coverage 一致",
          (len(_s4lp), _s4lp[0].end_date, _s4lp[0].boards, _s4lp[0].shsz_stocks,
           _s4lp[0].complete, _s4lp[0].raw_rows),
          (1, S4_END, 6, 5, True, 12))

    # ---- A3. 跨页重叠：并入同一条 raw，不等于两页相加 ----
    with s4_db(s4db) as _c:
        _s4b3 = _c.execute(
            "SELECT board_size, versions, raw_rows, ann_date, dup_names FROM top10_board "
            "WHERE dataset='floatholders' AND ts_code='600003.SH' AND end_date=?",
            (S4_END,)).fetchone()
        _s4raw3 = _c.execute(
            "SELECT ann_date, seq FROM raw_top10_holder WHERE dataset='floatholders' "
            "AND ts_code='600003.SH' AND end_date=? ORDER BY ann_date, seq",
            (S4_END,)).fetchall()
        _s4cur3 = _c.execute(
            "SELECT rank_no, holder_name, hold_amount FROM cur_top10_holder "
            "WHERE dataset='floatholders' AND ts_code='600003.SH' AND end_date=? "
            "ORDER BY rank_no", (S4_END,)).fetchall()
        _s4b4 = _c.execute(
            "SELECT board_size, dup_names, raw_rows FROM top10_board "
            "WHERE dataset='floatholders' AND ts_code='600004.SH' AND end_date=?",
            (S4_END,)).fetchone()
    check("十大股东S4·跨页重叠并榜（600003 board_size=2 / versions=2 / raw_rows=3）",
          tuple(_s4b3), (2, 2, 3, "2026-11-05", 0))
    check("十大股东S4·跨页重叠在该股该公告下无重复 seq",
          _s4raw3, [("2026-10-30", 1), ("2026-11-05", 1), ("2026-11-05", 2)])
    check("十大股东S4·多公告取最新整榜（600003 取 2026-11-05 的戊650/己550）",
          [tuple(r) for r in _s4cur3], [(1, "戊", 650.0), (2, "己", 550.0)])
    check("十大股东S4·同公告同名两行各占一位（600004 board_size=3 / dup_names=2）",
          tuple(_s4b4), (3, 2, 3))
    with s4_db(s4db) as _c:
        _s4b_bj = _c.execute(
            "SELECT board_size FROM top10_board WHERE dataset='floatholders' "
            "AND ts_code='830001.BJ' AND end_date=?", (S4_END,)).fetchone()
        _s4cur_bj = _c.execute(
            "SELECT holder_name FROM cur_top10_holder WHERE dataset='floatholders' "
            "AND ts_code='830001.BJ' AND end_date=?", (S4_END,)).fetchall()
    # 说明：store.board() 走 normalize_ts_code（天然拒绝 .BJ），北交所榜单只能查库断言
    check("十大股东S4·.BJ 单独成榜（830001.BJ board_size=1 / cur 1 行）",
          (tuple(_s4b_bj), [r[0] for r in _s4cur_bj]), ((1,), ["丁"]))

    # ---- A4. 重复回填同一 fake：不新增只刷新，fetched_at 前移 ----
    s4clk[0] = "2026-12-18 10:05:00"
    s4r2 = s4store.ingest_period(
        "floatholders", S4_END, poster=s4_poster, page_limit=5, sleep_fn=s4_sleep,
    )
    check("十大股东S4·重复回填 rows_new=0 / rows_refreshed=12 / boards_changed=0",
          (s4r2.rows_new, s4r2.rows_refreshed, s4r2.boards_changed), (0, 12, 0))
    check("十大股东S4·重复回填仍 complete 且页数行数不变",
          (s4r2.complete, s4r2.pages, s4r2.rows_fetched), (True, 3, 13))
    with s4_db(s4db) as _c:
        _s4stat2 = _c.execute(
            "SELECT fetched_at, updated_at, run_id, boards, raw_rows, complete "
            "FROM top10_period_stat WHERE dataset='floatholders' AND end_date=?",
            (S4_END,)).fetchone()
    check("十大股东S4·重复回填刷新 fetched_at 与 run_id（计数不变）",
          tuple(_s4stat2), ("2026-12-18 10:05:00", "2026-12-18 10:05:00", s4r2.run_id, 6, 12, 1))

    # ---- A5. period_catalog：8 期降序 + 未回填占位 ----
    _s4cat = s4store.period_catalog("floatholders", limit=8)
    check("十大股东S4·期次目录 8 期降序（截至 2026-12-18 的已完成季末）",
          [p.end_date for p in _s4cat],
          ["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31",
           "2025-09-30", "2025-06-30", "2025-03-31", "2024-12-31"])
    check("十大股东S4·目录已回填期语义（boards/complete/is_full_market）",
          (_s4cat[0].boards, _s4cat[0].complete, _s4cat[0].is_full_market(5),
           _s4cat[0].is_full_market(10)), (6, True, True, False))
    check("十大股东S4·目录其余 7 期为未回填占位（boards=0 / complete=False）",
          [(p.boards, p.complete) for p in _s4cat[1:]], [(0, False)] * 7)
    check("十大股东S4·目录 limit=4 只给 4 期",
          [p.end_date for p in s4store.period_catalog("floatholders", limit=4)],
          ["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31"])

    # ---- A6. 失败回滚：先成功回填一期，再让第 2 页抛错 ----
    S4_END2 = "2026-06-30"
    s4_q2 = [
        s4_row("600001.SH", "老甲", 100.0, ann="20260830", end="20260630"),
        s4_row("600001.SH", "老乙", 90.0, ann="20260830", end="20260630"),
        s4_row("600002.SH", "老丙", 80.0, ann="20260830", end="20260630"),
    ]
    s4r3 = s4store.ingest_period(
        "floatholders", S4_END2, poster=s4_poster_of(s4_q2), page_limit=5, sleep_fn=s4_sleep,
    )
    check("十大股东S4·第二期回填 1 页 3 行 / 2 只成榜",
          (s4r3.pages, s4r3.rows_fetched, s4r3.rows_new, s4r3.boards), (1, 3, 3, 2))

    def s4_snap(path, end):
        """某期在库内的全部计数 + stat 全字段（回滚前后必须逐字段相同）。"""
        with s4_db(path) as _c:
            _st = _c.execute(
                "SELECT run_id, pages, raw_rows, raw_codes, shsz_codes, bj_codes, boards, "
                "multi_ann_codes, dup_name_codes, max_ann_date, complete, fetched_at, updated_at "
                "FROM top10_period_stat WHERE dataset='floatholders' AND end_date=?",
                (end,)).fetchone()
            _cnt = tuple(_c.execute(
                f"SELECT COUNT(*) FROM {t} WHERE dataset='floatholders' AND end_date=?",
                (end,)).fetchone()[0]
                for t in ("top10_board", "cur_top10_holder", "raw_top10_holder"))
            _sig = [tuple(r) for r in _c.execute(
                "SELECT ts_code, signature FROM top10_board WHERE dataset='floatholders' "
                "AND end_date=? ORDER BY ts_code", (end,))]
        return (_st, _cnt, _sig)

    _s4snap_before = s4_snap(s4db, S4_END2)
    s4_fail_calls = []

    def s4_fail_poster(api, params):
        """第 1 页满页（5 行）→ 第 2 页抛错，验证整期回滚。"""
        s4_fail_calls.append(dict(params))
        if params.get("offset"):
            raise top10_mod.Top10Error("boom-page2")
        return t10_payload([
            s4_row("600009.SH", f"补{i}", 100.0 + i, ann="20260830", end="20260630")
            for i in range(5)
        ])

    _s4err = ""
    try:
        s4store.ingest_period(
            "floatholders", S4_END2, poster=s4_fail_poster, page_limit=5, sleep_fn=s4_sleep)
    except top10_mod.Top10Error as _exc:
        _s4err = str(_exc)
    check("十大股东S4·第 2 页失败抛 Top10Error（且确实请求了 2 页）",
          ("boom-page2" in _s4err, len(s4_fail_calls)), (True, 2))
    check("十大股东S4·失败整期回滚（stat 全字段 / board·cur·raw 行数 / 签名全同）",
          s4_snap(s4db, S4_END2), _s4snap_before)
    check("十大股东S4·失败不留半截股票（600009 无榜）",
          s4store.board("floatholders", "600009.SH", S4_END2), None)
    _s4runf = s4store.runs(1)[0]
    check("十大股东S4·失败批次 run=failed 且 error 记原因",
          (_s4runf.kind, _s4runf.dataset, _s4runf.scope, _s4runf.status,
           "boom-page2" in _s4runf.error), ("period", "floatholders", S4_END2, "failed", True))

    # ---- A7. 取消：新库，should_cancel 第 2 次（第 2 页前）返回 True ----
    s4cdb = _tmp("selfcheck_top10_s4_cancel.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(s4cdb + _ext):
            os.remove(s4cdb + _ext)
    s4cstore = top10_mod.Top10Store(s4cdb, now_fn=lambda: "2026-12-18 10:00:00")
    s4cstore.ensure_schema()
    s4c_calls = []
    s4c_n = {"n": 0}

    def s4c_poster(api, params):
        s4c_calls.append(dict(params))
        return t10_payload(s4_page1)

    def s4c_cancel():
        """ ``should_cancel``：每页请求前调一次 —— 第 1 页放行、第 2 页前请求取消。"""
        s4c_n["n"] += 1
        return s4c_n["n"] >= 2

    _s4cexc = None
    try:
        s4cstore.ingest_period(
            "floatholders", S4_END, poster=s4c_poster, should_cancel=s4c_cancel,
            page_limit=5, sleep_fn=s4_sleep)
    except top10_mod.Top10Error as _exc:
        _s4cexc = _exc
    check("十大股东S4·取消抛 Top10Cancelled（且 isinstance Top10Error）",
          (type(_s4cexc).__name__, isinstance(_s4cexc, top10_mod.Top10Cancelled),
           isinstance(_s4cexc, top10_mod.Top10Error), "已取消" in str(_s4cexc)),
          ("Top10Cancelled", True, True, True))
    with s4_db(s4cdb) as _c:
        _s4ccnt = tuple(_c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in (
            "top10_board", "cur_top10_holder", "raw_top10_holder",
            "top10_period_stat", "top10_manual_merge"))
    check("十大股东S4·取消后新库不留行（board/cur/raw/stat/merge 全 0）", _s4ccnt, (0, 0, 0, 0, 0))
    check("十大股东S4·取消只发 1 次请求、should_cancel 被调 2 次",
          (len(s4c_calls), s4c_n["n"]), (1, 2))
    _s4crun = s4cstore.runs(1)[0]
    check("十大股东S4·取消批次 run=cancelled",
          (_s4crun.kind, _s4crun.scope, _s4crun.status, "已取消" in _s4crun.error),
          ("period", S4_END, "cancelled", True))

    # ---- A8. 空结果 / 非季末 / 非法日期 / max_pages 上限 ----
    def s4_empty_poster(api, params):
        return t10_payload([])

    _s4e = ""
    try:
        s4store.ingest_period(
            "floatholders", "2025-06-30", poster=s4_empty_poster, page_limit=5, sleep_fn=s4_sleep)
    except top10_mod.Top10Error as _exc:
        _s4e = str(_exc)
    check("十大股东S4·空结果抛 Top10Error", "未返回任何十大股东数据" in _s4e, True)
    with s4_db(s4db) as _c:
        _s4e_stat = _c.execute(
            "SELECT COUNT(*) FROM top10_period_stat WHERE end_date='2025-06-30'").fetchone()[0]
        _s4e_board = _c.execute(
            "SELECT COUNT(*) FROM top10_board WHERE end_date='2025-06-30'").fetchone()[0]
    check("十大股东S4·空结果不写 stat、不留榜（run 仍记 failed）",
          (_s4e_stat, _s4e_board, s4store.coverage("floatholders", "2025-06-30"),
           s4store.runs(1)[0].status), (0, 0, None, "failed"))
    _s4nrun = len(s4store.runs(20))
    _s4top = s4store.runs(1)[0].run_id
    _s4ncalls = len(s4_calls)
    _s4bad = ""
    try:
        s4store.ingest_period("floatholders", "2026-11-05", poster=s4_poster, page_limit=5)
    except top10_mod.Top10Error as _exc:
        _s4bad = str(_exc)
    _s4bad2 = ""
    try:
        s4store.ingest_period("floatholders", "2026-13-40", poster=s4_poster, page_limit=5)
    except top10_mod.Top10Error as _exc:
        _s4bad2 = str(_exc)
    check("十大股东S4·非季末期拒绝（提示含「季末」）", "季末" in _s4bad, True)
    check("十大股东S4·非法日期拒绝（提示含「日期」）", "日期" in _s4bad2, True)
    check("十大股东S4·两次参数校验失败都零请求、不记批次",
          (len(s4_calls), s4store.runs(1)[0].run_id, len(s4store.runs(20))),
          (_s4ncalls, _s4top, _s4nrun))
    _s4mpcalls = len(s4_calls)
    _s4mp = ""
    try:
        s4store.ingest_period(
            "floatholders", "2025-03-31", poster=s4_poster, page_limit=5, max_pages=2,
            sleep_fn=s4_sleep)
    except top10_mod.Top10Error as _exc:
        _s4mp = str(_exc)
    check("十大股东S4·页数上限中止（2 页上限、请求 2 页、提示含「超过 2 页」）",
          ("超过 2 页" in _s4mp, len(s4_calls) - _s4mpcalls,
           s4store.coverage("floatholders", "2025-03-31")), (True, 2, None))

    # ---- A9. 两口径独立：holders 走 top10_holders，stat 各自一行 ----
    s4_hcalls = []

    def s4_hold_poster(api, params):
        s4_hcalls.append((api, dict(params)))
        return t10_payload([s4_row("600100.SH", "独有", 42.0)])

    s4r_h = s4store.ingest_period(
        "holders", S4_END, poster=s4_hold_poster, page_limit=5, sleep_fn=s4_sleep)
    check("十大股东S4·holders 口头口径走 top10_holders 接口",
          (s4_hcalls[-1][0], s4r_h.dataset, s4r_h.rows_new, s4r_h.boards),
          ("top10_holders", "holders", 1, 1))
    with s4_db(s4db) as _c:
        _s4stats = {r[0]: tuple(r[1:]) for r in _c.execute(
            "SELECT dataset, boards, shsz_codes, raw_rows, complete FROM top10_period_stat "
            "WHERE end_date=?", (S4_END,))}
    check("十大股东S4·两口径 stat 各一行互不覆盖",
          (_s4stats.get("floatholders"), _s4stats.get("holders")),
          ((6, 5, 12, 1), (1, 1, 1, 1)))
    check("十大股东S4·两口径榜单互不可见",
          (s4store.board("floatholders", "600100.SH", S4_END),
           s4store.board("holders", "600100.SH", S4_END) is not None), (None, True))

    # ---- B. 页面 Top10Page：三按钮显隐 / 空闲文案 / 回填 / 取消 / 警示 / 期次回传 ----
    t10s4 = top10_page_mod.Top10Page(store=s4store)
    t10s4._last_activate = 0.0
    check("S4页·单股视角两回填按钮隐藏 · 报告期管理可见",
          (t10s4.btn_backfill_cur.isHidden(), t10s4.btn_backfill_prev.isHidden(),
           t10s4.btn_periods.isHidden()), (True, True, False))
    t10s4.btn_view_cross.click()
    app.processEvents()
    check("S4页·跨股显示回填本期与报告期管理",
          (t10s4._view, t10s4.btn_backfill_cur.isHidden(), t10s4.btn_periods.isHidden()),
          ("cross", False, False))
    check("S4页·跨股默认期次对，有对比期 → 回填对比期可见",
          (t10s4._cur_end, t10s4._prev_end, t10s4.btn_backfill_prev.isHidden()),
          ("2026-09-30", "2026-06-30", False))
    t10s4.cb_prev.setCurrentIndex(t10s4.cb_prev.findData(""))
    app.processEvents()
    check("S4页·不设对比期时回填对比期隐藏",
          (t10s4._prev_end, t10s4.btn_backfill_prev.isHidden()), ("", True))
    t10s4.cb_prev.setCurrentIndex(t10s4.cb_prev.findData("2026-06-30"))
    app.processEvents()
    check("S4页·重设对比期后按钮再现且可用",
          (t10s4._prev_end, t10s4.btn_backfill_prev.isHidden(),
           t10s4.btn_backfill_prev.isEnabled()), ("2026-06-30", False, True))
    check("S4页·空闲文案随覆盖（大池 → 两期都算样本 → 回填…）",
          (t10s4._universe > 5000, t10s4.btn_backfill_cur.text(),
           t10s4.btn_backfill_prev.text()),
          (True, "回填本期", "回填对比期"))
    t10s4._universe = 5            # 本期 boards=6/沪深 5 → 全市场；对比期沪深 2 → 样本
    t10s4._reload_from_local(cur="2026-09-30", prev="2026-06-30")
    app.processEvents()
    check("S4页·全市场期的空闲文案变刷新本期（对比期仍回填）",
          (t10s4.btn_backfill_cur.text(), t10s4.btn_backfill_prev.text()),
          ("刷新本期", "回填对比期"))

    # ---- B2. 跨股回填本期（fake 单页 3 只，< PAGE_LIMIT 即收尾）----
    t10s4._universe = 0
    t10s4._reload_from_local()
    app.processEvents()
    t10s4.cb_cur.setCurrentIndex(t10s4.cb_cur.findData("2026-06-30"))
    app.processEvents()
    check("S4页·切本期到 2026-06-30，原对比期让位改由 2026-09-30 当对比期",
          (t10s4._cur_end, t10s4._prev_end), ("2026-06-30", "2026-09-30"))
    s4pg_calls = []
    s4p_items = [
        s4_row("600007.SH", "庚", 60.0, ann="20260830", end="20260630"),
        s4_row("600008.SH", "辛", 50.0, ann="20260830", end="20260630"),
        s4_row("600009.SH", "壬", 40.0, ann="20260830", end="20260630"),
    ]

    def s4_page_poster(api, params):
        s4pg_calls.append((api, dict(params)))
        return t10_payload(s4p_items)

    t10s4._poster = s4_page_poster
    check("S4页·回填本期按钮可用", t10s4.btn_backfill_cur.isEnabled(), True)
    t10s4.btn_backfill_cur.click()
    check("S4页·回填启动：忙碌 + 按钮变取消 + 另一枚与期次/口径/视角/读取/期次管理全禁用",
          (t10s4._busy, t10s4._backfill, t10s4.btn_backfill_cur.text(),
           t10s4.btn_backfill_prev.isEnabled(), t10s4.cb_cur.isEnabled(),
           t10s4.cb_prev.isEnabled(), t10s4.cb_dataset.isEnabled(),
           t10s4.btn_view_stock.isEnabled(), t10s4.btn_view_cross.isEnabled(),
           t10s4.btn_read.isEnabled(), t10s4.btn_periods.isEnabled()),
          (True, ("cur", "floatholders", "2026-06-30"), "取消",
           False, False, False, False, False, False, False, False))
    check("S4页·回填已结束（_busy 回落）", s4_wait_done(t10s4), False)
    check("S4页·回填后状态复位（_backfill/_worker/取消标记）",
          (t10s4._busy, t10s4._backfill, t10s4._backfill_worker,
           t10s4._backfill_cancel_requested), (False, None, None, False))
    check("S4页·回填请求参数（period=20260630，无 limit）",
          s4pg_calls, [("top10_floatholders", {"period": "20260630"})])
    _s4phint = t10s4.lb_hint.text()
    check("S4页·回填完成提示（期/页/行/沪深/耗时/新增/变更）",
          (_s4phint.startswith("2026-06-30 回填完成 · 1 页 · 3 行 · 沪深 5 只 · "),
           _s4phint.endswith(" s · 新增 3 行 · 变更 3 期")), (True, True))
    check("S4页·回填后该期覆盖更新（boards 5 / 沪深 5 / complete）",
          (t10s4._period_map["2026-06-30"].boards, t10s4._period_map["2026-06-30"].shsz_stocks,
           t10s4._period_map["2026-06-30"].complete, t10s4._agg.stocks_cur),
          (5, 5, True, 5))
    check("S4页·回填后保持原期次选择",
          (t10s4._cur_end, t10s4._prev_end), ("2026-06-30", "2026-09-30"))
    check("S4页·回填后控件恢复",
          (t10s4.btn_backfill_cur.isEnabled(), t10s4.btn_backfill_cur.text(),
           t10s4.btn_backfill_prev.isEnabled(), t10s4.cb_cur.isEnabled(),
           t10s4.btn_read.isEnabled(), t10s4.btn_periods.isEnabled(),
           t10s4.btn_view_stock.isEnabled(), t10s4.cb_dataset.isEnabled()),
          (True, "回填本期", True, True, True, True, True, True))

    # ---- B3. 页面取消：满页慢 fake（=PAGE_LIMIT 行）→ 运行中再点同一枚=取消 ----
    def s4_slow_poster(api, params):
        """满页（PAGE_LIMIT 行）慢 fake：让取消落在「第 1 页返回后、第 2 页请求前」。"""
        time.sleep(0.1)
        _end = params.get("period", "")
        return t10_payload([
            s4_row("600200.SH", f"慢{i}", 1000.0 + i, ann="20261105", end=_end)
            for i in range(top10_mod.PAGE_LIMIT)
        ])

    t10s4._poster = s4_slow_poster
    _s4b_before = s4store.coverage("floatholders", "2026-06-30")
    t10s4.btn_backfill_cur.click()
    check("S4页·回填运行中同一枚按钮变取消且可点",
          (t10s4._backfill, t10s4.btn_backfill_cur.text(),
           t10s4.btn_backfill_cur.isEnabled()),
          (("cur", "floatholders", "2026-06-30"), "取消", True))
    t10s4.btn_backfill_cur.click()
    check("S4页·运行中再点=请求取消（标记 / 取消中… / 禁用 / 提示）",
          (t10s4._backfill_cancel_requested, t10s4.btn_backfill_cur.text(),
           t10s4.btn_backfill_cur.isEnabled(), t10s4.lb_hint.text()),
          (True, "取消中…", False, "正在取消…（当前页返回后停止，本期不写入）"))
    check("S4页·取消已结束（_busy 回落）", s4_wait_done(t10s4), False)
    check("S4页·取消提示为「已取消 · 期 未写入」",
          t10s4.lb_hint.text(), "已取消 · 2026-06-30 未写入")
    check("S4页·取消后状态复位",
          (t10s4._backfill, t10s4._backfill_worker, t10s4._backfill_cancel_requested,
           t10s4._busy), (None, None, False, False))
    check("S4页·取消不写库（该期 coverage 一字不变）",
          (s4store.coverage("floatholders", "2026-06-30") == _s4b_before,
           t10s4._period_map["2026-06-30"].boards), (True, 5))
    check("S4页·取消后控件恢复",
          (t10s4.btn_backfill_cur.isEnabled(), t10s4.btn_backfill_cur.text(),
           t10s4.btn_read.isEnabled(), t10s4.btn_periods.isEnabled()),
          (True, "回填本期", True, True))

    # ---- B4. 全市场 / 混合态警示（真实库路径 + PeriodCoverage 三分支）----
    t10s4._universe = 5
    t10s4._reload_from_local(cur="2026-06-30", prev="")
    app.processEvents()
    check("S4页·仅本期全市场且无对比期 → 无警示",
          (t10s4._cross_warn_text()[0], t10s4.lb_warn.text(), t10s4.lb_warn.isHidden()),
          ("", "", True))
    check("S4页·样本文案·全市场", t10s4._sample_text(), "全市场 · 沪深 5 只")
    t10s4._universe = 10
    t10s4._reload_from_local(cur="2026-06-30", prev="")
    app.processEvents()
    check("S4页·覆盖不足 80% → 样本警示（lb_warn 可见）",
          (t10s4._cross_warn_text()[0], t10s4.lb_warn.text(), t10s4.lb_warn.isHidden()),
          ("样本视图 · 基于本地 5 只（沪深全市场 10 只，未回填）",
           "样本视图 · 基于本地 5 只（沪深全市场 10 只，未回填）", False))
    check("S4页·样本文案·样本", t10s4._sample_text(),
          "样本 5 只（沪深全市场 10 只，未回填）")
    t10s4._period_map = {
        "2026-09-30": top10_mod.PeriodCoverage(
            "floatholders", "2026-09-30", boards=5, shsz_stocks=5, complete=True),
        "2026-06-30": top10_mod.PeriodCoverage(
            "floatholders", "2026-06-30", boards=5, shsz_stocks=5, complete=True),
        "2026-03-31": top10_mod.PeriodCoverage(
            "floatholders", "2026-03-31", boards=2, shsz_stocks=2, complete=True),
    }
    t10s4._universe = 5
    t10s4._cur_end, t10s4._prev_end = "2026-06-30", ""
    check("S4页·警示·本期全市场 + 无对比期 → 空", t10s4._cross_warn_text()[0], "")
    t10s4._prev_end = "2026-09-30"
    check("S4页·警示·本期与对比期都全市场 → 空", t10s4._cross_warn_text()[0], "")
    t10s4._prev_end = "2026-03-31"
    check("S4页·警示·对比期为样本",
          t10s4._cross_warn_text()[0], "对比期 2026-03-31 为样本视图 · 基于本地 2 只（未回填）")
    t10s4._cur_end, t10s4._prev_end = "2026-03-31", "2026-09-30"
    check("S4页·警示·本期为样本",
          t10s4._cross_warn_text()[0], "本期 2026-03-31 为样本视图 · 基于本地 2 只（未回填）")
    t10s4._period_map["2025-12-31"] = top10_mod.PeriodCoverage(
        "floatholders", "2025-12-31", boards=2, shsz_stocks=2, complete=True)
    t10s4._cur_end, t10s4._prev_end = "2026-03-31", "2025-12-31"
    check("S4页·警示·两期都是样本",
          t10s4._cross_warn_text()[0],
          "样本视图 · 本期 2 只 / 对比期 2 只（沪深全市场 5 只，未回填）")

    # ---- B5. _on_periods_changed：库里多了一期 → 页面重读且保留选择 ----
    s4_p031 = [
        s4_row("600007.SH", "庚", 61.0, ann="20260430", end="20260331"),
        s4_row("600008.SH", "辛", 51.0, ann="20260430", end="20260331"),
        s4_row("600009.SH", "壬", 41.0, ann="20260430", end="20260331"),
    ]
    s4store.ingest_period(
        "floatholders", "2026-03-31", poster=s4_poster_of(s4_p031), page_limit=10,
        sleep_fn=s4_sleep)
    _s4plen_before = len(t10s4._periods)
    t10s4._cur_end, t10s4._prev_end = "2026-06-30", "2026-09-30"
    t10s4._universe = 0
    t10s4._on_periods_changed()
    app.processEvents()
    check("S4页·_on_periods_changed 重读期次（2 → 3 期）且保留选择",
          (_s4plen_before, [p.end_date for p in t10s4._periods],
           t10s4._cur_end, t10s4._prev_end, t10s4._universe > 5000),
          (2, ["2026-09-30", "2026-06-30", "2026-03-31"], "2026-06-30", "2026-09-30", True))
    check("S4页·_on_periods_changed 后回填按钮重同步（样本 → 回填本期）",
          (t10s4.btn_backfill_cur.isEnabled(), t10s4.btn_backfill_cur.text(),
           t10s4.btn_backfill_prev.text()), (True, "回填本期", "回填对比期"))
    t10s4.deleteLater()
    app.processEvents()

    # ---- C. 原 Top10PeriodDialog 的纯函数 / 列常量（C3 该对话框已退场；docs/46） ----
    # C1 纯函数：period_state（顺序敏感）+ period_cell 各列文案
    _s4c_none = top10_mod.PeriodCoverage("floatholders", "2026-09-30")
    _s4c_smp = top10_mod.PeriodCoverage(
        "floatholders", "2026-03-31", boards=2, shsz_stocks=2, raw_rows=2,
        max_ann_date="2026-04-30", complete=True, fetched_at="2026-12-18 10:00:00",
        pages=1)
    _s4c_full = top10_mod.PeriodCoverage(
        "floatholders", "2026-06-30", boards=5, shsz_stocks=5, bj_stocks=1, raw_rows=12,
        multi_ann_codes=1, dup_name_codes=2, max_ann_date="2026-08-30", complete=True,
        fetched_at="2026-12-18 10:05:00", pages=3)
    check("S4对话框·period_state 四态（未回填/样本/全市场/回填中）",
          (s4dlg_mod.period_state(_s4c_none, 5), s4dlg_mod.period_state(_s4c_smp, 5),
           s4dlg_mod.period_state(_s4c_full, 5), s4dlg_mod.period_state(_s4c_full, 10),
           s4dlg_mod.period_state(_s4c_full, 5, "2026-06-30"),
           s4dlg_mod.period_state(_s4c_none, 5, "2026-09-30")),
          ("未回填", "样本", "全市场", "样本", "回填中", "回填中"))
    check("S4对话框·period_cell 未回填行（数值列占位 —）",
          [s4dlg_mod.period_cell(_s4c_none, k, 5) for k in s4dlg_mod.PERIOD_KEYS],
          ["2026-09-30", "三季报", "2026-10-31", "未回填", "—", "—", "—", "—", "—"])
    check("S4对话框·period_cell 已回填行",
          [s4dlg_mod.period_cell(_s4c_full, k, 5) for k in s4dlg_mod.PERIOD_KEYS],
          ["2026-06-30", "半年报", "2026-08-31", "全市场", "5 只", "12", "1",
           "2026-08-30", "2026-12-18 10:05:00"])
    check("S4对话框·period_cell 回填中覆盖状态列",
          s4dlg_mod.period_cell(_s4c_full, "state", 5, "2026-06-30"), "回填中")
    check("S4对话框·period_tooltip 五要素",
          all(_t in s4dlg_mod.period_tooltip(_s4c_full, 5) for _t in (
              "覆盖 5 只（北交所 1 只）", "原始 12 行", "多公告 1 只",
              "同名重复 2 只", "页数 3", "最晚公告 2026-08-30",
              "最近回填 2026-12-18 10:05:00", "状态 全市场")), True)

    # C3（docs/46）：Top10PeriodDialog / Top10PeriodModel 已退场，仅保留纯函数与列常量断言（上方 6 条 + 下方 2 条）
    check("S4残留·列键顺序（PERIOD_KEYS = 9 列键）", s4dlg_mod.PERIOD_KEYS,
          ["end_date", "kind", "deadline", "state", "coverage", "raw_rows", "multi",
           "max_ann", "fetched_at"])
    check("S4残留·列宽合计 814（PERIOD_COLUMNS 第 3 列）",
          [s4dlg_mod.PERIOD_COLUMNS[i][2] for i in range(9)],
          [92, 78, 88, 112, 92, 88, 68, 88, 108])

    # ---- D. 回填过程日志：开始/每页(has_more,count)/规范化/取数完成/完成、取消、失败 ----
    _s4log_lines: list[str] = []

    class _S4LogCap(logging.Handler):
        def emit(self, record):
            _s4log_lines.append(record.getMessage())

    _s4cap = _S4LogCap(level=logging.INFO)
    top10_mod.log.addHandler(_s4cap)
    try:
        s4ldb = _tmp("selfcheck_top10_s4_log.db")
        for _ext in ("", "-wal", "-shm"):
            if os.path.exists(s4ldb + _ext):
                os.remove(s4ldb + _ext)
        s4lstore = top10_mod.Top10Store(s4ldb, now_fn=lambda: "2026-12-18 12:00:00")
        s4l_rows = [
            s4_row("600301.SH", "声甲", 900.0),
            s4_row("600301.SH", "声乙", 800.0),
            s4_row("600302.SH", "声丙", 700.0),
        ]
        s4lstore.ingest_period(
            "floatholders", "2026-09-30", poster=s4_poster_of(s4l_rows),
            page_limit=5, sleep_fn=s4_sleep,
        )
        _s4log_ok = list(_s4log_lines)
        _s4log_lines.clear()

        def s4l_cancel():
            return True

        try:
            s4lstore.ingest_period(
                "floatholders", "2026-06-30", poster=s4_poster_of(s4l_rows),
                page_limit=5, sleep_fn=s4_sleep, should_cancel=s4l_cancel,
            )
        except top10_mod.Top10Cancelled:
            pass
        _s4log_cancel = list(_s4log_lines)
        _s4log_lines.clear()

        def s4l_boom(api, params):
            raise RuntimeError("log-boom")

        try:
            s4lstore.ingest_period(
                "floatholders", "2026-03-31", poster=s4l_boom,
                page_limit=5, sleep_fn=s4_sleep,
            )
        except top10_mod.Top10Error:
            pass
        _s4log_fail = list(_s4log_lines)
    finally:
        top10_mod.log.removeHandler(_s4cap)
    check("S4日志·成功回填含 开始/取数页/规范化/取数完成/完成（附耗时）",
          (any(l.startswith("十大股东回填开始 · 十大流通股东 · floatholders · 期次=2026-09-30")
               and "运行#" in l for l in _s4log_ok),
           any(l.startswith("十大股东回填取数 · 期次=2026-09-30 · 第 1 页 · offset=0 · 返回 3 行")
               and "has_more=" in l and "count=" in l for l in _s4log_ok),
           any(l.startswith("十大股东回填规范化 · 2026-09-30 · 接口 3 行 → 去重 3 行 → 2 份公告"
                            " → 规范 3 行 / 2 只股票") for l in _s4log_ok),
           any(l.startswith("十大股东回填取数完成 · 2026-09-30 · 十大流通股东 · 共 1 页")
               for l in _s4log_ok),
           any(l.startswith("十大股东回填完成 · 2026-09-30 · 十大流通股东 · 回填完成 · 1 页")
               and "取数 " in l and "规范化 " in l and "写库 " in l for l in _s4log_ok)),
          (True, True, True, True, True))
    check("S4日志·取消记录（取数取消 + 回填已取消）",
          (any(l.startswith("十大股东回填取数取消 · 2026-06-30 · 第 1 页前") for l in _s4log_cancel),
           any(l.startswith("十大股东回填已取消 · 2026-06-30 · 运行#") and "未写入本期" in l
               for l in _s4log_cancel)),
          (True, True))
    check("S4日志·失败记录（取数失败 + 回填失败）",
          (any(l.startswith("十大股东回填取数失败 · 2026-03-31 · 已取 0 页 / 0 行：log-boom")
               for l in _s4log_fail),
           any(l.startswith("十大股东回填失败 · 2026-03-31 · 运行#") and "Top10Error" in l
               for l in _s4log_fail)),
          (True, True))

    # ==== 11.7) 十大股东 多股·按期全市场明细（docs/36 方案 A）：数据层 period_holders + 长表页面 ====
    # 复用 11.5 的 t10store 做页面基本路径（floatholders 4 期 × 000002/600000/600519/600817；000002 来自 11.5 单股异步拉取）；
    # 另建 t10hstore 做数据层专项（含 .BJ / 多公告 / 同名重复 / 手工合并）；另建 t10mpstore 做分页/导出/全市场。
    # 全部离线（fake poster）+ 临时库，不碰 data/rating.db。
    from dataclasses import is_dataclass as _m7_is_dc  # noqa: E402

    def _m7_row(ts, name, amt, typ="机构", ann="20261030", end="20260930",
                ratio=1.0, float_ratio=0.5, chg=0.0):
        """多股明细 fake 的一行（字段序同 TOP10_FIELDS；ratio=None 造缺失）。"""
        return [ts, ann, end, name, amt, ratio, float_ratio, chg, typ]

    M7_END = "2026-09-30"

    # ---- A. 数据层：PeriodHolderRow + Top10Store.period_holders()（临时库 t10hstore）----
    # 夹具：000001.SZ 丙 / 600001.SH 甲1甲2甲3 / 600002.SH 重复人×2+乙 /
    #       600003.SH 两公告（取最新）/ 830001.BJ 北1北2（默认排除）
    t10hdb = _tmp("selfcheck_top10_period.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(t10hdb + _ext):
            os.remove(t10hdb + _ext)
    t10hstore = top10_mod.Top10Store(t10hdb, now_fn=lambda: "2026-12-18 10:00:00")
    t10hstore.ensure_schema()
    _m7_items = [
        _m7_row("000001.SZ", "丙", 600.0),
        _m7_row("600001.SH", "甲1", 1000.0, chg=10.0),
        _m7_row("600001.SH", "甲2", 900.0, chg=-20.0),
        _m7_row("600001.SH", "甲3", 800.0, chg=0.0),
        _m7_row("600002.SH", "重复人", 700.0, typ="自然人"),
        _m7_row("600002.SH", "重复人", 300.0, typ="自然人"),
        _m7_row("600002.SH", "乙", 500.0),
        _m7_row("600003.SH", "戊", 600.0, ann="20261030"),
        _m7_row("600003.SH", "己", 500.0, ann="20261030"),
        _m7_row("600003.SH", "戊", 650.0, ann="20261105"),
        _m7_row("600003.SH", "己", 550.0, ann="20261105"),
        _m7_row("830001.BJ", "北1", 400.0),
        _m7_row("830001.BJ", "北2", 200.0),
    ]

    def _m7_poster(api, params):
        return t10_payload(list(_m7_items))

    _m7res = t10hstore.ingest_period(
        "floatholders", M7_END, poster=_m7_poster, page_limit=100,
        sleep_fn=lambda _s: None)
    check("多股数据·夹具入库 5 只成榜（含 .BJ）+ 沪深 4 只",
          (_m7res.boards, _m7res.complete, len(t10hstore.list_periods("floatholders"))),
          (5, True, 1))

    _m7rows = t10hstore.period_holders("floatholders", M7_END)
    _m7all = t10hstore.period_holders("floatholders", M7_END, include_bj=True)
    check("多股数据·period_holders 行数（沪深 9 / 含北交所 11）且默认排除 .BJ",
          (len(_m7rows), len(_m7all), any(r.ts_code.endswith(".BJ") for r in _m7rows),
           sum(1 for r in _m7all if r.ts_code.endswith(".BJ"))),
          (9, 11, False, 2))
    check("多股数据·行对象 PeriodHolderRow（frozen slots dataclass）",
          (_m7_is_dc(_m7rows[0]), isinstance(_m7rows[0], top10_mod.PeriodHolderRow),
           top10_mod.PeriodHolderRow.__dataclass_params__.frozen,
           hasattr(_m7rows[0], "__dict__")),
          (True, True, True, False))
    check("多股数据·按 ts_code + rank_no 升序（同票名次 1..N / .BJ 在末尾）",
          ([(r.ts_code, r.rank_no) for r in _m7rows],
           [(r.ts_code, r.rank_no) for r in _m7all[-2:]],
           [r.rank_no for r in _m7rows if r.ts_code == "600001.SH"]),
          ([("000001.SZ", 1), ("600001.SH", 1), ("600001.SH", 2), ("600001.SH", 3),
            ("600002.SH", 1), ("600002.SH", 2), ("600002.SH", 3),
            ("600003.SH", 1), ("600003.SH", 2)],
           [("830001.BJ", 1), ("830001.BJ", 2)], [1, 2, 3]))
    _m7first = _m7rows[0]
    check("多股数据·首行字段（代码/期次/公告日/名次/股东/类型/持股/比例/变动/标注）",
          (_m7first.ts_code, _m7first.end_date, _m7first.ann_date, _m7first.rank_no,
           _m7first.holder_name, _m7first.holder_type, _m7first.hold_amount,
           _m7first.hold_ratio, _m7first.hold_float_ratio, _m7first.hold_change,
           _m7first.dup_name, _m7first.tie, _m7first.merged_rows, _m7first.versions),
          ("000001.SZ", "2026-09-30", "2026-10-30", 1, "丙", "机构", 600.0,
           1.0, 0.5, 0.0, False, False, 0, 1))
    _m7b3 = [r for r in _m7rows if r.ts_code == "600003.SH"]
    check("多股数据·多公告取最新整榜（600003 versions=2 / 650·550 / 公告 2026-11-05）",
          ([(r.holder_name, r.hold_amount, r.versions, r.ann_date) for r in _m7b3],
           [r.versions for r in _m7rows if r.ts_code == "600001.SH"]),
          ([("戊", 650.0, 2, "2026-11-05"), ("己", 550.0, 2, "2026-11-05")], [1, 1, 1]))
    _m7b2 = [r for r in _m7rows if r.ts_code == "600002.SH"]
    check("多股数据·同名重复原样保留（重复人 2 行 dup_name=True / merged_rows=0）",
          [(r.holder_name, bool(r.dup_name), r.merged_rows) for r in _m7b2],
          [("重复人", True, 0), ("乙", False, 0), ("重复人", True, 0)])

    # 缓存：同参命中同一对象；LRU 上限 2；invalidate 清空后重建
    check("多股数据·同参第二次命中缓存（同一对象）",
          t10hstore.period_holders("floatholders", M7_END) is _m7rows, True)
    t10hstore.period_holders("floatholders", "2025-09-30")
    check("多股数据·LRU 上限 2 项（第 3 个键淘汰最旧）",
          (len(t10hstore._period_cache),
           ("floatholders", "2025-09-30", False) in t10hstore._period_cache,
           ("floatholders", M7_END, False) in t10hstore._period_cache,
           ("floatholders", M7_END, True) in t10hstore._period_cache),
          (2, True, True, False))
    t10hstore.invalidate()
    check("多股数据·invalidate 清空 period 缓存",
          len(t10hstore._period_cache), 0)
    _m7rows2 = t10hstore.period_holders("floatholders", M7_END)
    check("多股数据·invalidate 后重建新对象（非同一引用，内容一致）",
          (_m7rows2 is _m7rows, len(_m7rows2)), (False, 9))

    # 手工合并口径对齐：set_merge 折叠同名 → 与单股 board() 逐字段一致
    _m7ok = t10hstore.set_merge("floatholders", "600002.SH", M7_END, "重复人")
    check("多股数据·set_merge 成功并清缓存",
          (_m7ok, len(t10hstore._period_cache)), (True, 0))
    _m7m = [r for r in t10hstore.period_holders("floatholders", M7_END)
            if r.ts_code == "600002.SH"]
    _m7board = t10hstore.board("floatholders", "600002.SH", M7_END)
    check("多股数据·手工合并折叠（3→2 行 / 合并行 merged_rows=2 / 金额比例求和重排名次）",
          [(r.holder_name, r.rank_no, r.hold_amount, r.hold_ratio,
            r.hold_float_ratio, r.hold_change, r.merged_rows) for r in _m7m],
          [("重复人", 1, 1000.0, 2.0, 1.0, 0.0, 2), ("乙", 2, 500.0, 1.0, 0.5, 0.0, 0)])
    check("多股数据·period_holders 与单股 board() 口径逐字段一致",
          [(r.rank_no, r.holder_name, r.holder_type, r.hold_amount, r.hold_ratio,
            r.hold_float_ratio, r.hold_change, r.dup_name, r.tie, r.merged_rows)
           for r in _m7m],
          [(t.rank_no, t.holder_name, t.holder_type, t.hold_amount, t.hold_ratio,
            t.hold_float_ratio, t.hold_change, t.dup_name, t.tie, t.merged_rows)
           for t in _m7board.rows])
    check("多股数据·合并后该期总行数 9 → 8",
          len(t10hstore.period_holders("floatholders", M7_END)), 8)
    _m7clr = t10hstore.clear_merge("floatholders", "600002.SH", M7_END, "重复人")
    check("多股数据·取消合并恢复 9 行（重复人 2 行原样）",
          (_m7clr, len(t10hstore.period_holders("floatholders", M7_END)),
           [r.merged_rows for r in t10hstore.period_holders("floatholders", M7_END)
            if r.ts_code == "600002.SH"]),
          (True, 9, [0, 0, 0]))

    # 容错 / 只读
    _m7bad = ""
    try:
        t10hstore.period_holders("bogus", M7_END)
    except top10_mod.Top10Error as _exc:
        _m7bad = str(_exc)
    check("多股数据·非法口径抛 Top10Error", "未知口径" in _m7bad, True)
    check("多股数据·非法/空/无数据期返回 []（口径无数据也 []）",
          (t10hstore.period_holders("floatholders", "bad-date"),
           t10hstore.period_holders("floatholders", ""),
           t10hstore.period_holders("floatholders", None),
           t10hstore.period_holders("floatholders", "2020-03-31"),
           t10hstore.period_holders("holders", M7_END)),
          ([], [], [], [], []))
    check("多股数据·8 位紧凑日期同结果（20260930）",
          len(t10hstore.period_holders("floatholders", "20260930")), 9)

    def _m7_counts(path):
        _conn = sqlite3.connect(path)
        try:
            return tuple(
                _conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in (
                    "raw_top10_holder", "top10_board", "cur_top10_holder",
                    "top10_period_stat", "top10_ingest_run", "top10_manual_merge")
            )
        finally:
            _conn.close()

    _m7cnt0 = _m7_counts(t10hdb)
    t10hstore.invalidate()
    t10hstore.period_holders("floatholders", M7_END, include_bj=True)
    check("多股数据·period_holders 只读（六表行数前后一致）",
          _m7_counts(t10hdb), _m7cnt0)

    # ---- B. 页面基本路径：多股视角（复用 t10store；floatholders 2026-09-30 共 29 行）----
    t10m = top10_page_mod.Top10Page(store=t10store)
    t10m._last_activate = 0.0
    app.processEvents()
    check("多股页·初始仍是单股视角（栈 0）",
          (t10m._view, t10m.stack_filters.currentIndex()), ("stock", 0))
    check("多股页·视角按钮（多股 / 50 / chip / 入组 / tooltip 全市场·按期·无「双击」·行=股票×股东）",
          (t10m.btn_view_multi.text(), t10m.btn_view_multi.width(),
           t10m.btn_view_multi.objectName(),
           t10m.btn_view_multi in t10m.view_group.buttons(),
           "全市场" in t10m.btn_view_multi.toolTip(),
           "按期" in t10m.btn_view_multi.toolTip(),
           "双击" not in t10m.btn_view_multi.toolTip(),
           "行=股票×股东" in t10m.btn_view_multi.toolTip()),
          ("多股", 50, "chip", True, True, True, True, True))
    check("多股页·矩阵遗留全下线（btn_add_multi / 清单控件 / 计数 / 退出勾选）",
          (hasattr(t10m, "btn_add_multi"), hasattr(t10m, "cb_multi_add"),
           hasattr(t10m, "lb_multi_list"), hasattr(t10m, "cb_count_multi"),
           hasattr(t10m, "chk_multi_exit"), hasattr(t10m, "lb_multi_count")),
          (False, False, False, False, False, False))

    t10m.btn_view_multi.click()
    app.processEvents()
    check("多股页·切到多股视角（栈 2 / 选中）",
          (t10m._view, t10m.stack_filters.currentIndex(),
           t10m.btn_view_multi.isChecked()), ("multi", 2, True))
    check("多股页·列 = MULTI_COLUMNS 11 列（含行业，总宽 990 ≤ 内宽 1006）+ 量词「行」",
          (t10m.model.columnCount(), t10m.COL_KEYS == top10_page_mod.MULTI_COL_KEYS,
           t10m.COL_KEYS, sum(w for _k, _l, w in t10m.model._columns),
           sum(w for _k, _l, w in t10m.model._columns) <= 1006,
           t10m.ROW_UNIT, t10m.status_payload()["unit"]),
          (11, True,
           ["stock_code", "stock_name", "holder_name", "holder_type", "industry",
            "hold_amount", "hold_ratio", "hold_float_ratio", "hold_change", "rank",
            "ann_date"],
           990, True, "行", "行"))
    check("多股页·分页选项 50–1000 无「全部」且默认 100",
          ([t10m.cb_page.itemText(i) for i in range(t10m.cb_page.count())],
           t10m.cb_page.currentText()),
          (["50", "100", "200", "500", "1000"], "100"))
    check("多股页·默认排序 stock_code 升序（下拉 / 排序键 / 方向一致）",
          (t10m._sort_key, t10m._sort_desc, t10m.cb_order.currentIndex(),
           t10m.cb_order.currentText(), t10m.cb_sort.currentData(),
           t10m.DEFAULT_SORT, t10m.SORT_ATTR["stock_code"]),
          ("stock_code", False, 1, "升序", "stock_code", "stock_code", "stock_code"))
    check("多股页·控件显隐（对比期/回填对比期隐藏；回填本期/报告期管理/读取本地可见）",
          (t10m.cb_stock.isHidden(), t10m.cb_scope.isHidden(), t10m.btn_fetch.isHidden(),
           t10m.cb_prev.isHidden(), t10m.btn_backfill_prev.isHidden(),
           t10m.btn_backfill_cur.isHidden(), t10m.btn_periods.isHidden(),
           t10m.btn_read.isHidden(), t10m.btn_read.isEnabled()),
          (True, True, True, True, True, False, False, False, True))

    # 默认数据：2026-09-30 全市场明细（4 只 × 榜行数：000002 3 + 600000 3 + 600519 10 + 600817 13 = 29）
    _m7names = t10m._stock_names()
    check("多股页·默认期次/行数（单期，无对比期）",
          (t10m._cur_end, t10m._prev_end, len(t10m._rows_all), len(t10m._rows_view)),
          ("2026-09-30", "", 29, 29))
    _m7c0 = t10m._rows_view[0]
    check("多股页·默认首行（代码升序：000002 第 1 名 平安股东3；票连续 4 票）",
          (_m7c0.stock_code, _m7c0.ts_code, _m7c0.holder_name, _m7c0.rank,
           len([1 for _i, _r in enumerate(t10m._rows_view)
                if _i == 0 or t10m._rows_view[_i - 1].stock_code != _r.stock_code])),
          ("000002", "000002.SZ", "平安股东3", 1, 4))
    check("多股页·股票名称走 SwMap（缺名容错：一致于 _stock_names() 或 —）",
          (_m7c0.stock_name, _m7c0.stock_name or "—"),
          (_m7names.get("000002", ""), _m7names.get("000002", "") or "—"))
    check("多股页·统计行 / 提示行（共 29 行 · 口径 · 期次 · 样本只数）",
          (t10m.lb_stat.text(), t10m.lb_hint.text()),
          ("共 29 行", "共 29 行 · 十大流通股东 · 2026-09-30 · 样本 4 只"))
    check("多股页·公告日显示（2026-10-30）",
          (top10_page_mod.display_text(_m7c0, "ann_date"), _m7c0.ann_date),
          ("2026-10-30", "2026-10-30"))
    _m7dup = next(r for r in t10m._rows_all
                  if r.stock_code == "600817" and r.holder_name == "重复人")
    check("多股页·同名重复行原样保留（600817 重复人 2 行 / dup_name）",
          (sum(1 for r in t10m._rows_all
               if r.stock_code == "600817" and r.holder_name == "重复人"),
           _m7dup.dup_name, _m7dup.merged_rows), (2, True, 0))

    # ---- 行业列（docs/37 方案 A2）：本地 SwMap 的申万一级 / 二级 → 「一级 / 二级」----
    _m7sw = get_map()
    _m7ind: dict[str, tuple[str, str]] = {}
    for _r in t10m._rows_all:
        _m7ind.setdefault(_r.stock_code, (_r.l1_name, _r.l2_name))
    _m7ind_exp: dict[str, tuple[str, str]] = {}
    for _c in ("000002", "600000", "600519", "600817"):
        _e = _m7sw.get(_c)
        _m7ind_exp[_c] = ((_e.l1_name or "", _e.l2_name or "") if _e else ("", ""))
    check("多股行业·夹具 4 票行业取本地 SwMap（一级 / 二级，零请求，与映射表一致）",
          (_m7ind, all(v[0] and v[1] for v in _m7ind.values())),
          (_m7ind_exp, all(v[0] and v[1] for v in _m7ind_exp.values())))
    # P2-4：字面锚点 —— 上面的期望值是从同一 get_map() 现取的（同源），若实现整列拿空/错位
    # 两边会一起错；这里钉死本地映射表的已知字面值，防止「期望与实现同源」的 tautology。
    check("多股行业·字面锚点（600000 银行 / 股份制银行Ⅱ；000002 房地产 / 房地产开发）",
          (_m7ind["600000"][0], _m7ind["600000"][1],
           _m7ind["000002"][0], _m7ind["000002"][1]),
          ("银行", "股份制银行Ⅱ", "房地产", "房地产开发"))
    _m7i_row = next(r for r in t10m._rows_all if r.stock_code == "600000")
    _m7i_exp = f"{_m7ind_exp['600000'][0]} / {_m7ind_exp['600000'][1]}"
    _m7i_tip = top10_page_mod._period_tip(_m7i_row, "stock_code")
    check("多股行业·合并串「一级 / 二级」（行属性 / 显示 / 导出同串）+ 只映射到一侧也可展示",
          (_m7i_row.industry,
           top10_page_mod.display_text(_m7i_row, "industry"),
           top10_page_mod.export_cell(_m7i_row, "industry"),
           top10_page_mod.PeriodBoardRow(
               ts_code="600000.SH", stock_code="600000",
               l1_name=_m7ind_exp["600000"][0]).industry,
           top10_page_mod.PeriodBoardRow(
               ts_code="600000.SH", stock_code="600000",
               l2_name=_m7ind_exp["600000"][1]).industry),
          (_m7i_exp, _m7i_exp, _m7i_exp,
           _m7ind_exp["600000"][0], _m7ind_exp["600000"][1]))
    check("多股行业·行 tooltip 追加「行业 一级 / 二级」（缺失不加 / 原有信息不丢）",
          (" · 行业 " + _m7i_exp in _m7i_tip,
           f"公告日 {_m7i_row.ann_date} · 行业 {_m7i_exp}" in _m7i_tip,
           "第 1 名 · 持股 " in _m7i_tip,
           "行业" in top10_page_mod._period_tip(
               top10_page_mod.PeriodBoardRow(
                   ts_code="600003.SH", stock_code="600003", ann_date="2026-10-30",
                   rank=1, holder_name="H1", holder_type="机构",
                   hold_amount=1.0),
               "stock_code")),
          (True, True, True, False))
    # 条件门（P2-4 说明）：600003 在本地映射表里当前无记录 → 仅在「确无映射」时验证缺映射
    # 行为；若将来映射表补上 600003，本分支跳过而不是报错（缺映射路径另有合成行用例覆盖）。
    if _m7sw.get("600003") is None:
        _m7ni_row = top10_page_mod.PeriodBoardRow(
            ts_code="600003.SH", stock_code="600003", stock_name="",
            end_date="2026-09-30", ann_date="2026-10-30", rank=1,
            holder_name="H1", holder_type="机构", hold_amount=1.0)
        check("多股行业·缺映射：属性空串 / 显示 — / 着色灰 / 导出留空 / 映射有值不着灰",
              (_m7ni_row.industry,
               top10_page_mod.display_text(_m7ni_row, "industry"),
               top10_page_mod.export_cell(_m7ni_row, "industry"),
               top10_page_mod.foreground(_m7ni_row, "industry") is top10_page_mod.MUTED,
               top10_page_mod.foreground(_m7i_row, "industry") is None),
              ("", "—", "", True, True))

    # ---- P2-3：名称缓存随 get_map() 快照失效 + 名称/行业同源（同一 SwMap 快照）----
    import core.swmap as _m7_swmod
    _m7sw_orig = _m7_swmod._INSTANCE

    class _M7FakeEntry:
        def __init__(self, name, l1, l2):
            self.name, self.l1_name, self.l2_name = name, l1, l2

    class _M7FakeSwMap:
        def __init__(self, data):
            self._data = data

        def stock_options(self):
            return [(c, e.name) for c, e in self._data.items()]

        def get(self, code):
            return self._data.get(code)

    _m7fake = _M7FakeSwMap({
        c: _M7FakeEntry(f"新名{c}", f"新一级{c}", f"新二级{c}")
        for c in ("000002", "600000", "600519", "600817")
    })
    _m7base_rows = [(r.stock_code, r.stock_name, r.industry) for r in t10m._rows_all]
    _m7base_names = t10m._stock_names()
    check("名称缓存·绑定当前 SwMap 快照（_stock_names_map is get_map()，重复调用复用同 dict）",
          (t10m._stock_names_map is get_map(), t10m._stock_names() is _m7base_names),
          (True, True))
    _m7_swmod._INSTANCE = _m7fake   # type: ignore[attr-defined]
    try:
        t10m._reload_from_local(cur="2026-09-30", prev="")
        app.processEvents()
        _m7new_names = t10m._stock_names()
        _m7r0n = t10m._rows_all[0]
        check("名称缓存·换快照后 _stock_names 自动重建（旧缓存不复用 / 二次调用复用新 dict）",
              (_m7new_names is not _m7base_names,
               _m7new_names.get("000002"), t10m._stock_names() is _m7new_names,
               t10m._stock_names_map is _m7fake),
              (True, "新名000002", True, True))
        check("名称/行业同源·_reload_multi 行名称与行业取自同一快照（首行 000002）",
              (_m7r0n.stock_code, _m7r0n.stock_name, _m7r0n.l1_name, _m7r0n.l2_name,
               _m7r0n.industry,
               all(r.stock_name == f"新名{r.stock_code}"
                   and r.industry == f"新一级{r.stock_code} / 新二级{r.stock_code}"
                   for r in t10m._rows_all)),
              ("000002", "新名000002", "新一级000002", "新二级000002",
               "新一级000002 / 新二级000002", True))
    finally:
        _m7_swmod._INSTANCE = _m7sw_orig   # type: ignore[attr-defined]
        t10m._reload_from_local(cur="2026-09-30", prev="")
        app.processEvents()
    _m7restored_rows = [(r.stock_code, r.stock_name, r.industry) for r in t10m._rows_all]
    _m7restored_names = t10m._stock_names()   # 惰性重建：再次调用按当前快照还原
    check("名称/行业同源·恢复旧快照后行内容与缓存同步还原",
          (_m7restored_rows == _m7base_rows,
           _m7restored_names is not _m7new_names,
           t10m._stock_names_map is _m7sw_orig,
           t10m._stock_names() is _m7restored_names),
          (True, True, True, True))

    # 显示 / 模型 / tooltip / 导出单元格（真实行 + 合成行）
    _m7p_row = top10_page_mod.PeriodBoardRow(
        ts_code="600519.SH", stock_code="600519", stock_name="贵州茅台",
        end_date="2026-09-30", ann_date="2026-10-30", rank=1, holder_name="股东1",
        holder_type="机构", hold_amount=1000.0, hold_ratio=1.0,
        hold_float_ratio=0.5, hold_change=12.0)
    _m7p_missing = top10_page_mod.PeriodBoardRow(
        ts_code="000001.SZ", stock_code="000001", stock_name="",
        end_date="2026-09-30", ann_date="", rank=None, holder_name="",
        holder_type="", hold_amount=None, hold_ratio=None,
        hold_float_ratio=None, hold_change=None)
    check("多股显示·有值（万位千分位 / 正变动带 + / 比例两位 / 名次 / 公告日）",
          [top10_page_mod.display_text(_m7p_row, _k) for _k in
           ("stock_code", "stock_name", "holder_name", "holder_type", "hold_amount",
            "hold_ratio", "hold_float_ratio", "hold_change", "rank", "ann_date")],
          ["600519", "贵州茅台", "股东1", "机构", "1,000", "1.00", "0.50",
           "+12", "1", "2026-10-30"])
    check("多股显示·缺失统一 —（名称/公告日/持股/比例/变动/名次）",
          [top10_page_mod.display_text(_m7p_missing, _k) for _k in
           ("stock_code", "stock_name", "holder_name", "holder_type", "hold_amount",
            "hold_ratio", "hold_float_ratio", "hold_change", "rank", "ann_date")],
          ["000001", "—", "—", "—", "—", "—", "—", "—", "—", "—"])
    check("多股导出·代码保前导零 / 缺失留空 / 数值写整数 / 比例两位",
          ([top10_page_mod.export_cell(_m7p_missing, _k) for _k in
            ("stock_code", "stock_name", "hold_amount", "hold_ratio",
             "hold_float_ratio", "hold_change", "rank", "ann_date")],
           [top10_page_mod.export_cell(_m7p_row, _k) for _k in
            ("stock_code", "stock_name", "holder_name", "hold_amount",
             "hold_ratio", "hold_float_ratio", "hold_change", "rank", "ann_date")]),
          (["000001", "", "", "", "", "", "", ""],
           ["600519", "贵州茅台", "股东1", "1000", "1.00", "0.50", "12", "1", "2026-10-30"]))
    check("多股着色·变动正红 / 负绿 / 0 与缺失灰 / 缺名灰 / 正常无覆盖",
          (top10_page_mod.foreground(_m7p_row, "hold_change") is top10_page_mod.RED,
           top10_page_mod.foreground(
               top10_page_mod.PeriodBoardRow(
                   ts_code="600519.SH", stock_code="600519", hold_change=-5.0),
               "hold_change") is top10_page_mod.GREEN,
           top10_page_mod.foreground(
               top10_page_mod.PeriodBoardRow(
                   ts_code="600519.SH", stock_code="600519", hold_change=0.0),
               "hold_change") is top10_page_mod.MUTED,
           top10_page_mod.foreground(_m7p_missing, "hold_change") is top10_page_mod.MUTED,
           top10_page_mod.foreground(_m7p_missing, "stock_name") is top10_page_mod.MUTED,
           top10_page_mod.foreground(_m7p_row, "stock_code") is None),
          (True, True, True, True, True, True))
    _m7tip = top10_page_mod._period_tip(
        top10_page_mod.PeriodBoardRow(
            ts_code="600519.SH", stock_code="600519", stock_name="贵州茅台",
            end_date="2026-09-30", ann_date="2026-10-30", rank=3, holder_name="重复人",
            holder_type="自然人", hold_amount=1000.0, hold_ratio=2.0,
            hold_float_ratio=1.5, hold_change=-12.0, dup_name=True,
            merged_rows=2, versions=3),
        "holder_name")
    check("多股 tooltip·holder_name 汇总 + 完整代码/期次标题 + 合并 / 多公告 / 同名重复三项标注",
          (_m7tip.splitlines()[0] == "重复人",
           "600519.SH 贵州茅台 · 2026-09-30" in _m7tip,
           "第 3 名 · 持股 1,000 股 · 占比 2.00% · 流通 1.50% · 变动 -12 · 公告日 2026-10-30"
           in _m7tip,
           "已手工合并 2 行" in _m7tip, "多公告 3 版 · 取最新" in _m7tip,
           "同名重复 · 原样保留" in _m7tip),
          (True, True, True, True, True, True))
    _m7m0 = t10m.model
    check("多股模型·显示对齐（代码居中 / 名称左 / 行业左 / 持股右 / 比例右 / 名次右 / 公告日居中）",
          (_m7m0.data(_m7m0.index(0, 0), Qt.DisplayRole),
           _m7m0.data(_m7m0.index(0, 0), Qt.TextAlignmentRole),
           _m7m0.data(_m7m0.index(0, 1), Qt.TextAlignmentRole),
           _m7m0.data(_m7m0.index(0, 4), Qt.TextAlignmentRole),
           _m7m0.data(_m7m0.index(0, 5), Qt.TextAlignmentRole),
           _m7m0.data(_m7m0.index(0, 6), Qt.TextAlignmentRole),
           _m7m0.data(_m7m0.index(0, 9), Qt.TextAlignmentRole),
           _m7m0.data(_m7m0.index(0, 10), Qt.TextAlignmentRole)),
          ("000002",
           int(Qt.AlignCenter),
           int(Qt.AlignLeft | Qt.AlignVCenter),
           int(Qt.AlignLeft | Qt.AlignVCenter),
           int(Qt.AlignRight | Qt.AlignVCenter),
           int(Qt.AlignRight | Qt.AlignVCenter),
           int(Qt.AlignRight | Qt.AlignVCenter),
           int(Qt.AlignCenter)))
    _m7tip0 = _m7m0.data(_m7m0.index(0, 0), Qt.ToolTipRole) or ""
    _m7tip2 = _m7m0.data(_m7m0.index(0, 2), Qt.ToolTipRole) or ""
    check("多股模型·tooltip（代码列带完整 ts_code / 股东列汇总名次持股比例变动公告日）",
          ("000002.SZ" in _m7tip0, "2026-09-30" in _m7tip0,
           "第 1 名 · 持股 3,000,000 股 · 占比 1.00% · 流通 0.50% · 变动 0 · 公告日 2026-10-30"
           in _m7tip2),
          (True, True, True))
    check("多股模型·行业列显示 + 该行 tooltip 带行业（000002 = 房地产 / 房地产开发）",
          (_m7m0.data(_m7m0.index(0, 4), Qt.DisplayRole),
           f"行业 {_m7ind_exp['000002'][0]} / {_m7ind_exp['000002'][1]}" in _m7tip2),
          (f"{_m7ind_exp['000002'][0]} / {_m7ind_exp['000002'][1]}", True))
    _m7dup_tip = _m7m0.data(
        _m7m0.index(t10m._rows_view.index(_m7dup), 2), Qt.ToolTipRole) or ""
    check("多股模型·同名重复行的 tooltip 标「同名重复 · 原样保留」",
          "同名重复 · 原样保留" in _m7dup_tip, True)
    check("多股模型·表头 tooltip（变动列口径说明 / 比例列期次口径 / 行业列本地映射 / 非空）",
          ("hold_change" in (_m7m0.headerData(8, Qt.Horizontal, Qt.ToolTipRole) or ""),
           "正=增持" in (_m7m0.headerData(8, Qt.Horizontal, Qt.ToolTipRole) or ""),
           "期次 · 口径 · 全市场/样本"
           in (_m7m0.headerData(6, Qt.Horizontal, Qt.ToolTipRole) or ""),
           bool(_m7m0.headerData(7, Qt.Horizontal, Qt.ToolTipRole)),
           "申万一级 / 二级" in (_m7m0.headerData(4, Qt.Horizontal, Qt.ToolTipRole) or ""),
           bool(_m7m0.headerData(9, Qt.Horizontal, Qt.ToolTipRole))),
          (True, True, True, True, True, True))
    # P2-2：11 个列键都要有表头 tooltip（此前股东名称 / 持股数列为空 → 悬停只有列名）
    check("多股模型·表头 tooltip 补全（股东名称列 / 持股数列：原值说明 + 手工合并口径）",
          ("股东名称" in (_m7m0.headerData(2, Qt.Horizontal, Qt.ToolTipRole) or ""),
           "原值" in (_m7m0.headerData(2, Qt.Horizontal, Qt.ToolTipRole) or ""),
           "合并" in (_m7m0.headerData(2, Qt.Horizontal, Qt.ToolTipRole) or ""),
           "持股数" in (_m7m0.headerData(5, Qt.Horizontal, Qt.ToolTipRole) or ""),
           "原值" in (_m7m0.headerData(5, Qt.Horizontal, Qt.ToolTipRole) or ""),
           "合并" in (_m7m0.headerData(5, Qt.Horizontal, Qt.ToolTipRole) or "")),
          (True, True, True, True, True, True))
    check("多股模型·11 列表头都有 tooltip（与行 tooltip 补齐后无空列）",
          [bool(_m7m0.headerData(_c, Qt.Horizontal, Qt.ToolTipRole)) for _c in range(11)],
          [True] * 11)
    check("多股模型·11 列都返回 tooltip（不崩不为 None）",
          [bool(_m7m0.data(_m7m0.index(0, _c), Qt.ToolTipRole)) for _c in range(11)],
          [True] * 11)
    check("多股导出单元格·真实行（无千分位 / 无 + 号 / 比例两位 / 代码字符串）",
          [top10_page_mod.export_cell(_m7c0, _k) for _k in
           ("stock_code", "stock_name", "holder_name", "holder_type", "hold_amount",
            "hold_ratio", "hold_float_ratio", "hold_change", "rank", "ann_date")],
          ["000002", _m7names.get("000002", ""), "平安股东3", "机构", "3000000",
           "1.00", "0.50", "0", "1", "2026-10-30"])

    # ---- 筛选：关键词三合一 + 多词 AND + 全角空格 + 类型 + 重置 + 无命中 ----
    t10m.ed_kw_multi.setText("600519")
    app.processEvents()
    check("多股筛选·关键词 600519（命中该票 10 行 + 提示）",
          (len(t10m._rows_filtered), sorted({r.stock_code for r in t10m._rows_filtered}),
           t10m.lb_hint.text()),
          (10, ["600519"],
           "命中 10 / 29 行（关键词 600519） · 十大流通股东 · 2026-09-30 · 样本 4 只"))
    t10m.ed_kw_multi.setText("股东1")
    app.processEvents()
    check("多股筛选·关键词 股东1（跨票子串命中：股东1 / 股东10 / 平安股东1）",
          (len(t10m._rows_filtered), sorted({r.stock_code for r in t10m._rows_filtered})),
          (4, ["000002", "600000", "600519"]))
    t10m.ed_kw_multi.setText("600519 股东1")
    app.processEvents()
    check("多股筛选·多词 AND（600519 + 股东1 → 股东1 / 股东10）",
          sorted(r.holder_name for r in t10m._rows_filtered), ["股东1", "股东10"])
    t10m.ed_kw_multi.setText("　600519　股东1　")
    app.processEvents()
    check("多股筛选·全角空格当分隔（同多词 AND）",
          len(t10m._rows_filtered), 2)
    _m7mt_kw = _m7names.get("600519", "")
    if _m7mt_kw:
        t10m.ed_kw_multi.setText(_m7mt_kw)
        app.processEvents()
        check("多股筛选·按股票名称命中（SwMap 映射名 → 该票 10 行）",
              (len(t10m._rows_filtered),
               sorted({r.stock_code for r in t10m._rows_filtered})),
              (10, ["600519"]))
    t10m.ed_kw_multi.setText("不存在的关键词")
    app.processEvents()
    check("多股筛选·无命中文案",
          (len(t10m._rows_filtered), t10m.lb_hint.text()),
          (0, "无匹配 · 29 行中命中 0 · 放宽条件或点【重置】"))
    t10m.reset_filters()
    app.processEvents()
    check("多股筛选·重置回全量 29 行 / 清条件 / 提示",
          (len(t10m._rows_filtered), t10m._criteria, t10m.lb_hint.text(),
           t10m.ed_kw_multi.text()),
          (29, None, "条件已重置 · 共 29 行", ""))
    _m7types = [t10m.cb_type_multi.itemData(_i) for _i in range(t10m.cb_type_multi.count())]
    t10m.cb_type_multi.setCurrentIndex(t10m.cb_type_multi.findData("自然人"))
    app.processEvents()
    check("多股筛选·股东类型=自然人（5 行：新人 / 新进股东 / 重复人×2 / 张戈）+ 标签",
          (_m7types, sorted(r.holder_name for r in t10m._rows_filtered),
           t10m._criteria.label() if t10m._criteria is not None else None),
          (["", "国资局", "机构", "自然人"],
           ["张戈", "新人", "新进股东", "重复人", "重复人"], "自然人"))
    t10m.reset_filters()
    app.processEvents()
    t10m.cb_type_multi.setCurrentIndex(t10m.cb_type_multi.findData("自然人"))
    t10m.ed_kw_multi.setText("600817")
    app.processEvents()
    check("多股筛选·关键词 + 类型组合（600817 的自然人 = 重复人×2 + 张戈）",
          (len(t10m._rows_filtered), t10m._criteria.label()),
          (3, "关键词 600817 · 自然人"))
    t10m.reset_filters()
    app.processEvents()
    check("多股筛选·再次重置（类型下拉回「全部」）",
          (t10m.cb_type_multi.currentIndex(), len(t10m._rows_filtered), t10m._criteria),
          (0, 29, None))

    # ---- P1 回归：所选类型在新期次/口径不存在 → 下拉归「全部」+ _criteria 丢失效类型 + 重新过滤 ----
    t10m.cb_type_multi.setCurrentIndex(t10m.cb_type_multi.findData("自然人"))
    app.processEvents()
    _m7td0 = (len(t10m._rows_filtered),
              t10m._criteria.label() if t10m._criteria is not None else "")
    # 先切口径 holders（2026-09-30 仍有「自然人」新进股东 → 类型保留，1 行）
    t10m.cb_dataset.setCurrentIndex(t10m.cb_dataset.findData("holders"))
    app.processEvents()
    _m7td1 = (t10m._cur_end, len(t10m._rows_filtered),
              t10m.cb_type_multi.currentData(),
              t10m._criteria.label() if t10m._criteria is not None else "")
    # 再切期次 2026-06-30（holders 该期只有「机构」）→ 自然人失效：下拉=全部 / criteria=None / 全量 10 行
    t10m.cb_cur.setCurrentIndex(t10m.cb_cur.findData("2026-06-30"))
    app.processEvents()
    check("多股筛选·类型失效自动归「全部」并重滤（holders 2026-06-30 仅机构 → 10 行 / 非「无匹配」）",
          (_m7td0, _m7td1,
           t10m._cur_end, t10m.cb_type_multi.currentData(), t10m.cb_type_multi.currentText(),
           t10m._criteria, len(t10m._rows_all), len(t10m._rows_filtered),
           "无匹配" in t10m.lb_hint.text()),
          ((5, "自然人"), ("2026-09-30", 1, "自然人", "自然人"),
           "2026-06-30", "", "全部", None, 10, 10, False))
    # keyword 等其它条件不被误丢：类型失效只去掉类型本身
    t10m.cb_type_multi.setCurrentIndex(t10m.cb_type_multi.findData("机构"))
    t10m.ed_kw_multi.setText("股东1")
    app.processEvents()
    _m7td2 = (len(t10m._rows_filtered),
              t10m._criteria.label() if t10m._criteria is not None else "")
    t10m.cb_dataset.setCurrentIndex(t10m.cb_dataset.findData("floatholders"))
    app.processEvents()
    t10m.cb_cur.setCurrentIndex(t10m.cb_cur.findData("2026-09-30"))
    app.processEvents()
    check("多股筛选·类型失效只丢类型 / 关键词保留（切回 floatholders 2026-09-30：类型=机构 与 关键词 都仍在）",
          (_m7td2, t10m._dataset, t10m._cur_end,
           t10m.cb_type_multi.currentData(), t10m.ed_kw_multi.text(),
           t10m._criteria is not None,
           t10m._criteria.label() if t10m._criteria is not None else ""),
          ((2, "关键词 股东1 · 机构"), "floatholders", "2026-09-30", "机构", "股东1",
           True, "关键词 股东1 · 机构"))
    t10m.reset_filters()
    app.processEvents()
    check("多股筛选·失效回归后重置回 29 行全量",
          (len(t10m._rows_filtered), t10m._criteria, t10m.ed_kw_multi.text(),
           t10m.cb_type_multi.currentIndex()),
          (29, None, "", 0))

    # 同路径回归（跨股视角共用 _sync_type_options / _recompute）：类型失效同样归「全部」并重滤
    t10mx = top10_page_mod.Top10Page(store=t10store)
    t10mx._last_activate = 0.0
    t10mx.btn_view_cross.click()
    app.processEvents()
    t10mx.chk_min2.setChecked(False)
    app.processEvents()
    t10mx.cb_type_agg.setCurrentIndex(t10mx.cb_type_agg.findData("自然人"))
    app.processEvents()
    _m7xd0 = (len(t10mx._rows_filtered),
              t10mx._criteria.label() if t10mx._criteria is not None else "")
    t10mx.cb_dataset.setCurrentIndex(t10mx.cb_dataset.findData("holders"))
    app.processEvents()
    t10mx.cb_cur.setCurrentIndex(t10mx.cb_cur.findData("2026-06-30"))
    app.processEvents()
    check("跨股回归·类型失效自动归「全部」（holders 2026-06-30 仅机构 → 10 位全量 / 无「无匹配」）",
          (_m7xd0, t10mx._view, t10mx._dataset, t10mx._cur_end,
           t10mx.cb_type_agg.currentData(), t10mx._criteria,
           len(t10mx._rows_all), len(t10mx._rows_filtered),
           "无匹配" in t10mx.lb_hint.text()),
          ((4, "自然人"), "cross", "holders", "2026-06-30", "", None,
           10, 10, False))
    t10mx.deleteLater()
    app.processEvents()

    # ---- 双击 / 明细（新行类）----
    _m7dlg1 = t10m.build_detail_dialog("股东1", ts_code="600519")
    _m7dlg2 = t10m.build_detail_dialog("股东1")
    check("按票明细能力保留（跨股 / 复用）：ts_code 过滤 600519 1 行 / 不传票 = 全量 2 行",
          (len(_m7dlg1._rows), [r.code for r in _m7dlg1._rows],
           len(_m7dlg2._rows), sorted(r.code for r in _m7dlg2._rows)),
          (1, ["600519"], 2, ["600000", "600519"]))
    _m7dlg1.deleteLater()
    _m7dlg2.deleteLater()
    app.processEvents()
    _m7act: list[tuple] = []
    _m7orig_detail0 = t10m._open_detail
    _m7orig_build0 = t10m.build_detail_dialog

    def _m7rec(*a, **k):
        _m7act.append((a, k))

    t10m._open_detail = _m7rec
    t10m.build_detail_dialog = _m7rec
    try:
        t10m._last_activate = 0.0
        t10m._activate_row(t10m.model.index(0, 2))
        app.processEvents()
    finally:
        t10m._open_detail = _m7orig_detail0
        t10m.build_detail_dialog = _m7orig_build0
    check("多股双击·不再弹窗（无 _open_detail_for / 不调 _open_detail 与 build_detail_dialog）",
          (t10m._view, hasattr(t10m, "_open_detail_for"), _m7act),
          ("multi", False, []))
    check("多股视角·表格 tooltip 不再提「双击」（多股行 = 悬停看行业 / 完整代码 / 比例 / 公告）",
          ("多股视角：行 = 股票 × 股东" in t10m.table.toolTip(),
           "悬停" in t10m.table.toolTip(),
           "多股视角：双击" not in t10m.table.toolTip(),
           "双击股东行 → 打开该股东的持仓明细" in t10m.table.toolTip()),
          (True, True, True, True))

    # 跨股双击只开一次窗（doubleClicked + activated 同轮先后到达 → 延迟一拍 + 0.25s 去抖）
    t10m.btn_view_cross.click()
    app.processEvents()
    _m7cact: list[str] = []
    _m7orig_detail1 = t10m._open_detail

    def _m7rec_cross(row):
        _m7cact.append(str(getattr(row, "holder_name", "")))

    t10m._open_detail = _m7rec_cross
    try:
        t10m._last_activate = 0.0
        _m7cm = t10m.model
        t10m._on_table_double_clicked(_m7cm.index(0, 0))
        t10m._on_table_activated(_m7cm.index(0, 0))
        app.processEvents()
    finally:
        t10m._open_detail = _m7orig_detail1
    _m7c_rows = len(t10m._rows_view)
    check("跨股双击·doubleClicked + activated 同轮只调一次 _open_detail（延迟一拍 + 去抖）",
          (t10m._view, _m7c_rows > 0, len(_m7cact)),
          ("cross", True, 1))
    t10m.btn_view_multi.click()
    app.processEvents()
    check("跨股双击回归·切回多股 29 行 / 默认排序代码升序",
          (t10m._view, t10m._cur_end, len(t10m._rows_view), t10m._sort_key, t10m._sort_desc),
          ("multi", "2026-09-30", 29, "stock_code", False))

    # P2-1：单股双击 → 跨股冷缓存重载慢（> 0.25s）时，Qt 在本槽返回后补发的 activated
    # 会按跨股同序号行误开明细；跳转结束时刷新 _last_activate，把补发信号挡在去抖窗口内。
    t10m.btn_view_stock.click()
    app.processEvents()
    t10m.preset_code("600519")
    app.processEvents()
    _m7p1_idx = t10m.model.index(0, 0)
    _m7p1_orig_reload = t10m._reload_from_local
    _m7p1_orig_open = t10m._open_detail
    _m7p1_opened: list[str] = []

    def _m7p1_slow_reload(*a, **k):
        time.sleep(0.30)
        return _m7p1_orig_reload(*a, **k)

    def _m7p1_rec(row, *a, **k):
        _m7p1_opened.append(str(getattr(row, "holder_name", "")))

    t10m._reload_from_local = _m7p1_slow_reload
    t10m._open_detail = _m7p1_rec
    try:
        t10m._last_activate = 0.0
        t10m._on_table_double_clicked(_m7p1_idx)
        t10m._on_table_activated(_m7p1_idx)
        app.processEvents()
        _m7p1_after_fix = (t10m._view, len(t10m._rows_view), len(_m7p1_opened))
        # 反证：若跳转结束不刷新去抖（旧实现），同序号补发的 activated 会按跨股第 1 行开窗
        t10m._last_activate = 0.0
        t10m._on_table_activated(_m7p1_idx)
        app.processEvents()
        _m7p1_after_old = len(_m7p1_opened)
    finally:
        t10m._reload_from_local = _m7p1_orig_reload
        t10m._open_detail = _m7p1_orig_open
    check("单股双击跳转·慢重载后补发 activated 不误开明细（P2-1），旧行为反证会开 1 次",
          (_m7p1_after_fix[0], _m7p1_after_fix[1] > 0, _m7p1_after_fix[2], _m7p1_after_old),
          ("cross", True, 0, 1))
    t10m.btn_view_multi.click()
    app.processEvents()
    check("P2-1 回归·切回多股 29 行",
          (t10m._view, len(t10m._rows_view)), ("multi", 29))

    # ---- 档期状态标签（四态）+ 期次池（未回填带标记）+ 运行中 ----
    _m7pool_dates = [p.end_date for p in t10m._multi_periods]
    check("多股期次池·period_catalog 8 个季末（本地已有 4 期有数据，其余未回填占位）",
          (_m7pool_dates,
           [t10m.cb_cur.itemText(_i) for _i in range(t10m.cb_cur.count())],
           [p.boards > 0 for p in t10m._multi_periods]),
          (["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31",
            "2025-09-30", "2025-06-30", "2025-03-31", "2024-12-31"],
           ["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31",
            "2025-09-30（未回填）", "2025-06-30（未回填）", "2025-03-31（未回填）",
            "2024-12-31（未回填）"],
           [True, True, True, True, False, False, False, False]))
    _m7cov = t10m._period_map["2026-09-30"]
    _m7univ = t10m._universe
    check("多股状态·样本态标签 + 颜色（源 cov.boards=4）",
          (t10m.lb_state_multi.text(), t10m.lb_state_multi.styleSheet(),
           _m7cov.boards, _m7cov.shsz_stocks),
          ("样本 · 2026-09-30 · 仅 4 只", "color: #b06000; font-weight: 600;", 4, 4))
    _m7state_tip = t10m.lb_state_multi.toolTip()
    check("多股状态·样本态 tooltip（覆盖只数 / 全市场基准与 80% 阈值 / 点回填本期补齐）",
          ("覆盖 4 只" in _m7state_tip,
           f"全市场基准 {_m7univ} 只（阈值 80% = {int(_m7univ * 0.8)} 只）" in _m7state_tip,
           "点【回填本期】补齐" in _m7state_tip),
          (True, True, True))
    check("多股警示·仅样本视图（ingest_stock 期无 top10_period_stat → 不报同名重复/多公告）",
          (t10m.lb_warn.text(), t10m.lb_warn.isHidden()),
          (f"样本视图 · 基于本地 4 只（沪深全市场 {_m7univ} 只，未回填）", False))
    check("多股按钮·未全市场 → 回填本期且可用",
          (t10m.btn_backfill_cur.text(), t10m.btn_backfill_cur.isEnabled(),
           t10m.btn_periods.isEnabled(), t10m.btn_periods.isHidden()),
          ("回填本期", True, True, False))

    # 切未回填期（2025-09-30）：空表 + 未回填态 + 提示 + 导出空提示
    _m7idx = t10m.cb_cur.findData("2025-09-30")
    t10m.cb_cur.setCurrentIndex(_m7idx)
    app.processEvents()
    check("多股未回填·空表 / 期次保留 / 统计行回空态",
          (t10m._cur_end, t10m._prev_end, len(t10m._rows_all),
           t10m.model.rowCount(), t10m.lb_stat.text(),
           t10m.cb_page.currentText()),
          ("2025-09-30", "", 0, 0, "本地暂无数据 · 等待拉取或读库", "100"))
    check("多股未回填·提示行 / 状态标签灰 / tooltip / 按钮文案",
          (t10m.lb_hint.text(),
           t10m.lb_state_multi.text(), t10m.lb_state_multi.styleSheet(),
           "点【回填本期】获取全市场（约 9–10 页 / 45–50 秒）" in t10m.lb_state_multi.toolTip(),
           t10m.btn_backfill_cur.text(), t10m.btn_backfill_cur.isEnabled(),
           t10m.lb_warn.isHidden()),
          ("2025-09-30 尚未回填 · 点【回填本期】获取全市场十大股东（约 9–10 页 / 45–50 秒）",
           "未回填 · 2025-09-30", "color: #9aa0a6; font-weight: 600;",
           True, "回填本期", True, True))
    _m7empty_csv = _tmp("selfcheck_top10_period_empty.csv")
    check("多股导出·空数据给出提示且不写文件",
          (t10m.export_csv(_m7empty_csv), t10m.lb_hint.text(),
           os.path.exists(_m7empty_csv)),
          ("", "当前没有可导出的数据 · 先拉取数据或读取本地", False))

    # 运行中（fakely 置 _backfill）：状态「回填中」蓝 + 按钮变取消 + 控件禁用
    t10m._backfill = ("cur", "floatholders", "2025-09-30")
    t10m._sync_backfill_controls()
    check("多股运行中·状态标签蓝「回填中」/ 按钮变取消 / 控件全禁用",
          (t10m.lb_state_multi.text(), t10m.lb_state_multi.styleSheet(),
           t10m.btn_backfill_cur.text(), t10m.btn_backfill_cur.isEnabled(),
           t10m.cb_cur.isEnabled(), t10m.cb_dataset.isEnabled(),
           t10m.btn_view_stock.isEnabled(), t10m.btn_view_cross.isEnabled(),
           t10m.btn_view_multi.isEnabled(), t10m.btn_read.isEnabled(),
           t10m.btn_periods.isEnabled(), t10m.ed_kw_multi.isEnabled(),
           t10m.cb_type_multi.isEnabled(), t10m.btn_reset_multi.isEnabled()),
          ("回填中 · 2025-09-30", "color: #1a73e8; font-weight: 600;",
           "取消", True, False, False, False, False, False, False, False,
           False, False, False))
    t10m._backfill = None
    t10m._reload_from_local(cur=t10m._cur_end, prev="")
    app.processEvents()
    check("多股运行中·复位（_backfill 清空重读）回未回填且控件恢复可用",
          (t10m.lb_state_multi.text(), t10m.btn_backfill_cur.text(),
           t10m.cb_cur.isEnabled(), t10m.cb_dataset.isEnabled(),
           t10m.btn_view_multi.isEnabled(), t10m.btn_read.isEnabled(),
           t10m.btn_periods.isEnabled(), t10m.ed_kw_multi.isEnabled(),
           t10m.cb_type_multi.isEnabled(), t10m.btn_reset_multi.isEnabled()),
          ("未回填 · 2025-09-30", "回填本期", True, True, True, True, True,
           True, True, True))

    # ---- 回填入口共享：multi 只放行 which=cur；完成后状态/数据/提示自动刷新 ----
    _m7_bf_items = [
        _m7_row("000002.SZ", "万科股东1", 800.0, ann="20251031", end="20250930"),
        _m7_row("000002.SZ", "万科股东2", 700.0, ann="20251031", end="20250930"),
        _m7_row("600006.SH", "东风股东1", 600.0, ann="20251031", end="20250930"),
        _m7_row("600006.SH", "东风股东2", 500.0, ann="20251031", end="20250930"),
    ]
    _m7_bf_calls: list[tuple] = []

    def _m7_bf_poster(api, params):
        _m7_bf_calls.append((api, dict(params)))
        return t10_payload(list(_m7_bf_items))

    t10m._start_backfill("prev")
    check("多股回填·which=prev 被拒（多股只允许 cur）",
          (t10m._backfill, t10m._busy, t10m.btn_backfill_cur.text()),
          (None, False, "回填本期"))
    t10m._start_backfill("cur", poster=_m7_bf_poster)
    check("多股回填·开始：忙碌 / _backfill / 取消 / 禁用清单",
          (t10m._busy, t10m._backfill, t10m.btn_backfill_cur.text(),
           t10m.btn_backfill_cur.isEnabled(), t10m.cb_dataset.isEnabled(),
           t10m.cb_cur.isEnabled(), t10m.btn_view_multi.isEnabled(),
           t10m.btn_read.isEnabled(), t10m.btn_periods.isEnabled(),
           t10m.ed_kw_multi.isEnabled(), t10m.cb_type_multi.isEnabled(),
           t10m.btn_reset_multi.isEnabled()),
          (True, ("cur", "floatholders", "2025-09-30"), "取消", True,
           False, False, False, False, False, False, False, False))
    check("多股回填·worker 结束（_busy 回落）", s4_wait_done(t10m), False)
    check("多股回填·请求参数（period=20250930，1 页收尾）",
          _m7_bf_calls, [("top10_floatholders", {"period": "20250930"})])
    _m7h_bf = t10m.lb_hint.text()
    check("多股回填·完成提示（期 / 页 / 行 / 沪深 / 耗时 / 新增 / 变更）",
          (_m7h_bf.startswith("2025-09-30 回填完成 · 1 页 · 4 行 · 沪深 2 只 · "),
           _m7h_bf.endswith(" s · 新增 4 行 · 变更 2 期")),
          (True, True))
    check("多股回填·完成后状态与数据刷新（保留期次 / 4 行 / 样本 2 只 / 控件恢复）",
          (t10m._busy, t10m._backfill, t10m._cur_end, t10m._prev_end,
           len(t10m._rows_all), t10m._period_map["2025-09-30"].boards,
           t10m.lb_state_multi.text(), t10m.cb_cur.currentData(),
           t10m.cb_cur.currentText(), t10m.btn_backfill_cur.text(),
           t10m.btn_backfill_cur.isEnabled(), t10m.btn_read.isEnabled(),
           t10m.btn_periods.isEnabled(), t10m.cb_cur.isEnabled()),
          (False, None, "2025-09-30", "", 4, 2, "样本 · 2025-09-30 · 仅 2 只",
           "2025-09-30", "2025-09-30", "回填本期", True, True, True, True))
    check("多股回填·新增 4 行的内容（000002.SZ 万科股东1 等 / 代码名称齐）",
          ([(r.stock_code, r.holder_name, r.rank) for r in t10m._rows_view[:2]],
           sorted({r.stock_code for r in t10m._rows_all})),
          ([("000002", "万科股东1", 1), ("000002", "万科股东2", 2)],
           ["000002", "600006"]))
    # 二次回填同一期：幂等刷新（新增 0 / 刷新 4 行 / 变更 0）
    t10m._start_backfill("cur", poster=_m7_bf_poster)
    check("多股回填·二次回填已结束", s4_wait_done(t10m), False)
    _m7h_bf2 = t10m.lb_hint.text()
    check("多股回填·二次同数据为幂等刷新（刷新 4 行 / 无变更 / 行数不变）",
          ("刷新 4 行" in _m7h_bf2, "变更" in _m7h_bf2, len(t10m._rows_all)),
          (True, False, 4))

    # 切回已回填期 2026-09-30 → 29 行（ingest_stock 的期次无 stat → 仍样本态）
    t10m.cb_cur.setCurrentIndex(t10m.cb_cur.findData("2026-09-30"))
    app.processEvents()
    check("多股状态·切回 2026-09-30 恢复 29 行（单股拉取的期次仍样本态）",
          (t10m._cur_end, len(t10m._rows_all), t10m.lb_state_multi.text(),
           t10m.lb_state_multi.styleSheet()),
          ("2026-09-30", 29, "样本 · 2026-09-30 · 仅 4 只",
           "color: #b06000; font-weight: 600;"))

    # ---- C. 分页 / 排序 / 导出 / 全市场（独立 60 行库 t10mpstore）----
    t10mpdb = _tmp("selfcheck_top10_period_big.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(t10mpdb + _ext):
            os.remove(t10mpdb + _ext)
    t10mpstore = top10_mod.Top10Store(t10mpdb, now_fn=lambda: "2026-12-18 10:00:00")
    t10mpstore.ensure_schema()
    _m7_big: list[list] = []
    for _s, _ts in enumerate(("000001.SZ", "600001.SH", "600002.SH",
                             "600003.SH", "600004.SH", "600005.SH")):
        for _i in range(1, 11):
            _ratio = None if (_ts == "000001.SZ" and _i == 10) else 1.0
            _fr = None if _ratio is None else 0.5
            _chg = 1000.0 if _i == 1 else (-500.0 if _i == 2 else 0.0)
            _m7_big.append(_m7_row(
                _ts, f"H{_i}", 10000.0 * (11 - _i) + _s * 100,
                ratio=_ratio, float_ratio=_fr, chg=_chg))
    _m7_big += [_m7_row("830001.BJ", "北1", 1.0), _m7_row("830001.BJ", "北2", 2.0)]
    _m7bigres = t10mpstore.ingest_period(
        "floatholders", M7_END,
        poster=lambda _a, _p: t10_payload(list(_m7_big)),
        page_limit=100, sleep_fn=lambda _s: None)
    check("多股分页夹具·7 只成榜（沪深 6 只）/ 明细 60 行（.BJ 排除）",
          (_m7bigres.boards, len(t10mpstore.period_holders("floatholders", M7_END))),
          (7, 60))

    t10mpg = top10_page_mod.Top10Page(store=t10mpstore)
    t10mpg._last_activate = 0.0
    t10mpg.btn_view_multi.click()
    app.processEvents()
    _m7bn = t10mpg._stock_names()
    check("多股分页页·初始 60 行 / 1 页 / 无对比期 / 排序代码升序",
          (t10mpg._view, t10mpg._cur_end, t10mpg._prev_end, len(t10mpg._rows_all),
           t10mpg.lb_page.text(), len(t10mpg._rows_view), t10mpg.model.rowCount(),
           t10mpg._sort_key, t10mpg._sort_desc),
          ("multi", "2026-09-30", "", 60, "1 / 1", 60, 60, "stock_code", False))
    check("多股分页页·样本态（6 只）+ 警示（无 dup/多公告）/ 刷新文案未触发",
          (t10mpg.lb_state_multi.text(), t10mpg.lb_state_multi.styleSheet(),
           t10mpg.lb_warn.text(), t10mpg.lb_warn.isHidden(),
           t10mpg.btn_backfill_cur.text()),
          ("样本 · 2026-09-30 · 仅 6 只", "color: #b06000; font-weight: 600;",
           f"样本视图 · 基于本地 6 只（沪深全市场 {t10mpg._universe} 只，未回填）",
           False, "回填本期"))

    # 导出全量 + 默认文件名（默认排序第 1 行 = 000001.SZ H1，代码保前导零）
    _m7csv = _tmp("selfcheck_top10_period.csv")
    check("多股导出·导出路径返回", t10mpg.export_csv(_m7csv), _m7csv)
    with open(_m7csv, "r", encoding="utf-8-sig") as _fh:
        _m7lines = _fh.read().splitlines()
    check("多股导出·表头 12 列（ts_code + 11 列，含行业）+ 全量 60 行",
          (_m7lines[0], len(_m7lines)),
          ("ts_code,股票代码,股票名称,股东名称,股东类型,行业,持股数(股),持股比例%,流通比例%,"
           "变动(股),名次,公告日", 61))
    _m7pgind = _m7bn.get("000001", "")
    _m7sw1 = get_map().get("000001")
    _m7pgexp_ind = ((_m7sw1.l1_name + " / " + _m7sw1.l2_name) if _m7sw1 else "")
    check("多股导出·首行（完整 ts_code / 前导零代码 / 名称 / 行业与屏显同串 / 数值无千分位 / 公告日）",
          (_m7lines[1],
           _m7lines[1].split(",")[5] ==
           top10_page_mod.export_cell(t10mpg._rows_view[0], "industry")),
          (f"000001.SZ,000001,{_m7pgind},H1,机构,{_m7pgexp_ind},100000,1.00,0.50,1000,1,"
           "2026-10-30", True))
    # 条件门（P2-4 说明）：同 11.7 行业段 —— 仅当本地映射表确无 600003 时验证缺映射行留空。
    if get_map().get("600003") is None:
        _m7no_ind = [ln.split(",")[5] for ln in _m7lines[1:] if ln.split(",")[1] == "600003"]
        check("多股导出·缺映射行行业留空（600003 无 SwMap 记录 → 10 行第 6 列均空串）",
              (_m7no_ind, len(_m7no_ind)), ([""] * 10, 10))
    _m7save = QFileDialog.getSaveFileName
    _m7seen: list[str] = []

    def _m7fake_save(*_a, **_k):
        _m7seen.append(_a[2] if len(_a) > 2 else "")
        return (_m7csv, "CSV 文件 (*.csv)")

    QFileDialog.getSaveFileName = staticmethod(_m7fake_save)
    try:
        t10mpg.export_csv()
    finally:
        QFileDialog.getSaveFileName = _m7save
    check("多股导出·默认文件名 十大股东全市场_口径_期次_今日.csv",
          _m7seen,
          [f"十大股东全市场_十大流通股东_2026-09-30_{time.strftime('%Y%m%d')}.csv"])

    # 分页：每页 50 → 2 页（50 / 10），翻页只切切片，_rows_view 恒全量
    t10mpg.cb_page.setCurrentText("50")
    app.processEvents()
    _m7pg1 = (t10mpg.lb_page.text(), len(t10mpg.model._rows), t10mpg.model._offset,
              len(t10mpg._rows_view), t10mpg.btn_prev.isEnabled(),
              t10mpg.btn_next.isEnabled())
    t10mpg._flip_page(1)
    app.processEvents()
    _m7pg2 = (t10mpg.lb_page.text(), len(t10mpg.model._rows), t10mpg.model._offset,
              len(t10mpg._rows_view), t10mpg.btn_prev.isEnabled(),
              t10mpg.btn_next.isEnabled())
    t10mpg._flip_page(1)
    app.processEvents()
    _m7pg2b = (t10mpg.lb_page.text(), t10mpg.model._offset)
    t10mpg._flip_page(-1)
    app.processEvents()
    _m7pg1b = (t10mpg.lb_page.text(), t10mpg.model._offset)
    check("多股分页·每页 50 → 2 页（第 1 页 50 行 / 第 2 页 10 行 / 偏移 0·50）",
          (_m7pg1, _m7pg2, _m7pg2b, _m7pg1b),
          (("1 / 2", 50, 0, 60, False, True),
           ("2 / 2", 10, 50, 60, True, False),
           ("2 / 2", 50), ("1 / 2", 0)))

    # 在第 2 页上导出：仍是全量 60 行（不是当前页 10 行），首行与默认排序一致
    t10mpg._flip_page(1)
    app.processEvents()
    _m7csv2 = _tmp("selfcheck_top10_period_page2.csv")
    t10mpg.export_csv(_m7csv2)
    with open(_m7csv2, "r", encoding="utf-8-sig") as _fh:
        _m7lines2 = _fh.read().splitlines()
    check("多股导出·第 2 页上仍导出全量 60 行（非当前页）/ 首行仍全量第 1 行 / 提示行数",
          (len(_m7lines2), _m7lines2[1] == _m7lines[1],
           t10mpg.lb_hint.text().startswith("已导出 60 行")),
          (61, True, True))
    t10mpg._flip_page(-1)
    app.processEvents()

    # 排序：数值列点表头默认降序 / 再点升序 / 缺失恒置底 / 文本列默认升序
    check("多股排序·_default_desc（数值列 True，文本列 False）",
          (t10mpg._default_desc("hold_amount"), t10mpg._default_desc("hold_ratio"),
           t10mpg._default_desc("hold_float_ratio"), t10mpg._default_desc("hold_change"),
           t10mpg._default_desc("rank"), t10mpg._default_desc("stock_code"),
           t10mpg._default_desc("holder_name"), t10mpg._default_desc("ann_date")),
          (True, True, True, True, True, False, False, False))
    t10mpg._on_header_clicked(5)     # 列 5 = 持股数 → 数值列首次点=降序
    app.processEvents()
    _m7s1 = (t10mpg._sort_key, t10mpg._sort_desc, t10mpg._rows_view[0].hold_amount,
             t10mpg._rows_view[-1].hold_amount, t10mpg.cb_order.currentIndex())
    t10mpg._on_header_clicked(5)     # 再点切升序
    app.processEvents()
    _m7s2 = (t10mpg._sort_desc, t10mpg._rows_view[0].hold_amount,
             t10mpg._rows_view[-1].hold_amount, t10mpg.cb_order.currentIndex())
    check("多股排序·持股数降序（首行最高 100,500）/ 再点升序（首行最低 10,000）",
          (_m7s1, _m7s2),
          (("hold_amount", True, 100500.0, 10000.0, 0),
           (False, 10000.0, 100500.0, 1)))
    t10mpg._on_header_clicked(6)     # 列 6 = 持股比例（含 1 行缺失）
    app.processEvents()
    _m7s3 = (t10mpg._sort_key, t10mpg._sort_desc, t10mpg._rows_view[0].hold_ratio,
             t10mpg._rows_view[-1].hold_ratio, t10mpg._rows_view[-1].holder_name,
             t10mpg._rows_view[-1].stock_code)
    t10mpg._on_header_clicked(6)     # 升序：缺失仍置底
    app.processEvents()
    _m7s4 = (t10mpg._sort_desc, t10mpg._rows_view[-1].hold_ratio,
             t10mpg._rows_view[-1].holder_name)
    check("多股排序·持股比例降序（首行最高）/ 升序缺失仍置底（000001 H10）",
          (_m7s3, _m7s4),
          (("hold_ratio", True, 1.0, None, "H10", "000001"),
           (False, None, "H10")))
    t10mpg._on_header_clicked(0)     # 回到代码升序
    app.processEvents()
    check("多股排序·点股票代码表头 → 升序首行 000001",
          (t10mpg._sort_key, t10mpg._sort_desc, t10mpg._rows_view[0].stock_code),
          ("stock_code", False, "000001"))
    t10mpg.cb_sort.setCurrentIndex(t10mpg.cb_sort.findData("rank"))
    t10mpg.cb_order.setCurrentIndex(0)
    app.processEvents()
    t10mpg.cb_sort.setCurrentIndex(t10mpg.cb_sort.findData("rank"))
    app.processEvents()
    check("多股排序·排序下拉切列 + 方向下拉（名次降序首行名次 10）",
          (t10mpg._sort_key, t10mpg._sort_desc, t10mpg._rows_view[0].rank),
          ("rank", True, 10))
    t10mpg._on_header_clicked(4)     # 列 4 = 行业（文本列首次点=升序，缺映射置底）
    app.processEvents()
    _m7s5 = (t10mpg._sort_key, t10mpg._sort_desc, t10mpg._rows_view[0].stock_code,
             t10mpg._rows_view[9].stock_code, t10mpg._rows_view[10].stock_code,
             t10mpg._rows_view[-1].industry, t10mpg._rows_view[-1].stock_code,
             t10mpg.cb_order.currentIndex())
    check("多股排序·行业列文本升序（600004 交通运输 10 行 / 000001 银行 10 行 / 缺映射 40 行置底）",
          _m7s5, ("industry", False, "600004", "600004", "000001", "", "600005", 1))
    t10mpg._on_header_clicked(0)     # 回到代码升序
    app.processEvents()

    # 全市场态（universe=6）：状态绿 + 警示清空 + 按钮刷新本期
    t10mpg._universe = 6
    t10mpg._reload_from_local(cur="2026-09-30", prev="")
    app.processEvents()
    check("多股全市场·状态绿 / 警示清空空 / 按钮刷新本期 / 量词仍「行」",
          (t10mpg.lb_state_multi.text(), t10mpg.lb_state_multi.styleSheet(),
           t10mpg.lb_warn.text(), t10mpg.lb_warn.isHidden(),
           t10mpg.btn_backfill_cur.text(), t10mpg.btn_backfill_cur.isEnabled(),
           t10mpg.status_payload()["unit"]),
          ("全市场 · 2026-09-30 · 6 只", "color: #188038; font-weight: 600;",
           "", True, "刷新本期", True, "行"))
    t10mpg._universe = 0
    t10mpg._reload_from_local(cur="2026-09-30", prev="")
    app.processEvents()
    check("多股全市场·恢复大池回样本（缓存期次不再重查也一致）",
          (t10mpg._universe > 5000, t10mpg.lb_state_multi.text(),
           len(t10mpg._rows_all)), (True, "样本 · 2026-09-30 · 仅 6 只", 60))
    t10mpg.deleteLater()
    app.processEvents()

    # ---- D. 三视角切换回归：列 / 排序 / 量词 / 分页选项逐字复原 ----
    t10m.btn_view_stock.click()
    app.processEvents()
    check("单股档案条/KPI·切回单股可见", (t10m.lb_profile.isHidden(), t10m.lb_kpi.isHidden()),
          (False, False))
    _m7reg_stock = (t10m._view, t10m.COL_KEYS == top10_page_mod.STOCK_COL_KEYS,
                    t10m.model.columnCount(), t10m._sort_key, t10m._sort_desc,
                    t10m.ROW_UNIT, t10m.status_payload()["unit"],
                    t10m.cb_page.currentText(),
                    [t10m.cb_page.itemText(_i) for _i in range(t10m.cb_page.count())],
                    t10m.cb_prev.isHidden(), t10m.cb_stock.isHidden(),
                    t10m.btn_backfill_cur.isHidden(), t10m.btn_periods.isHidden())
    t10m.btn_view_cross.click()
    app.processEvents()
    check("单股档案条/KPI·跨股隐藏", (t10m.lb_profile.isHidden(), t10m.lb_kpi.isHidden()),
          (True, True))
    _m7reg_cross = (t10m._view, t10m.COL_KEYS == top10_page_mod.HOLDER_COL_KEYS,
                    t10m.model.columnCount(), t10m._sort_key, t10m._sort_desc,
                    t10m.ROW_UNIT, t10m.status_payload()["unit"],
                    t10m.cb_page.currentText(), t10m.cb_prev.isHidden(),
                    t10m.btn_backfill_cur.isHidden(), t10m.btn_periods.isHidden())
    t10m.btn_view_multi.click()
    app.processEvents()
    check("单股档案条/KPI·多股隐藏", (t10m.lb_profile.isHidden(), t10m.lb_kpi.isHidden()),
          (True, True))
    _m7reg_multi = (t10m._view, t10m.COL_KEYS == top10_page_mod.MULTI_COL_KEYS,
                    t10m.model.columnCount(), t10m._sort_key, t10m._sort_desc,
                    t10m.ROW_UNIT, t10m.status_payload()["unit"],
                    t10m.cb_page.currentText(), t10m._cur_end, t10m._prev_end,
                    len(t10m._rows_all), t10m.cb_prev.isHidden(),
                    t10m.lb_state_multi.text())
    check("多股回归·单股：列/排序/量词「名」/分页含全部/回填按钮隐藏·报告期管理可见",
          _m7reg_stock,
          ("stock", True, 12, "cur_amount", True, "名", "名", "100",
           ["50", "100", "200", "500", "全部"], False, False, True, False))
    check("多股回归·跨股：列/排序/量词「位」/分页含全部/对比期与回填按钮可见",
          _m7reg_cross,
          ("cross", True, 10, "total_amount", True, "位", "位", "100", False,
           False, False))
    check("多股回归·回多股：列/排序代码升序/量词「行」/分页 50–1000/无对比期/29 行",
          _m7reg_multi,
          ("multi", True, 11, "stock_code", False, "行", "行", "100",
           "2026-09-30", "", 29, True, "样本 · 2026-09-30 · 仅 4 只"))

    # ---- E. 纯函数 / 常量契约 ----
    _mc_row = top10_page_mod.PeriodBoardRow(
        ts_code="600519.SH", stock_code="600519", stock_name="贵州茅台",
        end_date="2026-09-30", ann_date="2026-10-30", rank=1, holder_name="股东1",
        holder_type="机构", hold_amount=1000.0, hold_ratio=1.0,
        hold_float_ratio=0.5, hold_change=12.0)
    _mc = top10_page_mod.MultiCriteria
    check("多股筛选纯函数·MultiCriteria is_noop / label（空 / 空白 / 关键词 / 类型 / 两者）",
          (_mc().is_noop(), _mc().label(),
           _mc(keyword="  　 ").is_noop(),
           _mc(keyword="股东1").label(), _mc(keyword="股东1").is_noop(),
           _mc(holder_type="自然人").label(),
           _mc(keyword="600519 股东1", holder_type="机构").label()),
          (True, "", True, "关键词 股东1", False, "自然人", "关键词 600519 股东1 · 机构"))
    check("多股筛选纯函数·三合一匹配（股东名 / 6 位码 / 名称 / ts_code 大小写无关）",
          (_mc(keyword="股东1").match(_mc_row),
           _mc(keyword="600519").match(_mc_row),
           _mc(keyword="贵州").match(_mc_row),
           _mc(keyword="sh").match(_mc_row),
           _mc(keyword="600519 股东1").match(_mc_row),
           _mc(keyword="600519　股东1").match(_mc_row),
           _mc(keyword="600519 股东2").match(_mc_row),
           _mc(holder_type="机构").match(_mc_row),
           _mc(holder_type="自然人").match(_mc_row)),
          (True, True, True, True, True, True, False, True, False))
    check("多股常量·MULTI_COLUMNS 11 列顺序（含行业）+ 总宽 990 ≤ 1006 + SORT_ATTR_MULTI 同名映射",
          ([k for k, _l, _w in top10_page_mod.MULTI_COLUMNS],
           sum(w for _k, _l, w in top10_page_mod.MULTI_COLUMNS),
           sum(w for _k, _l, w in top10_page_mod.MULTI_COLUMNS) <= 1006,
           top10_page_mod.MULTI_COL_KEYS,
           list(top10_page_mod.SORT_ATTR_MULTI.keys()) == top10_page_mod.MULTI_COL_KEYS,
           top10_page_mod.SORT_ATTR_MULTI["stock_code"],
           top10_page_mod.SORT_ATTR_MULTI["industry"],
           top10_page_mod.SORT_ATTR_MULTI["hold_change"],
           "industry" in top10_page_mod._NUM_MULTI_KEYS),
          (["stock_code", "stock_name", "holder_name", "holder_type", "industry",
            "hold_amount", "hold_ratio", "hold_float_ratio", "hold_change", "rank",
            "ann_date"],
           990, True,
           ["stock_code", "stock_name", "holder_name", "holder_type", "industry",
            "hold_amount", "hold_ratio", "hold_float_ratio", "hold_change", "rank",
            "ann_date"],
           True, "stock_code", "industry", "hold_change", False))
    check("多股常量·MULTI_PAGE_SIZES 5 档且无「全部」",
          (top10_page_mod.MULTI_PAGE_SIZES,
           "全部" in top10_page_mod.MULTI_PAGE_SIZES),
          (["50", "100", "200", "500", "1000"], False))
    check("多股常量·矩阵遗留符号已移除（multi_columns / MULTI_MIN / STATE_SYMBOLS / MultiStockRow）",
          (hasattr(top10_page_mod, "multi_columns"), hasattr(top10_page_mod, "MULTI_MIN"),
           hasattr(top10_page_mod, "MULTI_MAX"), hasattr(top10_page_mod, "STATE_SYMBOLS"),
           hasattr(top10_page_mod, "MultiStockRow")),
          (False, False, False, False, False))
    t10m.deleteLater()
    app.processEvents()

    # ---- 市场阶段：core 纯函数 + 页面默认参数（绝不触碰 data/rating.db、不联网） ----
    from collections import Counter as _MSCounter  # noqa: E402

    import core.market_stage as _ms  # noqa: E402
    import ui.market_stage_page as _msp_mod  # noqa: E402
    from core.market_stage import (  # noqa: E402
        DailyRow as _MSDailyRow,
        ScanRow as _MSScanRow,
        StageResult as _MSStageResult,
        TierSnapshot as _MSTierSnapshot,
    )
    from core.screen_engine import ScreenHit as _MSScreenHit  # noqa: E402
    from core.tsdaily import SIZE_BUCKETS as _MS_SIZE_BUCKETS  # noqa: E402

    check("市场阶段·常量与默认参数",
          (_ms.TIERS, _ms.MISSING, _ms.TRAIL_WIN, _ms.BASE_DATE, _ms.DEFAULT_M,
           _ms.DEFAULT_N, _ms.DEFAULT_THRESHOLD, _ms.THRESHOLDS),
          (["微盘", "小盘", "中盘", "大盘", "超大盘"], "缺市值", 20, "2026-08-03",
           22, 83, 3.0, (2.5, 3.0, 3.5, 4.0)))
    check("市场阶段·五档与 tsdaily SIZE_BUCKETS 同源",
          _ms.TIERS, [b[0] for b in _MS_SIZE_BUCKETS])
    check("市场阶段·20 次扫描序列 (k+2, 4k+3) 且 N=4M-5",
          (len(_ms.SCANS), _ms.SCANS[0], _ms.SCANS[-1],
           all(n == 4 * m - 5 for m, n in _ms.SCANS)),
          (20, (3, 7), (22, 83), True))
    check("市场阶段·日级/扫描期特征清单",
          (_ms.DAILY_FEATURES, _ms.SCAN_FEATURES),
          (("R_t", "B_down", "B_crash5", "DISP", "DD20", "REB20"),
           ("REB_start", "MDD", "MIN_R", "CUM", "AVG_DOWN")))

    # 量级分档边界（左闭右开，亿元）
    _ms_tier_cases = [
        (None, "缺市值"), (0, "缺市值"), (-5, "缺市值"), (0.01, "微盘"),
        (29.999, "微盘"), (30, "小盘"), (99.999, "小盘"), (100, "中盘"),
        (299.999, "中盘"), (300, "大盘"), (999.999, "大盘"), (1000, "超大盘"),
        (1e9, "超大盘"),
    ]
    check("市场阶段·量级边界 30/100/300/1000",
          [_ms.tier_for_mv_yi(v) for v, _e in _ms_tier_cases],
          [_e for _v, _e in _ms_tier_cases])

    # Spearman：单调、并列取平均秩、常量
    check("市场阶段·Spearman 单调/并列/常量",
          (round(_ms.spearman5([1, 2, 3, 4, 5]), 6),
           round(_ms.spearman5([5, 4, 3, 2, 1]), 6),
           _ms.spearman5([2, 2, 2, 2, 2]),
           round(_ms.spearman5([1, 1, 2, 3, 4]), 4),
           _ms.spearman_5 is _ms.spearman5),
          (1.0, -1.0, 0.0, 0.9747, True))

    # 日级分档边界（含 REB20 阈值变化、DD20/R_t/B_down/B_crash5/DISP、空值）
    _ms_daily_bucket_cases = [
        ("REB20", 3.0, 3.0, "≤3%"), ("REB20", 3.0001, 3.0, "(3%,6%]"),
        ("REB20", 6.0, 3.0, "(3%,6%]"), ("REB20", 6.0001, 3.0, "(6%,8%]"),
        ("REB20", 8.0, 3.0, "(6%,8%]"), ("REB20", 8.0001, 3.0, ">8%"),
        ("REB20", 3.4, 3.0, "(3%,6%]"), ("REB20", 3.4, 3.5, "≤3.5%"),
        ("DD20", -15.0, 3.0, "≤-15%"), ("DD20", -14.9999, 3.0, "(-15%,-10%]"),
        ("DD20", -10.0, 3.0, "(-15%,-10%]"), ("DD20", -9.9999, 3.0, "(-10%,-5%]"),
        ("DD20", -5.0, 3.0, "(-10%,-5%]"), ("DD20", -4.9999, 3.0, ">-5%"),
        ("R_t", -3.0, 3.0, "≤-3%"), ("R_t", -1.0, 3.0, "(-3%,-1%]"),
        ("R_t", 1.0, 3.0, "(-1%,1%]"), ("R_t", 1.0001, 3.0, ">1%"),
        ("B_down", 49.99, 3.0, "<50%"), ("B_down", 50.0, 3.0, "[50%,70%)"),
        ("B_down", 85.0, 3.0, "≥85%"),
        ("B_crash5", 4.99, 3.0, "<5%"), ("B_crash5", 5.0, 3.0, "[5%,30%)"),
        ("B_crash5", 30.0, 3.0, "≥30%"),
        ("DISP", 2.5, 3.0, "[2.5,3.0)"), ("DISP", 3.0, 3.0, "[3.0,4.0)"),
        ("DISP", 4.0, 3.0, "≥4.0"), ("REB20", None, 3.0, ""),
    ]
    check("市场阶段·日级分档边界",
          [_ms.daily_bucket_label(f, v, t) for f, v, t, _e in _ms_daily_bucket_cases],
          [_e for _f, _v, _t, _e in _ms_daily_bucket_cases])

    # 扫描期分档边界
    _ms_scan_bucket_cases = [
        ("REB_start", 3.0, 3.0, "≤3%"), ("REB_start", 3.0001, 3.0, "(3%,8%]"),
        ("REB_start", 8.0, 3.0, "(3%,8%]"), ("REB_start", 8.0001, 3.0, ">8%"),
        ("REB_start", 3.4, 3.5, "≤3.5%"), ("REB_start", 3.6, 3.5, "(3.5%,8%]"),
        ("MDD", -2.0, 3.0, "[-6%,-2%]"), ("MDD", -6.0, 3.0, "[-6%,-2%]"),
        ("MDD", -6.0001, 3.0, "<-6%"), ("MDD", -1.9999, 3.0, ">-2%"),
        ("MIN_R", -5.0, 3.0, "[-5%,-2%]"), ("MIN_R", -2.0, 3.0, "[-5%,-2%]"),
        ("MIN_R", -1.9999, 3.0, ">-2%"), ("MIN_R", -5.0001, 3.0, "<-5%"),
        ("CUM", -2.0, 3.0, "[-2%,2%]"), ("CUM", 2.0, 3.0, "[-2%,2%]"),
        ("CUM", 2.0001, 3.0, ">2%"), ("CUM", -2.0001, 3.0, "<-2%"),
        ("AVG_DOWN", 49.99, 3.0, "<50%"), ("AVG_DOWN", 50.0, 3.0, "[50%,55%)"),
        ("AVG_DOWN", 55.0, 3.0, "≥55%"), ("AVG_DOWN", None, 3.0, ""),
    ]
    check("市场阶段·扫描期分档边界",
          [_ms.scan_bucket_label(f, v, t) for f, v, t, _e in _ms_scan_bucket_cases],
          [_e for _f, _v, _t, _e in _ms_scan_bucket_cases])

    # 阶段判定全部规则分支（含阈值变化优先于 DD20）
    def _ms_verdict(reb, dd, thr=3.0):
        return _ms.stage_verdict(_ms.DailyRow(rebound20=reb, dd20=dd), thr)

    _ms_verdict_cases = [
        ((None, -1.0, 3.0), "预热不足", "na"),
        ((2.0, -1.0, 3.0), "低位", "low"), ((3.0, -1.0, 3.0), "低位", "low"),
        ((3.0001, -20.0, 3.0), "深回撤", "low"),
        ((3.0001, -15.0, 3.0), "深回撤", "low"),
        ((3.0001, -14.9999, 3.0), "方向不稳", "mid"),
        ((3.0001, -10.0, 3.0), "方向不稳", "mid"),
        ((3.0001, -9.9999, 3.0), "中浅回撤", "high"),
        ((3.0001, -5.0, 3.0), "中浅回撤", "high"),
        ((3.0001, -4.9999, 3.0), "方向不稳", "mid"),
        ((3.0001, None, 3.0), "方向不稳", "mid"),
        ((8.0, -1.0, 3.0), "方向不稳", "mid"),
        ((8.0001, -1.0, 3.0), "高位", "high"),
        ((2.6, -1.0, 2.5), "方向不稳", "mid"),
        ((2.6, -1.0, 3.5), "低位", "low"),
        ((3.2, -1.0, 3.0), "方向不稳", "mid"),
        ((3.2, -1.0, 3.5), "低位", "low"),
        ((3.4, -16.0, 3.5), "低位", "low"),
    ]
    check("市场阶段·阶段判定全部分支与阈值变化",
          [(_ms_verdict(*a).tag, _ms_verdict(*a).tone) for a, _t, _tn in _ms_verdict_cases],
          [(_t, _tn) for _a, _t, _tn in _ms_verdict_cases])
    check("市场阶段·判定依据带当前阈值",
          (_ms_verdict(2.0, -1.0).rule, _ms_verdict(2.0, -1.0, 3.5).rule),
          ("REB20 ≤ 3%", "REB20 ≤ 3.5%"))

    # 05/01 日级 22 个判定日的 REB20/DD20 固定夹具（固定期望常量，不读实验目录）
    _ms_daily_fixture = [
        ("2026-11-19", -13.0323, 0.0000), ("2026-11-20", -17.0623, 0.0000),
        ("2026-11-23", -13.6104, 2.4144), ("2026-11-24", -14.1882, 1.7294),
        ("2026-11-25", -16.9171, 0.0000), ("2026-11-26", -17.5765, 0.0000),
        ("2026-11-27", -11.8839, 6.9065), ("2026-11-30", -9.2211, 10.1371),
        ("2026-12-01", -10.2172, 8.9286), ("2026-12-02", -9.4049, 9.9142),
        ("2026-12-03", -8.6268, 10.5248), ("2026-12-04", -12.5876, 5.7339),
        ("2026-12-07", -13.9897, 4.0379), ("2026-12-08", -11.0541, 7.5889),
        ("2026-12-09", -10.8719, 6.0735), ("2026-12-10", -7.8911, 7.4286),
        ("2026-12-11", -5.7380, 7.6138), ("2026-12-14", -3.8483, 8.3309),
        ("2026-12-15", -3.0380, 7.9316), ("2026-12-16", -3.1695, 7.0217),
        ("2026-12-17", -3.1695, 7.0217), ("2026-12-18", -3.8066, 6.3176),
    ]
    _ms_daily_rows = [
        _MSDailyRow(date=d, dd20=dd, rebound20=reb,
                    rates=[1.0, 2.0, 3.0, 4.0, 5.0], rho=0.0)
        for d, dd, reb in _ms_daily_fixture
    ]
    check("市场阶段·05 日级夹具 22 个判定日首末/末行 REB20",
          (len(_ms_daily_rows), _ms_daily_rows[0].date, _ms_daily_rows[-1].date,
           _ms_daily_rows[-1].rebound20, _ms_daily_rows[-1].dd20),
          (22, "2026-11-19", "2026-12-18", 6.3176, -3.8066))
    _ms_bins30 = _ms.summarize_daily_bins(_ms_daily_rows, 3.0)
    check("市场阶段·05 日级 REB20 分档天数 [6,2,9,5]",
          ([b.count for b in _ms_bins30["REB20"]],
           [b.bucket for b in _ms_bins30["REB20"]]),
          ([6, 2, 9, 5], ["≤3%", "(3%,6%]", "(6%,8%]", ">8%"]))
    check("市场阶段·05 日级 DD20 分档天数 [3,9,5,5]",
          [b.count for b in _ms_bins30["DD20"]], [3,9,5,5])
    check("市场阶段·05 日级判定分布（低位6/高位5/中浅回撤2/方向不稳9）",
          dict(_MSCounter(_ms.stage_verdict(r, 3.0).tag for r in _ms_daily_rows)),
          {"低位": 6, "高位": 5, "中浅回撤": 2, "方向不稳": 9})
    check("市场阶段·阈值 3.5 重分档 REB20 仍 6/2/9/5 且标签随阈值",
          ([b.count for b in _ms.summarize_daily_bins(_ms_daily_rows, 3.5)["REB20"]],
           _ms.summarize_daily_bins(_ms_daily_rows, 3.5)["REB20"][0].bucket,
           [b.count for b in _ms.summarize_daily_bins(_ms_daily_rows, 2.5)["REB20"]]),
          ([6, 2, 9, 5], "≤3.5%", [6, 2, 9, 5]))
    _ms_two = [
        _MSDailyRow(date="d1", rebound20=2.6, dd20=-1.0, rates=[1, 2, 3, 4, 5], rho=-1.0),
        _MSDailyRow(date="d2", rebound20=3.2, dd20=-1.0, rates=[1, 2, 3, 4, 5], rho=-1.0),
    ]
    check("市场阶段·阈值跨档移动（2.6/3.2：3.0 → 1/1，3.5 → 2/0）",
          ([b.count for b in _ms.summarize_daily_bins(_ms_two, 3.0)["REB20"]][:2],
           [b.count for b in _ms.summarize_daily_bins(_ms_two, 3.5)["REB20"]][:2]),
          ([1, 1], [2, 0]))
    _ms_b35 = _ms.summarize_daily_bins(_ms_two, 3.5)["REB20"]
    check("市场阶段·空分档占位 BinRow（rates=[]/ratio=None/rho=None）",
          (_ms_b35[1].count, _ms_b35[1].rates, _ms_b35[1].ratio,
           _ms_b35[1].rho_mean, _ms_b35[1].rho_min, _ms_b35[1].rho_max),
          (0, [], None, None, None, None))
    _ms_zero = _ms.summarize_daily_bins(
        [_MSDailyRow(date="z", rebound20=1.0, rates=[1.0, 0.0, 0.0, 0.0, 0.0], rho=1.0)],
        3.0,
    )["REB20"][0]
    check("市场阶段·超大盘事件率为 0 时 ratio=None",
          (_ms_zero.ratio, _ms_zero.count, _ms_zero.rho_mean, _ms_zero.span),
          (None, 1, 1.0, "z~z"))

    # 扫描期 REB_start 固定夹具（03 的 20 个取值）+ 06 四阈值分组
    _ms_reb_fixture = [
        7.0217, 7.9316, 8.3309, 7.6138, 7.4286, 6.0735, 7.5889, 4.0379, 5.7339, 10.5248,
        9.9142, 8.9286, 10.1371, 6.9065, 0.0, 0.0, 1.7294, 2.4144, 0.0, 0.0,
    ]
    _ms_scans = [
        _MSScanRow(k=k, m=k + 2, n=4 * k + 3, reb_start=v,
                   rates=[10.0, 9.0, 8.0, 7.0, 5.0], ratio=2.0,
                   rho=(-1.0 if k >= 15 else 0.5))
        for k, v in enumerate(_ms_reb_fixture, start=1)
    ]
    _ms_sb30 = _ms.summarize_scan_bins(_ms_scans, 3.0)
    check("市场阶段·05 扫描期 REB_start 分档 6/9/5 与低位序号 15-20",
          ([b.count for b in _ms_sb30["REB_start"]],
           _ms_sb30["REB_start"][0].items, _ms_sb30["REB_start"][0].bucket),
          ([6, 9, 5], ["15", "16", "17", "18", "19", "20"], "≤3%"))
    check("市场阶段·扫描期 REB_start@3.5 仍 6/9/5 且标签 ≤3.5%",
          ([b.count for b in _ms.summarize_scan_bins(_ms_scans, 3.5)["REB_start"]],
           _ms.summarize_scan_bins(_ms_scans, 3.5)["REB_start"][0].bucket),
          ([6, 9, 5], "≤3.5%"))
    _ms_sens = _ms.threshold_sensitivity(_ms_scans, _ms.THRESHOLDS)
    check("市场阶段·06 四阈值低位组均 15–20（6 次）其余 14 次",
          [(r.threshold, r.low_count, r.low_items, r.rest_count) for r in _ms_sens],
          [(2.5, 6, ["15", "16", "17", "18", "19", "20"], 14),
           (3.0, 6, ["15", "16", "17", "18", "19", "20"], 14),
           (3.5, 6, ["15", "16", "17", "18", "19", "20"], 14),
           (4.0, 6, ["15", "16", "17", "18", "19", "20"], 14)])
    check("市场阶段·阈值敏感性比值与 rho 均值公式",
          (_ms_sens[0].low_ratio, _ms_sens[0].low_rho_mean,
           _ms_sens[0].rest_ratio, _ms_sens[0].rest_rho_mean),
          (2.0, -1.0, 2.0, 0.5))

    # hit_detail 纯夹具：所选日过滤 / 档位计数（含缺市值）/ 代表日≠所选日 / amp 排序
    _ms_tier = _MSTierSnapshot(
        snapshot_date="2026-12-18",
        tier_of={"600001": "微盘", "600002": "超大盘", "600003": "缺市值", "600004": "小盘"},
        tier_n={"微盘": 1, "小盘": 1, "中盘": 0, "大盘": 0, "超大盘": 1},
        circ_mv_yi={"600001": 10.0, "600002": 2000.0, "600004": 50.0},
        missing=1,
    )
    _ms_hits = [
        _MSScreenHit(code="600001", name="甲", price=10.0, pct=-3.2, amp=1.5,
                     ref=10.15, samples=80, sample_pct=100.0, brk_date="2026-12-18"),
        _MSScreenHit(code="600002", name="乙", price=100.0, pct=-6.0, amp=9.9,
                     ref=110.99, samples=60, sample_pct=75.0, brk_date="2026-12-17"),
        _MSScreenHit(code="600004", name="丁", price=5.0, pct=-2.0, amp=None, ref=None,
                     samples=30, sample_pct=37.5, brk_date="2026-12-16"),
        _MSScreenHit(code="600009", name="未中", price=1.0, pct=0.0, amp=99.0,
                     ref=1.0, brk_date="2026-12-18"),
    ]
    _ms_stage_fx = _MSStageResult(
        hits=_ms_hits, tier=_ms_tier,
        day_hit_set={
            ("600001", "2026-12-18"), ("600002", "2026-12-18"),
            ("600003", "2026-12-18"), ("600004", "2026-12-18"),
            ("600001", "2026-12-17"),
        },
    )
    _ms_det = _ms_stage_fx.hit_detail("2026-12-18")
    check("市场阶段·hit_detail 只取所选日命中且按 amp 降序",
          ([r.code for r in _ms_det.rows], _ms_det.total),
          (["600002", "600001", "600003", "600004"], 4))
    check("市场阶段·hit_detail 档位计数含缺市值单列",
          _ms_det.tier_counts,
          {"微盘": 1, "小盘": 1, "中盘": 0, "大盘": 0, "超大盘": 1, "缺市值": 1})
    _ms_det_code = _ms_stage_fx.hit_detail("2026-12-18", sort="code")
    check("市场阶段·hit_detail 按代码排序且与所选日命中集合一致",
          ([r.code for r in _ms_det_code.rows],
           {r.code for r in _ms_det_code.rows}
           == {c for c, d in _ms_stage_fx.day_hit_set if d == "2026-12-18"}),
          (["600001", "600002", "600003", "600004"], True))
    check("市场阶段·hit_detail 代表日≠所选日 on_day=False 且取代表日字段",
          [(r.code, r.on_day, r.brk_date, r.tier, r.price, r.amp)
           for r in _ms_det_code.rows],
          [("600001", True, "2026-12-18", "微盘", 10.0, 1.5),
           ("600002", False, "2026-12-17", "超大盘", 100.0, 9.9),
           ("600003", False, "", "缺市值", None, None),
           ("600004", False, "2026-12-16", "小盘", 5.0, None)])
    _ms_det_empty = _ms_stage_fx.hit_detail("2030-01-01")
    check("市场阶段·hit_detail 无命中日 total=0 各档 0",
          (_ms_det_empty.total, _ms_det_empty.tier_counts),
          (0, {"微盘": 0, "小盘": 0, "中盘": 0, "大盘": 0, "超大盘": 0, "缺市值": 0}))
    check("市场阶段·hit_detail 同一 code 只出一行（不因多日命中重复）",
          len(_ms_stage_fx.hit_detail("2026-12-18").rows), 4)

    # CSV 行函数（列头/列数/格式；utf-8-sig 由页面 _save_csv 落盘）
    _ms_row = _MSDailyRow(
        date="2026-12-18", n=5573, ret_med=-2.5514, ret_mean=-2.5463,
        down_share=87.4912, crash5_share=13.1321, limit_share=2.21, disp=2.8163,
        index=77.9952, r5=-8.8555, dd20=-13.0323, rebound20=0.0, vol20=1.793,
        events=[1171, 1108, 239, 58, 8], missing_events=3, total_events=2587,
        rates=[61.1808, 48.9399, 26.1488, 15.978, 6.5041], ratio=9.4065, rho=-1.0,
    )
    _ms_hd, _ms_hr = _ms.daily_csv_table([_ms_row])
    check("市场阶段·日级 CSV 列头 27 列与固定格式（signed rho/4 位）",
          (len(_ms_hd), _ms_hd[0], _ms_hd[-1], len(_ms_hr[0]), _ms_hr[0][0],
           _ms_hr[0][1], _ms_hr[0][2], _ms_hr[0][12], _ms_hr[0][13], _ms_hr[0][14],
           _ms_hr[0][19], _ms_hr[0][20], _ms_hr[0][25], _ms_hr[0][26]),
          (27, "日期", "量级秩相关rho", 27, "2026-12-18", "5573", "-2.5514",
           "1.7930", "2587", "1171", "3", "61.1808", "9.4065", "-1.0000"))
    _ms_row_none = _MSDailyRow(
        date="d", n=1, r5=None, dd20=None, rebound20=None, vol20=None,
        events=[0] * 5, missing_events=0, total_events=0,
        ratio=None, rates=[0.0] * 5, rho=0.0,
    )
    _ms_hn, _ms_hrn = _ms.daily_csv_table([_ms_row_none])
    check("市场阶段·日级 CSV 预热空值留空",
          [_ms_hrn[0][i] for i in (9, 10, 11, 12, 25)],
          ["", "", "", "", ""])
    _ms_hb, _ms_rb = _ms.daily_bin_csv_table(_ms_bins30["REB20"])
    check("市场阶段·日级分档 CSV 列头 15 列/4 行与聚合值",
          (len(_ms_hb), _ms_hb[0], _ms_hb[-1], len(_ms_rb), len(_ms_rb[0]),
           _ms_rb[0][2], _ms_rb[0][5], _ms_rb[0][6], _ms_rb[0][11]),
          (15, "特征", "秩相关最大", 4, 15, "6", "0", "1.0000", "0.2000"))
    _ms_hb0, _ms_rb0 = _ms.daily_bin_csv_table([_ms_b35[1]])
    check("市场阶段·日级分档 CSV 空档占位（0 与空）",
          (len(_ms_rb0[0]), _ms_rb0[0][2], _ms_rb0[0][3], _ms_rb0[0][5]),
          (15, "0", "", ""))
    _ms_hsd, _ms_rsd = _ms.scan_detail_csv_table(_ms_scans[:1])
    _ms_hsb, _ms_rsb = _ms.scan_bin_csv_table(_ms_sb30["REB_start"][:1])
    _ms_hs, _ms_rs = _ms.threshold_sens_csv_table(_ms_sens[:1])
    check("市场阶段·扫描明细/分档/敏感性 CSV 列头与列数",
          (len(_ms_hsd), _ms_hsd[0], _ms_hsd[-1], len(_ms_rsd[0]),
           len(_ms_hsb), _ms_hsb[0], _ms_hsb[-1], len(_ms_rsb[0]),
           len(_ms_hs), _ms_hs[0], _ms_hs[-1], len(_ms_rs[0])),
          (20, "扫描序号", "量级秩相关rho", 20,
           13, "特征", "秩相关最大", 13,
           8, "REB_start阈值(%)", "其余秩相关均值", 8))
    check("市场阶段·扫描明细 CSV 行格式（4 位小数 + signed rho）",
          _ms_rsd[0][:3] + [_ms_rsd[0][5], _ms_rsd[0][18], _ms_rsd[0][19]],
          ["1", "3", "7", "7.0217", "2.0000", "+0.5000"])
    import re as _ms_re  # noqa: E402
    _ms_thousands = _ms_re.compile(r",\d{3}(?!\d)")
    check("市场阶段·CSV 数值不带千分位",
          [c for row in (_ms_hr[0], _ms_rb[0], _ms_rsd[0], _ms_rs[0])
           for c in row if _ms_thousands.search(c)],
          [])

    # 页面默认参数 / 方向只读 / 脏标记（不 show → 不触发自动首屏，绝不触库）
    _ms_page = _msp_mod.MarketStagePage()
    check("市场阶段页·默认控件值（M=22/N=83/阈值3.0/主特征REB20）",
          (_ms_page.sp_m.value(), _ms_page.sp_n.value(),
           round(_ms_page.sp_thr.value(), 1), _ms_page.cb_feature.currentData(),
           _ms_page.cb_feature.count(), _ms_page.cb_date.count(),
           _ms_page._result, len(_ms_page._threads)),
          (22, 83, 3.0, "REB20", 6, 0, None, 0))
    check("市场阶段页·方向只读且无 high（无下拉/无常量/文案含跌破参照日新低）",
          (hasattr(_ms_page, "cb_direction"), hasattr(_msp_mod, "DIR_HIGH"),
           hasattr(_ms, "DIR_HIGH"), _msp_mod.DIRECTION_TEXT,
           "方向：跌破参照日新低" in _ms_page.lb_scope.text(),
           "跌破参照日新低" in _ms_page._notes_html()),
          (False, False, False, "跌破参照日新低", True, True))
    check("市场阶段页·三 Tab 标题",
          [_ms_page.tabs.tabText(i) for i in range(_ms_page.tabs.count())],
          ["阶段与日级", "扫描级基线（20 次）", "口径与说明"])
    check("市场阶段页·未计算空态标题/提示",
          (_ms_page.lb_card_tag.text(), "尚未计算" in _ms_page.lb_hint.text(),
           _ms_page.btn_export_daily.isEnabled(), _ms_page.btn_export_bin.isEnabled()),
          ("尚未计算", True, False, False))
    _ms_page.sp_n.setValue(10)
    check("市场阶段页·M>N 自动纠正为 M=N",
          (_ms_page.sp_m.value(), _ms_page.sp_n.value()), (10, 10))
    check("市场阶段页·改 M/N 只置脏不启动线程/不产生结果",
          (_ms_page._dirty, not _ms_page.lb_dirty.isHidden(), _ms_page._result,
           len(_ms_page._threads), len(_ms_page._workers)),
          (True, True, None, 0, 0))
    _ms_page.sp_n.setValue(83)
    _ms_page.sp_m.setValue(21)
    check("市场阶段页·改 M 后仍无结果/无线程", (_ms_page.sp_m.value(), _ms_page._result, len(_ms_page._threads)),
          (21, None, 0))
    _ms_page.sp_thr.setValue(3.5)
    check("市场阶段页·阈值联动警示文案（3.5% 样本内）",
          ("3.5%" in _ms_page.lb_warn.text(), "3.5%" in _ms_page.lb_warn.toolTip()),
          (True, True))
    check("市场阶段页·未计算导出返回空并提示",
          (_ms_page.export_daily_csv(_tmp("selfcheck_stage_none.csv")),
           "尚未计算" in _ms_page.lb_hint.text()),
          ("", True))
    _ms_csv = _tmp("selfcheck_stage.csv")
    check("市场阶段页·CSV 以 utf-8-sig 落盘",
          (_ms_page._save_csv(_ms_csv, ["列A", "列B"], [["1", "x"]]),
           Path(_ms_csv).read_bytes()[:3],
           Path(_ms_csv).read_text(encoding="utf-8-sig").splitlines()),
          (True, b"\xef\xbb\xbf", ["列A,列B", "1,x"]))
    _ms_hh, _ms_hhr = _msp_mod.hit_detail_csv_table(_ms_det)
    check("市场阶段页·命中明细 CSV 13 列（数值 4 位/缺失空/on_day 是·否）",
          (len(_ms_hh), len(_ms_hhr[0]), _ms_hhr[0][0], _ms_hhr[0][1], _ms_hhr[0][2],
           _ms_hhr[0][3], _ms_hhr[0][7], _ms_hhr[0][12], _ms_hhr[2][2],
           _ms_hhr[2][3], _ms_hhr[2][12]),
          (13, 13, "600002", "乙", "超大盘", "2000.0000", "9.9000", "否",
           "缺市值", "", "否"))
    check("市场阶段页·命中明细 CSV 数值不带千分位",
          [c for row in _ms_hhr for c in row if _ms_thousands.search(c)], [])
    _ms_scan_base = _ms.ScanBaselineResult(
        scans=_ms_scans,
        threshold_sens=_ms.threshold_sensitivity(_ms_scans, _ms.THRESHOLDS),
    )
    _ms_page._baseline = _ms_scan_base
    _ms_page.sp_thr.setValue(5.0)
    check("市场阶段页·非默认阈值低位组≠15-20 时黄标复核提示",
          (not _ms_page.lb_sens_warn.isHidden(),
           "低位组 ≠ 15–20" in _ms_page.lb_sens_warn.text(),
           "5.0%" in _ms_page.lb_sens_note.text()),
          (True, True, True))
    _ms_page._baseline = None
    _ms_page.cancel_pending()
    _ms_page.deleteLater()
    app.processEvents()

    # ---- 市场阶段 P1（N 敏感性 / 按扫描次 k 下钻 / k=20 复用）：纯函数 + 离屏夹具 ----
    from types import SimpleNamespace as _MSNs  # noqa: E402

    check("市场阶段·P1 N 敏感性常量/别名与 CSV 表头 12 列",
          (_ms.NS_SENS_M, _ms.NS_SENS_NS, _ms.NS_FOR_SENS, _ms.FIXED_M_FOR_NS,
           _ms.NS_REUSE_N, len(_ms.NSENS_HEADERS), _ms.NSENS_HEADERS[0],
           _ms.NSENS_HEADERS[1], _ms.NSENS_HEADERS[-1],
           len(_ms.SCAN_HIT_HEADERS), _ms.SCAN_HIT_HEADERS[0], _ms.SCAN_HIT_HEADERS[-1],
           len(_ms.SCAN_DAY_EVENT_HEADERS)),
          (22, (22, 41, 59, 83), (22, 41, 59, 83), 22, 83,
           12, "参照日N", "20日低点反弹分档", "秩相关最大",
           13, "代码", "区间命中次数", 14))

    # events_from_day_hit_set：六类分桶（含缺市值）/ 未登记代码计入缺市值 / 判定期外事件忽略
    _ms_ev_days = ["2026-12-17", "2026-12-18"]
    _ms_ev_map = _ms.events_from_day_hit_set(
        {("600001", "2026-12-18"), ("600002", "2026-12-18"), ("600003", "2026-12-18"),
         ("600001", "2026-12-17"), ("600009", "2026-12-18"), ("600001", "2030-01-01")},
        _ms_tier.tier_of, _ms_ev_days,
    )
    check("市场阶段·P1 events_from_day_hit_set 六类计数与期外事件忽略",
          (_ms_ev_map["2026-12-18"], _ms_ev_map["2026-12-17"],
           sorted(_ms_ev_map), sum(_ms_ev_map["2026-12-18"])),
          ([1, 0, 0, 0, 1, 2], [1, 0, 0, 0, 0, 0], _ms_ev_days, 4))

    # summarize_n_sensitivity 夹具（4 日：2.0/3.0/5.0/9.0；两档非空 + 一个空档 + >8%）
    _ms_ns_tier_n = {"微盘": 10, "小盘": 10, "中盘": 10, "大盘": 10, "超大盘": 10}
    _ms_ns_days = ["2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]
    _ms_ns_reb = {"2026-12-15": 2.0, "2026-12-16": 3.0,
                  "2026-12-17": 5.0, "2026-12-18": 9.0}
    _ms_ns_ev = {
        22: {"2026-12-15": [10, 8, 6, 4, 2, 5], "2026-12-16": [9, 7, 5, 3, 1, 0],
             "2026-12-17": [1, 2, 3, 4, 5, 0], "2026-12-18": [0, 0, 0, 0, 0, 7]},
        83: {"2026-12-15": [5, 4, 3, 2, 1, 0], "2026-12-16": [1, 1, 1, 1, 1, 2],
             "2026-12-17": [2, 4, 6, 8, 10, 1], "2026-12-18": [10, 10, 10, 10, 10, 0]},
    }
    _ms_ns_rows = _ms.summarize_n_sensitivity(
        _ms_ns_ev, _ms_ns_reb, _ms_ns_days, _ms_ns_tier_n, 3.0, (22, 83)
    )
    check("市场阶段·P1 N 敏感性纯函数 8 行=2N×4 档/天数 2·1·0·1/空档占位",
          (len(_ms_ns_rows), [r.days for r in _ms_ns_rows],
           [r.bucket for r in _ms_ns_rows[:4]],
           _ms_ns_rows[2].rates, _ms_ns_rows[2].ratio,
           _ms_ns_rows[2].rho_mean, _ms_ns_rows[2].rho_min, _ms_ns_rows[2].rho_max,
           _ms_ns_rows[2].dates),
          (8, [2, 1, 0, 1, 2, 1, 0, 1],
           ["≤3%", "(3%,6%]", "(6%,8%]", ">8%"], [], None, None, None, None, []))
    check("市场阶段·P1 N 敏感性事件率/缺市值不入口/ratio 用未舍入值/rho 均值·极值",
          ([round(x, 4) for x in _ms_ns_rows[0].rates], round(_ms_ns_rows[0].ratio, 6),
           round(_ms_ns_rows[0].rho_mean, 6), round(_ms_ns_rows[0].rho_min, 6),
           round(_ms_ns_rows[0].rho_max, 6),
           [round(x, 4) for x in _ms_ns_rows[1].rates], round(_ms_ns_rows[1].ratio, 6),
           round(_ms_ns_rows[1].rho_mean, 6),
           [round(x, 4) for x in _ms_ns_rows[3].rates], _ms_ns_rows[3].ratio,
           round(_ms_ns_rows[3].rho_mean, 6),
           [round(x, 4) for x in _ms_ns_rows[4].rates], _ms_ns_rows[4].ratio,
           round(_ms_ns_rows[4].rho_mean, 6), round(_ms_ns_rows[4].rho_min, 6),
           round(_ms_ns_rows[4].rho_max, 6),
           _ms_ns_rows[7].ratio, round(_ms_ns_rows[7].rho_mean, 6)),
          ([95.0, 75.0, 55.0, 35.0, 15.0], round(95.0 / 15.0, 6),
           -1.0, -1.0, -1.0,
           [10.0, 20.0, 30.0, 40.0, 50.0], 0.2, 1.0,
           [0.0, 0.0, 0.0, 0.0, 0.0], None, 0.0,
           [30.0, 25.0, 20.0, 15.0, 10.0], 3.0, -0.5, -1.0, 0.0,
           1.0, 0.0))

    # nsens_csv_table：12 列 / 4 位小数 / 带符号 rho / 空档占位 / 无千分位
    _ms_ns_h, _ms_ns_csv = _ms.nsens_csv_table(_ms_ns_rows)
    check("市场阶段·P1 N 敏感性 CSV 12 列/4 位/空档占位/无千分位",
          (len(_ms_ns_h), _ms_ns_csv[0][:3], _ms_ns_csv[0][3], _ms_ns_csv[0][8],
           _ms_ns_csv[0][9], _ms_ns_csv[1][9], _ms_ns_csv[2][2], _ms_ns_csv[2][3],
           _ms_ns_csv[2][8], _ms_ns_csv[3][8],
           [c for row in _ms_ns_csv for c in row if _ms_thousands.search(c)]),
          (12, ["22", "≤3%", "2"], "95.0000", "6.3333", "-1.0000", "+1.0000",
           "0", "", "", "", []))

    # NSensResult.rows_for_threshold：只换首边界、事件缓存不变（3.0 / 4.5 / 7.0 空档）
    _ms_ns_res = _ms.NSensResult(
        m=22, n_values=[22, 83], judge_dates=_ms_ns_days, rebound20=_ms_ns_reb,
        events_by_n=_ms_ns_ev, tier_n=_ms_ns_tier_n,
    )
    _ms_ns_r30 = _ms_ns_res.rows_for_threshold(3.0)
    _ms_ns_r45 = _ms_ns_res.rows_for_threshold(4.5)
    _ms_ns_r70 = _ms_ns_res.rows_for_threshold(7.0)
    check("市场阶段·P1 N 敏感性 rows_for_threshold 只换首边界（3.0/4.5/7.0）",
          ([r.bucket for r in _ms_ns_r45[:4]], [r.days for r in _ms_ns_r45[:4]],
           [r.bucket for r in _ms_ns_r70[:4]], [r.days for r in _ms_ns_r70[:4]],
           _ms_ns_res.rows_for_threshold(3.0)[0].rates == _ms_ns_r30[0].rates,
           sorted(_ms_ns_res.events_by_n), _ms_ns_r30[0].rates == _ms_ns_rows[0].rates),
          (["≤4.5%", "(4.5%,6%]", "(6%,8%]", ">8%"], [2, 1, 0, 1],
           ["≤7%", "(7%,6%]", "(6%,8%]", ">8%"], [3, 0, 0, 1], True, [22, 83], True))

    # 复用守卫 stage_reuse_ok（同参真；异参/异 data_end/无 tier/异判定日/无 params 假）
    _ms_stage_reuse = _MSStageResult(
        params={"m": 22, "n": 83, "direction": "low", "min_samples_pct": 80,
                "exclude_small": False, "agg_mode": "recent", "first_break_k": 0,
                "include_live": False, "tier_snapshot_date": "2026-12-18",
                "tier_n": {"微盘": 1, "小盘": 1, "中盘": 0, "大盘": 0, "超大盘": 1},
                "threshold": 3.5},
        data_end="2026-12-18", judge_dates=["2026-12-17", "2026-12-18"],
        hits=_ms_hits, day_hit_set=_ms_stage_fx.day_hit_set, tier=_ms_tier,
    )
    _ms_base_stub = _MSNs(data_end="2026-12-18")
    check("市场阶段·P1 复用守卫 stage_reuse_ok（同参真 / 异参·异日·缺 tier 假）",
          (_ms.stage_reuse_ok(_ms_stage_reuse, _ms_base_stub, _ms_tier, 22, 83,
                              ["2026-12-17", "2026-12-18"]),
           _ms.stage_reuse_ok(_ms_stage_reuse, _ms_base_stub, _ms_tier, 22, 41),
           _ms.stage_reuse_ok(_ms_stage_reuse, _MSNs(data_end="2026-12-19"), _ms_tier, 22, 83),
           _ms.stage_reuse_ok(_ms_stage_reuse, _ms_base_stub, None, 22, 83),
           _ms.stage_reuse_ok(_ms_stage_reuse, _ms_base_stub, _ms_tier, 22, 83,
                              ["2026-12-16", "2026-12-18"]),
           _ms.stage_reuse_ok(_ms_stage_reuse, _ms_base_stub, _ms_tier, 22, 83),
           _ms.stage_reuse_ok(_MSStageResult(params={}), _ms_base_stub, _ms_tier, 22, 83),
           _ms.stage_reuse_ok(None, _ms_base_stub, _ms_tier, 22, 83)),
          (True, False, False, False, False, True, False, False))

    # build_scan_hit_detail：一票一行 / 缺市值单列 / 首次命中日 / 逐日事件与合计
    _ms_shd = _ms.build_scan_hit_detail(
        20, 22, 83, _ms_ev_days, _ms_hits,
        {("600001", "2026-12-18"), ("600002", "2026-12-18"),
         ("600003", "2026-12-18"), ("600001", "2026-12-17"),
         ("600099", "2030-01-01")},
        _ms_tier, data_end="2026-12-18",
    )
    check("市场阶段·P1 build_scan_hit_detail 一票一行/缺市值单列/首次命中日",
          ([r.code for r in _ms_shd.rows], _ms_shd.tier_counts, _ms_shd.hit_total,
           _ms_shd.event_total, _ms_shd.first, _ms_shd.last, _ms_shd.data_end,
           [(r.code, r.first_date, r.day_hits, r.tier) for r in _ms_shd.rows],
           _ms_shd.day_rows is _ms_shd.day_events,
           ("600001", "2026-12-17") in _ms_shd.day_hit_set,
           ("600099", "2030-01-01") in _ms_shd.day_hit_set),
          (["600009", "600002", "600001", "600004"],
           {"微盘": 1, "小盘": 1, "中盘": 0, "大盘": 0, "超大盘": 1, "缺市值": 1},
           4, 4, "2026-12-17", "2026-12-18", "2026-12-18",
           [("600009", "", 0, "缺市值"), ("600002", "2026-12-18", 1, "超大盘"),
            ("600001", "2026-12-17", 2, "微盘"), ("600004", "", 0, "小盘")],
           True, True, False))
    check("市场阶段·P1 逐判定日事件行（含缺市值单列/合计/事件率/rho）",
          ([(d.day, d.events, d.missing_events, d.total_events) for d in _ms_shd.day_events],
           _ms_shd.day_events[1].rates, _ms_shd.day_events[1].rho,
           _ms_shd.day_events[0].rates),
          ([("2026-12-17", [1, 0, 0, 0, 0], 0, 1),
            ("2026-12-18", [1, 0, 0, 0, 1], 1, 3)],
           [100.0, 0.0, 0.0, 0.0, 100.0], 0.0,
           [100.0, 0.0, 0.0, 0.0, 0.0]))

    # scan_hits_csv_table / scan_day_events_csv_table
    _ms_shh, _ms_shr = _ms.scan_hits_csv_table(_ms_shd)
    check("市场阶段·P1 扫描命中 CSV 13 列/4 位小数/缺市值行留空/无千分位",
          (len(_ms_shh), _ms_shh[0], _ms_shh[-1], len(_ms_shr), len(_ms_shr[0]),
           _ms_shr[0][:6], _ms_shr[0][8], _ms_shr[0][10], _ms_shr[0][11],
           _ms_shr[0][12],
           [c for row in _ms_shr for c in row if _ms_thousands.search(c)]),
          (13, "代码", "区间命中次数", 4, 13,
           ["600009", "未中", "缺市值", "", "1.0000", "0.0000"],
           "0", "2026-12-18", "", "0", []))
    _ms_deh, _ms_der = _ms.scan_day_events_csv_table(_ms_shd)
    check("市场阶段·P1 逐日事件 CSV 14 列/缺市值单列/事件率与 rho 格式",
          (len(_ms_deh), len(_ms_der), len(_ms_der[0]), _ms_der[1][:9],
           _ms_der[1][8], _ms_der[1][13]),
          (14, 2, 14, ["2026-12-18", "1", "0", "0", "0", "1", "1", "3", "100.0000"],
           "100.0000", "+0.0000"))

    # ---- 页面离屏夹具（不启真实线程、不读 rating.db） ----
    _ms_page.sp_thr.setValue(3.0)
    _ms_ns_res_full = _ms.NSensResult(
        params={"m": 22, "n_values": [22, 41, 59, 83], "reused_ns": [83],
                "tier_n": dict(_ms_ns_tier_n)},
        data_end="2026-12-18", tier_snapshot_date="2026-12-18", m=22,
        n_values=[22, 41, 59, 83], judge_dates=_ms_ns_days, rebound20=_ms_ns_reb,
        events_by_n={22: _ms_ns_ev[22], 41: _ms_ns_ev[22],
                     59: _ms_ns_ev[83], 83: _ms_ns_ev[83]},
        tier_n=dict(_ms_ns_tier_n), rows=[],
    )
    _ms_page._nsens = _ms_ns_res_full
    _ms_page._refresh_nsens_table()
    check("市场阶段页·P1 N 敏感性表 16 行×12 列/固定 M=22 标题/无黄标",
          (_ms_page.nsens_table.rowCount(), _ms_page.nsens_table.columnCount(),
           _ms_page.nsens_table.item(0, 0).text(), _ms_page.nsens_table.item(0, 1).text(),
           _ms_page.nsens_table.item(0, 2).text(), _ms_page.nsens_table.item(0, 3).text(),
           _ms_page.nsens_table.item(0, 8).text(), _ms_page.nsens_table.item(0, 9).text(),
           "固定 M=22" in _ms_page.lb_nsens_title.text(),
           "与顶栏 M/N 无关" in _ms_page.lb_nsens_title.text(),
           _ms_page.lb_nsens_warn.isHidden(), _ms_page.nsens_table.isHidden(),
           _ms_page.btn_export_nsens.isEnabled(), _ms_page.nsens_default_name(),
           len(_ms_page._threads)),
          (16, 12, "22", "≤3%", "2", "95.00", "6.33", "-1.00",
           True, True, True, False, True,
           "市场阶段_N敏感性_M22_20261218.csv", 0))

    _ms_page.sp_thr.setValue(3.5)
    _ms_page.sp_thr.setValue(3.0)
    _ms_page.sp_thr.setValue(3.5)
    check("市场阶段页·P1 阈值 3.5 即时重分档（0 新线程/黄标/导出名 _thr3.5pct）",
          (_ms_page.nsens_table.item(0, 1).text(),
           not _ms_page.lb_nsens_warn.isHidden(),
           "≠ 3.0%" in _ms_page.lb_nsens_warn.text(),
           "仅首边界变化" in _ms_page.lb_nsens_warn.text(),
           "_thr3.5pct" in _ms_page.lb_nsens_warn.text(),
           _ms_page.nsens_default_name(), len(_ms_page._threads),
           _ms_page._nsens is _ms_ns_res_full,
           _ms_page.nsens_table.item(0, 8).text()),
          ("≤3.5%", True, True, True, True,
           "市场阶段_N敏感性_M22_thr3.5pct_20261218.csv", 0, True, "6.33"))
    _ms_ns_export = _ms_page.export_nsens_csv(_tmp("selfcheck_nsens.csv"))
    check("市场阶段页·P1 N 敏感性导出 BOM/12 列/16 行/阈值 3.5 首边界",
          (_ms_ns_export != "", Path(_ms_ns_export).read_bytes()[:3],
           len(Path(_ms_ns_export).read_text(encoding="utf-8-sig").splitlines()),
           len(Path(_ms_ns_export).read_text(encoding="utf-8-sig").splitlines()[0].split(",")),
           Path(_ms_ns_export).read_text(encoding="utf-8-sig").splitlines()[1]),
          (True, b"\xef\xbb\xbf", 17, 12, "22,≤3.5%,2,95.0000,75.0000,55.0000,35.0000,15.0000,6.3333,-1.0000,-1.0000,-1.0000"))
    _ms_page.sp_thr.setValue(3.0)
    check("市场阶段页·P1 阈值回 3.0 黄标消失且导出名无 _thr 标记",
          (_ms_page.lb_nsens_warn.isHidden(), _ms_page.nsens_table.item(0, 1).text(),
           _ms_page.nsens_default_name()),
          (True, "≤3%", "市场阶段_N敏感性_M22_20261218.csv"))

    _ms_page._reset_nsens()
    check("市场阶段页·P1 _reset_nsens 清空表/禁用导出/空态恢复",
          (_ms_page._nsens, _ms_page._nsens_rows, _ms_page.nsens_table.rowCount(),
           _ms_page.nsens_table.isHidden(), _ms_page.btn_export_nsens.isEnabled(),
           _ms_page.lb_nsens_empty.isHidden(),
           _ms_page.export_nsens_csv(_tmp("selfcheck_nsens_none.csv"))),
          (None, [], 0, True, False, False, ""))

    # 取消 / 失败分支保留旧结果
    _ms_page._set_busy_ui("nsens", True)
    _ms_page._on_nsens_failed({"code": "E04", "message": "已取消"})
    check("市场阶段页·P1 N 敏感性取消复位忙态并保留旧结果",
          (_ms_page._busy_kind, _ms_page._nsens, _ms_page.btn_nsens_cancel.isHidden(),
           "已取消 N 敏感性" in _ms_page.lb_hint.text(), len(_ms_page._threads)),
          ("", None, True, True, 0))
    _ms_page._nsens = _ms_ns_res_full
    _ms_page._set_busy_ui("nsens", True)
    _ms_page._on_nsens_failed({"code": "E04", "message": "已取消"})
    check("市场阶段页·P1 N 敏感性取消后旧结果仍可用（导出不受影响）",
          (_ms_page._nsens is _ms_ns_res_full, _ms_page.btn_export_nsens.isEnabled(),
           "保留上次结果" in _ms_page.lb_hint.text()),
          (True, True, True))
    _ms_page._reset_nsens()

    # 忙态互斥 + k 下钻入口守卫（基线未就绪 / 忙态 / 越界 → 只提示不起线程）
    _ms_page._result = _ms_stage_reuse
    _ms_page._set_busy_ui("", False)
    _ms_ns_ready = _ms_page.btn_nsens.isEnabled()
    _ms_page._set_busy_ui("scan_k", True)
    _ms_ns_busy = (_ms_page.btn_nsens.isEnabled(),
                   _ms_page.btn_recompute.isEnabled(),
                   not _ms_page.btn_scanhit_cancel.isHidden(),
                   _ms_page.btn_scanhit_cancel.isEnabled())
    _ms_page._set_busy_ui("", False)
    check("市场阶段页·P1 忙态互斥（scan_k 时禁 N 敏感性/重算，取消按钮互斥可见）",
          (_ms_ns_ready, _ms_ns_busy, _ms_page.btn_scanhit_cancel.isHidden(),
           _ms_page.btn_nsens.isEnabled()),
          (True, (False, False, True, True), True, True))

    _ms_page._baseline = None
    _ms_page._on_scan_detail_double_clicked(_ms_page.scan_detail_table.model().index(0, 0))
    check("市场阶段页·P1 基线未就绪双击 k 行只提示不起线程",
          ("尚未计算扫描级基线" in _ms_page.lb_hint.text(),
           _ms_page._scanhit_worker, len(_ms_page._threads),
           _ms_page._scanhit_cache),
          (True, None, 0, {}))

    _ms_page._baseline = _ms_scan_base
    _ms_page._fill_scan_detail()
    _ms_page._set_busy_ui("nsens", True)
    _ms_page.open_scan_hits(20)
    _ms_page._set_busy_ui("", False)
    _ms_page.open_scan_hits(21)
    check("市场阶段页·P1 忙态/越界 k 不启动 k 下钻线程",
          (_ms_page._busy_kind, _ms_page._scanhit_worker, len(_ms_page._threads),
           _ms_page._scanhit_cache),
          ("", None, 0, {}))

    # 缓存上限 3 条（淘汰最早）
    for _ms_kk in (1, 2, 3, 4):
        _ms_page._cache_scanhit(_ms.ScanHitDetail(k=_ms_kk, m=_ms_kk + 2, n=4 * _ms_kk + 3))
    check("市场阶段页·P1 k 明细缓存上限 3 条（LRU 淘汰最早）",
          (sorted(_ms_page._scanhit_cache), _msp_mod.SCANHIT_CACHE_LIMIT),
          ([2, 3, 4], 3))

    # 缓存命中 → 弹窗（0 线程）
    _ms_page._scanhit_cache.clear()
    _ms_page._scanhit_cache[20] = _ms_shd
    _ms_page._scanhit_cache[9] = _ms.ScanHitDetail(k=9, m=11, n=39)
    _ms_page.open_scan_hits(20)
    _ms_dlg = _ms_page._scanhit_dialog
    check("市场阶段页·P1 缓存命中开 ScanHitsDialog（两页签/标题/无新线程）",
          (isinstance(_ms_dlg, _msp_mod.ScanHitsDialog), len(_ms_page._threads),
           _ms_dlg.tabs.count(), _ms_dlg.tabs.tabText(0), _ms_dlg.tabs.tabText(1),
           "第 20 次扫描命中明细" in _ms_dlg.windowTitle(),
           "M=22 N=83" in _ms_dlg.windowTitle(),
           _ms_dlg.hits_model.rowCount(), _ms_dlg.hits_model.columnCount(),
           _ms_dlg.day_table.rowCount(), _ms_dlg.day_table.columnCount(),
           _ms_dlg.hits_model.index(0, 2).data(),
           _ms_dlg.hits_model.index(0, 6).data(),
           _ms_dlg.day_table.item(1, 0).text(), _ms_dlg.day_table.item(1, 7).text(),
           "命中只数合计 4" in _ms_dlg.lb_summary.text()),
          (True, 0, 2, "命中股票（一票一行 · 4 只）", "逐判定日事件数（2 行）",
           True, True, 4, 13, 2, 14, "缺市值", "+99.00",
           "2026-12-18", "3", True))
    _ms_k_path = _ms_dlg.export_csv(_tmp("selfcheck_scank.csv"))
    _ms_kd_path = _ms_dlg.export_day_events_csv(_tmp("selfcheck_scankind.csv"))
    check("市场阶段页·P1 ScanHitsDialog 导出 BOM/13 列/默认文件名含 k",
          (_ms_k_path != "", _ms_kd_path != "",
           Path(_ms_k_path).read_bytes()[:3], Path(_ms_kd_path).read_bytes()[:3],
           len(Path(_ms_k_path).read_text(encoding="utf-8-sig").splitlines()),
           Path(_ms_k_path).read_text(encoding="utf-8-sig").splitlines()[0],
           len(Path(_ms_kd_path).read_text(encoding="utf-8-sig").splitlines()),
           _ms_dlg.default_csv_name(), _ms_dlg.default_day_csv_name()),
          (True, True, b"\xef\xbb\xbf", b"\xef\xbb\xbf", 5,
           ",".join(_ms.SCAN_HIT_HEADERS), 3,
           "市场阶段_扫描k明细_k20_20261218.csv",
           "市场阶段_扫描k逐日事件_k20_20261218.csv"))
    _ms_dlg.close()
    app.processEvents()
    check("市场阶段页·P1 弹窗关闭后引用清理且不影响主页",
          (_ms_page._scanhit_dialog, _ms_page._scanhit_cache.get(20) is _ms_shd,
           _ms_page._busy_kind, _ms_page._baseline is _ms_scan_base),
          (None, True, "", True))

    # 失效：刷新/数据变化路径 → 清 _nsens 与 _scanhit_cache 并关弹窗
    _ms_page._nsens = _ms_ns_res_full
    _ms_page._refresh_nsens_table()
    _ms_page._show_scan_hit_dialog(_ms_shd)
    _ms_page._reset_scanhit_cache()
    _ms_page._reset_nsens()
    check("市场阶段页·P1 失效复位（_nsens=None/缓存清空/弹窗关闭/导出禁用）",
          (_ms_page._nsens, _ms_page._scanhit_cache, _ms_page._scanhit_dialog,
           _ms_page.btn_export_nsens.isEnabled(), _ms_page.nsens_table.isHidden()),
          (None, {}, None, False, True))

    # cancel_pending 覆盖新增两个 worker；shutdown 关闭弹窗
    class _MSDummyWorker:  # noqa: N801
        def __init__(self) -> None:
            self.cancelled = False

        def cancel(self) -> None:
            self.cancelled = True

    _ms_dw1, _ms_dw2 = _MSDummyWorker(), _MSDummyWorker()
    _ms_page._nsens_worker = _ms_dw1
    _ms_page._scanhit_worker = _ms_dw2
    _ms_page.cancel_pending()
    check("市场阶段页·P1 cancel_pending 覆盖 nsens/scanhit worker 且无线程残留",
          (_ms_dw1.cancelled, _ms_dw2.cancelled, len(_ms_page._threads),
           _ms_page._threads),
          (True, True, 0, []))
    _ms_page._show_scan_hit_dialog(_ms_shd)
    _ms_page.shutdown()
    check("市场阶段页·P1 shutdown 关闭 k 明细弹窗并清空引用",
          (_ms_page._scanhit_dialog, _ms_page._detail_dialog, len(_ms_page._threads)),
          (None, None, 0))
    check("市场阶段页·P1 口径说明含 N 敏感性与 k 下钻两条",
          ("N 敏感性" in _ms_page._notes_html(),
           "固定 M=22" in _ms_page._notes_html(),
           "与顶栏 M/N 无关" in _ms_page._notes_html(),
           "扫描次 k 下钻" in _ms_page._notes_html(),
           "命中只数 ≠ 事件数" in _ms_page._notes_html()),
          (True, True, True, True, True))
    _ms_page._result = None
    _ms_page._nsens = None
    _ms_page._scanhit_cache.clear()
    _ms_page._baseline = None
    _ms_page.cancel_pending()
    _ms_page.deleteLater()
    app.processEvents()

    # 多页路由：侧栏十项各自惰性构造，状态栏「当前操作」跟着走
    # 股东变化页同样注入临时库（自检绝不触碰 data/rating.db）
    from core.holder_num import HolderNumStore as _HStoreRoute  # noqa: E402
    import ui.holders_page as _hp_route  # noqa: E402
    _tmp_hr = _tmp("selfcheck_holders_route.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_tmp_hr + _ext):
            os.remove(_tmp_hr + _ext)
    _hp_route.default_store = lambda: _HStoreRoute(_tmp_hr)
    # 十大股东页同样注入临时库（空库：验证路由后的空态）
    _tmp_t10 = _tmp("selfcheck_top10_route.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_tmp_t10 + _ext):
            os.remove(_tmp_t10 + _ext)
    top10_page_mod.default_store = lambda: top10_mod.Top10Store(_tmp_t10)
    # 报告期管理页同样注入临时库（空库：验证路由后的空态；绝不触碰 data/rating.db）
    _tmp_pr = _tmp("selfcheck_periods_route.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_tmp_pr + _ext):
            os.remove(_tmp_pr + _ext)
    _pr_hosted = _tmp("selfcheck_report_files_hosted")
    periods_page_mod.default_store = lambda: pa_mod.PeriodArchiveStore(
        _tmp_pr, hosted_root=_pr_hosted
    )
    check("操作项数量", win.op_list.count(), 10)
    check("操作项顺序", [win.op_list.item(i).data(Qt.UserRole)
                        for i in range(win.op_list.count())],
          ["rating", "swlive", "swquote", "screen", "stage", "tsdaily", "holders", "top10",
           "periods", "daily"])
    check("第二项名称", win.op_list.item(1).text(), "申万行业实时行情")
    check("第三项名称", win.op_list.item(2).text(), "全市场实时行情")
    check("第三项副标题", win.op_list.item(2).toolTip(), "5581 只 A 股 · 关键词 + 六维筛选 · 快照落库")
    check("第四项名称", win.op_list.item(3).text(), "股票筛选")
    check("第五项名称", win.op_list.item(4).text(), "市场阶段")
    check("第五项副标题", win.op_list.item(4).toolTip(),
          "判定日市场位置 · 量级×新低命中率 · 20 日窗口")
    check("第六项名称", win.op_list.item(5).text(), "每日指标")
    check("第七项名称", win.op_list.item(6).text(), "股东变化")
    check("第七项副标题", win.op_list.item(6).toolTip(), "股东户数两期对比 · 报告期管理 · 修订留痕")
    check("第八项名称", win.op_list.item(7).text(), "十大股东")
    check("第八项副标题", win.op_list.item(7).toolTip(), "单股十大名单 · 两期变动 · 跨股大股东归集")
    check("第九项名称", win.op_list.item(8).text(), "报告期管理")
    check("第九项副标题", win.op_list.item(8).toolTip(),
          "期次总览 · 数据集覆盖 · 股票×报告期 文件/链接/备注")
    check("第十项名称", win.op_list.item(9).text(), "历史日线")
    check("第十项副标题", win.op_list.item(9).toolTip(), "单股时间序列 · 前复权 · 逐日全市场入库")
    win.op_list.setCurrentRow(1)
    app.processEvents()
    check("切到实时行情页", win.stack.currentWidget() is win._pages.get("swlive"), True)
    check("实时行情页动作名", win.status.op.text(), "当前操作：申万行业实时行情")
    # 实时行情页**不自动取数**（手动刷新是唯一入口），首屏就是空态
    check("实时行情页空态状态栏", win.status.snap.text(), "无行情")
    win.op_list.setCurrentRow(2)
    app.processEvents()
    check("切到全市场行情页", win.stack.currentWidget() is win._pages.get("swquote"), True)
    check("全市场行情页动作名", win.status.op.text(), "当前操作：全市场实时行情")
    # 临时快照库是空的 → 进空态，且空态文案与「无匹配」不同
    check("全市场行情页空态状态栏", win.status.snap.text(), "无行情")
    check("全市场行情页空态文案", win._pages["swquote"].lb_stat.text(),
          "暂无数据 · 点【刷新全市场】加载 5581 只 A 股实时快照")
    # 筛选页构造时会只读探测 data/rating.db 的日线签名（_probe_data_end → open_ro）：
    # 只读连接也会在真实库旁生成/更新 -shm、-wal，自检必须跳过该探测（路由断言不依赖它）
    import ui.screen_page as _sp_probe  # noqa: E402
    _sp_probe_orig = _sp_probe.ScreenPage._probe_data_end
    _sp_probe.ScreenPage._probe_data_end = lambda self: None
    try:
        win.op_list.setCurrentRow(3)
        app.processEvents()
    finally:
        _sp_probe.ScreenPage._probe_data_end = _sp_probe_orig
    check("切到股票筛选页", win.stack.currentWidget() is win._pages.get("screen"), True)
    check("筛选页动作名", win.status.op.text(), "当前操作：股票筛选")
    spage = win._pages["screen"]
    # 未筛过 → 空态（1），默认列 12 列（含一级 + 二级行业），默认 M=10 / N=60 / 新高
    check("筛选页初始为空态", spage.stack.currentIndex(), 1)
    check("筛选页默认列数", spage.model.columnCount(), 12)
    check("二级行业紧跟一级行业", spage.model.column_keys().index("l2"),
          spage.model.column_keys().index("l1") + 1)
    check("一级/二级行业在默认列末两位", spage.model.column_keys()[-2:], ["l1", "l2"])
    check("二级行业表头", spage.model.headerData(11, Qt.Horizontal), "二级行业")
    check("筛选页默认条件", (spage.sp_m.value(), spage.sp_n.value(), spage._direction()),
          (10, 60, "high"))
    check("筛选页方向文案随N联动", spage.cb_dir.itemText(0), "突破 60 日新高")
    # 改条件只标记、不发起计算（实测一次 4–34s，自动重算会让界面看起来卡死）
    spage.sp_m.setValue(30)
    check("改M不触发计算", spage._busy, False)
    spage.sp_n.setValue(20)
    check("M不能大于N自动夹取", spage.sp_m.value(), 20)
    spage.sp_m.setValue(10)
    spage.sp_n.setValue(60)
    # 可选列显隐：列序固定为「默认列 + 可选列」
    spage._on_column_toggled("samples", True)
    check("开启样本数列", spage.model.columnCount(), 13)
    check("可选列追加在末尾", spage.model.column_keys()[-1], "samples")
    spage._on_column_toggled("samples", False)
    check("关闭样本数列", spage.model.columnCount(), 12)
    # 表现三列：全部可选、不进默认集（默认 12 列 916 保持不变）
    import ui.screen_page as _sp
    from core.screen_engine import ScreenHit as _Hit
    _demo = _Hit(code="300703", since_first=-30.62, diff_first=-5.98,
                 first_brk_date="2026-11-30", first_price=19.53)
    check("表现列在可选集",
          [k for k in ("fbrk", "since", "diff") if k in _sp.OPTIONAL_KEYS],
          ["fbrk", "since", "diff"])
    check("表现列不进默认集",
          [k for k in ("fbrk", "since", "diff") if k in _sp.DEFAULT_KEYS], [])
    # 加「二级行业」列没有加总宽：其余 11 列按实测自然宽度收紧后合计仍是 916
    check("默认 12 列宽度合计仍为 916", sum(_sp.COL_WIDTH[k] for k in _sp.DEFAULT_KEYS), 916)
    check("默认列宽 ≤ 视口 989",
          sum(_sp.COL_WIDTH[k] for k in _sp.DEFAULT_KEYS) <= 989, True)
    check("二级行业格式化",
          _sp.fmt_cell("l2", _Hit(code="600000", l2_code="480100", l2_name="股份制银行Ⅱ")),
          "股份制银行Ⅱ")
    check("二级行业缺映射显示破折号", _sp.fmt_cell("l2", _Hit(code="600000")), "—")
    check("二级行业排序走 l2_name", _sp.SORT_ATTR["l2"], "l2_name")
    check("涨跌幅格式化", _sp.fmt_cell("since", _demo), "-30.62%")
    check("涨跌额格式化", _sp.fmt_cell("diff", _demo), "-5.98")
    check("首次突破日格式化", _sp.fmt_cell("fbrk", _demo), "2026-11-30")
    check("涨跌幅排序走首次口径", _sp.SORT_ATTR["since"], "since_first")
    # 导出首行即表头（不带 # 注释行），且可被策略筛选 parse_csv 直接回读
    from core.strategy_filter import parse_csv as _sp_parse
    _old_rv = spage._rows_view
    spage._rows_view = [_Hit(code="600519", name="贵州茅台", price=1500.0)]
    _exp_path = spage.export_csv(_tmp("screen_export.csv"))
    _exp_raw = open(_exp_path, "rb").read()
    _exp_first = _exp_raw.decode("utf-8-sig").splitlines()[0]
    check("导出 CSV 首行不是 # 注释行", _exp_first.lstrip().startswith("#"), False)
    check("导出 CSV 首行即表头", _exp_first.split(",")[0], "代码")
    _exp_tb = _sp_parse(_exp_raw, has_header=True)
    check("导出 CSV 回读列名/行数", (_exp_tb.columns[0], len(_exp_tb.rows)), ("代码", 1))
    check("导出 CSV 回读注释行数为 0", _exp_tb.comment_lines, 0)
    spage._rows_view = _old_rv
    # 行头序号：纵向表头显示全量序号（含翻页偏移），与另三页一致
    _old_m_rows = list(spage.model._rows)
    _old_m_off = spage.model._offset
    spage.model.set_rows([_demo, _Hit(code="600519")], offset=200)
    check("筛选页行头首行序号带偏移", spage.model.headerData(0, Qt.Vertical), "201")
    check("筛选页行头次行序号", spage.model.headerData(1, Qt.Vertical), "202")
    check("筛选页行头序号居中", spage.model.headerData(0, Qt.Vertical, Qt.TextAlignmentRole),
          int(Qt.AlignCenter))
    spage.model.set_rows(_old_m_rows, _old_m_off)
    spage._on_column_toggled("diff", True)
    check("开启涨跌额列", spage.model.columnCount(), 13)
    check("涨跌额表头", spage.model.headerData(12, Qt.Horizontal), "至今涨跌额")
    spage._on_column_toggled("diff", False)
    check("关闭涨跌额列", spage.model.columnCount(), 12)

    # ---- 行业抽屉（docs/23）：纯内存构造，不依赖真实库 -------------------
    from types import SimpleNamespace as _NS

    from core.screen_agg import (CSV_HEADERS as _IND_HDR, build_stats as _agg,
                                 flat_rows as _flat, stats_note as _note)
    from core.screen_query import IndustryMap as _Imap, MIN_POOL as _MIN_POOL
    _imap = _Imap(base_date="2026-12-08")
    _imap.l1 = {"600001": "710000", "600002": "710000", "600003": "710000",
                "600004": "480000", "600005": ""}
    _imap.l2 = {"600001": "710100", "600002": "710100", "600003": "710200",
                "600004": "480100", "600005": ""}
    _imap.l1_names = {"710000": "计算机", "480000": "银行"}
    _imap.l2_names = {"710100": "IT服务Ⅱ", "710200": "软件开发Ⅱ", "480100": "国有大型银行Ⅱ"}
    for _i in range(12):            # 把计算机池补到 15，银行池 3（< MIN_POOL）
        _imap.l1[f"7100{_i:02d}"] = "710000"
        _imap.l2[f"7100{_i:02d}"] = "710100"
    for _i in range(2):
        _imap.l1[f"4800{_i:02d}"] = "480000"
        _imap.l2[f"4800{_i:02d}"] = "480100"
    _hits = [_NS(code=c, l1_code=_imap.l1[c], l2_code=_imap.l2[c])
             for c in ("600001", "600002", "600003", "600004", "600005")]
    _days = {("600001", "2026-12-01"), ("600001", "2026-12-02"),
             ("600002", "2026-12-03"), ("600004", "2026-12-04")}
    _st = _agg(_hits, _days, _imap)
    check("行业统计 · 一级组数（计算机/银行/未分类）", len(_st.l1), 3)
    check("行业统计 · Σ一级命中 == 5", sum(s.hit for s in _st.l1), 5)
    check("行业统计 · 首位为命中最多的一级", _st.l1[0].name, "计算机")
    check("行业统计 · 计算机 3 只 / 池 15", (_st.l1[0].hit, _st.l1[0].pool), (3, 15))
    check("行业统计 · 计算机命中率 20.0%", _st.l1[0].rate_text(), "20.0%")
    check("行业统计 · 计算机次数 3", _st.l1[0].times, 3)
    check("行业统计 · 小池（银行 3 只）不给命中率", _st.l1[1].rate, None)
    check("行业统计 · 未分类恒在最后", _st.l1[-1].uncategorized, True)
    check("行业统计 · 未分类不给命中率", _st.l1[-1].rate, None)
    check("行业统计 · 未分类命中 1 只", _st.unclassified_hit, 1)
    check("行业统计 · 合计次数 4", _st.total_times, 4)
    check("行业统计 · 二级行 IT服务Ⅱ 2 只 / 14",
          [(_s.name, _s.hit, _s.pool) for _s in _st.l2["710000"]],
          [("IT服务Ⅱ", 2, 14), ("软件开发Ⅱ", 1, 1)])
    check("行业统计 · 抽屉默认 3 行（只列一级）", len(_flat(_st)), 3)
    check("行业统计 · 展开一级后 +2 行", len(_flat(_st, {"710000"})), 5)
    check("行业统计 · 摘要文案", _note(_st), "5 只 / 4 次 · 未分类 1")
    check("行业统计 · CSV 表头 8 列", len(_IND_HDR), 8)
    check("行业统计 · 命中率列宽合计 ≤ 抽屉内宽 262",
          sum(_sp.IND_WIDTHS) <= 262, True)
    check("行业统计 · 紧凑 9 列 ≤ 抽屉展开视口 681",
          sum(_sp.COL_WIDTH[k] for k in _sp.DEFAULT_KEYS if k not in _sp.DRAWER_DROP_KEYS) <= 681,
          True)
    check("行业统计 · 紧凑列合计 670",
          sum(_sp.COL_WIDTH[k] for k in _sp.DEFAULT_KEYS if k not in _sp.DRAWER_DROP_KEYS), 670)
    _fake = _NS(ind_stats=_st, count=5, meta=None)
    spage._sync_industry(_fake)
    check("行业抽屉 · 默认收起", spage.drawer.isHidden(), True)
    check("行业抽屉 · 有结果后按钮可用", spage.btn_industry.isEnabled(), True)
    check("行业抽屉 · 行数 3", spage.ind_model.rowCount(), 3)
    check("行业抽屉 · 表头三列", [spage.ind_model.headerData(i, Qt.Horizontal) for i in range(3)],
          ["行业", "命中/池", "命中率"])
    _first = spage.ind_model.row_at(0)
    check("行业抽屉 · 首行文本", (spage.ind_model.index(0, 1).data(),
                              spage.ind_model.index(0, 2).data()), ("3 / 15", "20.0%"))
    check("行业抽屉 · 首行是粗体一级",
          bool(spage.ind_model.index(0, 0).data(Qt.FontRole).bold()), True)
    spage.btn_industry.setChecked(True)
    check("行业抽屉 · 展开后切紧凑 9 列", len(spage._visible_keys), 9)
    check("行业抽屉 · 展开后仍保留一级/二级行业列",
          ("l1" in spage._visible_keys, "l2" in spage._visible_keys), (True, True))
    check("行业抽屉 · 展开后列宽合计 670",
          sum(_sp.COL_WIDTH[k] for k in spage._visible_keys), 670)
    check("行业抽屉 · 展开后抽屉可见", spage.drawer.isHidden(), False)
    spage._on_ind_expand(spage.ind_model.index(0, 0))
    check("行业抽屉 · 双击一级展开二级到 5 行", spage.ind_model.rowCount(), 5)
    check("行业抽屉 · 二级行带缩进", spage.ind_model.row_at(1).label.startswith("　└ "), True)
    spage._on_ind_header(2)
    check("行业抽屉 · 点命中率表头切排序键", spage._ind_sort_key, "rate")
    check("行业抽屉 · 行业排序不影响个股排序键", spage._sort_key, spage.DEFAULT_SORT)
    spage.btn_industry.setChecked(False)
    check("行业抽屉 · 收起后恢复 12 列", len(spage._visible_keys), 12)
    check("行业抽屉 · 收起后抽屉隐藏", spage.drawer.isHidden(), True)

    # ---- 筛选前刷新实时快照（docs/22 §21）：全离线，注入 fake client + 临时库 ----
    from core import screen_live as _sl
    from core.quote import Snapshot as _Snap
    from core.quote import StockQuote as _Q
    from core.screen_query import ScreenCondition as _SC
    from core.screen_query import ScreenError as _SErr
    import ui.screen_worker as _swk

    def _q(code, price, pre, day="2026-12-09", t="10:30:00", status="valid"):
        return _Q(code=code, name=f"票{code[-2:]}", price=price, pre_close=pre,
                  open=pre, high=price, low=pre, volume=1000.0, amount=1000.0 * price,
                  date=day, time=t, status=status)

    _snap = _Snap(quotes=[_q("600001", 11.0, 10.0),
                          _q("600002", 0.0, 9.0, status="suspended")],
                  batch_total=1, batch_ok=1,
                  data_date="2026-12-09", data_time="10:30:00")
    _c1 = _sl.from_snapshot(_snap, "2026-12-08")
    check("刷新 · 盘中判 intraday", _c1.state, _sl.STATE_INTRADAY)
    check("刷新 · 有价行才生成 bar", list(_c1.bars), ["600001"])
    check("刷新 · 停牌不生成 bar", "600002" in _c1.bars, False)
    check("刷新 · bar 现价", _c1.bars["600001"].price, 11.0)
    check("刷新 · bar 涨跌幅自算", round(_c1.bars["600001"].pct or 0, 4), 10.0)
    check("刷新 · 标记为已刷新", _c1.refreshed, True)
    check("刷新 · 收盘后判 applied",
          _sl.from_snapshot(_Snap(quotes=[_q("600001", 11.0, 10.0, t="15:01:00")],
                                  batch_total=1, batch_ok=1,
                                  data_date="2026-12-09", data_time="15:01:00"),
                            "2026-12-08").state, _sl.STATE_APPLIED)
    check("刷新 · 同日判 same_day", _sl.from_snapshot(_snap, "2026-12-09").state,
          _sl.STATE_SAME_DAY)
    check("刷新 · 更旧判 stale",
          _sl.from_snapshot(_Snap(quotes=[_q("600001", 11.0, 10.0, day="2026-12-05")],
                                  batch_total=1, batch_ok=1,
                                  data_date="2026-12-05", data_time="15:01:00"),
                            "2026-12-08").state, _sl.STATE_STALE)
    check("刷新 · 空快照判 no_snapshot",
          _sl.from_snapshot(_Snap(), "2026-12-08").state, _sl.STATE_NO_SNAPSHOT)

    # 两个入口必须同口径：同一份数据，落库后 load_live 与 from_snapshot 结果一致
    _tmp_live = _tmp("selfcheck_screen_live.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_tmp_live + _ext):
            os.remove(_tmp_live + _ext)
    _lstore = quote_store_mod.QuoteStore(_tmp_live)
    check("刷新 · 落库成功", _lstore.save_snapshot(_snap, trigger="screen").ok, True)
    _c5 = _sl.load_live(_tmp_live, True, "2026-12-08")
    check("刷新 · 两入口 state 一致", _c5.state, _c1.state)
    check("刷新 · 两入口 bars 一致",
          [(b.code, b.price, round(b.pct or 0, 6)) for b in _c5.bars.values()],
          [(b.code, b.price, round(b.pct or 0, 6)) for b in _c1.bars.values()])
    check("刷新 · 落库 trigger=screen", _lstore.recent_refreshes(1)[0]["trigger"], "screen")
    check("刷新 · 读库路径不标 refreshed", _c5.refreshed, False)

    class _FakeClient:
        """假的 QuoteClient：不联网，只回放一份快照（或抛指定异常）。"""

        def __init__(self, snap=None, exc=None):
            self._snap, self._exc, self.calls = snap, exc, 0

        def fetch_all(self, codes, on_progress=None):
            self.calls += 1
            if on_progress is not None:
                on_progress(1, 12, 0.5)
            if self._exc is not None:
                raise self._exc
            return self._snap

    _tmp_rc = _tmp("selfcheck_screen_rc.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_tmp_rc + _ext):
            os.remove(_tmp_rc + _ext)
    _rc_store = quote_store_mod.QuoteStore(_tmp_rc)
    _snap2 = _Snap(quotes=[_q("600001", 12.0, 10.0)], batch_total=12, batch_ok=11,
                   batch_failed=1, elapsed=4.2,
                   data_date="2026-12-09", data_time="11:00:00")
    _ctx = _sl.refresh_context(_tmp_rc, "2026-12-08", client=_FakeClient(_snap2),
                               store=_rc_store, codes=["600001"])
    check("刷新 · 主路径 state", _ctx.state, _sl.STATE_INTRADAY)
    check("刷新 · 主路径 note 前缀", _ctx.note.startswith("筛选前已刷新 · "), True)
    check("刷新 · 部分批失败写进 note", "1/12 批失败已降级" in _ctx.note, True)
    check("刷新 · 耗时取自 snapshot", _ctx.elapsed, 4.2)
    check("刷新 · 主路径已落库", _rc_store.stats()["rows"], 1)

    # 全部批次失败 → 退回已落库快照，且不覆盖它
    _bad = _Snap(quotes=[_q("600001", 0.0, 10.0, status="invalid")], batch_total=12,
                 batch_ok=0, batch_failed=12,
                 data_date="2026-12-09", data_time="11:05:00")
    _ctx2 = _sl.refresh_context(_tmp_rc, "2026-12-08", client=_FakeClient(_bad),
                                store=_rc_store, codes=["600001"])
    check("刷新 · 全失败退回旧快照", _ctx2.bars["600001"].price, 12.0)
    check("刷新 · 全失败 note", _ctx2.note.startswith("实时刷新全部批次失败"), True)
    check("刷新 · 全失败不覆盖库", _rc_store.stats()["rows"], 1)

    # 取数整体抛异常 → 降级（不是失败）
    _ctx3 = _sl.refresh_context(_tmp_rc, "2026-12-08",
                                client=_FakeClient(exc=RuntimeError("网络断")),
                                store=_rc_store, codes=["600001"])
    check("刷新 · 取数异常降级", "RuntimeError" in _ctx3.note, True)
    check("刷新 · 取数异常仍可用旧快照", _ctx3.usable, True)

    # 落库失败 → 本次仍用内存快照（旁路不许反过来拖累主流程）
    class _DeadStore:
        def save_snapshot(self, snapshot, trigger="manual"):
            return quote_store_mod.SaveResult(ok=False, rows=0, elapsed_ms=0,
                                              error="磁盘满")

    _ctx4 = _sl.refresh_context(
        _tmp_rc, "2026-12-08",
        client=_FakeClient(_Snap(quotes=[_q("600001", 13.0, 10.0)], batch_total=1,
                                 batch_ok=1, data_date="2026-12-09",
                                 data_time="11:10:00")),
        store=_DeadStore(), codes=["600001"])
    check("刷新 · 落库失败仍用内存快照", _ctx4.bars["600001"].price, 13.0)
    check("刷新 · 落库失败写进 note", "落库失败" in _ctx4.note, True)

    # 取消：on_batch 抛 E04 必须**穿过** refresh_context（不能被降级吞掉）
    _cancel_hit = {"n": 0}

    def _boom(done, total, elapsed):
        _cancel_hit["n"] += 1
        raise _SErr("E04", "已取消")

    try:
        _sl.refresh_context(_tmp_rc, "2026-12-08", client=_FakeClient(_snap2),
                            store=_rc_store, codes=["600001"], on_batch=_boom)
        _raised = ""
    except _SErr as exc:
        _raised = exc.code
    check("刷新 · 取消抛 E04 且不被吞", (_cancel_hit["n"], _raised), (1, "E04"))

    # worker 侧：勾选才刷新；未勾选连库都不读
    _calls = {"n": 0}

    def _fake_refresh(path, data_end, **kw):
        _calls["n"] += 1
        if kw.get("on_batch"):
            kw["on_batch"](1, 1, 0.1)
        return _ctx

    _w1 = _swk.ScreenWorker(_SC(include_live=True), "x", _tmp_rc,
                            refresher=_fake_refresh)
    _got1, _sec1 = _w1._live_context("2026-12-08")
    check("刷新 · 勾选时 worker 调用刷新", _calls["n"], 1)
    check("刷新 · 勾选时返回刷新结果", _got1 is _ctx, True)
    check("刷新 · 勾选时计入耗时", _sec1 > 0, True)
    _w2 = _swk.ScreenWorker(_SC(include_live=False), "x", _tmp_rc,
                            refresher=_fake_refresh)
    _got2, _sec2 = _w2._live_context("2026-12-08")
    check("刷新 · 未勾选不触发刷新", _calls["n"], 1)
    check("刷新 · 未勾选耗时为 0", (_sec2, _got2.state), (0.0, _sl.STATE_DISABLED))
    _w3 = _swk.ScreenWorker(_SC(include_live=True), "x", _tmp_rc,
                            refresher=_fake_refresh)
    _w3.cancel()
    try:
        _w3._on_quote_batch(2, 12, 1.0)
        _code3 = ""
    except _SErr as exc:
        _code3 = exc.code
    check("刷新 · 刷新阶段可取消", _code3, "E04")
    from core.screen_engine import ScreenResult as _SRes
    check("刷新 · 结果对象带刷新耗时字段",
          "quote_refresh" in _SRes.__dataclass_fields__, True)
    check("刷新 · 刷新耗时默认 0（不计入引擎 elapsed）", _SRes().quote_refresh, 0.0)

    check("筛选页空态状态栏", win.status.snap.text(), "无结果")
    # 空态文案必须与「无匹配」不同：前者是没筛过，后者是筛了没有
    check("筛选页空态文案", spage.lb_stat.text(), "尚未筛选 · 设定条件后点【开始筛选】")
    # 市场阶段页：屏蔽自动首屏（自检绝不触碰 data/rating.db），只验证路由与空态
    import ui.market_stage_page as _msp_route  # noqa: E402
    _msp_orig_auto = _msp_route.MarketStagePage._on_auto_load
    _msp_route.MarketStagePage._on_auto_load = lambda self: None
    win.op_list.setCurrentRow(4)
    app.processEvents()
    _msp_route.MarketStagePage._on_auto_load = _msp_orig_auto
    _mstage = win._pages.get("stage")
    check("切到市场阶段页", win.stack.currentWidget() is _mstage, True)
    check("市场阶段页动作名", win.status.op.text(), "当前操作：市场阶段")
    check("市场阶段页空态状态栏", win.status.snap.text(), "无市场阶段")
    check("市场阶段页初始未计算", _mstage._result, None)
    check("市场阶段页默认参数", (_mstage.sp_m.value(), _mstage.sp_n.value(),
                                round(_mstage.sp_thr.value(), 1)), (22, 83, 3.0))
    check("市场阶段方向固定无下拉", hasattr(_mstage, "cb_direction"), False)
    _mstage.cancel_pending()
    win.op_list.setCurrentRow(5)
    app.processEvents()
    check("切到每日指标页", win.stack.currentWidget() is win._pages.get("tsdaily"), True)
    check("切页后状态栏动作名", win.status.op.text(), "当前操作：每日指标")
    check("切页后状态栏为主页空态", win.status.snap.text(), "无交易日")
    win.op_list.setCurrentRow(6)
    app.processEvents()
    check("切到股东变化页", win.stack.currentWidget() is win._pages.get("holders"), True)
    check("股东变化页动作名", win.status.op.text(), "当前操作：股东变化")
    check("股东变化页空态状态栏", win.status.snap.text(), "无股东户数")
    check("股东变化页空态标题", win._pages["holders"].lb_stat.text(), "本地暂无数据 · 等待拉取或读库")
    win.op_list.setCurrentRow(7)
    app.processEvents()
    check("切到十大股东页", win.stack.currentWidget() is win._pages.get("top10"), True)
    check("十大股东页动作名", win.status.op.text(), "当前操作：十大股东")
    check("十大股东页空态状态栏", win.status.snap.text(), "无十大股东")
    check("十大股东页空态标题", win._pages["top10"].lb_stat.text(), "本地暂无数据 · 等待拉取或读库")
    check("十大股东页空态提示", win._pages["top10"].lb_hint.text(),
          "请选择股票 · 输入代码（如 600519）或从下拉选择 · 再点【拉取数据】")
    check("十大股东页路由后仍单股视角", win._pages["top10"]._view, "stock")
    check("十大股东页列数 12", win._pages["top10"].model.columnCount(), 12)
    check("十大股东页·单股视角回填按钮隐藏 · 报告期管理可见",
          (win._pages["top10"].btn_backfill_cur.isHidden(),
           win._pages["top10"].btn_periods.isHidden()), (True, False))
    win.op_list.setCurrentRow(8)
    app.processEvents()
    check("切到报告期管理页", win.stack.currentWidget() is win._pages.get("periods"), True)
    check("报告期管理页动作名", win.status.op.text(), "当前操作：报告期管理")
    check("报告期管理页空态状态栏", win.status.snap.text(), "无报告期")
    check("报告期管理页空态标题", win._pages["periods"].lb_stat.text(),
          "共 0 期 · 有档案 0 期 · 本期档案 0 只")
    check("报告期管理页空态提示", win._pages["periods"].lb_hint.text(),
          "暂无报告期数据 · 请先在【股东变化】拉取一期以生成期次")
    check("报告期管理页空态三 Tab 均空", (
        win._pages["periods"].archive_model.rowCount(),
        win._pages["periods"].coverage_model.rowCount(),
        win._pages["periods"].rev_model.rowCount()), (0, 0, 0))
    win.op_list.setCurrentRow(9)
    app.processEvents()
    check("切到历史日线页", win.stack.currentWidget() is win._pages.get("daily"), True)
    check("日线页动作名", win.status.op.text(), "当前操作：历史日线")
    check("日线页空态状态栏", win.status.snap.text(), "无日线")
    win.op_list.setCurrentRow(0)
    app.processEvents()
    check("切回诊股评分页", win.stack.currentWidget() is win._pages.get("rating"), True)
    tpage.deleteLater()
    win._pages["top10"].deleteLater()
    win._pages["periods"].deleteLater()
    win._pages["daily"].deleteLater()

    # ==== 11.8) 报告期管理页（docs/42 P0）：数据层 + 页面 + 档案弹窗 ====
    # 只新建 3 张表（period_note / period_file / period_link），旧表只读；全离线、临时库，
    # 不碰 data/rating.db、不联网（链接只做 scheme 白名单校验，不发请求）。
    _pa_db = _tmp("selfcheck_periods.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_pa_db + _ext):
            os.remove(_pa_db + _ext)
    _HStorePA = _HStoreRoute  # 同款 HolderNumStore（旧表 schema 建在同一个临时库）
    _HStorePA(_pa_db).ensure_schema()
    top10_mod.Top10Store(_pa_db).ensure_schema()
    _pa_con = sqlite3.connect(_pa_db)
    _pa_con.executescript(
        "CREATE TABLE IF NOT EXISTS dim_stock ("
        "code TEXT PRIMARY KEY, name TEXT, exchange TEXT, first_seen TEXT, last_seen TEXT, "
        "active INTEGER DEFAULT 1, list_date TEXT, delist_date TEXT, list_status TEXT);"
        "DELETE FROM dim_stock; DELETE FROM dim_report_period; DELETE FROM holder_period_stat;"
        "DELETE FROM top10_period_stat; DELETE FROM holder_num_revision;"
    )
    for _c, _n, _e in (("600519", "贵州茅台", "SH"), ("000858", "五粮液", "SZ"),
                       ("000001", "平安银行", "SZ"), ("600000", "浦发银行", "SH"),
                       ("300750", "宁德时代", "SZ")):
        _pa_con.execute(
            "INSERT INTO dim_stock(code,name,exchange,active,list_status) VALUES (?,?,?,1,'L')",
            (_c, _n, _e))
    _pa_con.execute(
        "INSERT INTO dim_stock(code,name,exchange,active,list_status) "
        "VALUES ('000003','PT金田A(退)','SZ',0,'D')")
    for _e, _k, _y, _dl in (
        ("2026-12-31", "FY", 2026, "2027-04-30"),
        ("2026-09-30", "Q3", 2026, "2026-10-31"),
        ("2026-06-30", "H1", 2026, "2026-08-31"),
        ("2024-12-31", "FY", 2024, "2025-04-30"),
        ("2024-09-30", "Q3", 2024, "2024-10-31"),
    ):
        _pa_con.execute(
            "INSERT INTO dim_report_period(end_date,kind,fiscal_year,deadline,created_at,note) "
            "VALUES (?,?,?,?,'2025-01-01 00:00:00','')", (_e, _k, _y, _dl))

    def _pa_add_holder(end, raw, state="stable", fae=0):
        _pa_con.execute(
            "INSERT INTO holder_period_stat(end_date,fetched_at,run_id,pages,raw_rows,raw_codes,"
            "valid_codes,valid_shsz,bj_codes,null_codes,multi_codes,revised_codes,max_ann_date,"
            "state,frozen,new_after_freeze) VALUES (?,?,?,?,?,?,?,?,0,?,?,?,?,?,0,?)",
            (end, "2026-10-29 10:00:00", 7, 3, raw, 5, 5, 5, 1, 2, 1, "2026-10-28", state, fae))

    def _pa_add_top(ds, end, boards, shsz, raw):
        _pa_con.execute(
            "INSERT INTO top10_period_stat(dataset,end_date,fetched_at,run_id,pages,raw_rows,"
            "raw_codes,shsz_codes,bj_codes,boards,multi_ann_codes,dup_name_codes,max_ann_date,"
            "complete,updated_at) VALUES (?,?,?,?,?,?,?,?,0,?,?,?,'2026-10-28',1,"
            "'2026-10-29 11:00:00')",
            (ds, end, "2026-10-29 11:00:00", 5, 9, raw, boards, shsz, boards, 1, 0))

    _pa_add_holder("2026-09-30", 400)
    _pa_add_holder("2026-06-30", 390)
    _pa_add_holder("2024-12-31", 380)
    _pa_add_holder("2024-09-30", 370)
    _pa_add_top("floatholders", "2026-09-30", 4, 4, 40)
    _pa_add_top("holders", "2026-09-30", 4, 4, 40)
    _pa_add_top("floatholders", "2026-06-30", 4, 4, 38)
    _pa_add_top("floatholders", "2024-12-31", 4, 4, 38)
    _pa_con.execute(
        "INSERT INTO holder_num_revision(ts_code,end_date,old_ann_date,old_num,new_ann_date,"
        "new_num,kind,detected_at) VALUES ('600519','2026-09-30','2026-10-25',100000,"
        "'2026-10-28',100200,'revise','2026-10-29 10:05:00')")
    _pa_con.commit()
    _pa_tabs_before = {r[0] for r in _pa_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    _pa_con.close()

    _pa_hosted = _tmp("selfcheck_report_files_hosted")
    pa_store = pa_mod.PeriodArchiveStore(
        _pa_db, now_fn=lambda: "2026-12-20 15:30:00", hosted_root=_pa_hosted
    )
    pa_store.ensure_schema()
    _pa_con = sqlite3.connect(_pa_db)
    _pa_tabs_after = {r[0] for r in _pa_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    check("报告期档案·只新建 8 张表（B3 追加 period_item_log、C3 追加 period_memo、阶段二 3 张）",
          sorted(_pa_tabs_after - _pa_tabs_before),
          ["fact_fina_period", "period_eval_item", "period_file", "period_item_log",
           "period_link", "period_memo", "period_note", "stat_ind_median"])
    check("报告期档案·旧表一张未少", sorted(_pa_tabs_before - _pa_tabs_after), [])
    _pa_idx = [r[0] for r in _pa_con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name LIKE 'period_%' "
        "AND name NOT LIKE 'sqlite_autoindex%'")]
    check("报告期档案·新表索引 10 个（含 idx_period_file_sha 与 2 个留痕索引、3 个评估索引）", sorted(_pa_idx),
          ["idx_eval_item_pool", "idx_eval_item_stock", "idx_eval_item_veto",
           "idx_period_file_archive", "idx_period_file_sha", "idx_period_link_archive",
           "idx_period_log_code", "idx_period_log_end",
           "uq_period_file_path", "uq_period_link_url"])
    check("报告期档案·idx_period_file_sha 建在 sha256 列",
          [r[2] for r in _pa_con.execute("PRAGMA index_info(idx_period_file_sha)")],
          ["sha256"])
    _pa_con.close()

    # ---- 纯函数 ----
    def _pa_err(fn):
        try:
            fn()
        except pa_mod.PeriodArchiveError as exc:
            return str(exc)
        return ""

    check("报告期档案·猜文件类别（半年报先于年报）", [
        pa_mod.guess_doc_type(n) for n in (
            "贵州茅台2026年年度报告.pdf", "2026年半年度报告.pdf", "2026年第一季度报告.pdf",
            "三季报.pdf", "关于x的更正公告.pdf", "深度研报.pdf", "调研公告.pdf", "随机.bin")],
        ["annual", "semi", "q1", "q3", "correction", "research", "announcement", "other"])
    check("报告期档案·扩展名归一（白名单外归 other）",
          (pa_mod.normalize_ext("X.PDF"), pa_mod.normalize_ext("a.xyz")), ("pdf", "other"))
    check("报告期档案·URL 只认 http/https", [
        pa_mod.is_valid_url(u) for u in (
            "https://example.com/a", "http://a.cn", "javascript:alert(1)", "file:///C:/x",
            "ftp://x", "https://")],
        [True, True, False, False, False, False])
    check("报告期档案·URL 去首尾空白", pa_mod.validate_url(" https://example.com/a "),
          "https://example.com/a")
    check("报告期档案·URL 校验文案", [
        _pa_err(lambda: pa_mod.validate_url("javascript:alert(1)")),
        _pa_err(lambda: pa_mod.validate_url("https://a b.com")),
        _pa_err(lambda: pa_mod.validate_url("https://")),
        _pa_err(lambda: pa_mod.validate_url("https://x.com/" + "a" * 2050)),
    ], ["只支持 http/https 链接", "链接不能包含空白字符", "链接格式无效（缺少主机名）",
        "链接过长（≤2048 字符）"])
    check("报告期档案·标签归一（中英文逗号/去重/去空）",
          pa_mod.normalize_tags("已读, 关键期,已读，自选"), ["已读", "关键期", "自选"])
    check("报告期档案·标签过长拒绝",
          "标签过长" in _pa_err(lambda: pa_mod.normalize_tags(["x" * 13])), True)
    check("报告期档案·默认链接标题（主机·路径尾段）",
          (pa_mod.default_link_title(
              "https://static.cninfo.com.cn/finalpage/2026-10-28/1223456789.PDF"),
           pa_mod.default_link_title("https://example.com/")),
          ("static.cninfo.com.cn · 1223456789.PDF", "example.com"))
    check("报告期档案·大小格式",
          (pa_mod.fmt_size(800), pa_mod.fmt_size(1536), pa_mod.fmt_size(1234567),
           pa_mod.fmt_size(2 * 1024 ** 3)), ("800 B", "1.5 KB", "1.2 MB", "2.0 GB"))
    check("报告期档案·条目日期格式", (
        pa_mod.clean_pub_date("2026-10-28"), pa_mod.clean_pub_date(""),
        _pa_err(lambda: pa_mod.clean_pub_date("2026/13/40"))),
        ("2026-10-28", "", "日期格式无效：2026/13/40（应为 YYYY-MM-DD，可留空）"))
    check("报告期档案·核对结论四档", [lab for _, lab in pa_mod.CONCLUSIONS],
          ["未核", "一致", "有修订", "存疑"])
    check("报告期档案·户数状态文案（封存/采集/未拉取/稳定）", (
        pa_mod.HolderStat("x", raw_rows=10, state="frozen", new_after_freeze=1).state_label,
        pa_mod.HolderStat("x", raw_rows=10, state="frozen").short_state,
        pa_mod.HolderStat("x", raw_rows=10, state="collecting").state_label,
        pa_mod.HolderStat("x", raw_rows=10, state="collecting").short_state,
        pa_mod.HolderStat("x", raw_rows=0, state="stable").short_state,
        pa_mod.HolderStat("x", raw_rows=10, state="stable").short_state),
        ("已封存·有修订", "封存", "采集中", "采集", "未拉取", "稳定"))

    # ---- 总览（三数据集覆盖 + 缺口判定）----
    pa_ov = pa_store.overview()
    check("报告期档案·总览按期次降序", [o.end_date for o in pa_ov],
          ["2026-12-31", "2026-09-30", "2026-06-30", "2024-12-31", "2024-09-30"])
    pa_om = {o.end_date: o for o in pa_ov}
    check("报告期档案·覆盖·齐备期", (
        pa_om["2026-09-30"].holder_text, pa_om["2026-09-30"].float_text,
        pa_om["2026-09-30"].holders_text, pa_om["2026-09-30"].is_complete,
        pa_om["2026-09-30"].has_gap), ("稳定", "全市场", "全市场", True, False))
    check("报告期档案·覆盖·窗口内缺十股=缺口", (
        pa_om["2026-06-30"].holder_text, pa_om["2026-06-30"].float_text,
        pa_om["2026-06-30"].holders_text, pa_om["2026-06-30"].gap_labels,
        pa_om["2026-06-30"].has_gap),
        ("稳定", "全市场", "未填", ["十大股东未回填"], True))
    check("报告期档案·覆盖·未到期不算缺口", (
        pa_om["2026-12-31"].holder_text, pa_om["2026-12-31"].float_text,
        pa_om["2026-12-31"].holders_text, pa_om["2026-12-31"].due,
        pa_om["2026-12-31"].has_gap), ("未拉取", "未到期", "未到期", False, False))
    check("报告期档案·覆盖·窗口内第 8 期缺十股=缺口", (
        pa_om["2024-12-31"].float_text, pa_om["2024-12-31"].holders_text,
        pa_om["2024-12-31"].gap_labels),
        ("全市场", "未填", ["十大股东未回填"]))
    check("报告期档案·覆盖·窗口外不算缺口", (
        pa_om["2024-09-30"].holder_text, pa_om["2024-09-30"].float_text,
        pa_om["2024-09-30"].holders_text, pa_om["2024-09-30"].has_gap),
        ("稳定", "窗口外", "窗口外", False))
    check("报告期档案·全市场阈值=沪深 80%", (
        pa_om["2026-09-30"].universe,
        pa_mod.Top10Stat("floatholders", "2026-09-30", complete=True,
                         shsz_stocks=4).is_full_market(5),
        pa_mod.Top10Stat("floatholders", "2026-09-30", complete=True,
                         shsz_stocks=3).is_full_market(5),
        pa_mod.Top10Stat("floatholders", "2026-09-30", complete=False,
                         shsz_stocks=5).is_full_market(5)),
        (5, True, False, False))
    check("报告期档案·股票池默认仅在册", (
        [s.code for s in pa_store.stocks()],
        [s.code for s in pa_store.stocks(active_only=False)]),
        (["000001", "000858", "300750", "600000", "600519"],
         ["000001", "000003", "000858", "300750", "600000", "600519"]))

    # ---- 保存校验 + 落库 ----
    _pa_dir = _tmp("selfcheck_periods_files")
    os.makedirs(_pa_dir, exist_ok=True)

    def _pa_file(name, data):
        p = os.path.join(_pa_dir, name)
        with open(p, "wb") as fh:
            fh.write(data)
        return p

    pa_f1 = _pa_file("茅台2026三季报.pdf", b"%PDF-1.4" * 100)   # 800 B → 三季报
    pa_f2 = _pa_file("调研公告.txt", b"x" * 2048)               # 2048 B → 公告

    def _pa_save_err(**kw):
        try:
            pa_store.save_archive("600519", "2026-09-30", **kw)
        except pa_mod.PeriodArchiveError as exc:
            return str(exc)
        return ""

    check("报告期档案·空档案不保存", _pa_save_err(),
          "空档案不保存（至少填结论 / 标签 / 备注 / 文件 / 链接 之一）")
    check("报告期档案·未知结论拒绝", _pa_save_err(conclusion="xx"), "未知核对结论：xx")
    check("报告期档案·备注超长拒绝", _pa_save_err(memo="x" * 2001), "备注过长（≤2000 字）")
    check("报告期档案·相对路径拒绝", _pa_save_err(files=[{"path": "rel/a.pdf"}]),
          "文件路径必须是绝对路径：rel/a.pdf")
    check("报告期档案·文件标题超长拒绝",
          _pa_save_err(files=[{"path": pa_f1, "title": "x" * 121}]), "文件标题过长（≤120 字）")
    check("报告期档案·未知文件类别拒绝",
          _pa_save_err(files=[{"path": pa_f1, "doc_type": "zzz"}]), "未知文件类别：zzz")
    check("报告期档案·非法链接拒绝", _pa_save_err(links=[{"url": "javascript:alert(1)"}]),
          "只支持 http/https 链接")
    check("报告期档案·条目日期非法拒绝",
          _pa_save_err(links=[{"url": "https://x.com", "pub_date": "2026/13/40"}]),
          "日期格式无效：2026/13/40（应为 YYYY-MM-DD，可留空）")
    try:
        pa_store.save_archive("999999", "2026-09-30", conclusion="ok")
        _pa_bad_stock = ""
    except pa_mod.PeriodArchiveError as exc:
        _pa_bad_stock = str(exc)
    try:
        pa_store.save_archive("600519", "2020-03-31", conclusion="ok")
        _pa_bad_period = ""
    except pa_mod.PeriodArchiveError as exc:
        _pa_bad_period = str(exc)
    check("报告期档案·股票不在 dim_stock 拒绝", _pa_bad_stock, "股票代码不在 dim_stock：999999")
    check("报告期档案·报告期不在 dim_report_period 拒绝", _pa_bad_period,
          "报告期不在 dim_report_period：2020-03-31")
    check("报告期档案·校验失败不落库", (
        pa_store.archives("2026-09-30"), pa_store.overview()[1].attachment_text), ([], "—"))

    pa_r1 = pa_store.save_archive(
        "600519", "2026-09-30", conclusion="ok", tags=["已读", "关键期"], memo="三季报已核对，营收…",
        files=[{"path": pa_f1}, {"path": pa_f2, "doc_type": "announcement", "title": "调研公告"}],
        links=[{"url": "https://static.cninfo.com.cn/a/1.PDF", "link_type": "cninfo",
                "title": "2026 三季报公告"},
               {"url": "https://example.com/report", "link_type": "research"}])
    check("报告期档案·保存结果", (pa_r1.files, pa_r1.links, pa_r1.created, pa_r1.skipped_files,
                                  pa_r1.skipped_links, pa_r1.summary),
          (2, 2, True, 0, 0, "600519 · 2026-09-30：文件 2 · 链接 2"))
    pa_det = pa_store.archive("600519", "2026-09-30")
    check("报告期档案·文件条目元信息（类别/扩展名/大小）", [
        (f.title, f.doc_type, f.ext, f.size_bytes, f.exists) for f in pa_det.files],
        [("茅台2026三季报", "q3", "pdf", 800, True), ("调研公告", "announcement", "txt", 2048, True)])
    check("报告期档案·链接默认标题与类型", [
        (l.title, l.link_type, l.link_type_label) for l in pa_det.links],
        [("2026 三季报公告", "cninfo", "巨潮"),
         ("example.com · report", "research", "券商研报")])
    check("报告期档案·备注/标签/结论回读",
          (pa_det.conclusion, pa_det.tags, pa_det.memo, pa_det.name),
          ("ok", ["已读", "关键期"], "三季报已核对，营收…", "贵州茅台"))
    check("报告期档案·storage 恒 linked（P1 托管预留不启用）",
          {f.storage for f in pa_det.files}, {"linked"})

    pa_r2 = pa_store.save_archive("000858", "2026-09-30", conclusion="doubt", tags="待读")
    check("报告期档案·仅备注档案", (pa_r2.created, pa_r2.files, pa_r2.links), (True, 0, 0))
    check("报告期档案·附件列文案（多条目 2+2 / 仅备注 注 / 无 —）", (
        [o.attachment_text for o in pa_store.overview()],
        [o.attachment_text for o in pa_store.overview("000858")]),
        (["—", "2+2", "—", "—", "—"], ["—", "注", "—", "—", "—"]))
    check("报告期档案·本期档案列表（更新时间降序·同刻按代码）",
          [(a.ts_code, a.name, a.conclusion_label, a.file_count, a.link_count, a.tags)
           for a in pa_store.archives("2026-09-30")],
          [("000858", "五粮液", "存疑", 0, 0, "待读"),
           ("600519", "贵州茅台", "一致", 2, 2, "已读,关键期")])
    check("报告期档案·关键词搜索（名称 / 文件标题）", (
        [a.ts_code for a in pa_store.archives("2026-09-30", keyword="茅台")],
        [a.ts_code for a in pa_store.archives("2026-09-30", keyword="调研公告")]),
        (["600519"], ["600519"]))

    pa_del_file = _pa_file("删除样本.txt", b"del-sample")
    pa_r3 = pa_store.save_archive(
        "000001", "2026-09-30", conclusion="revised", memo="待核对",
        files=[{"path": pa_del_file}, {"path": pa_del_file}],
        links=[{"url": "https://example.com/x"}, {"url": "https://example.com/x"}])
    check("报告期档案·同股同期重复文件/链接去重计数",
          (pa_r3.files, pa_r3.skipped_files, pa_r3.links, pa_r3.skipped_links), (1, 1, 1, 1))
    pa_del = pa_store.delete_archive("000001", "2026-09-30")
    check("报告期档案·删除档案级联 3 表并删磁盘原文件",
          (pa_del.note, pa_del.files, pa_del.links, pa_del.total,
           pa_del.originals_removed, pa_del.disk_removed), (1, 1, 1, 3, 1, 1))
    check("报告期档案·删除档案后磁盘文件与登记一并消失",
          (os.path.exists(pa_del_file), pa_store.archive("000001", "2026-09-30"),
           pa_store.delete_archive("000001", "2026-09-30").total), (False, None, 0))

    pa_det = pa_store.archive("600519", "2026-09-30")
    check("报告期档案·移除单个文件登记", (
        pa_store.remove_file(pa_det.files[0].id, "600519", "2026-09-30"),
        pa_store.remove_file(pa_det.files[0].id, "600519", "2026-09-30")), (True, False))
    check("报告期档案·移除单个链接登记", (
        pa_store.remove_link(pa_det.links[1].id, "600519", "2026-09-30"),
        pa_store.remove_link(pa_det.links[1].id, "600519", "2026-09-30")), (True, False))
    pa_det = pa_store.archive("600519", "2026-09-30")
    check("报告期档案·移除后剩余条目", (
        [f.path for f in pa_det.files], [l.url for l in pa_det.links]),
        ([os.path.normpath(pa_f2)], ["https://static.cninfo.com.cn/a/1.PDF"]))
    check("报告期档案·移除后附件文案 1+1", pa_store.overview()[1].attachment_text, "1+1")

    # ---- 页面：期次总览表 + 三 Tab + 筛选 + 导出 + 打开/移除 ----
    pa_page = periods_page_mod.PeriodsPage(store=pa_store)
    check("报告期管理页·期次表行数/默认选中最近有数据期", (
        pa_page.period_model.rowCount(), pa_page._selected_end, pa_page._selected_code),
        (5, "2026-09-30", "000858"))
    check("报告期管理页·档案列表", [a.ts_code for a in pa_page._archives],
          ["000858", "600519"])
    check("报告期管理页·摘要条", pa_page.lb_summary.text(),
          "2026-09-30 · 三季报 · 法定截止 2026-10-31 · 户数 稳定 · 十流 全市场 · 十股 全市场")
    check("报告期管理页·标题计数与范围", (pa_page.lb_stat.text(), pa_page.lb_scope.text()),
          ("共 5 期 · 有档案 1 期 · 本期档案 2 只", "本期档案 2 只 · 文件 1 · 链接 1"))
    check("报告期管理页·初始提示", (pa_page.lb_hint.objectName(), pa_page.lb_hint.text()),
          ("hint", "已读取 5 期 · 有档案 1 期 · 本期档案 2 只"))
    check("报告期管理页·底部口径说明", pa_page.lb_footer.text(),
          periods_page_mod.FOOTER_TEXT)
    check("报告期管理页·状态栏载荷", pa_page.status_payload(),
          {"label": "报告期", "snap_at": "", "rows": 5, "hits": 5, "criteria": "", "unit": "期"})
    check("报告期管理页·仅备注档案明细空态", (
        pa_page.detail_model.rowCount(), pa_page.detail_table.empty_text),
        (0, "该档案暂无文件或链接（仅结论 / 标签 / 备注）"))

    def _pa_grid(model, r):
        return [model.data(model.index(r, c)) for c in range(model.columnCount())]

    check("报告期管理页·覆盖 Tab 三行", (
        pa_page.coverage_model.rowCount(),
        _pa_grid(pa_page.coverage_model, 0),
        _pa_grid(pa_page.coverage_model, 1),
        _pa_grid(pa_page.coverage_model, 2)),
        (3,
         ["股东户数", "已稳定", "沪深 5 只", "400", "2", "1", "1", "2026-10-28",
          "2026-10-29 10:00:00", "3"],
         ["十大流通股东", "全市场", "沪深 4 只", "40", "1", "0", "—", "2026-10-28",
          "2026-10-29 11:00:00", "9"],
         ["十大股东", "全市场", "沪深 4 只", "40", "1", "0", "—", "2026-10-28",
          "2026-10-29 11:00:00", "9"]))
    check("报告期管理页·修订 Tab（只读 holder_num_revision）", (
        pa_page.rev_model.rowCount(),
        [pa_page.rev_model.data(pa_page.rev_model.index(0, c)) for c in range(8)],
        pa_page.rev_info.text()),
        (1,
         [1, "600519", "2026-10-25", "100,000", "2026-10-28", "100,200", "数值修订",
          "2026-10-29 10:05:00"],
         "2026-09-30 · 共 1 条值变更记录（空值补数 / 数值修订 / 同日冲突；同值重复公告不记）"))

    check("报告期管理页·选中有条目档案", pa_page.select_archive("600519"), True)
    check("报告期管理页·明细表（文件+链接合并）",
          [_pa_grid(pa_page.detail_model, i) for i in range(pa_page.detail_model.rowCount())],
          [["文件", "公告", "调研公告", "—", "正常", "2.0 KB"],
           ["链接", "巨潮", "2026 三季报公告", "—", "已登记", "static.cninfo.com.cn"]])
    check("报告期管理页·明细标题", pa_page.lb_detail_title.text(),
          "条目明细 · 600519 贵州茅台（文件 1 · 链接 1）")

    # 筛选：状态 / 年份 / 类型 / 股票 / 仅有档案
    pa_page.cb_status.setCurrentIndex(pa_page.cb_status.findData("complete"))
    check("报告期管理页·状态筛选·齐备", (
        pa_page.period_model.rowCount(), pa_page.status_payload()["hits"],
        pa_page.status_payload()["criteria"]), (1, 1, "状态 齐备"))
    pa_page.cb_status.setCurrentIndex(pa_page.cb_status.findData("gap"))
    check("报告期管理页·状态筛选·有缺口", (
        pa_page.period_model.rowCount(),
        [pa_page.period_model.row_at(i).end_date for i in range(pa_page.period_model.rowCount())]),
        (2, ["2026-06-30", "2024-12-31"]))
    pa_page.cb_status.setCurrentIndex(pa_page.cb_status.findData("archive"))
    check("报告期管理页·状态筛选·有档案", (
        pa_page.period_model.rowCount(),
        [pa_page.period_model.row_at(i).end_date for i in range(pa_page.period_model.rowCount())]),
        (1, ["2026-09-30"]))
    pa_page.cb_status.setCurrentIndex(pa_page.cb_status.findData(""))
    pa_page.cb_year.setCurrentIndex(pa_page.cb_year.findData("2026"))
    check("报告期管理页·年份筛选 2026", pa_page.period_model.rowCount(), 3)
    pa_page.cb_year.setCurrentIndex(pa_page.cb_year.findData(""))
    pa_page.cb_kind.setCurrentIndex(pa_page.cb_kind.findData("FY"))
    check("报告期管理页·类型筛选·年报", (
        pa_page.period_model.rowCount(),
        [pa_page.period_model.row_at(i).end_date for i in range(pa_page.period_model.rowCount())]),
        (2, ["2026-12-31", "2024-12-31"]))
    pa_page.cb_kind.setCurrentIndex(pa_page.cb_kind.findData(""))
    check("报告期管理页·恢复全量并回选期次", (
        pa_page.period_model.rowCount(), pa_page.select_period("2026-09-30")), (5, True))

    pa_page.ed_stock.setText("600")
    check("报告期管理页·股票筛选·多只候选", (
        pa_page.period_model.rowCount(), pa_page.lb_hint.objectName(), pa_page.lb_hint.text()),
        (0, "warnHint", "匹配到多只股票（600）· 请补全代码或名称"))
    check("报告期管理页·无期时不建档案", (
        pa_page.btn_new.isEnabled(), pa_page.btn_export.isEnabled(),
        pa_page._on_new_archive(), pa_page.lb_hint.text()),
        (False, False, False, "请先在左侧选择报告期"))
    pa_page.ed_stock.setText("不存在的股票")
    check("报告期管理页·股票筛选·无此股", (
        pa_page.period_model.rowCount(), pa_page.lb_hint.objectName(), pa_page.lb_hint.text()),
        (0, "warnHint", "未找到在册股票：不存在的股票"))
    pa_page.ed_stock.setText("茅台")
    check("报告期管理页·股票筛选·唯一命中只看其有档案期", (
        pa_page.period_model.rowCount(), pa_page.period_model.row_at(0).end_date,
        pa_page.period_model.data(pa_page.period_model.index(0, 5)), pa_page.lb_scope.text()),
        (1, "2026-09-30", "1+1", "命中档案 1 只 · 文件 1 · 链接 1"))
    pa_page.ed_stock.setText("000858")
    check("报告期管理页·股票筛选·仅备注股附件列=注", (
        pa_page.period_model.rowCount(),
        pa_page.period_model.data(pa_page.period_model.index(0, 5)), pa_page.lb_scope.text()),
        (1, "注", "命中档案 1 只 · 文件 0 · 链接 0"))
    pa_page.ed_stock.setText("")
    check("报告期管理页·清空股票筛选恢复 5 期", pa_page.period_model.rowCount(), 5)
    pa_page.chk_archive.setChecked(True)
    check("报告期管理页·仅有档案筛出 1 期", (
        pa_page.period_model.rowCount(), pa_page.status_payload()["criteria"]),
        (1, "仅有档案"))
    pa_page.chk_archive.setChecked(False)
    pa_page.select_period("2026-09-30")

    # 搜索 / 排序
    pa_page.ed_search.setText("不存在xyz")
    check("报告期管理页·档案搜索无命中", (
        pa_page.archive_model.rowCount(), "无匹配档案" in pa_page.archive_table.empty_text,
        pa_page.detail_model.rowCount()), (0, True, 0))
    pa_page.ed_search.setText("茅台")
    check("报告期管理页·档案搜索命中", [a.ts_code for a in pa_page._archives], ["600519"])
    pa_page.ed_search.setText("")
    check("报告期管理页·清空搜索恢复全量", sorted(a.ts_code for a in pa_page._archives),
          ["000858", "600519"])
    pa_page._on_archive_header(3)   # 「文件」列：默认降序（1 文件在前）
    check("报告期管理页·表头排序·文件降序", [a.ts_code for a in pa_page._archives],
          ["600519", "000858"])
    pa_page._on_archive_header(3)   # 再点一次 → 升序
    check("报告期管理页·表头排序·文件升序", [a.ts_code for a in pa_page._archives],
          ["000858", "600519"])

    # 导出 CSV（明细级）
    pa_csv = os.path.join(_pa_dir, "export.csv")
    pa_out = pa_page.export_csv(pa_csv)
    with open(pa_csv, "rb") as _fh:
        _pa_rawcsv = _fh.read()
    _pa_csvrows = list(csv.reader(_pa_rawcsv.decode("utf-8-sig").splitlines()))
    check("报告期管理页·导出 CSV 路径与 UTF-8 BOM", (
        pa_out == pa_csv, _pa_rawcsv.startswith(b"\xef\xbb\xbf")), (True, True))
    check("报告期管理页·导出表头 16 列与明细行数（备注 1 + 文件 1 + 链接 1）", (
        _pa_csvrows[0], len(_pa_csvrows)),
        (["报告期", "代码", "名称", "核对结论", "标签", "备注", "条目类型", "类别", "标题",
          "日期", "状态", "路径 / URL", "条目备注", "存储方式", "托管路径", "研报要点"], 4))
    check("报告期管理页·导出条目类型/状态列与提示", (
        [_r[6] for _r in _pa_csvrows[1:]], [_r[10] for _r in _pa_csvrows[1:]],
        pa_page.lb_hint.text() == f"已导出 3 行 → {pa_csv}"),
        (["备注", "文件", "链接"], ["—", "正常", "已登记"], True))

    # 文件缺失：标缺失 / 打开只提示不删登记 / 移除只删登记
    os.remove(pa_f2)
    pa_page.select_archive("600519")
    check("报告期管理页·文件缺失标缺失且大小置—",
          _pa_grid(pa_page.detail_model, 0), ["文件", "公告", "调研公告", "—", "缺失", "—"])
    _pa_missing_item = pa_page._detail_items[0]
    _pa_open_ok = pa_page.open_detail_item(_pa_missing_item)
    check("报告期管理页·打开缺失文件只提示不删登记", (
        _pa_open_ok, pa_page.lb_hint.objectName(),
        "文件不存在（可能已移动）" in pa_page.lb_hint.text(),
        os.path.normpath(pa_f2) in pa_page.lb_hint.toolTip()),
        (False, "warnHint", True, True))
    check("报告期管理页·移除登记（只删登记，不删磁盘文件）", (
        pa_page._remove_detail_item(_pa_missing_item), pa_page.lb_hint.objectName(),
        pa_page.lb_hint.text()), (True, "hint", "已移除登记（只删登记，不删磁盘文件）"))
    check("报告期管理页·移除后档案表与明细联动", (
        [(a.ts_code, a.file_count, a.link_count) for a in pa_page._archives],
        pa_page._selected_code, pa_page.detail_model.rowCount()),
        ([("000858", 0, 0), ("600519", 0, 1)], "600519", 1))

    _pa_clip = QApplication.clipboard()
    if _pa_clip is not None:
        _pa_cp = (pa_page._copy_period(), _pa_clip.text())
        _pa_cc = (pa_page._copy_code("600519"), _pa_clip.text())
        check("报告期管理页·复制报告期/复制代码", (_pa_cp, _pa_cc),
              ((True, "2026-09-30"), (True, "600519")))

    pa_page.select_archive("000858")
    check("报告期管理页·删除档案（无文件登记）", (
        pa_page.delete_archive(), pa_page.lb_hint.text(),
        pa_store.archive("000858", "2026-09-30"), len(pa_page._archives)),
        (True, "已删除 000858 · 2026-09-30 的档案（无文件登记；共 1 条记录）",
         None, 1))

    pa_page.select_period("2026-06-30")
    check("报告期管理页·缺口在摘要条显式列出", pa_page.lb_summary.text(),
          "2026-06-30 · 半年报 · 法定截止 2026-08-31 · 户数 稳定 · 十流 全市场 · 十股 未填 · "
          "待补：十大股东未回填")
    check("报告期管理页·空档案期次", (
        pa_page.archive_model.rowCount(), pa_page.archive_table.empty_text,
        pa_page.lb_scope.text(), pa_page.btn_export.isEnabled(), pa_page.btn_export.toolTip(),
        pa_page.btn_new.isEnabled()),
        (0, "本期暂无档案 · 点【+ 新建档案】挂 文件 / 链接 / 备注",
         "本期档案 0 只 · 文件 0 · 链接 0", False, "本期没有可导出的内容", True))
    check("报告期管理页·空期导出早退", (
        pa_page.export_csv(os.path.join(_pa_dir, "empty.csv")), pa_page.lb_hint.text()),
        ("", "本期没有可导出的内容"))

    # ---- 弹窗：新建 / 校验 / 文件链接标签备注 / 保存 / 编辑态 / dirty ----
    pa_f3 = _pa_file("dlg公告.md", "# note".encode("utf-8"))
    pa_f4 = _pa_file("dlg_d4.pdf", b"%PDF-1.4" + b"0" * 1500)
    pa_dlg = pa_dlg_mod.ArchiveDialog(pa_store, "2026-09-30", stocks=pa_store.stocks())
    check("档案弹窗·新建态标题/未脏/预置标签", (
        pa_dlg.windowTitle(), pa_dlg.is_dirty(), list(pa_dlg.tag_btns)),
        ("新建档案 · 2026-09-30", False, ["已读", "待读", "有更正", "关键期"]))
    check("档案弹窗·未选股票不保存", (
        pa_dlg.save(), pa_dlg.lb_hint.objectName(), pa_dlg.lb_hint.text()),
        (False, "errorHint", "请先选择股票（输入代码或名称片段后从候选选择）"))
    check("档案弹窗·选股", (pa_dlg.select_stock("600000"), pa_dlg.ts_code, pa_dlg.is_dirty()),
          (True, "600000", False))
    check("档案弹窗·空档案不保存", (
        pa_dlg.save(), pa_dlg.lb_hint.objectName(), pa_dlg.lb_hint.text()),
        (False, "errorHint", "空档案不保存（至少填结论 / 标签 / 备注 / 文件 / 链接 之一）"))
    check("档案弹窗·添加文件（不存在跳过并提示）", (
        pa_dlg.add_paths([pa_f3, os.path.join(_pa_dir, "no_such.pdf")]),
        pa_dlg.lb_hint.objectName(), pa_dlg.lb_hint.text()),
        (1, "warnHint", "已添加 1 个文件；已跳过 1 个：文件不存在（可能已移动）"))
    check("档案弹窗·重复添加同一文件跳过", (
        pa_dlg.add_paths([pa_f3]), pa_dlg.lb_hint.objectName(), pa_dlg.lb_hint.text()),
        (0, "warnHint", "已跳过 1 个：该期该股已登记过这个文件，已跳过"))
    check("档案弹窗·非 http/https 链接拒绝", (
        pa_dlg.add_link("javascript:alert(1)"), pa_dlg.lb_hint.objectName(),
        pa_dlg.lb_hint.text()), (False, "errorHint", "只支持 http/https 链接"))
    check("档案弹窗·添加链接（默认标题=主机·尾段）", (
        pa_dlg.add_link("https://www.sse.com.cn/600000/notice/123.html"),
        [(l.title, l.link_type) for l in pa_dlg.links]),
        (True, [("www.sse.com.cn · 123.html", "announcement")]))
    check("档案弹窗·重复链接跳过", (
        pa_dlg.add_link("https://www.sse.com.cn/600000/notice/123.html"),
        pa_dlg.lb_hint.objectName(), pa_dlg.lb_hint.text()),
        (False, "warnHint", "该期该股已登记过这个链接，已跳过"))
    pa_dlg.tag_btns["关键期"].click()
    pa_dlg.tag_btns["关键期"].click()
    check("档案弹窗·预置标签 chip 点击增删", list(pa_dlg.tags), [])
    pa_dlg.ed_tag.setText("自选")
    pa_dlg._on_add_tag()
    check("档案弹窗·自定义标签（chip 样式）", (
        list(pa_dlg.tags), "自选" in pa_dlg.tag_btns,
        pa_dlg.tag_btns["自选"].objectName(), pa_dlg.tag_btns["已读"].objectName()),
        (["自选"], True, "chip", "chip"))
    pa_dlg.ed_tag.setText("")
    pa_dlg._on_add_tag()
    check("档案弹窗·空标签忽略", list(pa_dlg.tags), ["自选"])
    pa_dlg.cb_conclusion.setCurrentIndex(pa_dlg.cb_conclusion.findData("revised"))
    pa_dlg.ed_memo.setPlainText("x" * 2005)
    check("档案弹窗·备注 2000 字上限截断", (
        len(pa_dlg.ed_memo.toPlainText()), pa_dlg.lb_count.text(),
        pa_dlg.lb_hint.objectName(), "备注最多 2000 字" in pa_dlg.lb_hint.text()),
        (2000, "2000/2000", "warnHint", True))
    check("档案弹窗·保存成功", (
        pa_dlg.save(), pa_dlg.saved, pa_dlg.last_result.summary, pa_dlg.windowTitle(),
        pa_dlg.btn_save.objectName()),
        (True, True, "600000 · 2026-09-30：文件 1 · 链接 1",
         "编辑档案 · 600000 浦发银行 · 2026-09-30", "primary"))
    pa_det2 = pa_store.archive("600000", "2026-09-30")
    check("档案弹窗·保存后落库内容", (
        pa_det2.conclusion, pa_det2.tags, len(pa_det2.memo),
        [(f.title, f.doc_type, f.ext) for f in pa_det2.files],
        [(l.title, l.link_type) for l in pa_det2.links]),
        ("revised", ["自选"], 2000, [("dlg公告", "announcement", "md")],
         [("www.sse.com.cn · 123.html", "announcement")]))

    pa_dlg2 = pa_dlg_mod.ArchiveDialog(pa_store, "2026-09-30", ts_code="600519",
                                       stocks=pa_store.stocks())
    check("档案弹窗·编辑态（选股锁死/不脏/载入条目）", (
        pa_dlg2.windowTitle(), pa_dlg2.cb_stock.isEnabled(), pa_dlg2.is_dirty(),
        len(pa_dlg2.files), len(pa_dlg2.links)),
        ("编辑档案 · 600519 贵州茅台 · 2026-09-30", False, False, 0, 1))
    check("档案弹窗·编辑态添加文件后变脏", (
        pa_dlg2.add_paths([pa_f4]), pa_dlg2.is_dirty(), pa_dlg2.lb_hint.text()),
        (1, True, "已添加 1 个文件（仅登记路径，不复制）"))
    pa_dlg2._remove_file(0)
    check("档案弹窗·移除待保存文件回到基准不脏", (len(pa_dlg2.files), pa_dlg2.is_dirty()),
          (0, False))
    pa_dlg2.cb_conclusion.setCurrentIndex(pa_dlg2.cb_conclusion.findData("doubt"))
    check("档案弹窗·改结论变脏（标题加 *）", (
        pa_dlg2.is_dirty(), pa_dlg2.windowTitle().startswith("* ")), (True, True))
    pa_dlg2.cb_conclusion.setCurrentIndex(pa_dlg2.cb_conclusion.findData("ok"))
    check("档案弹窗·改回原值不脏", (
        pa_dlg2.is_dirty(), pa_dlg2.windowTitle().startswith("* ")), (False, False))
    check("档案弹窗·编辑态重复链接跳过", (
        pa_dlg2.add_link("https://static.cninfo.com.cn/a/1.PDF"),
        pa_dlg2.lb_hint.objectName(), pa_dlg2.lb_hint.text()),
        (False, "warnHint", "该期该股已登记过这个链接，已跳过"))
    pa_dlg2.cb_conclusion.setCurrentIndex(pa_dlg2.cb_conclusion.findData("doubt"))
    pa_dlg2.reject()
    check("档案弹窗·脏态取消经确认后关闭且未落库", (
        pa_dlg2._force_close, pa_store.archive("600519", "2026-09-30").conclusion,
        pa_dlg2.isVisible()), (True, "ok", False))

    pa_dlg3 = pa_dlg_mod.ArchiveDialog(pa_store, "2026-09-30", stocks=pa_store.stocks())
    pa_dlg4 = pa_dlg_mod.ArchiveDialog(pa_store, "2026-09-30", stocks=pa_store.stocks())
    check("档案弹窗·不在册股票拒绝", (
        pa_dlg4.select_stock("999999"), pa_dlg4.lb_hint.objectName(), pa_dlg4.lb_hint.text()),
        (False, "errorHint", "股票代码不在 dim_stock（在册股）：999999"))
    check("档案弹窗·选到已有档案的股票转入编辑态", (
        pa_dlg3.select_stock("600000"), pa_dlg3.ts_code, pa_dlg3._edit_mode,
        pa_dlg3.cb_stock.isEnabled(), pa_dlg3.windowTitle()),
        (True, "600000", True, False, "编辑档案 · 600000 浦发银行 · 2026-09-30"))
    pa_dlg4.cb_stock.setEditText("贵州茅台")
    _pa_by_name = pa_dlg4._code_from_combo()
    pa_dlg4.cb_stock.setEditText("300750 宁德时代")
    check("档案弹窗·候选框解析（全名→代码 / 代码 名称→代码）", (
        _pa_by_name, pa_dlg4._code_from_combo()), ("600519", "300750"))

    check("报告期档案·打开缺失文件只返回提示",
          pa_dlg_mod.open_local_path(os.path.join(_pa_dir, "nope.pdf")),
          (False, f"文件不存在（可能已移动）：{os.path.join(_pa_dir, 'nope.pdf')}"))
    check("报告期档案·打开链接前再次校验白名单",
          pa_dlg_mod.open_external_url("javascript:alert(1)"), (False, "只支持 http/https 链接"))

    # ---- 旧表只读守门：全程行数未变、dim_report_period.note 未改 ----
    _pa_con = sqlite3.connect(_pa_db)
    check("报告期档案·旧表行数全程未变", [
        _pa_con.execute(f"SELECT COUNT(*) FROM {_t}").fetchone()[0]
        for _t in ("holder_period_stat", "top10_period_stat", "dim_report_period",
                   "holder_num_revision", "dim_stock")], [4, 4, 5, 1, 6])
    check("报告期档案·dim_report_period.note 未改",
          _pa_con.execute("SELECT COUNT(*) FROM dim_report_period WHERE note<>''").fetchone()[0],
          0)
    check("报告期档案·档案只落在 3 张新表", (
        _pa_con.execute("SELECT COUNT(*) FROM period_note").fetchone()[0],
        _pa_con.execute("SELECT COUNT(*) FROM period_file").fetchone()[0],
        _pa_con.execute("SELECT COUNT(*) FROM period_link").fetchone()[0]), (2, 1, 2))
    _pa_con.close()

    pa_dlg.deleteLater()
    pa_dlg2.deleteLater()
    pa_dlg3.deleteLater()
    pa_dlg4.deleteLater()
    pa_page.deleteLater()
    app.processEvents()

    # ==== 11.9) 报告期档案 A 组（托管副本 / 体检 / 批量导入 / 去重）docs/44 ====
    # 全部落临时库 + 临时 hosted_root；阈值类临时改模块常量（try/finally 还原）；
    # 确认框录制用局部 _FakeMB（只在本段临时替换 pa_dlg_mod / periods_page_mod 的 QMessageBox）。
    import hashlib as _hashlib
    import re as _re
    import ui.period_check_worker as pcw_mod
    _a2_repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _a2_tmp_rf = os.path.join(tempfile.gettempdir(), "report_files")
    _a2_tmp_rf_before = os.path.exists(_a2_tmp_rf)

    _a2_db = _tmp("selfcheck_periods_a.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_a2_db + _ext):
            os.remove(_a2_db + _ext)
    _HStoreRoute(_a2_db).ensure_schema()
    top10_mod.Top10Store(_a2_db).ensure_schema()
    _a2_con = sqlite3.connect(_a2_db)
    _a2_con.executescript(
        "CREATE TABLE IF NOT EXISTS dim_stock ("
        "code TEXT PRIMARY KEY, name TEXT, exchange TEXT, first_seen TEXT, last_seen TEXT, "
        "active INTEGER DEFAULT 1, list_date TEXT, delist_date TEXT, list_status TEXT);"
        "DELETE FROM dim_stock; DELETE FROM dim_report_period; DELETE FROM holder_period_stat;"
        "DELETE FROM top10_period_stat; DELETE FROM holder_num_revision;"
    )
    for _c, _n, _e in (("600519", "贵州茅台", "SH"), ("000858", "五粮液", "SZ"),
                       ("300750", "宁德时代", "SZ"), ("000001", "平安银行", "SZ")):
        _a2_con.execute(
            "INSERT INTO dim_stock(code,name,exchange,active,list_status) VALUES (?,?,?,1,'L')",
            (_c, _n, _e))
    for _e, _k, _y, _dl in (
        ("2026-12-31", "FY", 2026, "2027-04-30"),
        ("2026-09-30", "Q3", 2026, "2026-10-31"),
        ("2026-06-30", "H1", 2026, "2026-08-31"),
    ):
        _a2_con.execute(
            "INSERT INTO dim_report_period(end_date,kind,fiscal_year,deadline,created_at,note) "
            "VALUES (?,?,?,?,'2025-01-01 00:00:00','')", (_e, _k, _y, _dl))
    _a2_con.commit()

    def _a2_old_counts():
        out = {}
        for _t in ("dim_stock", "dim_report_period", "holder_period_stat",
                   "top10_period_stat", "holder_num_revision"):
            out[_t] = _a2_con.execute(f"SELECT COUNT(*) FROM {_t}").fetchone()[0]
        return out

    _a2_old_before = _a2_old_counts()
    _a2_tabs_before = {r[0] for r in _a2_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    _a2_con.close()

    _a2_hosted = _tmp("selfcheck_report_files_hosted_a")
    _a2_store = pa_mod.PeriodArchiveStore(
        _a2_db, now_fn=lambda: "2026-12-20 15:30:00", hosted_root=_a2_hosted
    )
    _a2_store.ensure_schema()
    _a2_con = sqlite3.connect(_a2_db)
    _a2_tabs_after = {r[0] for r in _a2_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    _a2_idx_names = sorted(
        r[0] for r in _a2_con.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name LIKE 'period_%' "
            "AND name NOT LIKE 'sqlite_autoindex%'")
    )
    _a2_idx_info = [r[2] for r in _a2_con.execute("PRAGMA index_info(idx_period_file_sha)")]
    _a2_pf_uniq = {r[1]: r[2] for r in _a2_con.execute("PRAGMA index_list(period_file)")}
    _a2_link_uniq = {r[1]: r[2] for r in _a2_con.execute("PRAGMA index_list(period_link)")}
    _a2_pf_cols = [r[1] for r in _a2_con.execute("PRAGMA table_info(period_file)") if r[1] != "id"]
    _a2_con.close()
    _a2_store.ensure_schema()
    _a2_store.ensure_schema()
    _a2_con = sqlite3.connect(_a2_db)
    _a2_tabs_again = {r[0] for r in _a2_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    _a2_idx_again = sorted(
        r[0] for r in _a2_con.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name LIKE 'period_%' "
            "AND name NOT LIKE 'sqlite_autoindex%'")
    )
    _a2_con.close()

    check("A组·schema·只新增 8 张新表（B3 period_item_log、C3 period_memo、阶段二 3 张）",
          sorted(_a2_tabs_after - _a2_tabs_before),
          ["fact_fina_period", "period_eval_item", "period_file", "period_item_log",
           "period_link", "period_memo", "period_note", "stat_ind_median"])
    check("A组·schema·旧表一张未少", sorted(_a2_tabs_before - _a2_tabs_after), [])
    check("A组·schema·period_* 显式索引 10 个且 idx_period_file_sha 在 sha256 列",
          (_a2_idx_names, _a2_idx_info),
          (["idx_eval_item_pool", "idx_eval_item_stock", "idx_eval_item_veto",
            "idx_period_file_archive", "idx_period_file_sha", "idx_period_link_archive",
            "idx_period_log_code", "idx_period_log_end",
            "uq_period_file_path", "uq_period_link_url"], ["sha256"]))
    check("A组·schema·period_file 16 个数据列名单不变", _a2_pf_cols,
          ["ts_code", "end_date", "doc_type", "title", "path", "ext", "size_bytes", "mtime",
           "storage", "hosted_rel", "sha256", "pub_date", "source", "added_at", "updated_at",
           "note"])
    check("A组·schema·ensure_schema 连跑两次幂等（表集合/索引集合不变）",
          (_a2_tabs_again == _a2_tabs_after, _a2_idx_again == _a2_idx_names), (True, True))
    check("A组·schema·唯一约束（path/url 唯一，idx_period_file_sha 仅普通索引）",
          (_a2_pf_uniq.get("uq_period_file_path"), _a2_pf_uniq.get("idx_period_file_sha"),
           _a2_link_uniq.get("uq_period_link_url")),
          (1, 0, 1))

    # 旧库无 idx_period_file_sha：ensure_schema() 幂等补建、旧行保持
    _a2_leg = _tmp("selfcheck_periods_a_legacy.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_a2_leg + _ext):
            os.remove(_a2_leg + _ext)
    _a2_leg_con = sqlite3.connect(_a2_leg)
    _a2_leg_con.executescript(
        pa_mod.SCHEMA.replace(
            "CREATE INDEX IF NOT EXISTS idx_period_file_sha ON period_file(sha256);", "")
    )
    _a2_leg_con.execute(
        "INSERT INTO period_file(ts_code,end_date,title,path,sha256) "
        "VALUES ('600519','2026-09-30','旧行','/x/old.pdf','abc')")
    _a2_leg_con.commit()
    _a2_leg_before = [r[0] for r in _a2_leg_con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_period_file_sha'")]
    _a2_leg_con.close()
    _a2_leg_store = pa_mod.PeriodArchiveStore(
        _a2_leg, hosted_root=_tmp("selfcheck_report_files_hosted_legacy")
    )
    _a2_leg_store.ensure_schema()
    _a2_leg_con = sqlite3.connect(_a2_leg)
    _a2_leg_idx = [r[0] for r in _a2_leg_con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_period_file_sha'")]
    _a2_leg_row = _a2_leg_con.execute(
        "SELECT COUNT(*), MIN(title) FROM period_file").fetchone()
    _a2_leg_tabs = sorted(r[0] for r in _a2_leg_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'period_%'"))
    _a2_leg_con.close()
    check("A组·schema·旧库补建 idx_period_file_sha 且旧行/新表保持",
          (_a2_leg_before, _a2_leg_idx, _a2_leg_row, _a2_leg_tabs),
          ([], ["idx_period_file_sha"], (1, "旧行"),
           ["period_eval_item", "period_file", "period_item_log", "period_link",
            "period_memo", "period_note"]))

    # ---- 夹具：源文件 / 通用工具 ----
    _a2_dir = _tmp("selfcheck_periods_a_files")
    os.makedirs(_a2_dir, exist_ok=True)

    def _a2_file(name, data):
        p = os.path.join(_a2_dir, name)
        with open(p, "wb") as fh:
            fh.write(data)
        return p

    def _a2_err(fn):
        try:
            fn()
        except pa_mod.PeriodArchiveError as exc:
            return str(exc)
        return ""

    def _a2_wipe():
        c = sqlite3.connect(_a2_db)
        for t in ("period_note", "period_file", "period_link", "period_item_log", "period_memo"):
            c.execute(f"DELETE FROM {t}")
        c.commit()
        c.close()

    _RealQMB = QMessageBox
    _mb_state = {"answer": _RealQMB.Yes, "calls": []}

    class _FakeMB:
        Yes = _RealQMB.Yes
        No = _RealQMB.No
        Ok = _RealQMB.Ok

        @staticmethod
        def question(_parent, title="", body="", buttons=None, default=None):
            _mb_state["calls"].append((title, body, buttons, default))
            return _mb_state["answer"]

        @staticmethod
        def warning(*_a, **_k):
            return _RealQMB.Ok

        @staticmethod
        def information(*_a, **_k):
            return _RealQMB.Ok

    def _a2_ask(answer, fn, *args, **kwargs):
        _mb_state["answer"] = answer
        _mb_state["calls"] = []
        _orig_dlg_mb = pa_dlg_mod.QMessageBox
        _orig_page_mb = periods_page_mod.QMessageBox
        pa_dlg_mod.QMessageBox = _FakeMB
        periods_page_mod.QMessageBox = _FakeMB
        try:
            res = fn(*args, **kwargs)
        finally:
            pa_dlg_mod.QMessageBox = _orig_dlg_mb
            periods_page_mod.QMessageBox = _orig_page_mb
        return res, list(_mb_state["calls"])

    _a2_a = _a2_file("a.pdf", b"%PDF-1.4 aaaa")
    _a2_a_copy = _a2_file("a_copy.pdf", b"%PDF-1.4 aaaa")
    _a2_b = _a2_file("b.txt", b"bbb-content")
    _a2_c = _a2_file("c.pdf", b"%PDF-1.4 c")
    _a2_q1 = _a2_file("600519_2026年第一季度报告.pdf", b"%PDF-1.4 q1")
    _a2_q3s = _a2_file("600519_2026年第三季度报告_摘要.pdf", b"%PDF-1.4 q3")
    _a2_x2025 = _a2_file("x_2025年度报告.pdf", b"%PDF-1.4 x")
    _a2_ann = _a2_file("2026-04-28公告.pdf", b"%PDF-1.4 ann")
    _a2_x = _a2_file("a_other_period.pdf", b"%PDF-1.4 aaaa")
    _digest = _hashlib.sha256(b"%PDF-1.4 aaaa").hexdigest()
    _digest_b = _hashlib.sha256(b"bbb-content").hexdigest()

    # ---- G2 纯函数：根目录 / 命名 / 哈希 / 路径校验 / 打开目标 / 状态文案 ----
    check("A组·hosted_root·默认库同级 report_files / override 优先",
          (pa_mod.resolve_hosted_root(_a2_db),
           pa_mod.resolve_hosted_root(_a2_db, "/tmp/xyz-hosted")),
          (Path(_a2_db).resolve().parent / "report_files",
           Path("/tmp/xyz-hosted").resolve()))
    check("A组·safe_stem·非法字符→_ / 中文保留 / 空白压缩 / 去首尾点",
          (pa_mod.safe_stem('a/b:c*d?e"f<g>h|i'), pa_mod.safe_stem("贵州茅台 2026 三季报"),
           pa_mod.safe_stem("a   b"), pa_mod.safe_stem("  a. ")),
          ("a_b_c_d_e_f_g_h_i", "贵州茅台 2026 三季报", "a b", "a"))
    check("A组·safe_stem·截断 60 / 保留名前缀 _ / 空→file",
          (len(pa_mod.safe_stem("x" * 80)), pa_mod.safe_stem("CON"), pa_mod.safe_stem("con"),
           pa_mod.safe_stem(""), pa_mod.safe_stem("  . ")),
          (60, "_CON", "_con", "file", "file"))
    _sha_ok = "ab12cd34" + "0" * 56
    check("A组·hosted_rel_for·恒 / 相对且 ext 白名单外→other / 短 sha 抛错",
          (pa_mod.hosted_rel_for("2026-09-30", "600519", "q3", "标题", "PDF", _sha_ok),
           pa_mod.hosted_rel_for("2026-09-30", "600519", "q3", "标题", "exe", _sha_ok),
           _a2_err(lambda: pa_mod.hosted_rel_for(
               "2026-09-30", "600519", "q3", "标题", "pdf", "abc"))),
          ("2026-09-30/600519_q3_标题_ab12cd34.pdf",
           "2026-09-30/600519_q3_标题_ab12cd34.other", "托管指纹无效"))
    _ha_bad_rels = ("../x", "C:/x", "a/../b", "/abs/x", "")
    check("A组·hosted_abs·合法路径落根内 / 五类非法一律拒绝",
          (os.path.normcase(str(pa_mod.hosted_abs("2026-09-30/x.pdf", _a2_hosted)))
           == os.path.normcase(str(Path(_a2_hosted).resolve() / "2026-09-30" / "x.pdf")),
           [_a2_err(lambda r=r: pa_mod.hosted_abs(r, _a2_hosted)) for r in _ha_bad_rels]),
          (True, [f"托管路径非法：{r}" for r in _ha_bad_rels]))
    check("A组·sha256_file·小文件=hashlib / 超限空 / 不存在空",
          (pa_mod.sha256_file(_a2_a), pa_mod.sha256_file(_a2_a, limit_bytes=4),
           pa_mod.sha256_file(os.path.join(_a2_dir, "nope_sha.bin"))),
          (_digest, "", ""))
    _a2_probe_dst = os.path.join(_a2_hosted, "probe_copy.bin")
    _cw_size, _cw_sha = pa_mod.copy_with_sha256(_a2_b, _a2_probe_dst)
    check("A组·copy_with_sha256·返回 size+sha / 字节一致 / 无 tmp 残留",
          (_cw_size, _cw_sha, Path(_a2_probe_dst).read_bytes(),
           [n for n in os.listdir(_a2_hosted) if n.endswith(".tmp")]),
          (os.path.getsize(_a2_b), _digest_b, b"bbb-content", []))
    _a2_fail_dst = os.path.join(_a2_hosted, "failprobe", "fail.bin")
    _orig_replace = os.replace

    def _deny_replace(_src, _dst):
        raise OSError(28, "No space left on device")

    os.replace = _deny_replace
    try:
        _a2_cw_fail = _a2_err(lambda: pa_mod.copy_with_sha256(_a2_b, _a2_fail_dst))
    finally:
        os.replace = _orig_replace
    check("A组·copy_with_sha256·replace 失败→磁盘空间不足且无终文件无 tmp",
          (_a2_cw_fail, os.path.exists(_a2_fail_dst),
           os.listdir(os.path.join(_a2_hosted, "failprobe"))),
          ("磁盘空间不足", False, []))
    _e_linked_ok = pa_mod.PeriodFile(path=_a2_c)
    _e_linked_missing = pa_mod.PeriodFile(path=os.path.join(_a2_dir, "absent_2.pdf"))
    _e_hosted_ok = pa_mod.PeriodFile(path=_a2_b, storage="hosted", hosted_rel="probe_copy.bin")
    _e_hosted_cm = pa_mod.PeriodFile(path=_a2_b, storage="hosted", hosted_rel="absent_copy.bin")
    _e_hosted_bad_rel = pa_mod.PeriodFile(path=_a2_b, storage="hosted", hosted_rel="../evil.bin")
    _rot = [
        pa_mod.resolve_open_target(_e_linked_ok, _a2_hosted),
        pa_mod.resolve_open_target(_e_linked_missing, _a2_hosted),
        pa_mod.resolve_open_target(_e_hosted_ok, _a2_hosted),
        pa_mod.resolve_open_target(_e_hosted_cm, _a2_hosted),
        pa_mod.resolve_open_target(
            pa_mod.PeriodFile(path=os.path.join(_a2_dir, "absent_3.pdf"),
                              storage="hosted", hosted_rel="absent_copy.bin"),
            _a2_hosted),
        pa_mod.resolve_open_target(_e_hosted_bad_rel, _a2_hosted),
    ]
    check("A组·resolve_open_target·linked 正常/缺失 / hosted 副本优先",
          (_rot[0], _rot[1], _rot[2][1], Path(_rot[2][0]) == Path(_a2_probe_dst).resolve()),
          ((_a2_c, "ok"), ("", "missing"), "ok", True))
    check("A组·resolve_open_target·副本缺→回退原文件 / 双缺→missing / 非法 rel 不抛",
          (_rot[3], _rot[4], _rot[5]),
          ((_a2_b, "copy_missing"), ("", "missing"), (_a2_b, "copy_missing")))
    check("A组·entry_status·四态文案", [
        pa_mod.entry_status(e, _a2_hosted) for e in (
            _e_hosted_ok, _e_linked_ok, _e_hosted_cm, _e_hosted_bad_rel, _e_linked_missing)],
        [("ok", "正常"), ("ok", "正常"), ("copy_missing", "副本缺失"),
         ("copy_missing", "副本缺失"), ("missing", "缺失")])
    check("A组·check_label·hosted ok→托管 / linked ok→正常 / changed→已变更 / 副本缺失",
          [pa_mod.check_label(*a) for a in (
              ("ok", "hosted"), ("ok", "linked"), ("changed", "linked"),
              ("missing", "hosted"), ("copy_missing", "hosted"))],
          ["托管", "正常", "已变更", "缺失", "副本缺失"])
    _old_hash_max = pa_mod.HASH_SYNC_MAX_BYTES
    pa_mod.HASH_SYNC_MAX_BYTES = 4
    try:
        _mfe_small = pa_mod.make_file_entry(_a2_a)
    finally:
        pa_mod.HASH_SYNC_MAX_BYTES = _old_hash_max
    _nf_explicit, _ = _a2_store._normalize_files([{"path": _a2_a, "sha256": "f" * 64}])
    _nf_auto, _ = _a2_store._normalize_files([{"path": _a2_a}])
    check("A组·指纹·make_file_entry 带 sha / 打阈值后空 / _normalize_files 保留显式、补算空",
          (pa_mod.make_file_entry(_a2_a).sha256, _mfe_small.sha256,
           _nf_explicit[0].sha256, _nf_auto[0].sha256),
          (_digest, "", "f" * 64, _digest))

    # ---- G3 托管落盘：host_file ----
    _st_before = os.stat(_a2_a)
    _bytes_before = Path(_a2_a).read_bytes()
    _g3_res = _a2_store.host_file(_a2_a, "600519", "2026-09-30", doc_type="q3", title="标题", ext="pdf")
    _g3_res2 = _a2_store.host_file(_a2_a, "600519", "2026-09-30", doc_type="q3", title="标题", ext="pdf")
    _st_after = os.stat(_a2_a)
    _g3_rel = f"2026-09-30/600519_q3_标题_{_digest[:8]}.pdf"
    _g3_copy = _a2_store.hosted_abs(_g3_res.hosted_rel)
    _g3_mtime_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(_st_before.st_mtime))
    check("A组·host_file·HostedCopy 与命名 / 副本字节一致",
          (_g3_res.hosted_rel, _g3_res.sha256, _g3_res.size_bytes, _g3_res.ext,
           _g3_copy.is_file(), _g3_copy.read_bytes()),
          (_g3_rel, _digest, os.path.getsize(_a2_a), "pdf", True, _bytes_before))
    check("A组·host_file·重复托管同 rel / 原文件字节与 mtime_ns 不变 / mtime 文本一致",
          (_g3_res2.hosted_rel == _g3_res.hosted_rel,
           Path(_a2_a).read_bytes() == _bytes_before,
           _st_after.st_mtime_ns == _st_before.st_mtime_ns,
           _g3_res.mtime == _g3_mtime_text, len(_g3_res.sha256) == 64),
          (True, True, True, True, True))
    _g3_c_res = _a2_store.host_file(_a2_c, "600519", "2026-09-30", doc_type="q3", title="标题", ext="pdf")
    check("A组·host_file·同标题不同内容→rel 不同（sha8 区分）", _g3_c_res.hosted_rel != _g3_res.hosted_rel, True)
    _old_hash_max = pa_mod.HASH_SYNC_MAX_BYTES
    pa_mod.HASH_SYNC_MAX_BYTES = 4
    try:
        _g3_big = _a2_store.host_file(
            _a2_q3s, "600519", "2026-09-30", doc_type="q3", title="大文件样本", ext="pdf")
    finally:
        pa_mod.HASH_SYNC_MAX_BYTES = _old_hash_max
    check("A组·host_file·同步哈希阈值不截断托管 sha",
          _g3_big.sha256 == _hashlib.sha256(Path(_a2_q3s).read_bytes()).hexdigest(), True)
    check("A组·host_file·源文件不存在→含「源文件不存在」",
          _a2_err(lambda: _a2_store.host_file(
              os.path.join(_a2_dir, "host_nope.pdf"), "600519", "2026-09-30")),
          "源文件不存在（可能已移动）：host_nope.pdf")
    _old_limit = pa_mod.HOSTED_PATH_LIMIT
    pa_mod.HOSTED_PATH_LIMIT = 10
    try:
        _g3_long = _a2_err(lambda: _a2_store.host_file(
            _a2_b, "600519", "2026-09-30", doc_type="q3", title="过长", ext="pdf"))
    finally:
        pa_mod.HOSTED_PATH_LIMIT = _old_limit
    check("A组·host_file·路径超限→托管路径过长", _g3_long, "托管路径过长（>10 字符），无法托管")
    _g3_fail_rel = pa_mod.hosted_rel_for("2026-09-30", "600519", "q3", "失败注入", "pdf", _digest_b)
    _g3_fail_abs = _a2_store.hosted_abs(_g3_fail_rel)
    _orig_replace = os.replace
    os.replace = _deny_replace
    try:
        _g3_fail_msg = _a2_err(lambda: _a2_store.host_file(
            _a2_b, "600519", "2026-09-30", doc_type="q3", title="失败注入", ext="pdf"))
    finally:
        os.replace = _orig_replace
    _g3_dir = os.path.dirname(str(_g3_fail_abs))
    check("A组·host_file·replace 失败→无终文件无 tmp 残留",
          (_g3_fail_msg, _g3_fail_abs.exists(),
           [n for n in os.listdir(_g3_dir) if n.endswith(".tmp")] if os.path.isdir(_g3_dir) else []),
          ("磁盘空间不足", False, []))

    # ---- G4 去重：find_same_content / 文案 / add_paths 提示 ----
    _g4_r1 = _a2_store.save_archive(
        "600519", "2026-09-30", conclusion="ok",
        files=[{"path": _a2_a}, {"path": _a2_a_copy}])
    check("A组·去重·同股同期不同路径同内容可保存 2 行", (_g4_r1.files, _g4_r1.skipped_files), (2, 0))
    _g4_hits_same = _a2_store.find_same_content(
        _digest, ts_code="600519", end_date="2026-09-30", exclude_paths=[_a2_a])
    check("A组·find_same_content·同档命中 scope=same 且排除自身",
          [(h.path, h.scope, h.ts_code, h.end_date, h.title) for h in _g4_hits_same],
          [(_a2_a_copy, "same", "600519", "2026-09-30", "a_copy")])
    _g4_r2 = _a2_store.save_archive(
        "600519", "2026-06-30", conclusion="ok",
        files=[{"path": _a2_a}, {"path": _a2_x}])
    _g4_hits_other = _a2_store.find_same_content(
        _digest, ts_code="600519", end_date="2026-09-30", exclude_paths=[_a2_a, _a2_a_copy])
    check("A组·find_same_content·跨档命中 scope=other 带代码/期次/标题",
          [(h.ts_code, h.end_date, h.title, h.scope) for h in _g4_hits_other],
          [("600519", "2026-06-30", "a_other_period", "other")])
    check("A组·find_same_content·空 sha→[]",
          _a2_store.find_same_content("", ts_code="600519", end_date="2026-09-30"), [])
    _g4_plan_con = sqlite3.connect(_a2_db)
    _g4_plan_txt = " ".join(
        str(x) for r in _g4_plan_con.execute(
            "EXPLAIN QUERY PLAN SELECT ts_code, end_date, title, path FROM period_file "
            "WHERE sha256=? ORDER BY id LIMIT 3", (_digest,)).fetchall()
        for x in r)
    _g4_plan_con.close()
    check("A组·find_same_content·查询计划走 idx_period_file_sha",
          "idx_period_file_sha" in _g4_plan_txt, True)
    _dh_same = pa_mod.DuplicateHit("600519", "2026-09-30", "a_copy", "/x/a_copy.pdf", "same")
    _dh_other = pa_mod.DuplicateHit("600519", "2026-06-30", "a_other_period", "/x/x.pdf", "other")
    _dh_other2 = pa_mod.DuplicateHit("000858", "2026-06-30", "b", "/x/b.pdf", "other")
    check("A组·去重文案·无命中/同档/跨档/多处/合并",
          (pa_mod.format_duplicate_note([]),
           pa_mod.format_duplicate_note([_dh_same]),
           pa_mod.format_duplicate_note([_dh_other]),
           pa_mod.format_duplicate_note([_dh_other, _dh_other2]),
           pa_mod.format_duplicate_note([_dh_same, _dh_other])),
          ("",
           "内容相同：该期该股已有『a_copy』（路径不同，仍可保存）",
           "与 600519 · 2026-06-30 的『a_other_period』相同",
           "与 600519 · 2026-06-30 的『a_other_period』等 2 处相同",
           "内容相同：该期该股已有『a_copy』（路径不同，仍可保存）；"
           "与 600519 · 2026-06-30 的『a_other_period』相同"))
    _a2_new_same = _a2_file("a_new_same.pdf", b"%PDF-1.4 aaaa")
    _g4_dlg = pa_dlg_mod.ArchiveDialog(
        _a2_store, "2026-09-30", ts_code="600519", stocks=_a2_store.stocks())
    _g4_added = _g4_dlg.add_paths([_a2_new_same])
    check("A组·弹窗 add_paths 去重命中→#warnHint 含内容相同（P0 前缀+去重文案）",
          (_g4_added, _g4_dlg.lb_hint.objectName(), _g4_dlg.lb_hint.text(),
           "内容相同" in _g4_dlg.lb_hint.toolTip()),
          (1, "warnHint",
           "已添加 1 个文件（仅登记路径，不复制）；内容相同：该期该股已有『a』（路径不同，仍可保存）",
           True))

    # ---- G5 回收与引用：save/delete/remove/hosted_ref_count/unlink_hosted ----
    _a2_wipe()

    def _a2_hosted_entry(src, code, end, doc_type, title, ext="pdf"):
        hc = _a2_store.host_file(src, code, end, doc_type=doc_type, title=title, ext=ext)
        ent = dataclasses.replace(
            pa_mod.make_file_entry(src),
            storage="hosted",
            hosted_rel=hc.hosted_rel,
            sha256=hc.sha256,
            size_bytes=hc.size_bytes,
            mtime=hc.mtime,
            title=title,
            doc_type=doc_type,
            ext=ext,
        )
        return ent, hc

    _g5_a = _a2_file("g5_a.pdf", b"%PDF-1.4 g5-a")
    _g5_b = _a2_file("g5_b.pdf", b"%PDF-1.4 g5-b")
    _g5_c = _a2_file("g5_c.pdf", b"%PDF-1.4 g5-c")
    _g5_ent1, _g5_h1 = _a2_hosted_entry(_g5_a, "600519", "2026-09-30", "q3", "吊销样本")
    _g5_r1 = _a2_store.save_archive("600519", "2026-09-30", conclusion="ok", files=[_g5_ent1])
    _g5_copy1 = _a2_store.hosted_abs(_g5_h1.hosted_rel)
    check("A组·回收·托管条目落库且 hosted_count/ref_count=1",
          (_g5_r1.files, _a2_store.hosted_count("600519", "2026-09-30"),
           _a2_store.hosted_ref_count(_g5_h1.hosted_rel)), (1, 1, 1))
    _g5_del1 = _a2_store.delete_archive("600519", "2026-09-30")
    check("A组·回收·delete_archive 返回 hosted=1 且 total=note+files",
          (_g5_del1.note, _g5_del1.files, _g5_del1.hosted, _g5_del1.total), (1, 1, 1, 2))
    check("A组·回收·删除后副本与原文件同删/行清零",
          (_g5_copy1.exists(), os.path.exists(_g5_a),
           _a2_store.archive("600519", "2026-09-30"),
           _a2_store.hosted_count("600519", "2026-09-30")), (False, False, None, 0))
    _g5_a = _a2_file("g5_a.pdf", b"%PDF-1.4 g5-a")
    _g5_ent2a, _g5_h2 = _a2_hosted_entry(_g5_b, "600519", "2026-09-30", "q3", "共享样本")
    _g5_ent2b = dataclasses.replace(
        pa_mod.make_file_entry(_g5_b), storage="hosted", hosted_rel=_g5_h2.hosted_rel,
        sha256=_g5_h2.sha256, size_bytes=_g5_h2.size_bytes, mtime=_g5_h2.mtime,
        title="共享样本", doc_type="q3", ext="pdf")
    _a2_store.save_archive("600519", "2026-09-30", conclusion="ok", files=[_g5_ent2a])
    _a2_store.save_archive("000858", "2026-09-30", conclusion="ok", files=[_g5_ent2b])
    _g5_copy2 = _a2_store.hosted_abs(_g5_h2.hosted_rel)
    check("A组·回收·hosted_ref_count 全量 2 / 排除自身 1",
          (_a2_store.hosted_ref_count(_g5_h2.hosted_rel),
           _a2_store.hosted_ref_count(
               _g5_h2.hosted_rel, exclude_ts_code="600519", exclude_end_date="2026-09-30")),
          (2, 1))
    _g5_del_a = _a2_store.delete_archive("600519", "2026-09-30")
    _g5_ref_after_a = _a2_store.hosted_ref_count(_g5_h2.hosted_rel)
    check("A组·回收·两档引用同一 rel→删其一不删副本",
          (_g5_del_a.hosted, _g5_ref_after_a, _g5_copy2.exists()), (0, 1, True))
    _g5_del_b = _a2_store.delete_archive("000858", "2026-09-30")
    check("A组·回收·删其二才回收副本且原文件同删（跨档共享期保留、最后引用删除）",
          (_g5_del_b.hosted, _g5_copy2.exists(), os.path.exists(_g5_b)), (1, False, False))
    _g5_b = _a2_file("g5_b.pdf", b"%PDF-1.4 g5-b")
    _g5_ent3, _g5_h3 = _a2_hosted_entry(_g5_c, "600519", "2026-09-30", "q3", "保留样本")
    _a2_store.save_archive("600519", "2026-09-30", conclusion="ok", files=[_g5_ent3])
    _g5_added_at = _a2_store.archive("600519", "2026-09-30").files[0].added_at
    _g5_copy3 = _a2_store.hosted_abs(_g5_h3.hosted_rel)
    _g5_r_keep = _a2_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", files=[_g5_ent3])
    _g5_det_keep = _a2_store.archive("600519", "2026-09-30")
    check("A组·回收·重写保留托管→hosted_removed=0/副本在/added_at 不变",
          (_g5_r_keep.hosted_removed, _g5_copy3.exists(),
           _g5_det_keep.files[0].added_at == _g5_added_at, _g5_det_keep.files[0].storage),
          (0, True, True, "hosted"))
    _g5_r_drop = _a2_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", files=[{"path": _g5_c}])
    _g5_det_drop = _a2_store.archive("600519", "2026-09-30")
    check("A组·回收·重写剔除托管→hosted_removed=1/副本删/原文件在/字段回 linked",
          (_g5_r_drop.hosted_removed, _g5_copy3.exists(), os.path.exists(_g5_c),
           _g5_det_drop.files[0].storage, _g5_det_drop.files[0].hosted_rel),
          (1, False, True, "linked", ""))
    _g5_ent4, _g5_h4 = _a2_hosted_entry(_g5_a, "000001", "2026-09-30", "q3", "移除样本")
    _a2_store.save_archive("000001", "2026-09-30", conclusion="ok", files=[_g5_ent4])
    _g5_fid = _a2_store.archive("000001", "2026-09-30").files[0].id
    _g5_copy4 = _a2_store.hosted_abs(_g5_h4.hosted_rel)
    _g5_rm1 = _a2_store.remove_file(_g5_fid, "000001", "2026-09-30")
    _g5_rm2 = _a2_store.remove_file(_g5_fid, "000001", "2026-09-30")
    check("A组·回收·remove_file hosted→副本事后删/原文件在/二次 False",
          (_g5_rm1, _g5_rm2, _g5_copy4.exists(), os.path.exists(_g5_a)), (True, False, False, True))
    _a2_store.save_archive("000858", "2026-09-30", conclusion="doubt", files=[{"path": _g5_b}])
    _g5_del_l = _a2_store.delete_archive("000858", "2026-09-30")
    check("A组·回收·linked 档案删除同删原文件",
          (_g5_del_l.files, _g5_del_l.hosted, _g5_del_l.originals_removed,
           os.path.exists(_g5_b)), (1, 0, 1, False))
    _g5_b = _a2_file("g5_b.pdf", b"%PDF-1.4 g5-b")
    _g5_ext = _a2_file("external.pdf", b"external")
    check("A组·unlink_hosted·越界/盘符/不存在一律 False 且不删外部文件",
          (_a2_store.unlink_hosted("../selfcheck_periods_a_files/external.pdf"),
           _a2_store.unlink_hosted("C:/Windows/win.ini"),
           _a2_store.unlink_hosted("no/such/file.pdf"),
           os.path.exists(_g5_ext)),
          (False, False, False, True))
    _g5_ent5, _g5_h5 = _a2_hosted_entry(_g5_b, "000001", "2026-09-30", "q3", "失败注入副本")
    _a2_store.save_archive("000001", "2026-09-30", conclusion="ok", files=[_g5_ent5])
    _g5_copy5 = _a2_store.hosted_abs(_g5_h5.hosted_rel)
    _orig_path_unlink = Path.unlink

    def _deny_unlink(self, *a, **k):
        raise PermissionError(13, "denied")

    Path.unlink = _deny_unlink
    try:
        _g5_del5 = _a2_store.delete_archive("000001", "2026-09-30")
    finally:
        Path.unlink = _orig_path_unlink
    check("A组·回收·unlink 失败不抛且 delete 仍成功（hosted=0）",
          (_g5_del5.files, _g5_del5.hosted, _g5_copy5.exists(),
           _a2_store.archive("000001", "2026-09-30")), (1, 0, True, None))

    # ---- G6 体检数据层：fetch_check_targets / classify_check_target / CheckReport ----
    _a2_wipe()
    _c_ok = _a2_file("chk_ok.pdf", b"chk-ok-content")
    _c_gone = _a2_file("chk_gone.pdf", b"chk-gone-content")
    _c_size = _a2_file("chk_size.pdf", b"chk-size-content")
    _c_mtime = _a2_file("chk_mtime.pdf", b"chk-mtime-content")
    _c_hok = _a2_file("chk_hosted_ok.pdf", b"chk-hosted-ok")
    _c_hchg = _a2_file("chk_hosted_chg.pdf", b"chk-hosted-chg")
    _c_hmiss = _a2_file("chk_hosted_miss.pdf", b"chk-hosted-miss")
    _c_hboth = _a2_file("chk_hosted_both.pdf", b"chk-hosted-both")
    _digest_ok = _hashlib.sha256(b"chk-ok-content").hexdigest()

    def _a2_hosted_from(src, hc, title, doc_type="q3", ext="pdf"):
        return dataclasses.replace(
            pa_mod.make_file_entry(src), storage="hosted", hosted_rel=hc.hosted_rel,
            sha256=hc.sha256, size_bytes=hc.size_bytes, mtime=hc.mtime,
            title=title, doc_type=doc_type, ext=ext)

    _hc_ok = _a2_store.host_file(_c_hok, "600519", "2026-06-30", doc_type="q3", title="体检托管正常", ext="pdf")
    _hc_chg = _a2_store.host_file(_c_hchg, "600519", "2026-06-30", doc_type="q3", title="体检托管变更", ext="pdf")
    _hc_miss = _a2_store.host_file(_c_hmiss, "600519", "2026-06-30", doc_type="q3", title="体检副本缺失", ext="pdf")
    _hc_both = _a2_store.host_file(_c_hboth, "600519", "2026-06-30", doc_type="q3", title="体检双缺", ext="pdf")
    _g6_saved = _a2_store.save_archive(
        "600519", "2026-06-30", conclusion="ok",
        files=[
            pa_mod.make_file_entry(_c_ok),
            pa_mod.make_file_entry(_c_gone),
            pa_mod.make_file_entry(_c_size),
            pa_mod.make_file_entry(_c_mtime),
            _a2_hosted_from(_c_hok, _hc_ok, "体检托管正常"),
            _a2_hosted_from(_c_hchg, _hc_chg, "体检托管变更"),
            _a2_hosted_from(_c_hmiss, _hc_miss, "体检副本缺失"),
            _a2_hosted_from(_c_hboth, _hc_both, "体检双缺"),
        ])
    check("A组·体检夹具·8 条文件登记落库", _g6_saved.files, 8)
    os.remove(_c_gone)
    os.remove(_a2_store.hosted_abs(_hc_miss.hosted_rel))
    os.remove(_a2_store.hosted_abs(_hc_both.hosted_rel))
    os.remove(_c_hboth)
    _g6_con = sqlite3.connect(_a2_db)
    _g6_con.execute(
        "UPDATE period_file SET size_bytes = size_bytes + 5 WHERE path=? AND end_date='2026-06-30'",
        (_c_size,))
    _g6_con.execute(
        "UPDATE period_file SET size_bytes = size_bytes + 5 WHERE hosted_rel=? AND end_date='2026-06-30'",
        (_hc_chg.hosted_rel,))
    _g6_con.execute(
        "UPDATE period_file SET mtime='2000-01-01 00:00:00' WHERE path=? AND end_date='2026-06-30'",
        (_c_mtime,))
    _g6_con.commit()
    _g6_targets = pa_mod.fetch_check_targets(_g6_con, "2026-06-30")
    _g6_all = pa_mod.fetch_check_targets(_g6_con, "")
    _g6_other = pa_mod.fetch_check_targets(_g6_con, "2026-09-30")
    _g6_con.close()
    _g6_empty_con = sqlite3.connect(":memory:")
    _g6_none = pa_mod.fetch_check_targets(_g6_empty_con)
    _g6_empty_con.close()
    check("A组·fetch_check_targets·按期 8 / 全量 8 / 空期 0 / 无表 []",
          (len(_g6_targets), len(_g6_all), len(_g6_other), _g6_none), (8, 8, 0, []))
    _g6_t0 = _g6_targets[0]
    check("A组·fetch_check_targets·字段映射（id/代码/期次/标题/路径/storage/sha/size/mtime）",
          (_g6_t0.id > 0, _g6_t0.ts_code, _g6_t0.end_date, _g6_t0.title, _g6_t0.path,
           _g6_t0.storage, _g6_t0.sha256 == _digest_ok, _g6_t0.size_bytes, _g6_t0.mtime != ""),
          (True, "600519", "2026-06-30", "chk_ok", _c_ok, "linked", True,
           os.path.getsize(_c_ok), True))
    _g6_items = [pa_mod.classify_check_target(t, _a2_store.hosted_root) for t in _g6_targets]
    check("A组·classify·linked 4 情形（ok/missing/大小变时间变）",
          [it.state for it in _g6_items[:4]], ["ok", "missing", "changed", "changed"])
    check("A组·classify·hosted 4 情形（ok/大小变/副本缺失/双缺）",
          [it.state for it in _g6_items[4:]], ["ok", "changed", "copy_missing", "missing"])
    check("A组·classify·实测大小/mtime 取被探查路径",
          (_g6_items[0].actual_size, _g6_items[1].actual_size, _g6_items[1].actual_mtime,
           _g6_items[2].actual_size, _g6_items[3].actual_size, _g6_items[4].actual_size,
           _g6_items[6].actual_size, _g6_items[6].actual_mtime != "",
           _g6_items[7].actual_size),
          (os.path.getsize(_c_ok), 0, "", os.path.getsize(_c_size),
           os.path.getsize(_c_mtime), os.path.getsize(_c_hok),
           os.path.getsize(_c_hmiss), True, 0))
    _g6_t_pos = pa_mod.CheckTarget(
        id=9001, ts_code="600519", end_date="2026-06-30", path=_c_ok, size_bytes=0, mtime="")
    _g6_t_hostm = pa_mod.CheckTarget(
        id=9002, ts_code="600519", end_date="2026-06-30", path=_c_hok, storage="hosted",
        hosted_rel=_hc_ok.hosted_rel, size_bytes=_hc_ok.size_bytes, mtime="1900-01-01 00:00:00")
    _g6_t_badrel = pa_mod.CheckTarget(
        id=9003, ts_code="600519", end_date="2026-06-30", path=_c_ok, storage="hosted",
        hosted_rel="../evil.pdf", size_bytes=10)
    check("A组·classify·size=0/mtime 空不误报 / 托管不比 mtime / 非法 rel→copy_missing",
          tuple(pa_mod.classify_check_target(t, _a2_store.hosted_root).state
                for t in (_g6_t_pos, _g6_t_hostm, _g6_t_badrel)),
          ("ok", "ok", "copy_missing"))
    _g6_rep = pa_mod.CheckReport(ok=2, missing=2, changed=3, copy_missing=1)
    check("A组·CheckReport·bad 与 counts_text", (_g6_rep.bad, _g6_rep.counts_text()),
          (6, "正常 2 · 缺失 2 · 已变更 3 · 副本缺失 1"))
    check("A组·CheckReport·无异常 counts_text 只列正常",
          (pa_mod.CheckReport(ok=3).counts_text(), pa_mod.CheckReport().bad), ("正常 3", 0))
    _g6_rep2 = pa_mod.CheckReport(ok=1, changed=2, copy_missing=1)
    check("A组·CheckReport·仅异常项按序入 counts_text（缺失为 0 不列）",
          (_g6_rep2.bad, _g6_rep2.counts_text()),
          (3, "正常 1 · 已变更 2 · 副本缺失 1"))

    # ---- G7 worker：信号 / 取消 / 只读 / A13 ----
    def _a2_db_sha():
        h = _hashlib.sha256()
        with open(_a2_db, "rb") as fh:
            for blk in iter(lambda: fh.read(1 << 20), b""):
                h.update(blk)
        return h.hexdigest()

    def _a2_table_sig():
        c = sqlite3.connect(_a2_db)
        try:
            rows = c.execute("SELECT * FROM period_file ORDER BY id").fetchall()
        finally:
            c.close()
        return _hashlib.sha256(repr(rows).encode("utf-8")).hexdigest()

    def _a2_disk_sig():
        found = []
        for dp, dns, fns in os.walk(_a2_hosted):
            dns.sort()
            for fn in sorted(fns):
                found.append(os.path.relpath(os.path.join(dp, fn), _a2_hosted).replace("\\", "/"))
        return sorted(found)

    _cc = sqlite3.connect(_a2_db)
    _cc.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    _cc.close()
    _a2_db_sig_before = _a2_db_sha()
    _a2_tab_sig_before = _a2_table_sig()
    _a2_disk_sig_before = _a2_disk_sig()

    _w1 = pcw_mod.PeriodCheckWorker(
        _a2_db, end_date="2026-06-30", scope="period", hosted_root=_a2_hosted)
    _w1_done, _w1_fail, _w1_prog = [], [], []
    _w1.done.connect(_w1_done.append)
    _w1.failed.connect(_w1_fail.append)
    _w1.progress.connect(_w1_prog.append)
    _w1.run()
    _w1_report = _w1_done[0] if _w1_done else None
    check("A组·worker·同步 run 发一次 done 且无 failed", (len(_w1_done), _w1_fail), (1, []))
    check("A组·worker·报告 scope/end_date/total/计数/bad/periods",
          None if _w1_report is None else (
              _w1_report.scope, _w1_report.end_date, _w1_report.total, _w1_report.ok,
              _w1_report.missing, _w1_report.changed, _w1_report.copy_missing,
              _w1_report.bad, _w1_report.periods),
          ("period", "2026-06-30", 8, 2, 2, 3, 1, 6, 1))
    _w1_ids = {t.id for t in _g6_targets}
    check("A组·worker·items 以 period_file.id 为键且全覆盖",
          None if _w1_report is None else (
              set(_w1_report.items) == _w1_ids, len(_w1_report.items)), (True, 8))
    check("A组·worker·checked_at 为 YYYY-MM-DD HH:MM:SS 文本",
          bool(_re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$",
                         _w1_report.checked_at if _w1_report is not None else "")), True)
    check("A组·worker·进度文案与条数上界",
          (len(_w1_prog) >= 1, len(_w1_prog) <= 8,
           _w1_prog[0] if _w1_prog else None,
           all(d.get("text") == f"正在体检 {d.get('done')}/{d.get('total')}…"
               for d in _w1_prog)),
          (True, True, {"done": 1, "total": 8, "text": "正在体检 1/8…"}, True))
    _w2 = pcw_mod.PeriodCheckWorker(
        _a2_db, end_date="2026-06-30", scope="period", hosted_root=_a2_hosted)
    _w2_done, _w2_fail = [], []
    _w2.done.connect(_w2_done.append)
    _w2.failed.connect(_w2_fail.append)
    _w2.cancel()
    _w2.run()
    check("A组·worker·前置 cancel→E04 已检查 0/N 且无 done", (_w2_done, _w2_fail),
          ([], [{"code": "E04", "message": "已取消体检（已检查 0/8）"}]))
    _w3 = pcw_mod.PeriodCheckWorker(
        _a2_db, end_date="2026-06-30", scope="period", hosted_root=_a2_hosted)
    _w3_done, _w3_fail = [], []
    _w3.done.connect(_w3_done.append)
    _w3.failed.connect(_w3_fail.append)
    _w3.progress.connect(lambda _d, _w=_w3: _w.cancel())
    _w3.run()
    _w3_msg = _w3_fail[0]["message"] if _w3_fail else ""
    _w3_match = _re.search(r"已检查 (\d+)/(\d+)", _w3_msg)
    _w3_k = int(_w3_match.group(1)) if _w3_match else -1
    check("A组·worker·progress 槽内 cancel→E04 且 k<N",
          (_w3_done, len(_w3_fail), _w3_fail[0]["code"] if _w3_fail else "",
           0 <= _w3_k < 8, _w3_msg),
          ([], 1, "E04", True, "已取消体检（已检查 1/8）"))
    _w4_path = os.path.join(_a2_dir, "no_such_db_a.db")
    _w4 = pcw_mod.PeriodCheckWorker(
        _w4_path, end_date="2026-06-30", scope="period", hosted_root=_a2_hosted)
    _w4_done, _w4_fail = [], []
    _w4.done.connect(_w4_done.append)
    _w4.failed.connect(_w4_fail.append)
    _w4.run()
    check("A组·worker·库不存在→E01", (_w4_done, _w4_fail),
          ([], [{"code": "E01", "message": f"数据库不存在：{Path(_w4_path)}"}]))
    _w5 = pcw_mod.PeriodCheckWorker(
        _a2_db, end_date="2026-13-40", scope="period", hosted_root=_a2_hosted)
    _w5_done, _w5_fail = [], []
    _w5.done.connect(_w5_done.append)
    _w5.failed.connect(_w5_fail.append)
    _w5.run()
    check("A组·worker·非法期末→E02", (_w5_done, _w5_fail),
          ([], [{"code": "E02", "message": "报告期格式无效：2026-13-40"}]))
    _w6 = pcw_mod.PeriodCheckWorker(
        _a2_db, end_date="", scope="all", hosted_root=_a2_hosted)
    _w6_done, _w6_fail = [], []
    _w6.done.connect(_w6_done.append)
    _w6.failed.connect(_w6_fail.append)
    _w6.run()
    check("A组·worker·scope=all→报告 scope/end_date 空/期数",
          None if not _w6_done else (
              len(_w6_done), _w6_fail, _w6_done[0].scope, _w6_done[0].end_date,
              _w6_done[0].total, _w6_done[0].periods),
          (1, [], "all", "", 8, 1))
    check("A组·worker·run 前后主库字节/表内容/磁盘文件集合不变",
          (_a2_db_sha() == _a2_db_sig_before,
           _a2_table_sig() == _a2_tab_sig_before,
           _a2_disk_sig() == _a2_disk_sig_before), (True, True, True))
    _w7_bad_db = _a2_file("not_a_db.db", b"this file is not a sqlite database")
    _w7 = pcw_mod.PeriodCheckWorker(
        _w7_bad_db, end_date="2026-06-30", scope="period", hosted_root=_a2_hosted)
    _w7_done, _w7_fail = [], []
    _w7.done.connect(_w7_done.append)
    _w7.failed.connect(_w7_fail.append)
    _w7.run()
    check("A组·worker·库文件非 SQLite→E02 读取数据库失败且无 done",
          (_w7_done, len(_w7_fail), _w7_fail[0]["code"] if _w7_fail else "",
           (_w7_fail[0]["message"].startswith("读取数据库失败：") if _w7_fail else False)),
          ([], 1, "E02", True))
    _w8_orig_fetch = pcw_mod.fetch_check_targets
    _w8_orig_log = pcw_mod.log

    class _A2SilentLog:
        @staticmethod
        def exception(*_a, **_k):
            return None

    def _w8_boom(*_a, **_k):
        raise RuntimeError("模拟体检异常")

    pcw_mod.fetch_check_targets = _w8_boom
    pcw_mod.log = _A2SilentLog()
    try:
        _w8 = pcw_mod.PeriodCheckWorker(
            _a2_db, end_date="2026-06-30", scope="period", hosted_root=_a2_hosted)
        _w8_done, _w8_fail = [], []
        _w8.done.connect(_w8_done.append)
        _w8.failed.connect(_w8_fail.append)
        _w8.run()
    finally:
        pcw_mod.fetch_check_targets = _w8_orig_fetch
        pcw_mod.log = _w8_orig_log
    check("A组·worker·意外异常兜底→E03 体检异常且无 done", (_w8_done, _w8_fail),
          ([], [{"code": "E03", "message": "体检异常：模拟体检异常"}]))

    def _a13_hits(path):
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        hits = [tok for tok in ("requests", "urllib.request", "socket", "subprocess",
                                "os.system") if tok in text]
        if _re.search(r"(?<![.\w])(?:eval|exec)\(", text):
            hits.append("eval(/exec(")
        return hits

    for _f in ("core/period_archive.py", "ui/period_check_worker.py",
               "ui/period_archive_dialog.py", "ui/periods_page.py"):
        check(f"A组·A13·{os.path.basename(_f)} 无联网/子进程/eval-exec",
              _a13_hits(os.path.join(_a2_repo, _f)), [])

    # ---- G8 页面体检：真线程 / 三态 / 报告缓存与合并 / 菜单 / 删除移除 hosted 文案 ----
    _a2_wipe()
    _a2_ph_src = _a2_file("page_hosted.pdf", b"%PDF-1.4 hosted-page")
    _a2_gone_src = _a2_file("gone.pdf", b"gone-content")
    _a2_page_host = _a2_store.host_file(
        _a2_ph_src, "600519", "2026-09-30", doc_type="q3", title="托管样本", ext="pdf")
    _a2_page_hosted_rel = _a2_page_host.hosted_rel
    _a2_page_host_ent = dataclasses.replace(
        pa_mod.make_file_entry(_a2_ph_src), storage="hosted",
        hosted_rel=_a2_page_host.hosted_rel, sha256=_a2_page_host.sha256,
        size_bytes=_a2_page_host.size_bytes, mtime=_a2_page_host.mtime,
        title="托管样本", doc_type="q3", ext="pdf")
    _a2_store.save_archive(
        "600519", "2026-09-30", conclusion="ok", files=[{"path": _a2_a}, _a2_page_host_ent])
    _a2_store.save_archive(
        "000858", "2026-09-30", conclusion="doubt", files=[{"path": _a2_gone_src}])
    _a2_store.save_archive("000001", "2026-09-30", conclusion="ok")
    os.remove(_a2_gone_src)
    _a2_page = periods_page_mod.PeriodsPage(store=_a2_store)
    check("A组·页面体检·初始无报告/按钮文案/无 objectName/可用",
          (_a2_page._check_reports, _a2_page.btn_check.text(),
           _a2_page.btn_check.objectName(), _a2_page.btn_check.isEnabled(),
           _a2_page._selected_end),
          ({}, "一键体检", "", True, "2026-09-30"))
    _a2_busy = []
    _a2_page.busy_changed.connect(lambda b: _a2_busy.append(bool(b)))
    _a2_started = _a2_page._start_check("period")
    _a2_deadline = time.time() + 15.0
    while _a2_page._check_running and time.time() < _a2_deadline:
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()
    app.processEvents()
    _a2_rep = _a2_page._check_reports.get("2026-09-30")
    check("A组·页面体检·真线程完成（started/not running/busy 序列）",
          (_a2_started, _a2_page._check_running, _a2_busy), (True, False, [True, False]))
    check("A组·页面体检·报告缓存与计数",
          None if _a2_rep is None else (
              _a2_rep.scope, _a2_rep.total, _a2_rep.ok, _a2_rep.missing,
              _a2_rep.bad, _a2_rep.periods),
          ("period", 3, 2, 1, 1, 1))
    check("A组·页面体检·异常态 P2 warnHint 文案",
          (_a2_page.lb_hint.objectName(), _a2_page.lb_hint.text()),
          ("warnHint", "体检发现 1 份异常：缺失 1（记录保留，未自动删除）"))
    check("A组·页面体检·btn_check 回一键体检且可用",
          (_a2_page.btn_check.text(), _a2_page.btn_check.isEnabled()), ("一键体检", True))
    check("A组·页面体检·lb_scope 体检后缀与 tooltip 全文",
          (" · 体检 正常 2/缺失 1（" in _a2_page.lb_scope.text(),
           "体检：正常 2 · 缺失 1" in _a2_page.lb_scope.toolTip()), (True, True))
    check("A组·页面体检·体检不删记录与文件",
          (len(_a2_store.archive("000858", "2026-09-30").files),
           len(_a2_store.archive("600519", "2026-09-30").files),
           os.path.exists(_a2_gone_src), os.path.exists(_a2_a)),
          (1, 2, False, True))
    _a2_page.select_archive("000858")
    _a2_it_miss = _a2_page._detail_items[0]
    check("A组·页面明细·缺失来自报告且标缺失/AMBER",
          (periods_page_mod.detail_item_state(_a2_it_miss),
           periods_page_mod.detail_item_status(_a2_it_miss),
           _a2_it_miss.from_report,
           _a2_page.detail_model.data(_a2_page.detail_model.index(0, 4)),
           _a2_page.detail_model.data(
               _a2_page.detail_model.index(0, 4), Qt.ForegroundRole)
           == periods_page_mod.AMBER),
          ("missing", "缺失", True, "缺失", True))
    _a2_page.select_archive("600519")
    _a2_it_host = next(it for it in _a2_page._detail_items if it.storage == "hosted")
    _a2_it_link = next(it for it in _a2_page._detail_items if it.storage == "linked")
    _a2_det_tip = _a2_page.detail_model.data(
        _a2_page.detail_model.index(_a2_page._detail_items.index(_a2_it_host), 0),
        Qt.ToolTipRole)
    check("A组·页面明细·托管正常显示托管 / linked 正常显示正常 / tooltip 副本路径",
          (periods_page_mod.detail_item_status(_a2_it_host),
           periods_page_mod.detail_item_status(_a2_it_link),
           periods_page_mod.detail_item_state(_a2_it_host),
           f"托管副本：data/report_files/{_a2_it_host.hosted_rel}" in _a2_det_tip),
          ("托管", "正常", "ok", True))
    _a2_new_after = _a2_file("new_after_report.pdf", b"%PDF-1.4 new-after")
    _a2_det_now = _a2_store.archive("600519", "2026-09-30")
    _a2_store.save_archive(
        "600519", "2026-09-30", conclusion=_a2_det_now.conclusion,
        tags=_a2_det_now.tags, memo=_a2_det_now.memo,
        files=_a2_det_now.files + [{"path": _a2_new_after}], links=_a2_det_now.links)
    _a2_page._refresh_detail()
    _a2_new_item = _a2_page._detail_items[-1]
    check("A组·页面明细·报告外新增条目回退实时；保存重写条目后旧报告项按 id 失效",
          (_a2_new_item.from_report, periods_page_mod.detail_item_state(_a2_new_item),
           periods_page_mod.detail_item_status(_a2_new_item),
           _a2_page._detail_items[1].from_report),
          (False, "ok", "正常", False))
    _a2_page.reload()
    check("A组·页面体检·reload 清空报告与 lb_scope 回基文",
          (_a2_page._check_reports, "体检" in _a2_page.lb_scope.text(),
           _a2_page.lb_scope.toolTip()), ({}, False, ""))
    _a2_rep_ok = pa_mod.CheckReport(
        scope="period", end_date="2026-09-30", checked_at="2026-12-20 15:30:00",
        total=3, ok=3, periods=1, elapsed_s=0.0)
    _a2_page._on_check_done(_a2_rep_ok)
    check("A组·页面体检·P1 无异常精确文案与缓存",
          (_a2_page.lb_hint.objectName(), _a2_page.lb_hint.text(),
           _a2_page._check_reports.get("2026-09-30") is _a2_rep_ok),
          ("hint", "体检完成 · 本期 3 份：正常 3 · 用时 0.0s", True))
    _a2_rep_allok = pa_mod.CheckReport(
        scope="all", end_date="", checked_at="2026-12-20 15:30:00",
        total=5, ok=5, periods=2, elapsed_s=0.0)
    _a2_page._on_check_done(_a2_rep_allok)
    check("A组·页面体检·全部期 P1 文案与键 *",
          (_a2_page.lb_hint.text(), _a2_page._check_reports.get("*") is _a2_rep_allok),
          ("体检完成 · 全部 2 期 / 文件 5 份：正常 5 · 用时 0.0s", True))
    _a2_page._on_check_done(pa_mod.CheckReport(
        scope="period", end_date="2026-09-30", total=0,
        checked_at="2026-12-20 15:30:00", elapsed_s=0.0))
    _a2_p5_period = _a2_page.lb_hint.text()
    _a2_page._on_check_done(pa_mod.CheckReport(
        scope="all", end_date="", total=0, checked_at="2026-12-20 15:30:00", elapsed_s=0.0))
    check("A组·页面体检·P5 无文件两口径文案",
          (_a2_p5_period, _a2_page.lb_hint.text()),
          ("本期暂无文件可体检", "暂无可体检的文件"))
    _a2_page._on_check_failed({"code": "E04", "message": "已取消体检（已检查 1/3）"})
    check("A组·页面体检·P3 取消文案",
          (_a2_page.lb_hint.objectName(), _a2_page.lb_hint.text()),
          ("hint", "已取消体检（已检查 1/3），结果未应用"))
    _a2_longmsg = "打开数据库失败：" + "x" * 80
    _a2_page._on_check_failed({"code": "E02", "message": _a2_longmsg})
    check("A组·页面体检·P4 失败文案 clip60 且 tooltip 全文",
          (_a2_page.lb_hint.objectName(),
           _a2_page.lb_hint.text() == f"体检失败 · {clip(_a2_longmsg, 60)}",
           _a2_page.lb_hint.toolTip() == f"体检失败 · {_a2_longmsg}"),
          ("errorHint", True, True))
    _a2_page._check_running = True
    _a2_page._check_cancel_requested = False
    _a2_page._apply_check_ui()
    _a2_ui1 = (_a2_page.btn_check.text(), _a2_page.btn_check.isEnabled())
    _a2_page._check_cancel_requested = True
    _a2_page._apply_check_ui()
    _a2_ui2 = (_a2_page.btn_check.text(), _a2_page.btn_check.isEnabled())
    _a2_page._check_running = False
    _a2_page._check_cancel_requested = False
    _a2_page._apply_check_ui()
    _a2_ui3 = (_a2_page.btn_check.text(), _a2_page.btn_check.isEnabled())
    check("A组·页面体检·_apply_check_ui 三态", (_a2_ui1, _a2_ui2, _a2_ui3),
          (("取消", True), ("取消中…", False), ("一键体检", True)))
    _a2_page._check_running = True
    _a2_page._check_cancel_requested = False
    _a2_page._check_worker = None
    _a2_page._on_check_clicked()
    _a2_click_state = (_a2_page._check_cancel_requested, _a2_page.btn_check.text(),
                       _a2_page.btn_check.isEnabled())
    _a2_page._check_running = False
    _a2_page._check_cancel_requested = False
    _a2_page._apply_check_ui()
    check("A组·页面体检·运行中点击按钮置取消中…", _a2_click_state, (True, "取消中…", False))
    _a2_prog = []
    _a2_page.progress_text.connect(_a2_prog.append)
    _a2_hint_before = _a2_page.lb_hint.text()
    _a2_page._on_check_progress({"done": 1, "total": 3, "text": "正在体检 1/3…"})
    _a2_page._on_check_progress({"done": 2, "total": 3})
    check("A组·页面体检·进度只进状态栏不刷 lb_hint",
          (_a2_prog[-2:], _a2_page.lb_hint.text() == _a2_hint_before),
          (["正在体检 1/3…", "正在体检 2/3…"], True))
    _a2_page.reload()
    _a2_page.select_period("2026-09-30")
    _a2_page._start_check("all")
    _a2_deadline2 = time.time() + 15.0
    while _a2_page._check_running and time.time() < _a2_deadline2:
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()
    app.processEvents()
    _a2_rep_star = _a2_page._check_reports.get("*")
    check("A组·页面体检·_start_check('all')→存 * 且口径全部期",
          None if _a2_rep_star is None else (
              _a2_rep_star.scope, _a2_rep_star.end_date, _a2_rep_star.total,
              _a2_rep_star.ok, _a2_rep_star.missing),
          ("all", "", 4, 3, 1))
    _a2_menu = _a2_page._build_period_menu()
    _a2_menu_texts = [a.text() for a in _a2_menu.actions()]
    _a2_menu_third_en = _a2_menu.actions()[2].isEnabled()
    _a2_page._check_running = True
    _a2_page._apply_check_ui()
    _a2_menu_third_dis = _a2_page._build_period_menu().actions()[2].isEnabled()
    _a2_page._check_running = False
    _a2_page._apply_check_ui()
    check("A组·页面体检·期次菜单第三项体检全部期（较慢）启用位",
          (_a2_menu_texts, _a2_menu_third_en, _a2_menu_third_dis),
          (["导出本期清单", "复制报告期", "体检全部期（较慢）"], True, False))
    _a2_page._check_reports.clear()
    _a2_page._check_running = True
    _a2_page._on_check_done({"not": "report"})
    check("A组·页面体检·_on_check_done 非 CheckReport→E03 errorHint 且不入缓存",
          (_a2_page.lb_hint.objectName(), _a2_page.lb_hint.text(), _a2_page._check_reports,
           _a2_page.btn_check.text(), _a2_page._check_running),
          ("errorHint", "体检失败 · 体检结果无效", {}, "一键体检", False))
    _a2_page._on_check_failed({"code": "E04", "message": "已取消体检"})
    _a2_p3b = (_a2_page.lb_hint.objectName(), _a2_page.lb_hint.text())
    _a2_page._on_check_failed("意外断开")
    check("A组·页面体检·E04 无 k/N 与纯文本载荷失败兜底",
          (_a2_p3b, _a2_page.lb_hint.objectName(), _a2_page.lb_hint.text()),
          (("hint", "已取消体检，结果未应用"), "errorHint", "体检失败 · 意外断开"))
    _a2_page._on_check_progress("正在体检 3/3…")
    check("A组·页面体检·进度纯文本载荷写入状态栏", _a2_prog[-1], "正在体检 3/3…")
    _a2_page._selected_end = ""
    _a2_page._apply_check_ui()
    _a2_btn_empty = _a2_page.btn_check.isEnabled()
    _a2_refuse_empty = _a2_page._start_check("period")
    _a2_empty_hint = _a2_page.lb_hint.text()
    _a2_page._selected_end = "2026-09-30"
    _a2_page._apply_check_ui()
    check("A组·页面体检·未选报告期按钮禁用/启动拒绝并提示",
          (_a2_btn_empty, _a2_refuse_empty, _a2_empty_hint),
          (False, False, "请先在左侧选择报告期"))
    _a2_page._check_running = True
    _a2_guard = _a2_page._start_check("period")
    _a2_page._check_running = False
    _a2_page._apply_check_ui()
    check("A组·页面体检·运行中 _start_check 直接返回 False（不并发）", _a2_guard, False)
    _a2_del_src = _a2_file("del_hosted.pdf", b"%PDF-1.4 del-hosted")
    _a2_del_hc = _a2_store.host_file(
        _a2_del_src, "600519", "2026-12-31", doc_type="annual", title="年报托管", ext="pdf")
    _a2_del_ent = dataclasses.replace(
        pa_mod.make_file_entry(_a2_del_src), storage="hosted",
        hosted_rel=_a2_del_hc.hosted_rel, sha256=_a2_del_hc.sha256,
        size_bytes=_a2_del_hc.size_bytes, mtime=_a2_del_hc.mtime,
        title="年报托管", doc_type="annual", ext="pdf")
    _a2_store.save_archive("600519", "2026-12-31", conclusion="ok", files=[_a2_del_ent])
    _a2_del_copy = _a2_store.hosted_abs(_a2_del_hc.hosted_rel)
    _a2_page.reload(keep_end="2026-12-31", hint=False)
    _a2_page.select_period("2026-12-31")
    _a2_page.select_archive("600519")
    _a2_del_ok, _a2_del_calls = _a2_ask(_FakeMB.Yes, _a2_page.delete_archive)
    _a2_p7 = ("删除 600519 贵州茅台 在 2026-12-31 的档案：文件 1（其中托管 1）· 链接 0 · "
              "备注 无？\n将同时删除登记的磁盘文件：原文件 1 个 + 托管副本 1 份"
              "（位于 data/report_files/）；被其它档案共用引用的文件保留。此操作不可撤销")
    check("A组·页面删除·P7 含托管确认文案与默认按钮",
          (_a2_del_ok, _a2_del_calls[0][0], _a2_del_calls[0][1]),
          (True, "删除档案", _a2_p7))
    check("A组·页面删除·P8 含托管回执与磁盘文件同删",
          (_a2_page.lb_hint.text(), _a2_del_copy.exists(), os.path.exists(_a2_del_src),
           _a2_store.archive("600519", "2026-12-31")),
          ("已删除 600519 · 2026-12-31 的档案（磁盘文件已删 2 份：原文件 1 + 托管副本 1；"
           "共 2 条记录）", False, False, None))
    _a2_rm_src = _a2_file("rm_hosted.pdf", b"%PDF-1.4 rm-hosted")
    _a2_rm_hc = _a2_store.host_file(
        _a2_rm_src, "000858", "2026-12-31", doc_type="annual", title="移除样本", ext="pdf")
    _a2_rm_ent = dataclasses.replace(
        pa_mod.make_file_entry(_a2_rm_src), storage="hosted",
        hosted_rel=_a2_rm_hc.hosted_rel, sha256=_a2_rm_hc.sha256,
        size_bytes=_a2_rm_hc.size_bytes, mtime=_a2_rm_hc.mtime,
        title="移除样本", doc_type="annual", ext="pdf")
    _a2_store.save_archive("000858", "2026-12-31", conclusion="ok", files=[_a2_rm_ent])
    _a2_rm_copy = _a2_store.hosted_abs(_a2_rm_hc.hosted_rel)
    _a2_page.reload(keep_end="2026-12-31", hint=False)
    _a2_page.select_period("2026-12-31")
    _a2_page.select_archive("000858")
    _a2_rm_ok, _a2_rm_calls = _a2_ask(
        _FakeMB.Yes, _a2_page._remove_detail_item, _a2_page._detail_items[0])
    _a2_p9 = (f"从登记中移除该文件并删除托管副本？\n{os.path.basename(_a2_rm_src)}\n"
              f"仅删除登记记录与本应用复制的副本（data/report_files/{_a2_rm_hc.hosted_rel}）；"
              f"原文件 {_a2_rm_ent.path} 不受影响。此操作不可撤销")
    check("A组·页面移除·P9 hosted 确认文案",
          (_a2_rm_ok, _a2_rm_calls[0][0], _a2_rm_calls[0][1]),
          (True, "移除文件登记", _a2_p9))
    check("A组·页面移除·P10 hosted 回执与副本回收",
          (_a2_page.lb_hint.text(), _a2_rm_copy.exists(), os.path.exists(_a2_rm_src)),
          ("已移除登记并删除托管副本（原文件不动）", False, True))

    # ---- G9 弹窗托管 UI / 批量导入 / 导出 / 文案与隔离 ----
    _a2_solo = _a2_file("solo.pdf", b"solo-unique-content")
    _a2_manual = _a2_file("manual_src.pdf", b"manual-content")
    _a2_vanish = _a2_file("vanish.pdf", b"vanish-content")
    _a2_solo_sha = _hashlib.sha256(b"solo-unique-content").hexdigest()
    check("A组·弹窗列·FILE_COLUMNS 6 列逐项等值 / 总宽 742",
          (pa_dlg_mod.FILE_COLUMNS, sum(c[2] for c in pa_dlg_mod.FILE_COLUMNS)),
          ((("title", "标题", 170), ("doc_type", "类别", 80), ("size", "大小", 74),
            ("status", "状态", 66), ("storage", "存储", 52), ("path", "路径", 300)), 742))
    _a2_hc_model = _a2_store.host_file(
        _a2_b, "300750", "2026-06-30", doc_type="other", title="b", ext="txt")
    _a2_fm = pa_dlg_mod._FileTableModel()
    _a2_fm.set_rows([
        pa_mod.PeriodFile(path=_a2_c, title="c", doc_type="other", ext="pdf",
                          size_bytes=os.path.getsize(_a2_c)),
        pa_mod.PeriodFile(path=_a2_b, title="b", doc_type="other", ext="txt",
                          storage="hosted", hosted_rel=_a2_hc_model.hosted_rel,
                          sha256=_a2_hc_model.sha256, size_bytes=_a2_hc_model.size_bytes,
                          mtime=_a2_hc_model.mtime),
        pa_mod.PeriodFile(path=_a2_b, title="副本缺", storage="hosted",
                          hosted_rel="2026-06-30/missing_xyz.pdf", size_bytes=5),
        pa_mod.PeriodFile(path=os.path.join(_a2_dir, "no_such_model.pdf"), title="缺"),
    ], _a2_store.hosted_root)
    _a2_tip1 = _a2_fm.data(_a2_fm.index(1, 0), Qt.ToolTipRole)
    check("A组·弹窗模型·状态/存储列文案与前景色",
          ((_a2_fm.columnCount(), _a2_fm.headerData(3, Qt.Horizontal),
            _a2_fm.headerData(4, Qt.Horizontal)),
           [_a2_fm.data(_a2_fm.index(r, 3)) for r in range(4)],
           [_a2_fm.data(_a2_fm.index(0, 4)), _a2_fm.data(_a2_fm.index(1, 4))],
           _a2_fm.data(_a2_fm.index(0, 4), Qt.ForegroundRole) == pa_dlg_mod.MUTED,
           _a2_fm.data(_a2_fm.index(1, 4), Qt.ForegroundRole) == pa_dlg_mod.BLUE,
           _a2_fm.data(_a2_fm.index(2, 3), Qt.ForegroundRole) == pa_dlg_mod.WARN,
           _a2_fm.data(_a2_fm.index(3, 3), Qt.ForegroundRole) == pa_dlg_mod.WARN,
           _a2_fm.data(_a2_fm.index(0, 3), Qt.ForegroundRole)),
          ((6, "状态", "存储"), ["正常", "正常", "副本缺失", "缺失"], ["链接", "托管"],
           True, True, True, True, None))
    check("A组·弹窗模型·缺失行大小— / tooltip 副本与哈希 / 异常原因",
          (_a2_fm.data(_a2_fm.index(3, 2)),
           _a2_fm.data(_a2_fm.index(1, 2)) == pa_mod.fmt_size(_a2_hc_model.size_bytes),
           f"托管副本：data/report_files/{_a2_hc_model.hosted_rel}" in _a2_tip1,
           f"SHA-256 {_a2_hc_model.sha256[:12]}…" in _a2_tip1,
           "托管副本缺失（打开时回退原文件）" in _a2_fm.data(
               _a2_fm.index(2, 0), Qt.ToolTipRole),
           "文件不存在（可能已移动；记录保留）" in _a2_fm.data(
               _a2_fm.index(3, 0), Qt.ToolTipRole)),
          ("—", True, True, True, True, True))
    _a2_dlg0 = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-06-30", stocks=_a2_store.stocks())
    check("A组·弹窗托管·未选股添加文件成功且 source=manual",
          (_a2_dlg0.add_paths([_a2_solo]), _a2_dlg0.lb_hint.text(),
           _a2_dlg0.files[0].source),
          (1, "已添加 1 个文件（仅登记路径，不复制）", "manual"))
    _a2_nostock_ok, _a2_nostock_calls = _a2_ask(_FakeMB.Yes, _a2_dlg0.host_file, 0)
    check("A组·弹窗托管·未选股 warnHint 请先选择股票（再纳入托管）",
          (_a2_nostock_ok, _a2_dlg0.lb_hint.objectName(), _a2_dlg0.lb_hint.text(),
           _a2_nostock_calls), (False, "warnHint", "请先选择股票（再纳入托管）", []))
    check("A组·弹窗托管·选股进入新建态",
          (_a2_dlg0.select_stock("300750"), _a2_dlg0.ts_code, _a2_dlg0._edit_mode),
          (True, "300750", False))
    _a2_h_ok = _a2_dlg0.host_file(0)
    _a2_h_rel = _a2_dlg0.files[0].hosted_rel
    _a2_h_abs = _a2_store.hosted_abs(_a2_h_rel)
    check("A组·弹窗托管·host_file 成功 hint/脏/会话副本/列即时变托管/字节一致",
          (_a2_h_ok, _a2_dlg0.lb_hint.objectName(), _a2_dlg0.lb_hint.text(),
           _a2_dlg0.is_dirty(), _a2_dlg0._session_copies,
           _a2_dlg0.file_model.data(_a2_dlg0.file_model.index(0, 4)),
           _a2_h_abs.read_bytes() == Path(_a2_solo).read_bytes()),
          (True, "hint", "已纳入托管：solo.pdf（保存后生效）", True, [_a2_h_rel],
           "托管", True))
    check("A组·弹窗托管·storage/hosted_rel 命名/sha256",
          (_a2_dlg0.files[0].storage,
           _a2_h_rel.startswith("2026-06-30/300750_other_solo_"),
           _a2_h_rel.endswith(f"_{_a2_solo_sha[:8]}.pdf"),
           _a2_dlg0.files[0].sha256 == _a2_solo_sha),
          ("hosted", True, True, True))
    _a2_un_no, _a2_un_no_calls = _a2_ask(_FakeMB.No, _a2_dlg0.unhost_file, 0)
    _a2_c2 = (f"取消托管将删除本应用复制的副本，文件改回仅登记路径（原文件不受影响）：\n"
              f"副本：data/report_files/{_a2_h_rel}\n原文件：{_a2_solo}\n"
              f"（若其它档案仍引用同一副本则保留文件）此操作不可撤销")
    check("A组·弹窗取消托管·C2 文案/默认 No，No 不删副本不改 storage",
          (_a2_un_no, _a2_un_no_calls[0][0], _a2_un_no_calls[0][1],
           _a2_un_no_calls[0][3] == _FakeMB.No, _a2_dlg0.files[0].storage,
           _a2_h_abs.exists()),
          (False, "取消托管", _a2_c2, True, "hosted", True))
    _a2_un_yes, _a2_un_yes_calls = _a2_ask(_FakeMB.Yes, _a2_dlg0.unhost_file, 0)
    check("A组·弹窗取消托管·会话副本立即删且保留 sha",
          (_a2_un_yes, _a2_dlg0.files[0].storage, _a2_dlg0.files[0].hosted_rel,
           _a2_dlg0.files[0].sha256 == _a2_solo_sha, _a2_dlg0.lb_hint.text(),
           _a2_h_abs.exists(), _a2_dlg0._session_copies),
          (True, "linked", "", True,
           "已取消托管（本次新建的副本已删；保存后生效，原文件不动）", False, []))
    _a2_dlg0.host_file(0)
    _a2_saved0 = _a2_dlg0.save()
    _a2_saved0_det = _a2_store.archive("300750", "2026-06-30")
    _a2_saved0_file = _a2_saved0_det.files[0] if _a2_saved0_det else None
    _a2_rel_saved = _a2_saved0_file.hosted_rel if _a2_saved0_file is not None else ""
    check("A组·弹窗保存·托管条目落库回读 storage/hosted_rel/sha256",
          (_a2_saved0, _a2_dlg0.saved,
           _a2_saved0_file.storage if _a2_saved0_file is not None else "",
           _a2_rel_saved.startswith("2026-06-30/300750_other_solo_"),
           _a2_saved0_file is not None and _a2_saved0_file.sha256 == _a2_solo_sha),
          (True, True, "hosted", True, True))
    _a2_dlg1 = pa_dlg_mod.ArchiveDialog(
        _a2_store, "2026-06-30", ts_code="300750", stocks=_a2_store.stocks())
    check("A组·弹窗重开·托管条目 open_state=ok/状态正常/存储托管",
          (_a2_dlg1.files[0].open_state, _a2_dlg1.files[0].exists,
           _a2_dlg1.file_model.data(_a2_dlg1.file_model.index(0, 3)),
           _a2_dlg1.file_model.data(_a2_dlg1.file_model.index(0, 4))),
          ("ok", True, "正常", "托管"))
    _a2_p_copy = _a2_store.hosted_abs(_a2_rel_saved)
    _a2_un2_ok, _a2_un2_calls = _a2_ask(_FakeMB.Yes, _a2_dlg1.unhost_file, 0)
    check("A组·弹窗取消托管·已落库副本取消时先不删（保存后回收）",
          (_a2_un2_ok, _a2_dlg1.lb_hint.text(), _a2_p_copy.exists(),
           _a2_dlg1.files[0].storage, _a2_dlg1.files[0].sha256 == _a2_solo_sha),
          (True, "已取消托管（保存后回收副本；放弃编辑则不删）", True, "linked", True))
    _a2_saved1 = _a2_dlg1.save()
    _a2_saved1_det = _a2_store.archive("300750", "2026-06-30")
    check("A组·弹窗取消托管·保存重写后副本回收且 DB 回 linked",
          (_a2_saved1, _a2_p_copy.exists(),
           _a2_saved1_det.files[0].storage if _a2_saved1_det is not None else "",
           _a2_saved1_det.files[0].hosted_rel if _a2_saved1_det is not None else "x"),
          (True, False, "linked", ""))
    _a2_dlg1.host_file(0)
    _a2_saved2 = _a2_dlg1.save()
    _a2_p_copy2 = _a2_store.hosted_abs(_a2_dlg1.files[0].hosted_rel)
    check("A组·弹窗再托管保存·副本存在",
          (_a2_saved2, _a2_p_copy2.exists(), _a2_dlg1.files[0].storage), (True, True, "hosted"))
    _a2_dlg2 = pa_dlg_mod.ArchiveDialog(
        _a2_store, "2026-06-30", ts_code="300750", stocks=_a2_store.stocks())
    _a2_un3_ok, _a2_un3_calls = _a2_ask(_FakeMB.Yes, _a2_dlg2.unhost_file, 0)
    _a2_rej_no, _a2_rej_no_calls = _a2_ask(_FakeMB.No, _a2_dlg2.reject)
    check("A组·弹窗放弃编辑·取消托管后放弃不删已落库副本（默认 No 保持打开）",
          (_a2_un3_ok, _a2_rej_no_calls[0][1], _a2_rej_no_calls[0][3] == _FakeMB.No,
           _a2_dlg2._force_close, _a2_p_copy2.exists(),
           _a2_store.archive("300750", "2026-06-30").files[0].storage),
          (True, "有未保存的修改，确定放弃并关闭？", True, False, True, "hosted"))
    _a2_rej_yes, _a2_rej_yes_calls = _a2_ask(_FakeMB.Yes, _a2_dlg2.reject)
    check("A组·弹窗放弃编辑·确认后关闭且不删已落库副本",
          (_a2_dlg2._force_close, _a2_p_copy2.exists()), (True, True))
    _a2_dlg3 = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-06-30", stocks=_a2_store.stocks())
    _a2_dlg3.select_stock("000858")
    _a2_dlg3.add_paths([_a2_b])
    _a2_c3_host = _a2_dlg3.host_file(0)
    _a2_c3_rel = _a2_dlg3._session_copies[0] if _a2_dlg3._session_copies else ""
    _a2_c3_copy = _a2_store.hosted_abs(_a2_c3_rel) if _a2_c3_rel else None
    _a2_c5 = "有未保存的修改，确定放弃并关闭？本次托管的 1 份副本将一并删除（原文件不受影响）"
    check("A组·弹窗放弃·C5 文案含本次托管 1 份副本",
          (_a2_c3_host, _a2_dlg3._abandon_confirm_text()), (True, _a2_c5))
    _a2_r3_no, _a2_r3_no_calls = _a2_ask(_FakeMB.No, _a2_dlg3.reject)
    check("A组·弹窗放弃·C5 点 No 不关闭不删副本",
          (_a2_r3_no_calls[0][0], _a2_r3_no_calls[0][1], _a2_dlg3._force_close,
           _a2_c3_copy.exists()), ("放弃未保存的修改", _a2_c5, False, True))
    _a2_r3_yes, _a2_r3_yes_calls = _a2_ask(_FakeMB.Yes, _a2_dlg3.reject)
    check("A组·弹窗放弃·C5 点 Yes 删本次副本并关闭",
          (_a2_dlg3._force_close, _a2_c3_copy.exists(), _a2_dlg3._session_copies),
          (True, False, []))
    _a2_dlg4 = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-06-30", stocks=_a2_store.stocks())
    _a2_dlg4.select_stock("000001")
    _a2_dlg4.add_paths([_a2_c])
    _a2_dlg4.host_file(0)
    _a2_fail_rel = _a2_dlg4._session_copies[0] if _a2_dlg4._session_copies else ""
    _a2_fail_copy = _a2_store.hosted_abs(_a2_fail_rel) if _a2_fail_rel else None
    _a2_orig_save_arch = _a2_store.save_archive

    def _a2_boom_save(*_a, **_k):
        raise pa_mod.PeriodArchiveError("模拟保存失败")

    _a2_store.save_archive = _a2_boom_save
    try:
        _a2_save_fail = _a2_dlg4.save()
    finally:
        _a2_store.save_archive = _a2_orig_save_arch
    check("A组·弹窗保存失败·回滚删本次副本并加清理后缀",
          (_a2_save_fail, _a2_dlg4.saved, _a2_dlg4.lb_hint.objectName(),
           _a2_dlg4.lb_hint.text(), _a2_fail_copy.exists(),
           _a2_dlg4._session_copies, _a2_store.archive("000001", "2026-06-30")),
          (False, False, "errorHint", "模拟保存失败（已清理本次新复制的 1 份托管副本）",
           False, [], None))
    _a2_dlg5 = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-06-30", stocks=_a2_store.stocks())
    _a2_dlg5.select_stock("600519")
    _a2_dlg5.add_paths([_a2_b])
    _a2_confirm_orig = pa_dlg_mod.HOSTED_CONFIRM_BYTES
    pa_dlg_mod.HOSTED_CONFIRM_BYTES = 0
    try:
        _a2_big_no, _a2_big_no_calls = _a2_ask(_FakeMB.No, _a2_dlg5.host_file, 0)
    finally:
        pa_dlg_mod.HOSTED_CONFIRM_BYTES = _a2_confirm_orig
    _a2_c1 = (f"b.txt 大小 {pa_mod.fmt_size(os.path.getsize(_a2_b))}，"
              "复制并计算 SHA-256 可能需要数秒，仍要纳入托管？\n"
              "目标：data/report_files/2026-06-30/")
    check("A组·弹窗托管大字确认·C1 文案/默认 No，No→已取消纳入托管且无副本",
          (_a2_big_no, _a2_big_no_calls[0][0], _a2_big_no_calls[0][1],
           _a2_big_no_calls[0][3] == _FakeMB.No, _a2_dlg5.lb_hint.objectName(),
           _a2_dlg5.lb_hint.text(), _a2_dlg5._session_copies,
           _a2_dlg5.files[0].storage),
          (False, "文件较大", _a2_c1, True, "hint", "已取消纳入托管", [], "linked"))
    pa_dlg_mod.HOSTED_CONFIRM_BYTES = 0
    try:
        _a2_big_yes, _a2_big_yes_calls = _a2_ask(_FakeMB.Yes, _a2_dlg5.host_file, 0)
    finally:
        pa_dlg_mod.HOSTED_CONFIRM_BYTES = _a2_confirm_orig
    check("A组·弹窗托管大字确认·Yes→有副本且改托管",
          (_a2_big_yes, _a2_dlg5.files[0].storage, bool(_a2_dlg5._session_copies),
           _a2_store.hosted_abs(_a2_dlg5.files[0].hosted_rel).exists(),
           _a2_dlg5.lb_hint.text()),
          (True, "hosted", True, True, "已纳入托管：b.txt（保存后生效）"))
    _a2_dlg6 = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-06-30", stocks=_a2_store.stocks())
    _a2_dlg6.select_stock("000858")
    _a2_dlg6.add_paths([_a2_vanish])
    os.remove(_a2_vanish)
    _a2_vanish_ok = _a2_dlg6.host_file(0)
    check("A组·弹窗托管·源文件缺失 error 文案且原登记未改",
          (_a2_vanish_ok, _a2_dlg6.lb_hint.objectName(), _a2_dlg6.lb_hint.text(),
           _a2_dlg6.files[0].storage),
          (False, "errorHint",
           f"纳入托管失败：源文件不存在（可能已移动）：{os.path.basename(_a2_vanish)}（原登记未改）",
           "linked"))
    _a2_hh_again = _a2_dlg5.host_file(0)
    _a2_uh_non = _a2_dlg6.unhost_file(0)
    check("A组·弹窗托管·已托管再 host_file / linked 上 unhost_file 均返回 False 且状态不变",
          (_a2_hh_again, _a2_uh_non, _a2_dlg5.files[0].storage, _a2_dlg6.files[0].storage,
           _a2_dlg5.lb_hint.text()),
          (False, False, "hosted", "linked", "已纳入托管：b.txt（保存后生效）"))
    _a2_dlg7 = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-06-30", stocks=_a2_store.stocks())
    _a2_dlg7.select_stock("000001")
    _a2_dlg7.add_paths([_a2_a])
    _a2_e7 = _a2_dlg7.files[0]
    _a2_k0 = _a2_dlg7._state_key()
    _a2_e7.storage = "hosted"
    _a2_k1 = _a2_dlg7._state_key()
    _a2_e7.hosted_rel = "2026-06-30/x.pdf"
    _a2_k2 = _a2_dlg7._state_key()
    _a2_e7.sha256 = "0" * 64
    _a2_k3 = _a2_dlg7._state_key()
    _a2_e7.source = "import"
    _a2_k4 = _a2_dlg7._state_key()
    check("A组·弹窗脏判定·托管字段变更即进 _state_key 且变脏",
          (_a2_k0 != _a2_k1, _a2_k1 != _a2_k2, _a2_k2 != _a2_k3,
           _a2_k3 != _a2_k4, _a2_dlg7.is_dirty()),
          (True, True, True, True, True))
    _a2_menu_h = _a2_dlg5._build_file_menu(0)
    _a2_menu_l = _a2_dlg6._build_file_menu(0)
    check("A组·弹窗文件菜单·5 项文案 / hosted 与 linked 启用位",
          ([a.text() for a in _a2_menu_h.actions()],
           [a.isEnabled() for a in _a2_menu_h.actions()],
           [a.isEnabled() for a in _a2_menu_l.actions()]),
          (["打开", "编辑标题与类别…", "纳入托管…", "取消托管…", "移除"],
           [True, True, False, True, True], [True, True, True, False, True]))

    # ---- G10 批量导入：推断 / 确认表 / 集成 / source ----
    check("A组·类别推断·第一季度/第三季度/更正优先",
          (pa_mod.guess_doc_type("2026年第一季度报告.pdf"),
           pa_mod.guess_doc_type("2026年第三季度报告.pdf"),
           pa_mod.guess_doc_type("更正半年度报告.pdf")),
          ("q1", "q3", "correction"))
    check("A组·期次推断·6 种写法 / 非季末与无日期→空",
          ([pa_mod.guess_period_from_name(n) for n in (
              "2026-09-30公告.pdf", "20260930.pdf", "2026年第一季度报告.pdf",
              "600519_2026年第三季度报告_摘要.pdf", "x_2025年度报告.pdf",
              "2026Q3.pdf", "2026-04-28公告.pdf", "abc.pdf", "")]),
          (["2026-09-30", "2026-09-30", "2026-03-31", "2026-09-30", "2025-12-31",
            "2026-09-30", "", "", ""]))
    _sug_q1 = pa_mod.suggest_import_entry(_a2_q1, "600519", "2026-09-30")
    _sug_q3s = pa_mod.suggest_import_entry(_a2_q3s, "600519", "2026-09-30")
    _sug_miss = pa_mod.suggest_import_entry(
        os.path.join(_a2_dir, "missing_import.pdf"), "600519", "2026-09-30")
    check("A组·suggest_import_entry·剥代码前缀/source=import/pub_date 空/类别/期次判定",
          (None if _sug_q1.entry is None else (
              _sug_q1.exists, _sug_q1.entry.title, _sug_q1.entry.source,
              _sug_q1.entry.pub_date, _sug_q1.entry.doc_type, _sug_q1.guessed_end,
              _sug_q1.other_period),
           (_sug_q3s.guessed_end, _sug_q3s.other_period),
           (_sug_miss.exists, _sug_miss.entry is None)),
          ((True, "2026年第一季度报告", "import", "", "q1", "2026-03-31", True),
           ("2026-09-30", False), (False, True)))
    _bi_missing = os.path.join(_a2_dir, "bi_missing.pdf")
    _bi = pa_dlg_mod.BatchImportDialog(
        [_a2_b, _a2_c, _bi_missing, _a2_x2025, _a2_q1, _a2_solo],
        "300750", "2026-06-30", _a2_store, existing_paths=[_a2_c])
    check("A组·批量导入确认表·状态优先级与计数（含 DB 已登记）",
          ([r["status"] for r in _bi.rows], _bi.importable_count(),
           _bi.skipped_parts(), _bi.other_period_count(), _bi.btn_ok.isEnabled(),
           _bi.table.rowCount()),
          (["将添加", "已登记·跳过", "文件不存在", "疑似其它期次", "疑似其它期次", "已登记·跳过"],
           3, ["已登记 2", "不存在 1"], 2, True, 6))
    check("A组·批量导入确认表·可导出行有控件/跳过行灰显无控件",
          (_bi.table.cellWidget(0, 1) is _bi.rows[0]["ed_title"],
           _bi.table.cellWidget(1, 1) is None,
           bool(_bi.table.item(1, 0).flags() & Qt.ItemIsEnabled),
           _bi.rows[1]["ed_title"] is None),
          (True, True, False, True))
    _bi.rows[0]["ed_title"].setText("改过的标题")
    _bi.rows[0]["cb_type"].setCurrentIndex(_bi.rows[0]["cb_type"].findData("note"))
    _bi.rows[0]["ed_date"].setText("2026-07-01")
    _bi._on_ok()
    _bi_entries = _bi.result_entries()
    _bi_first = next((e for e in _bi_entries if e.path == _a2_b), None)
    check("A组·批量导入确认表·改标题/类别/日期后 accept 且 source=import/疑似期次仍计入",
          (_bi.result() == pa_dlg_mod.QDialog.Accepted, len(_bi_entries),
           None if _bi_first is None else (
               _bi_first.title, _bi_first.doc_type, _bi_first.pub_date, _bi_first.source),
           sorted(os.path.basename(e.path) for e in _bi_entries)),
          (True, 3, ("改过的标题", "note", "2026-07-01", "import"),
           sorted(["b.txt", "x_2025年度报告.pdf", "600519_2026年第一季度报告.pdf"])))
    _bi4 = pa_dlg_mod.BatchImportDialog([_a2_b], "000001", "2026-06-30", _a2_store)
    _bi4.rows[0]["ed_date"].setText("2026-13-40")
    _bi4._on_ok()
    _bi4_err1 = (_bi4.lb_hint.objectName(), _bi4.lb_hint.text(), _bi4.result_entries(),
                 _bi4.result() == pa_dlg_mod.QDialog.Accepted)
    _bi4.rows[0]["ed_date"].setText("")
    _bi4.rows[0]["ed_title"].setText("")
    _bi4._on_ok()
    check("A组·批量导入确认表·日期非法/标题空不 accept 且行号提示",
          (_bi4_err1, _bi4.lb_hint.objectName(), _bi4.lb_hint.text(),
           _bi4.result_entries()),
          (("errorHint", "日期格式无效（第 1 行，应为 YYYY-MM-DD，可留空）", [], False),
           "errorHint", "标题不能为空（第 1 行）", []))
    _bi3 = pa_dlg_mod.BatchImportDialog(
        [_bi_missing, _a2_c], "300750", "2026-06-30", _a2_store, existing_paths=[_a2_c])
    check("A组·批量导入确认表·无可用行禁用确定并 errorHint",
          (_bi3.btn_ok.isEnabled(), _bi3.lb_hint.objectName(), _bi3.lb_hint.text(),
           _bi3.importable_count(), _bi3.result_entries()),
          (False, "errorHint", "没有可导入的文件（均已登记或不存在）", 0, []))
    _bi_empty = pa_dlg_mod.BatchImportDialog([], "300750", "2026-06-30", _a2_store)
    _bi_empty._on_ok()
    check("A组·批量导入确认表·空列表 0 行/禁确定/_on_ok 不 accept",
          (_bi_empty.rows, _bi_empty.table.rowCount(), _bi_empty.btn_ok.isEnabled(),
           _bi_empty.importable_count(), _bi_empty.skipped_parts(),
           _bi_empty.other_period_count(), _bi_empty.lb_hint.objectName(),
           _bi_empty.lb_hint.text(), _bi_empty.result() == pa_dlg_mod.QDialog.Accepted),
          ([], 0, False, 0, [], 0, "errorHint",
           "没有可导入的文件（均已登记或不存在）", False))
    _dlg10 = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-06-30", stocks=_a2_store.stocks())
    _dlg10.select_stock("000858")
    _orig_open_files = QFileDialog.getOpenFileNames
    _orig_bi_exec = pa_dlg_mod.BatchImportDialog.exec

    def _auto_bi_exec(self):
        self._on_ok()
        return self.result()

    QFileDialog.getOpenFileNames = staticmethod(lambda *a, **k: ([_a2_ann], ""))
    pa_dlg_mod.BatchImportDialog.exec = _auto_bi_exec
    try:
        _n10 = _dlg10._on_batch_import()
    finally:
        QFileDialog.getOpenFileNames = _orig_open_files
        pa_dlg_mod.BatchImportDialog.exec = _orig_bi_exec
    check("A组·批量导入集成·无跳过→I3 hint 且 source=import 变脏",
          (_n10, _dlg10.lb_hint.objectName(), _dlg10.lb_hint.text(),
           len(_dlg10.files), _dlg10.files[0].source, _dlg10.is_dirty()),
          (1, "hint", "已批量导入 1 个文件（保存后生效）", 1, "import", True))
    QFileDialog.getOpenFileNames = staticmethod(
        lambda *a, **k: ([_bi_missing, _a2_x2025], ""))
    pa_dlg_mod.BatchImportDialog.exec = _auto_bi_exec
    try:
        _n10b = _dlg10._on_batch_import()
    finally:
        QFileDialog.getOpenFileNames = _orig_open_files
        pa_dlg_mod.BatchImportDialog.exec = _orig_bi_exec
    check("A组·批量导入集成·有跳过/疑似期次→I4 warnHint",
          (_n10b, _dlg10.lb_hint.objectName(), _dlg10.lb_hint.text(),
           len(_dlg10.files), _dlg10.files[1].source),
          (1, "warnHint", "已批量导入 1 个；跳过 1 个：不存在 1、疑似其它期次 1", 2, "import"))
    _dlg10_saved = _dlg10.save()
    _dlg10_det = _a2_store.archive("000858", "2026-06-30")
    check("A组·批量导入落库·source=import 两行",
          (_dlg10_saved, None if _dlg10_det is None else (
              len(_dlg10_det.files), sorted({f.source for f in _dlg10_det.files}))),
          (True, (2, ["import"])))
    _dlg10_nostock = pa_dlg_mod.ArchiveDialog(
        _a2_store, "2026-06-30", stocks=_a2_store.stocks())
    _n10_ns = _dlg10_nostock._on_batch_import()
    check("A组·批量导入集成·未选股 E8 文案", (_n10_ns, _dlg10_nostock.lb_hint.objectName(),
          _dlg10_nostock.lb_hint.text()),
          (0, "warnHint", "请先选择股票（再批量导入）"))
    _dlg10b = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-06-30", stocks=_a2_store.stocks())
    _dlg10b.select_stock("600519")
    _dlg10b.add_paths([_a2_manual])
    _dlg10b_saved = _dlg10b.save()
    _dlg10b_det = _a2_store.archive("600519", "2026-06-30")
    check("A组·普通 add_paths 仍 source=manual 落库",
          (_dlg10b_det is not None and _dlg10b_det.files[0].source,
           _dlg10b.files[0].source, _dlg10b_saved),
          ("manual", "manual", True))
    _dlg10c = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-06-30", stocks=_a2_store.stocks())
    _dlg10c.select_stock("000001")
    QFileDialog.getOpenFileNames = staticmethod(lambda *a, **k: ([], ""))
    try:
        _n10_empty = _dlg10c._on_batch_import()
    finally:
        QFileDialog.getOpenFileNames = _orig_open_files
    QFileDialog.getOpenFileNames = staticmethod(lambda *a, **k: ([_a2_b], ""))
    pa_dlg_mod.BatchImportDialog.exec = lambda self: pa_dlg_mod.QDialog.Rejected
    try:
        _n10_rej = _dlg10c._on_batch_import()
    finally:
        QFileDialog.getOpenFileNames = _orig_open_files
        pa_dlg_mod.BatchImportDialog.exec = _orig_bi_exec
    check("A组·批量导入集成·未选文件/确认表取消→返回 0 且不改 files",
          (_n10_empty, _n10_rej, _dlg10c.files, _dlg10c.is_dirty()),
          (0, 0, [], False))

    # ---- G11 导出 15 列 / FOOTER / 提示长度 / 隔离与旧表复核 ----
    _a2_page2 = periods_page_mod.PeriodsPage(store=_a2_store)
    _a2_page2.select_period("2026-09-30")
    _a2_csv_path = os.path.join(_a2_dir, "export_a.csv")
    _a2_out = _a2_page2.export_csv(_a2_csv_path)
    with open(_a2_csv_path, "rb") as _fh:
        _a2_raw = _fh.read()
    _a2_rows = list(csv.reader(_a2_raw.decode("utf-8-sig").splitlines()))
    _a2_head, _a2_data = _a2_rows[0], _a2_rows[1:]
    check("A组·导出·16 列表头与 UTF-8 BOM",
          (_a2_out == _a2_csv_path, _a2_raw.startswith(b"\xef\xbb\xbf"), _a2_head),
          (True, True,
           ["报告期", "代码", "名称", "核对结论", "标签", "备注", "条目类型", "类别", "标题",
            "日期", "状态", "路径 / URL", "条目备注", "存储方式", "托管路径", "研报要点"]))
    _a2_hosted_row = next(
        (r for r in _a2_data if r[1] == "600519" and r[13] == "托管"), None)
    _a2_link_row = next(
        (r for r in _a2_data if r[1] == "600519" and r[11] == _a2_a), None)
    _a2_miss_row = next(
        (r for r in _a2_data if r[1] == "000858" and r[6] == "文件"), None)
    _a2_note_row = next(
        (r for r in _a2_data if r[1] == "000001" and r[6] == "备注"), None)
    check("A组·导出·hosted 行 存储方式=托管 + 托管路径=hosted_rel + 状态正常",
          None if _a2_hosted_row is None else (
              _a2_hosted_row[10], _a2_hosted_row[13], _a2_hosted_row[14]),
          ("正常", "托管", _a2_page_hosted_rel))
    check("A组·导出·linked 行 链接+空托管路径 / 缺失状态 / 备注行末两列空",
          (None if _a2_link_row is None else (
              _a2_link_row[10], _a2_link_row[13], _a2_link_row[14]),
           None if _a2_miss_row is None else (
               _a2_miss_row[10], _a2_miss_row[13], _a2_miss_row[14]),
           None if _a2_note_row is None else (
               _a2_note_row[13], _a2_note_row[14]),
           len(_a2_data)),
          (("正常", "链接", ""), ("缺失", "链接", ""), ("", ""), 5))
    check("A组·页脚·FOOTER_TEXT 含 data/report_files 与 rating.db 备份且 ≤140",
          ("data/report_files" in periods_page_mod.FOOTER_TEXT,
           "data/rating.db" in periods_page_mod.FOOTER_TEXT,
           periods_page_mod.FOOTER_TEXT.endswith("一起备份"),
           len(periods_page_mod.FOOTER_TEXT) <= 140),
          (True, True, True, True))
    _a2_page2._hint("长" * 200)
    _a2_dlg7._hint("长" * 200)
    _a2_dlg7._warn("长" * 200)
    _a2_dlg7._error("长" * 200)
    check("A组·文案上限·页面 hint≤140 / 弹窗 hint≤150 / warn·error≤170 且 tooltip 全文",
          (len(_a2_page2.lb_hint.text()) <= 140,
           len(_a2_dlg7.lb_hint.text()) <= 170 and _a2_dlg7.lb_hint.objectName() == "errorHint",
           _a2_dlg7.lb_hint.toolTip() == "长" * 200,
           _a2_dlg7._hint("短") or len(_a2_dlg7.lb_hint.text()) <= 150),
          (True, True, True, True))
    check("A组·隔离·仓库 data/report_files 不存在 / %TEMP%/report_files 未被本段创建",
          (os.path.exists(os.path.join(_a2_repo, "data", "report_files")),
           os.path.exists(_a2_tmp_rf) == _a2_tmp_rf_before),
          (False, True))
    check("A组·隔离·临时库/临时 hosted_root/源目录均登记在 _temp_paths",
          all(p in _temp_paths for p in (
              _a2_db, _a2_hosted, _a2_dir, _pa_hosted, _pr_hosted)),
          True)
    _a2_con = sqlite3.connect(_a2_db)
    _a2_old_after = _a2_old_counts()
    _a2_con.close()
    check("A组·隔离·旧表行数全程复核未变（dim_stock 4 / dim_report_period 3 / 其余 0）",
          (_a2_old_after == _a2_old_before, _a2_old_after),
          (True, {"dim_stock": 4, "dim_report_period": 3, "holder_period_stat": 0,
                  "top10_period_stat": 0, "holder_num_revision": 0}))

    for _w in (_w1, _w2, _w3, _w4, _w5, _w6):
        _w.deleteLater()
    for _dlg in (_g4_dlg, _a2_dlg0, _a2_dlg1, _a2_dlg2, _a2_dlg3, _a2_dlg4,
                 _a2_dlg5, _a2_dlg6, _a2_dlg7, _dlg10, _dlg10_nostock, _dlg10b,
                 _bi, _bi3, _bi4):
        _dlg.deleteLater()
    _a2_page.shutdown()
    _a2_page2.shutdown()
    _a2_page.deleteLater()
    _a2_page2.deleteLater()
    app.processEvents()

    # ==== 11.10) 报告期档案 B 组（P1-8 单股入口 / P1-9 thesis+标签 / P1-5 待办 / P1-10 粘贴识别 / P1-6 留痕）====
    # 本段当前只有 B1：P1-8（十大股东三视角恒显【报告期管理】）+ P1-10（extract_urls + 弹窗粘贴识别）。
    # 零 DDL、全离线：独立临时库 + 显式 hosted_root（不碰 data/rating.db / data/report_files）。
    # P1-9 / P1-5（B2）与 P1-6（B3）落地后在本段之后续加断言。
    _b1_db = _tmp("selfcheck_periods_b1.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_b1_db + _ext):
            os.remove(_b1_db + _ext)
    _HStoreRoute(_b1_db).ensure_schema()
    top10_mod.Top10Store(_b1_db).ensure_schema()
    _b1_con = sqlite3.connect(_b1_db)
    _b1_con.executescript(
        "CREATE TABLE IF NOT EXISTS dim_stock ("
        "code TEXT PRIMARY KEY, name TEXT, exchange TEXT, first_seen TEXT, last_seen TEXT, "
        "active INTEGER DEFAULT 1, list_date TEXT, delist_date TEXT, list_status TEXT);"
        "DELETE FROM dim_stock; DELETE FROM dim_report_period; DELETE FROM holder_period_stat;"
        "DELETE FROM top10_period_stat; DELETE FROM holder_num_revision;"
    )
    for _c, _n, _e in (("600519", "贵州茅台", "SH"), ("000858", "五粮液", "SZ")):
        _b1_con.execute(
            "INSERT INTO dim_stock(code,name,exchange,active,list_status) VALUES (?,?,?,1,'L')",
            (_c, _n, _e))
    for _e, _k, _y, _dl in (
        ("2026-09-30", "Q3", 2026, "2026-10-31"),
        ("2026-06-30", "H1", 2026, "2026-08-31"),
    ):
        _b1_con.execute(
            "INSERT INTO dim_report_period(end_date,kind,fiscal_year,deadline,created_at,note) "
            "VALUES (?,?,?,?,'2025-01-01 00:00:00','')", (_e, _k, _y, _dl))
    _b1_con.commit()
    _b1_con.close()

    _b1_hosted = _tmp("selfcheck_report_files_hosted_b1")
    _b1_store = pa_mod.PeriodArchiveStore(
        _b1_db, now_fn=lambda: "2026-12-21 10:00:00", hosted_root=_b1_hosted
    )
    _b1_store.ensure_schema()

    # ---- B1-1) extract_urls 纯函数（docs/45 §2.5.2 表的 10 个用例）----
    _b1_pdf = "https://static.cninfo.com.cn/finalpage/2026-10-28/1223456789.PDF"
    check("B组·extract_urls·整串就是链接 → 1 条",
          pa_mod.extract_urls(_b1_pdf), [_b1_pdf])
    check("B组·extract_urls·整串带首尾空白 → 去空白后 1 条",
          pa_mod.extract_urls("  https://a.com/x  "), ["https://a.com/x"])
    check("B组·extract_urls·分享文案遇中文逗号截断",
          pa_mod.extract_urls("【贵州茅台】2026 三季报公告：https://static.cninfo.com.cn/a/1.PDF，请查收"),
          ["https://static.cninfo.com.cn/a/1.PDF"])
    check("B组·extract_urls·遇到中文右括号截断",
          pa_mod.extract_urls("（见 https://a.com/x）"), ["https://a.com/x"])
    check("B组·extract_urls·半角括号尾部 ) 被 rstrip 去掉",
          pa_mod.extract_urls("(https://a.com/x)"), ["https://a.com/x"])
    check("B组·extract_urls·多链接按出现顺序全取（去重前）",
          pa_mod.extract_urls("http://a.com/1\nhttp://b.com/2"),
          ["http://a.com/1", "http://b.com/2"])
    check("B组·extract_urls·同一链接重复出现去重保序",
          pa_mod.extract_urls("https://a.com/x https://a.com/x"), ["https://a.com/x"])
    check("B组·extract_urls·句末英文句点不进链接",
          pa_mod.extract_urls("见 https://a.com/x. 共 1 条"), ["https://a.com/x"])
    check("B组·extract_urls·非 http(s) / 无链接 / 空串 → []",
          (pa_mod.extract_urls("ftp://x"), pa_mod.extract_urls("javascript:alert(1)"),
           pa_mod.extract_urls("没有链接的一段话"), pa_mod.extract_urls(""),
           pa_mod.extract_urls(None)),
          ([], [], [], [], []))
    check("B组·extract_urls·只做字符串处理不联网（无 poster/request 参数）",
          (pa_mod.extract_urls.__module__, pa_mod.extract_urls("https://a.com/x")),
          ("core.period_archive", ["https://a.com/x"]))

    # ---- B1-8) 弹窗模块可见 extract_urls ----
    check("B组·弹窗模块导入 extract_urls 且槽可调用",
          (hasattr(pa_dlg_mod, "extract_urls"),
           pa_dlg_mod.extract_urls is pa_mod.extract_urls,
           callable(getattr(pa_dlg_mod.ArchiveDialog, "_on_url_text_changed", None)),
           pa_dlg_mod.extract_urls("见 https://a.com/x。")),
          (True, True, True, ["https://a.com/x"]))

    # ---- B1-2 ~ B1-5) 弹窗 ed_url 粘贴识别（不读剪贴板，只看文本变化）----
    _b1_dlg = pa_dlg_mod.ArchiveDialog(_b1_store, "2026-09-30", stocks=_b1_store.stocks())
    app.processEvents()
    _b1_hint0 = (_b1_dlg.lb_hint.objectName(), _b1_dlg.lb_hint.text())
    check("B组·弹窗·粘贴守卫初始态（_url_prev 空 / ed_url 空）",
          (_b1_dlg._url_prev, _b1_dlg.ed_url.text()), ("", ""))
    # 逐字键入（每次 +1 字符）→ 不干预、提示不变
    _b1_dlg.ed_url.setText("h")
    _b1_dlg.ed_url.setText("ht")
    check("B组·弹窗·逐字键入 delta=1 不触发识别（文本/提示均不变）",
          (_b1_dlg.ed_url.text(), _b1_dlg._url_prev,
           (_b1_dlg.lb_hint.objectName(), _b1_dlg.lb_hint.text())),
          ("ht", "ht", _b1_hint0))
    # 纯文本粘贴（delta>1 但识别不到链接）→ 原样留在框里、提示不变、点添加仍报错
    _b1_dlg.ed_url.setText("一段没有链接的文字")
    check("B组·弹窗·粘贴纯文本不改文本、不改提示",
          (_b1_dlg.ed_url.text(), _b1_dlg._url_prev,
           (_b1_dlg.lb_hint.objectName(), _b1_dlg.lb_hint.text())),
          ("一段没有链接的文字", "一段没有链接的文字", _b1_hint0))
    check("B组·弹窗·粘贴纯文本后 add_link 仍失败并报 #errorHint",
          (_b1_dlg.add_link(), _b1_dlg.lb_hint.objectName(),
           _b1_dlg.lb_hint.text(), len(_b1_dlg.links)),
          (False, "errorHint", "只支持 http/https 链接", 0))
    # 多 URL：只填第 1 个 + warnHint
    _b1_dlg.ed_url.setText("http://a.com/1\nhttp://b.com/2")
    check("B组·弹窗·粘贴多链接只填第 1 个并 warnHint 提示",
          (_b1_dlg.ed_url.text(), _b1_dlg._url_prev, _b1_dlg.lb_hint.objectName(),
           _b1_dlg.lb_hint.text()),
          ("http://a.com/1", "http://a.com/1", "warnHint",
           "已从粘贴内容识别 2 个链接 · 只填入第 1 个（其余请逐个粘贴）"))
    # 巨潮分享文案：归一为首个 URL + hint + 可直接添加（标题取 default_link_title）
    _b1_share = "【贵州茅台】2026 三季报公告：https://static.cninfo.com.cn/a/1.PDF，请查收"
    _b1_dlg.ed_url.setText(_b1_share)
    check("B组·弹窗·粘贴分享文案归一为首个 URL 并 hint",
          (_b1_dlg.ed_url.text(), _b1_dlg._url_prev, _b1_dlg.lb_hint.objectName(),
           _b1_dlg.lb_hint.text()),
          ("https://static.cninfo.com.cn/a/1.PDF", "https://static.cninfo.com.cn/a/1.PDF",
           "hint", "已从粘贴内容识别链接 · 按回车或点【添加链接】加入"))
    check("B组·弹窗·选股（识别后仍可正常选）", _b1_dlg.select_stock("600519"), True)
    _b1_added = _b1_dlg.add_link()
    check("B组·弹窗·粘贴识别出的链接可直接 add_link（标题=default_link_title）",
          (_b1_added, [(l.url, l.title) for l in _b1_dlg.links],
           pa_mod.default_link_title("https://static.cninfo.com.cn/a/1.PDF")),
          (True, [("https://static.cninfo.com.cn/a/1.PDF",
                   "static.cninfo.com.cn · 1.PDF")],
           "static.cninfo.com.cn · 1.PDF"))
    check("B组·弹窗·add_link 后输入框清空且 _url_prev 同步复位",
          (_b1_dlg.ed_url.text(), _b1_dlg._url_prev), ("", ""))
    check("B组·弹窗·保存后粘贴识别出的链接落库",
          (_b1_dlg.save(), _b1_dlg.saved,
           [l.url for l in _b1_store.archive("600519", "2026-09-30").links]),
          (True, True, ["https://static.cninfo.com.cn/a/1.PDF"]))

    # ---- B1-6) 十大股东：P1-8 三视角恒显【报告期管理】+ 忙碌禁用 ----
    _b1_t10db = _tmp("selfcheck_top10_b1.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_b1_t10db + _ext):
            os.remove(_b1_t10db + _ext)
    _b1_t10store = top10_mod.Top10Store(_b1_t10db, now_fn=lambda: "2026-12-21 10:00:00")
    _b1_t10store.ensure_schema()
    _b1_page = top10_page_mod.Top10Page(store=_b1_t10store)
    _b1_page._last_activate = 0.0
    app.processEvents()
    check("B组·十股东单股·报告期管理可见且空闲可用",
          (_b1_page._view, _b1_page.btn_periods.isHidden(),
           _b1_page.btn_periods.isEnabled()), ("stock", False, True))
    check("B组·十股东·报告期管理 tooltip 含「报告期」「三视角」「不限于当前这只股」",
          ("报告期" in _b1_page.btn_periods.toolTip(),
           "三视角" in _b1_page.btn_periods.toolTip(),
           "不是只针对当前这只股票" in _b1_page.btn_periods.toolTip()),
          (True, True, True))
    _b1_page.btn_view_cross.click()
    app.processEvents()
    check("B组·十股东跨股·报告期管理仍可见且可用",
          (_b1_page._view, _b1_page.btn_periods.isHidden(),
           _b1_page.btn_periods.isEnabled()), ("cross", False, True))
    _b1_page.btn_view_multi.click()
    app.processEvents()
    check("B组·十股东多股·报告期管理仍可见且可用",
          (_b1_page._view, _b1_page.btn_periods.isHidden(),
           _b1_page.btn_periods.isEnabled()), ("multi", False, True))
    _b1_page.btn_view_stock.click()
    app.processEvents()
    _b1_page._busy = True
    _b1_page._sync_backfill_controls()
    check("B组·十股东单股·忙碌时报告期管理仍可见但禁用",
          (_b1_page._view, _b1_page.btn_periods.isHidden(),
           _b1_page.btn_periods.isEnabled()), ("stock", False, False))
    _b1_page._busy = False
    _b1_page._sync_backfill_controls()
    check("B组·十股东单股·忙碌结束恢复可用",
          (_b1_page.btn_periods.isHidden(), _b1_page.btn_periods.isEnabled()), (False, True))

    # ---- B1-7) 单股 row1 不溢出（确定性计算：可见项最小宽 + 间距 ≤ 面板内宽 1054）----
    # 为什么不直接读 row1.minimumSize()：未 show() 时 QHBoxLayout 把隐藏项与已隐藏项间的间距
    # 也计入（离屏实测 1232），show() 后才是 1044（隐藏项被跳过）。这里按同一规则手算，
    # 不依赖窗口是否显示：隐藏控件不计宽也不占间距，行尾弹簧（isEmpty）不计。
    _b1_row1 = _b1_page.panel.layout().itemAt(0).layout()
    _b1_row1_sum = 0
    _b1_row1_n = 0
    for _bi in range(_b1_row1.count()):
        _bit = _b1_row1.itemAt(_bi)
        _bw = _bit.widget()
        if _bw is not None:
            if _bw.isHidden():
                continue
            _b1_row1_n += 1
            _b1_row1_sum += _bw.minimumWidth()
        elif not _bit.isEmpty():          # 嵌套布局（视角三连 3×50 = 150）
            _b1_row1_n += 1
            _b1_row1_sum += _bit.minimumSize().width()
    _b1_row1_w = _b1_row1_sum + _b1_row1.spacing() * max(0, _b1_row1_n - 1)
    check("B组·单股 row1 行宽（间距 6 + cb_scope 84 + 9 项最小宽）≤ 面板内宽 1054",
          (_b1_row1_w <= 1054, _b1_row1_w, _b1_row1.spacing(), _b1_row1_n,
           _b1_page.cb_scope.minimumWidth()),
          (True, 1044, 6, 9, 84))

    _b1_dlg.deleteLater()
    _b1_page.deleteLater()
    app.processEvents()

    # ==== 11.10-B2) 报告期档案 B 组 B2：P1-9 研报要点 thesis + 标签统计/筛选；P1-5 待办 Tab ====
    # 独立临时库 + 显式 hosted_root；零新表（D1 只给 period_note 加 thesis 一列，新库进 SCHEMA、
    # 旧库 ALTER 补列）；全离线，不碰 data/rating.db / data/report_files。
    _b2_db = _tmp("selfcheck_periods_b2.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_b2_db + _ext):
            os.remove(_b2_db + _ext)
    _HStoreRoute(_b2_db).ensure_schema()
    top10_mod.Top10Store(_b2_db).ensure_schema()
    _b2_con = sqlite3.connect(_b2_db)
    _b2_con.executescript(
        "CREATE TABLE IF NOT EXISTS dim_stock ("
        "code TEXT PRIMARY KEY, name TEXT, exchange TEXT, first_seen TEXT, last_seen TEXT, "
        "active INTEGER DEFAULT 1, list_date TEXT, delist_date TEXT, list_status TEXT);"
        "DELETE FROM dim_stock; DELETE FROM dim_report_period; DELETE FROM holder_period_stat;"
        "DELETE FROM top10_period_stat; DELETE FROM holder_num_revision;"
    )
    for _c, _n, _e in (("600519", "贵州茅台", "SH"), ("000858", "五粮液", "SZ"),
                       ("000001", "平安银行", "SZ")):
        _b2_con.execute(
            "INSERT INTO dim_stock(code,name,exchange,active,list_status) VALUES (?,?,?,1,'L')",
            (_c, _n, _e))
    for _e, _k, _y, _dl in (
        ("2026-12-31", "FY", 2026, "2027-04-30"),
        ("2026-09-30", "Q3", 2026, "2026-10-31"),
        ("2026-06-30", "H1", 2026, "2026-08-31"),
        ("2024-12-31", "FY", 2024, "2025-04-30"),
        ("2024-09-30", "Q3", 2024, "2024-10-31"),
    ):
        _b2_con.execute(
            "INSERT INTO dim_report_period(end_date,kind,fiscal_year,deadline,created_at,note) "
            "VALUES (?,?,?,?,'2025-01-01 00:00:00','')", (_e, _k, _y, _dl))
    for _e, _raw in (("2026-09-30", 400), ("2026-06-30", 390),
                     ("2024-12-31", 380), ("2024-09-30", 370)):
        _b2_con.execute(
            "INSERT INTO holder_period_stat(end_date,fetched_at,run_id,pages,raw_rows,raw_codes,"
            "valid_codes,valid_shsz,bj_codes,null_codes,multi_codes,revised_codes,max_ann_date,"
            "state,frozen,new_after_freeze) VALUES (?,?,?,?,?,?,?,?,0,?,?,?,?,?,0,?)",
            (_e, "2026-10-29 10:00:00", 7, 3, _raw, 5, 5, 5, 1, 2, 1, "2026-10-28", "stable", 0))
    for _ds, _e in (("floatholders", "2026-09-30"), ("holders", "2026-09-30"),
                    ("floatholders", "2026-06-30"), ("floatholders", "2024-12-31")):
        _b2_con.execute(
            "INSERT INTO top10_period_stat(dataset,end_date,fetched_at,run_id,pages,raw_rows,"
            "raw_codes,shsz_codes,bj_codes,boards,multi_ann_codes,dup_name_codes,max_ann_date,"
            "complete,updated_at) VALUES (?,?,?,?,?,?,?,?,0,?,?,?,'2026-10-28',1,"
            "'2026-10-29 11:00:00')",
            (_ds, _e, "2026-10-29 11:00:00", 5, 9, 40, 4, 4, 4, 1, 0))
    _b2_con.commit()
    _b2_con.close()

    # ---- B2-11) 新库结构：period_note 带 thesis（memo 之后）；仍 3 表 5 索引 ----
    _b2_hosted = _tmp("selfcheck_report_files_hosted_b2")
    _b2_store = pa_mod.PeriodArchiveStore(
        _b2_db, now_fn=lambda: "2026-12-20 15:30:00", hosted_root=_b2_hosted
    )
    _b2_store.ensure_schema()
    _b2_con = sqlite3.connect(_b2_db)
    _b2_cols = [r[1] for r in _b2_con.execute("PRAGMA table_info(period_note)")]
    _b2_tabs_names = sorted(r[0] for r in _b2_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'period_%'"))
    _b2_idx_names = sorted(r[0] for r in _b2_con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name LIKE 'period_%' "
        "AND name NOT LIKE 'sqlite_autoindex%'"))
    _b2_con.close()
    check("B组·B2·新库 period_note 列序（thesis 在 memo 之后）", _b2_cols,
          ["ts_code", "end_date", "conclusion", "tags", "memo", "thesis",
           "created_at", "updated_at"])
    check("B组·B2·零新表/零新索引（period_% 共 6 表 10 索引：B2 自身不加表；period_item_log/period_memo/period_eval_item 分属 B3/C3/阶段二）",
          (_b2_tabs_names, _b2_idx_names),
          (["period_eval_item", "period_file", "period_item_log", "period_link", "period_memo", "period_note"],
           ["idx_eval_item_pool", "idx_eval_item_stock", "idx_eval_item_veto",
            "idx_period_file_archive", "idx_period_file_sha", "idx_period_link_archive",
            "idx_period_log_code", "idx_period_log_end",
            "uq_period_file_path", "uq_period_link_url"]))

    # ---- B2-1) D1 旧库迁移：无 thesis 的 period_note → ensure_schema 幂等 ALTER 补列 ----
    _b2_leg = _tmp("selfcheck_periods_b2_legacy.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_b2_leg + _ext):
            os.remove(_b2_leg + _ext)
    _b2_leg_con = sqlite3.connect(_b2_leg)
    _b2_leg_con.executescript(
        pa_mod.SCHEMA.replace("    thesis     TEXT NOT NULL DEFAULT '',\n", ""))
    _b2_leg_con.execute(
        "INSERT INTO period_note(ts_code, end_date, conclusion, tags, memo, created_at, updated_at) "
        "VALUES ('600519','2026-09-30','ok','已读','旧备注','2026-10-01 09:00:00','2026-10-02 10:00:00')"
    )
    _b2_leg_con.commit()
    _b2_leg_cols0 = [r[1] for r in _b2_leg_con.execute("PRAGMA table_info(period_note)")]
    _b2_leg_con.close()
    check("B组·B2·D1 旧库迁移·夹具 period_note 无 thesis 列",
          ("thesis" in _b2_leg_cols0, _b2_leg_cols0),
          (False, ["ts_code", "end_date", "conclusion", "tags", "memo", "created_at", "updated_at"]))
    _b2_leg_store = pa_mod.PeriodArchiveStore(
        _b2_leg, now_fn=lambda: "2026-12-20 15:30:00",
        hosted_root=_tmp("selfcheck_report_files_hosted_b2_legacy"))
    _b2_leg_store.ensure_schema()
    _b2_leg_con = sqlite3.connect(_b2_leg)
    _b2_leg_cols1 = [r[1] for r in _b2_leg_con.execute("PRAGMA table_info(period_note)")]
    _b2_leg_con.close()
    check("B组·B2·D1 旧库迁移·ensure_schema 以 ALTER 补 thesis（旧库加在列序末尾）",
          _b2_leg_cols1,
          ["ts_code", "end_date", "conclusion", "tags", "memo", "created_at", "updated_at",
           "thesis"])
    _b2_leg_det = _b2_leg_store.archive("600519", "2026-09-30")
    _b2_leg_stat = _b2_leg_store.tag_stats()
    check("B组·B2·D1 旧库迁移·旧行回读 thesis=='' 且原字段/统计可用",
          (None if _b2_leg_det is None else (
              _b2_leg_det.thesis, _b2_leg_det.memo, _b2_leg_det.tags, _b2_leg_det.conclusion),
           [(s.tag, s.count, s.periods, s.last_at) for s in _b2_leg_stat]),
          (("", "旧备注", ["已读"], "ok"),
           [("已读", 1, ("2026-09-30",), "2026-10-02 10:00:00")]))
    _b2_leg_store.ensure_schema()
    _b2_leg_store2 = pa_mod.PeriodArchiveStore(
        _b2_leg, now_fn=lambda: "2026-12-20 15:30:00",
        hosted_root=_tmp("selfcheck_report_files_hosted_b2_legacy2"))
    _b2_leg_store2.ensure_schema()
    _b2_leg_con = sqlite3.connect(_b2_leg)
    _b2_leg_cols2 = [r[1] for r in _b2_leg_con.execute("PRAGMA table_info(period_note)")]
    _b2_leg_n = _b2_leg_con.execute("SELECT COUNT(*) FROM period_note").fetchone()[0]
    _b2_leg_con.close()
    check("B组·B2·D1 旧库迁移·幂等（再跑 / 新实例 ensure 不抛、列不加倍、旧行仍在）",
          (_b2_leg_cols2, _b2_leg_n), (_b2_leg_cols1, 1))

    # ---- B2-2) thesis 三态读写（草稿用 000001/2024-09-30，用完删除不留痕） ----
    _b2_dir = _tmp("selfcheck_periods_b2_files")
    os.makedirs(_b2_dir, exist_ok=True)
    _b2_f1 = os.path.join(_b2_dir, "茅台2026三季报.pdf")
    with open(_b2_f1, "wb") as _fh:
        _fh.write(b"%PDF-1.4" * 100)

    def _b2_err(**kw):
        try:
            _b2_store.save_archive("000001", "2024-09-30", **kw)
        except pa_mod.PeriodArchiveError as exc:
            return str(exc)
        return ""

    _b2_r1 = _b2_store.save_archive("000001", "2024-09-30", conclusion="ok", thesis="  第一版要点  ")
    _b2_d1 = _b2_store.archive("000001", "2024-09-30")
    check("B组·B2·save_archive(thesis=…) 落库并 strip 回读（archive 与 archives 均带）",
          (_b2_r1.created, _b2_d1.thesis, _b2_store.archives("2024-09-30")[0].thesis),
          (True, "第一版要点", "第一版要点"))
    _b2_store.save_archive("000001", "2024-09-30", conclusion="ok", memo="补备注")
    _b2_keep = _b2_store.archive("000001", "2024-09-30")
    _b2_store.save_archive("000001", "2024-09-30", conclusion="ok", memo="补备注", thesis="第二版要点")
    _b2_v2 = _b2_store.archive("000001", "2024-09-30").thesis
    _b2_store.save_archive("000001", "2024-09-30", conclusion="ok", memo="补备注", thesis="")
    _b2_cleared = _b2_store.archive("000001", "2024-09-30")
    check("B组·B2·thesis 三态：None 保留旧值 / 覆盖 / 空串清空",
          (_b2_keep.thesis, _b2_keep.memo, _b2_v2, _b2_cleared.thesis, _b2_cleared.memo),
          ("第一版要点", "补备注", "第二版要点", "", "补备注"))
    _b2_del_scratch = _b2_store.delete_archive("000001", "2024-09-30")
    check("B组·B2·草稿档案删除（回 None；B2 不写留痕）",
          (_b2_del_scratch.total, _b2_store.archive("000001", "2024-09-30")), (1, None))
    check("B组·B2·thesis 1001 字 → PeriodArchiveError 文案且不落库",
          (_b2_err(thesis="字" * 1001), _b2_store.archive("000001", "2024-09-30")),
          ("研报要点过长（≤1000 字）", None))
    check("B组·B2·clean_thesis 边界（strip / 1000 通过 / 1001 报错 / None→''）",
          (pa_mod.clean_thesis("  a  "), len(pa_mod.clean_thesis("字" * 1000)),
           pa_mod.clean_thesis(None), _pa_err(lambda: pa_mod.clean_thesis("字" * 1001))),
          ("a", 1000, "", "研报要点过长（≤1000 字）"))

    # ---- B2-3) 只填 thesis 可保存；空白 thesis 不可单独保存（空档案文案保持原样） ----
    check("B组·B2·空白 thesis 不可单独保存（空档案提示文案保持 P0 原文）",
          _b2_err(thesis="   "),
          "空档案不保存（至少填结论 / 标签 / 备注 / 文件 / 链接 之一）")
    _b2_r_only = _b2_store.save_archive("000001", "2026-09-30", thesis="只填研报要点也能保存")
    _b2_d_only = _b2_store.archive("000001", "2026-09-30")
    check("B组·B2·只填研报要点（结论未核 / 无标签 / 无备注 / 无文件 / 无链接）可保存",
          (_b2_r_only.created, _b2_d_only.conclusion, _b2_d_only.tags, _b2_d_only.memo,
           _b2_d_only.thesis, len(_b2_d_only.files), len(_b2_d_only.links)),
          (True, "unchecked", [], "", "只填研报要点也能保存", 0, 0))

    # ---- 夹具播种：600519（齐备 + 文件/链接 + 标签含 aXb）、000858（仅备注 + 含 %/_ 标签）----
    _b2_store.save_archive(
        "600519", "2026-09-30", conclusion="ok", tags=["已读", "关键期", "aXb"],
        memo="三季报已核对", thesis="目标价 2000 元，护城河稳固",
        files=[{"path": _b2_f1}],
        links=[{"url": "https://static.cninfo.com.cn/a/1.PDF", "link_type": "cninfo"}],
    )
    _b2_store.save_archive(
        "000858", "2026-09-30", conclusion="doubt", tags=["待读", "100%", "a_b"],
        memo="仅备注无附件",
    )

    # ---- B2-4) keyword 搜 thesis / summary_flat 回退 / _ARCHIVE_SORT["memo"] ----
    check("B组·B2·archives(keyword) 命中 thesis 关键词（仅命中对应档案）",
          ([a.ts_code for a in _b2_store.archives("2026-09-30", keyword="目标价")],
           [a.ts_code for a in _b2_store.archives("2026-09-30", keyword="研报要点")],
           [a.ts_code for a in _b2_store.archives("2026-09-30", keyword="护城河")]),
          (["600519"], ["000001"], ["600519"]))
    _b2_row_memo = pa_mod.ArchiveRow("600519", memo="备注  优先", thesis="目标价 2000 元")
    _b2_row_th = pa_mod.ArchiveRow("000001", thesis="  目标价 2000 元\n  护城河  ")
    _b2_row_long = pa_mod.ArchiveRow("000001", thesis="字" * 80)
    _b2_row_60 = pa_mod.ArchiveRow("000001", thesis="a" * 60)
    _b2_row_none = pa_mod.ArchiveRow("000001")
    check("B组·B2·summary_flat 回退（memo 优先 / 单行要点：前缀 / >60 截断加 … / 恰 60 不加 / 空 → ''）",
          (_b2_row_memo.summary_flat, _b2_row_th.summary_flat,
           _b2_row_long.summary_flat, _b2_row_60.summary_flat, _b2_row_none.summary_flat),
          ("备注 优先", "要点：目标价 2000 元 护城河",
           "要点：" + "字" * 60 + "…", "要点：" + "a" * 60, ""))
    check("B组·B2·_ARCHIVE_SORT['memo'] 使用 summary_flat（memo 空回退要点）",
          (periods_page_mod._ARCHIVE_SORT["memo"](_b2_row_th),
           periods_page_mod._ARCHIVE_SORT["memo"](_b2_row_none)),
          ("要点：目标价 2000 元 护城河", ""))

    # ---- B2-6) tag_stats / archives(tag) 精确匹配 ----
    _b2_stats = _b2_store.tag_stats()
    check("B组·B2·tag_stats 排序（count↓、同数 tag↑）与 count/periods/last_at",
          [(s.tag, s.count, s.periods, s.last_at) for s in _b2_stats],
          [("100%", 1, ("2026-09-30",), "2026-12-20 15:30:00"),
           ("aXb", 1, ("2026-09-30",), "2026-12-20 15:30:00"),
           ("a_b", 1, ("2026-09-30",), "2026-12-20 15:30:00"),
           ("关键期", 1, ("2026-09-30",), "2026-12-20 15:30:00"),
           ("已读", 1, ("2026-09-30",), "2026-12-20 15:30:00"),
           ("待读", 1, ("2026-09-30",), "2026-12-20 15:30:00")])
    check("B组·B2·tag_stats(end_date) 指定期次 / 其它期为空 / 非法期次报错",
          ([(s.tag, s.count) for s in _b2_store.tag_stats("2026-09-30")],
           _b2_store.tag_stats("2026-06-30"),
           _pa_err(lambda: _b2_store.tag_stats("2026/13/40"))),
          ([("100%", 1), ("aXb", 1), ("a_b", 1), ("关键期", 1), ("已读", 1), ("待读", 1)],
           [], "报告期格式无效：'2026/13/40'"))
    check("B组·B2·archives(tag='待读') 只回含该标签档案",
          [a.ts_code for a in _b2_store.archives("2026-09-30", tag="待读")], ["000858"])
    check("B组·B2·archives(tag) 精确匹配：含 % 的 100% 命中、100 不命中",
          ([a.ts_code for a in _b2_store.archives("2026-09-30", tag="100%")],
           [a.ts_code for a in _b2_store.archives("2026-09-30", tag="100")]),
          (["000858"], []))
    check("B组·B2·archives(tag) 精确匹配：含 _ 的 a_b 不误匹配 aXb",
          ([a.ts_code for a in _b2_store.archives("2026-09-30", tag="a_b")],
           [a.ts_code for a in _b2_store.archives("2026-09-30", tag="aXb")]),
          (["000858"], ["600519"]))
    check("B组·B2·archives(tag='') 与旧签名逐字一致；tag 与 keyword/ts_code 取交集（AND）",
          ([a.ts_code for a in _b2_store.archives("2026-09-30")],
           [a.ts_code for a in _b2_store.archives("2026-09-30", tag="")],
           [a.ts_code for a in _b2_store.archives("2026-09-30", tag="待读", keyword="五粮液")],
           [a.ts_code for a in _b2_store.archives("2026-09-30", tag="待读", ts_code="600519")],
           [a.ts_code for a in _b2_store.archives("2026-09-30", tag="待读", ts_code="000858")]),
          (["000001", "000858", "600519"], ["000001", "000858", "600519"],
           ["000858"], [], ["000858"]))

    # ---- B2-9) todo_scan / todo_of / deadline_text / TodoRow（docs/45 §2.1.4 口径） ----
    _b2_scan = _b2_store.todo_scan()
    check("B组·B2·todo_scan 只回出现过档案的期次（2026-09-30：待补附件 2 / 待核对 1）",
          [(r.end_date, r.fill_items, r.no_file, r.unchecked) for r in _b2_scan],
          [("2026-09-30", (), 2, 1)])
    _b2_ov = {o.end_date: o for o in _b2_store.overview()}
    _b2_agg = {r.end_date: r for r in _b2_scan}
    _b2_td = {e: pa_mod.todo_of(ov, _b2_agg.get(e)) for e, ov in _b2_ov.items()}
    check("B组·B2·todo_of·2026-09-30 待补附件 2 / 待核对 1 / 无待回填（total=3）",
          (_b2_td["2026-09-30"].fill_items, _b2_td["2026-09-30"].no_file,
           _b2_td["2026-09-30"].unchecked, _b2_td["2026-09-30"].total,
           _b2_td["2026-09-30"].has_todo, _b2_td["2026-09-30"].parts_text()),
          ((), 2, 1, 3, True, "待回填 0 · 待补附件 2 · 待核对 1"))
    check("B组·B2·todo_of·2026-06-30 待回填 1（十大股东未回填）/ 2024-12-31 待回填 1（窗口内第 8 期）",
          (_b2_td["2026-06-30"].fill_items, _b2_td["2026-06-30"].total,
           _b2_td["2024-12-31"].fill_items, _b2_td["2024-12-31"].total),
          (("十大股东未回填",), 1, ("十大股东未回填",), 1))
    check("B组·B2·todo_of·2024-09-30 窗口外=0 / 2026-12-31 未到期无档案=0",
          (_b2_td["2024-09-30"].has_todo, _b2_td["2024-09-30"].total,
           _b2_td["2026-12-31"].has_todo, _b2_td["2026-12-31"].total),
          (False, 0, False, 0))
    _b2_ov_c = pa_mod.PeriodOverview(
        end_date="2026-09-30", kind_label="三季报", deadline="2026-10-31",
        today="2026-12-20", holder=pa_mod.HolderStat("2026-09-30", raw_rows=10, state="collecting"))
    _b2_td_c = pa_mod.todo_of(_b2_ov_c, (2, 1))
    _b2_ov_c0 = pa_mod.PeriodOverview(
        end_date="2026-09-30", today="2026-12-20",
        holder=pa_mod.HolderStat("2026-09-30", raw_rows=0, state="collecting"))
    check("B组·B2·todo_of·collecting 且 raw_rows>0 追加「股东户数采集中」（二元组 agg）；raw_rows==0 不追加",
          (_b2_td_c.fill_items, _b2_td_c.no_file, _b2_td_c.unchecked, _b2_td_c.total,
           _b2_td_c.parts_text(), pa_mod.todo_of(_b2_ov_c0).fill_items),
          (("股东户数采集中",), 2, 1, 4, "待回填 1 · 待补附件 2 · 待核对 1",
           ("股东户数未拉取",)))
    _b2_td_obj = pa_mod.todo_of(_b2_ov_c0, pa_mod.TodoRow("2026-09-30", no_file=3, unchecked=4))
    check("B组·B2·todo_of·agg 为 TodoRow 取属性 / None 视 0；TodoRow total/has_todo/parts_text",
          (_b2_td_obj.no_file, _b2_td_obj.unchecked, pa_mod.todo_of(_b2_ov_c0).no_file,
           pa_mod.todo_of(_b2_ov_c0).unchecked,
           pa_mod.TodoRow("2026-09-30", ("a", "b"), 2, 3).total,
           pa_mod.TodoRow("2026-09-30", ("a", "b"), 2, 3).parts_text(),
           pa_mod.TodoRow("x").total, pa_mod.TodoRow("x").has_todo),
          (3, 4, 0, 0, 7, "待回填 2 · 待补附件 2 · 待核对 3", 0, False))
    check("B组·B2·deadline_text 四档（已过 / 今日 / ≤7 天 / >7 天 / 空 / 非法）",
          (pa_mod.deadline_text("2026-12-20", "2026-12-17"),
           pa_mod.deadline_text("2026-12-20", "2026-12-20"),
           pa_mod.deadline_text("2026-12-20", "2026-12-26"),
           pa_mod.deadline_text("2026-12-20", "2026-12-27"),
           pa_mod.deadline_text("2026-12-20", "2026-12-28"),
           pa_mod.deadline_text("2026-12-20", ""),
           pa_mod.deadline_text("", "2026-12-20"),
           pa_mod.deadline_text("2026-12-20", "2026/13/40")),
          ("已过法定截止 3 天", "今日法定截止", "距法定截止 6 天", "距法定截止 7 天",
           "", "", "", ""))

    # ---- B2-10) 页面「待办」Tab：结构 / 汇总 / 着色 / tooltip / 双击跳转 / 筛选 / 错误态 ----
    _b2_page = periods_page_mod.PeriodsPage(store=_b2_store)
    app.processEvents()
    check("B组·B2·页面·右栏 5 个 Tab（B3 追加第 5 个「操作留痕」），前 4 个不变",
          (_b2_page.tabs.count(),
           [_b2_page.tabs.tabText(i) for i in range(_b2_page.tabs.count())]),
          (5, ["股票档案", "数据集覆盖", "修订日志", "待办", "操作留痕"]))
    check("B组·B2·页面·默认选中 2026-09-30；无筛选时 status_payload 逐字不变",
          (_b2_page._selected_end, _b2_page._selected_code, _b2_page.period_model.rowCount(),
           _b2_page.status_payload()),
          ("2026-09-30", "000001", 5,
           {"label": "报告期", "snap_at": "", "rows": 5, "hits": 5, "criteria": "", "unit": "期"}))
    check("B组·B2·页面·初始提示/摘要条/页脚保持原样（B2 未动被锁定文案）",
          (_b2_page.lb_hint.text(), _b2_page.lb_summary.text(),
           _b2_page.lb_footer.text() == periods_page_mod.FOOTER_TEXT),
          ("已读取 5 期 · 有档案 1 期 · 本期档案 3 只",
           "2026-09-30 · 三季报 · 法定截止 2026-10-31 · 户数 稳定 · 十流 全市场 · 十股 全市场",
           True))
    _b2_todo_txt = [
        [_b2_page.todo_model.data(_b2_page.todo_model.index(r, c)) for c in range(6)]
        for r in range(_b2_page.todo_model.rowCount())
    ]
    check("B组·B2·待办 Tab·3 行（2026-09-30 / 2026-06-30 / 2024-12-31，按 end_date 降序）",
          _b2_todo_txt,
          [["2026-09-30", "三季报", "—", "2", "1", "已过法定截止 50 天"],
           ["2026-06-30", "半年报", "十大股东未回填", "—", "—", "已过法定截止 111 天"],
           ["2024-12-31", "年报", "十大股东未回填", "—", "—", "已过法定截止 599 天"]])
    check("B组·B2·待办 Tab·汇总文案（待办 3 期 · 待回填 2 · 待补附件 2 · 待核对 1）",
          (_b2_page.lb_todo_info.objectName(), _b2_page.lb_todo_info.text()),
          ("hint", "待办 3 期 · 待回填 2 · 待补附件 2 · 待核对 1"))

    def _b2_fg(model, r):
        out = []
        for c in range(model.columnCount()):
            color = model.data(model.index(r, c), Qt.ForegroundRole)
            out.append(color.name() if color is not None else None)
        return out

    check("B组·B2·待办 Tab·琥珀 #b06000（待回填/非零计数/已过期限）与 — 灰（#9aa0a6）",
          (_b2_fg(_b2_page.todo_model, 0), _b2_fg(_b2_page.todo_model, 1)),
          ([None, None, "#9aa0a6", "#b06000", "#b06000", "#b06000"],
           [None, None, "#b06000", "#9aa0a6", "#9aa0a6", "#b06000"]))
    check("B组·B2·待办 Tab·tooltip（逐项来源 / 待补附件口径 / 待核对口径 / 法定截止与期限）",
          (_b2_page.todo_model.data(_b2_page.todo_model.index(0, 2), Qt.ToolTipRole),
           _b2_page.todo_model.data(_b2_page.todo_model.index(1, 2), Qt.ToolTipRole),
           _b2_page.todo_model.data(_b2_page.todo_model.index(0, 3), Qt.ToolTipRole),
           _b2_page.todo_model.data(_b2_page.todo_model.index(0, 4), Qt.ToolTipRole),
           _b2_page.todo_model.data(_b2_page.todo_model.index(0, 5), Qt.ToolTipRole)),
          (None, "逐项：十大股东未回填（来自 holder_period_stat / top10_period_stat）",
           "有档案但未挂任何文件（链接不计）的只数", "核对结论 = 未核 的只数",
           "法定截止 2026-10-31 · 已过法定截止 50 天"))
    check("B组·B2·档案表·备注列回退显示「要点：…」（000001 仅要点行）",
          (_b2_page.archive_model.rowCount(),
           _b2_page.archive_model.data(_b2_page.archive_model.index(0, 5))),
          (3, "要点：只填研报要点也能保存"))
    check("B组·B2·档案表·备注列 tooltip 追加「研报要点：…」（空则（无研报要点））",
          (_b2_page.archive_model.data(_b2_page.archive_model.index(0, 5), Qt.ToolTipRole),
           _b2_page.archive_model.data(_b2_page.archive_model.index(1, 5), Qt.ToolTipRole),
           _b2_page.archive_model.data(_b2_page.archive_model.index(2, 5), Qt.ToolTipRole)),
          ("（无备注）\n研报要点：只填研报要点也能保存",
           "仅备注无附件\n研报要点：（无研报要点）",
           "三季报已核对\n研报要点：目标价 2000 元，护城河稳固"))
    _b2_page.tabs.setCurrentIndex(3)
    _b2_page._on_todo_double_clicked(_b2_page.todo_model.index(1, 0))
    check("B组·B2·待办 Tab·双击行 → 选中该期 + 跳回「股票档案」Tab(0)；待办行仍 3（与选中哪期无关）",
          (_b2_page._selected_end, _b2_page.tabs.currentIndex(),
           _b2_page.lb_summary.text(), _b2_page.todo_model.rowCount()),
          ("2026-06-30", 0,
           "2026-06-30 · 半年报 · 法定截止 2026-08-31 · 户数 稳定 · 十流 全市场 · 十股 未填 · "
           "待补：十大股东未回填", 3))
    _b2_page.select_period("2026-09-30")
    _b2_page.cb_year.setCurrentIndex(_b2_page.cb_year.findData("2024"))
    check("B组·B2·待办 Tab·筛年份 2024 → 只余 2024-12-31 一行且汇总随之",
          (_b2_page.todo_model.rowCount(),
           [_b2_page.todo_model.data(_b2_page.todo_model.index(0, c)) for c in range(6)],
           _b2_page.lb_todo_info.text()),
          (1, ["2024-12-31", "年报", "十大股东未回填", "—", "—", "已过法定截止 599 天"],
           "待办 1 期 · 待回填 1 · 待补附件 0 · 待核对 0"))
    _b2_page.cb_kind.setCurrentIndex(_b2_page.cb_kind.findData("Q3"))
    check("B组·B2·待办 Tab·2024+三季报 无待办 → 空态文案",
          (_b2_page.todo_model.rowCount(), _b2_page.lb_todo_info.text()),
          (0, "暂无待办 · 当前筛选范围内到期期次均已齐备"))
    _b2_page.cb_kind.setCurrentIndex(_b2_page.cb_kind.findData("Q1"))
    check("B组·B2·待办 Tab·无匹配期次（_view_periods 为空）→ 同右栏空态文案、0 行",
          (_b2_page._view_periods, _b2_page.todo_model.rowCount(),
           _b2_page.lb_todo_info.objectName(), _b2_page.lb_todo_info.text()),
          ([], 0, "hint", "请先在左侧选择一个报告期"))
    _b2_page.cb_kind.setCurrentIndex(_b2_page.cb_kind.findData(""))
    _b2_page.cb_year.setCurrentIndex(_b2_page.cb_year.findData(""))
    check("B组·B2·待办 Tab·筛选复位恢复 5 期 / 3 待办行",
          (_b2_page.period_model.rowCount(), _b2_page.todo_model.rowCount()), (5, 3))

    # ---- B2-10) todo_scan 抛异常 → 错误态、整页不炸；恢复后 reload 重建 ----
    _b2_orig_scan = _b2_store.todo_scan

    def _b2_boom_scan():
        raise RuntimeError("simulated todo_scan failure")

    _b2_store.todo_scan = _b2_boom_scan
    try:
        _b2_page.reload(keep_end="2026-09-30", hint=False)
        _b2_err_state = (_b2_page._todo_error, _b2_page.lb_todo_info.objectName(),
                         _b2_page.lb_todo_info.text(), _b2_page.todo_model.rowCount(),
                         _b2_page.period_model.rowCount())
    finally:
        _b2_store.todo_scan = _b2_orig_scan
    check("B组·B2·todo_scan 抛异常 → 待办 Tab errorHint 错误态且期次表仍 5 行",
          _b2_err_state,
          (True, "errorHint", "待办统计读取失败 · 点【刷新】重试", 0, 5))
    _b2_page.reload(keep_end="2026-09-30", hint=False)
    check("B组·B2·todo_scan 恢复后 reload 清错误态并重建 3 行待办",
          (_b2_page._todo_error, _b2_page.lb_todo_info.objectName(),
           _b2_page.lb_todo_info.text(), _b2_page.todo_model.rowCount()),
          (False, "hint", "待办 3 期 · 待回填 2 · 待补附件 2 · 待核对 1", 3))

    # ---- B2-7) 标签下拉 cb_tag：选项 / tooltip / 双筛 / criteria / 与搜索·股票 AND ----
    check("B组·B2·标签下拉·选项「全部」+ {tag}（n）按统计顺序",
          [_b2_page.cb_tag.itemText(i) for i in range(_b2_page.cb_tag.count())],
          ["全部", "100%（1）", "aXb（1）", "a_b（1）", "关键期（1）", "已读（1）", "待读（1）"])
    check("B组·B2·标签下拉·项 tooltip「全量 n 只 · 涉及 k 期 · 最近 MM-DD HH:MM」",
          (_b2_page.cb_tag.itemData(0, Qt.ToolTipRole),
           _b2_page.cb_tag.itemData(_b2_page.cb_tag.findData("待读"), Qt.ToolTipRole)),
          ("不按标签筛选（显示全部期次与档案）",
           "全量 1 只 · 涉及 1 期 · 最近 12-20 15:30"))
    _b2_page.cb_tag.setCurrentIndex(_b2_page.cb_tag.findData("待读"))
    check("B组·B2·标签筛选·左表只留含该标签档案的期次 + criteria 追加「标签 待读」",
          ([o.end_date for o in _b2_page._view_periods], _b2_page.period_model.rowCount(),
           _b2_page._tag_filter, _b2_page._criteria_label(),
           _b2_page.status_payload()["criteria"], _b2_page.status_payload()["hits"]),
          (["2026-09-30"], 1, "待读", "标签 待读", "标签 待读", 1))
    check("B组·B2·标签筛选·右栏档案表只列含该标签档案（空态清空）",
          ([a.ts_code for a in _b2_page._archives], _b2_page._selected_end,
           _b2_page._selected_code, _b2_page.archive_table.empty_text),
          (["000858"], "2026-09-30", "000858", ""))
    _b2_page.ed_search.setText("茅台")
    _b2_search_miss = (_b2_page.archive_model.rowCount(), _b2_page.archive_table.empty_text)
    _b2_page.ed_search.setText("五粮液")
    _b2_search_hit = [a.ts_code for a in _b2_page._archives]
    check("B组·B2·标签筛选·与搜索 AND（茅台 → 0 行且 keyword 空态优先；五粮液 → 000858）",
          (_b2_search_miss, _b2_search_hit), ((0, "无匹配档案 · 清空搜索词"), ["000858"]))
    _b2_page.ed_search.setText("")
    _b2_page.ed_stock.setText("600519")
    check("B组·B2·标签筛选·与股票筛选 AND（600519 无「待读」档案 → 换标签空态文案）",
          ([o.end_date for o in _b2_page._view_periods],
           [a.ts_code for a in _b2_page._archives],
           _b2_page.archive_table.empty_text, _b2_page._criteria_label(),
           _b2_page.status_payload()["criteria"]),
          (["2026-09-30"], [], "本期无「待读」标签的档案 · 清空标签筛选或换期",
           "股票 600519 · 标签 待读", "股票 600519 · 标签 待读"))
    _b2_page.ed_stock.setText("")
    _b2_page.cb_tag.setCurrentIndex(_b2_page.cb_tag.findData(""))
    check("B组·B2·标签筛选·切回「全部」恢复 5 期 / 3 档案 / criteria 与 _tag_periods 清空",
          ([o.end_date for o in _b2_page._view_periods],
           sorted(a.ts_code for a in _b2_page._archives),
           _b2_page._criteria_label(), _b2_page.status_payload()["criteria"],
           _b2_page._tag_periods),
          (["2026-12-31", "2026-09-30", "2026-06-30", "2024-12-31", "2024-09-30"],
           ["000001", "000858", "600519"], "", "", set()))

    # ---- B2-8) 保存新标签后 reload：cb_tag 出现新选项、计数 +1、跨期聚合 ----
    _b2_store.save_archive("600519", "2026-06-30", conclusion="ok", tags=["已读", "新标签"])
    _b2_store.save_archive("000858", "2026-06-30", conclusion="doubt", tags=["待读"])
    _b2_page.reload(keep_end="2026-09-30", hint=False)
    check("B组·B2·保存新标签后 reload：cb_tag 出现「新标签（1）」、已读（2）、待读（2）",
          (_b2_page.cb_tag.findData("新标签") >= 0,
           [_b2_page.cb_tag.itemText(_b2_page.cb_tag.findData(t))
            for t in ("新标签", "已读", "待读")]),
          (True, ["新标签（1）", "已读（2）", "待读（2）"]))
    check("B组·B2·tag_stats 跨期聚合：count 2 / periods 去重降序 / 新标签 1 期",
          [(s.tag, s.count, s.periods) for s in _b2_store.tag_stats()
           if s.tag in {"已读", "待读", "新标签"}],
          [("已读", 2, ("2026-09-30", "2026-06-30")),
           ("待读", 2, ("2026-09-30", "2026-06-30")),
           ("新标签", 1, ("2026-06-30",))])
    _b2_page.cb_tag.setCurrentIndex(_b2_page.cb_tag.findData("已读"))
    check("B组·B2·标签筛选·跨期：已读 命中 2 期（左表）+ 右栏只列 600519",
          ([o.end_date for o in _b2_page._view_periods], _b2_page.period_model.rowCount(),
           [a.ts_code for a in _b2_page._archives], _b2_page._criteria_label()),
          (["2026-09-30", "2026-06-30"], 2, ["600519"], "标签 已读"))
    _b2_page.reload(keep_end="2026-09-30", hint=False)
    check("B组·B2·reload 保留当前标签选中（已读）与筛选结果",
          (_b2_page.cb_tag.currentData(), _b2_page._tag_filter,
           [o.end_date for o in _b2_page._view_periods]),
          ("已读", "已读", ["2026-09-30", "2026-06-30"]))
    _b2_page.cb_tag.setCurrentIndex(_b2_page.cb_tag.findData("新标签"))
    _b2_store.delete_archive("600519", "2026-06-30")
    _b2_page.reload(keep_end="2026-09-30", hint=False)
    check("B组·B2·选中标签被删光后 reload → 回「全部」并清 _tag_filter",
          (_b2_page.cb_tag.currentData(), _b2_page.cb_tag.currentText(),
           _b2_page._tag_filter, _b2_page.period_model.rowCount()),
          ("", "全部", "", 5))

    # ---- B2-2/B2-3) 弹窗研报要点区：默认值 / 计数 / 截断 / 载入 / dirty / 保存 ----
    _b2_dlg0 = pa_dlg_mod.ArchiveDialog(_b2_store, "2026-09-30", stocks=_b2_store.stocks())
    app.processEvents()
    check("B组·B2·弹窗·研报要点区（标签 / 计数 0/1000 / placeholder / 78px）且尺寸 880×700",
          (_b2_dlg0.lb_thesis.text(), _b2_dlg0.lb_thesis.objectName(),
           _b2_dlg0.lb_thesis_count.text(), _b2_dlg0.lb_thesis_count.objectName(),
           _b2_dlg0.ed_thesis.placeholderText(),
           _b2_dlg0.ed_thesis.minimumHeight(), _b2_dlg0.ed_thesis.maximumHeight(),
           _b2_dlg0.width(), _b2_dlg0.height()),
          ("研报要点", "fieldLabel", "0/1000", "hint",
           "研报核心观点 / 投资逻辑 / 目标价依据（≤1000 字）", 78, 78, 880, 700))
    _b2_dlg0.ed_thesis.setPlainText("目标价 2000 元")
    check("B组·B2·弹窗·输入要点更新计数 10/1000 并变脏（_state_key 含 ed_thesis）",
          (_b2_dlg0.lb_thesis_count.text(), _b2_dlg0.is_dirty()),
          ("10/1000", True))
    _b2_dlg0.ed_thesis.setPlainText("字" * 1005)
    check("B组·B2·弹窗·要点超 1000 字截断 + #warnHint + 计数 1000/1000",
          (len(_b2_dlg0.ed_thesis.toPlainText()), _b2_dlg0.lb_thesis_count.text(),
           _b2_dlg0.lb_hint.objectName(), _b2_dlg0.lb_hint.text()),
          (1000, "1000/1000", "warnHint", "研报要点最多 1000 字（超出部分已截断）"))
    _b2_dlg1 = pa_dlg_mod.ArchiveDialog(
        _b2_store, "2026-09-30", ts_code="600519", stocks=_b2_store.stocks())
    app.processEvents()
    _b2_loaded = (_b2_dlg1.ed_thesis.toPlainText(), _b2_dlg1.lb_thesis_count.text(),
                  _b2_dlg1.is_dirty())
    _b2_dlg1.ed_thesis.setPlainText("上调至 2500 元")
    _b2_dirty_on = _b2_dlg1.is_dirty()
    _b2_dlg1.ed_thesis.setPlainText("目标价 2000 元，护城河稳固")
    check("B组·B2·弹窗·载入已有档案回填要点 16/1000 且不脏；只改要点变脏、改回不脏",
          (_b2_loaded, _b2_dirty_on, _b2_dlg1.is_dirty()),
          (("目标价 2000 元，护城河稳固", "16/1000", False), True, False))
    _b2_dlg1.ed_thesis.setPlainText("上调至 2500 元")
    _b2_dlg1_saved = _b2_dlg1.save()
    check("B组·B2·弹窗·保存把 thesis 传给 save_archive 并落库（计数保 10/1000、不脏）",
          (_b2_dlg1_saved, _b2_dlg1.saved, _b2_store.archive("600519", "2026-09-30").thesis,
           _b2_dlg1.lb_thesis_count.text(), _b2_dlg1.is_dirty()),
          (True, True, "上调至 2500 元", "10/1000", False))
    _b2_dlg2 = pa_dlg_mod.ArchiveDialog(_b2_store, "2026-06-30", stocks=_b2_store.stocks())
    _b2_dlg2.select_stock("000001")
    _b2_dlg2.ed_thesis.setPlainText("只有一段研报要点")
    _b2_only_saved = _b2_dlg2.save()
    _b2_only_det = _b2_store.archive("000001", "2026-06-30")
    check("B组·B2·弹窗·只填研报要点可保存（结论未核 / 无标签 / 无文件 / 无链接）",
          (_b2_only_saved, _b2_only_det is not None,
           None if _b2_only_det is None else (
               _b2_only_det.thesis, _b2_only_det.conclusion, _b2_only_det.tags,
               len(_b2_only_det.files), len(_b2_only_det.links))),
          (True, True, ("只有一段研报要点", "unchecked", [], 0, 0)))
    _b2_dlg3 = pa_dlg_mod.ArchiveDialog(_b2_store, "2024-09-30", stocks=_b2_store.stocks())
    _b2_dlg3.select_stock("000001")
    check("B组·B2·弹窗·要点为空仍判空档案不保存（文案保持 P0 原文）",
          (_b2_dlg3.save(), _b2_dlg3.lb_hint.objectName(), _b2_dlg3.lb_hint.text()),
          (False, "errorHint", "空档案不保存（至少填结论 / 标签 / 备注 / 文件 / 链接 之一）"))

    # ---- B2-11) 守门：结构未变 / 无 B3 留痕 / 隔离 ----
    _b2_page.cb_tag.setCurrentIndex(_b2_page.cb_tag.findData(""))
    _b2_page.reload(keep_end="2026-09-30", hint=False)
    _b2_menu = _b2_page._build_period_menu()
    check("B组·B2·守门·无筛选 status_payload 逐字不变 / 期次右键菜单仍 3 项（未加菜单）",
          (_b2_page._tag_filter, _b2_page.status_payload(),
           [a.text() for a in _b2_menu.actions()]),
          ("", {"label": "报告期", "snap_at": "", "rows": 5, "hits": 5, "criteria": "", "unit": "期"},
           ["导出本期清单", "复制报告期", "体检全部期（较慢）"]))
    _b2_con = sqlite3.connect(_b2_db)
    _b2_tabs_end = sorted(r[0] for r in _b2_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'period_%'"))
    _b2_idx_end = sorted(r[0] for r in _b2_con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name LIKE 'period_%' "
        "AND name NOT LIKE 'sqlite_autoindex%'"))
    _b2_con.close()
    check("B组·B2·守门·全程 period_% 6 表 / 10 索引（B3 的 period_item_log + 2 索引已落地，logs() 存在；C3 加 period_memo 0 显式索引；阶段二加 period_eval_item + 3 索引）",
          (_b2_tabs_end, len(_b2_idx_end), hasattr(pa_mod.PeriodArchiveStore, "logs")),
          (["period_eval_item", "period_file", "period_item_log", "period_link", "period_memo", "period_note"], 10, True))
    check("B组·B2·隔离·仓库 data/report_files 仍不存在（全部落临时库 + 临时 hosted_root）",
          os.path.exists(os.path.join(_a2_repo, "data", "report_files")), False)

    for _dlg in (_b2_dlg0, _b2_dlg1, _b2_dlg2, _b2_dlg3):
        _dlg.deleteLater()
    _b2_page.shutdown()
    _b2_page.deleteLater()
    app.processEvents()

    # ==== 11.10-B3) 报告期档案 B 组 B3：P1-6 留痕表 period_item_log + 操作留痕 Tab ====
    # 独立临时库 + 显式 hosted_root；唯一结构变更 = D2（1 表 + 2 索引，无外键/无 actor）；
    # 全离线，不碰 data/rating.db / data/report_files。实现约定（与 docs/45 的差异见交付回报）：
    #   * LogEntry.at 追加在最后（页面「时间」列 = fmt_time_short(at) → MM-DD HH:MM）；
    #   * 结论 / 类别 / 链接类型 old/new 存中文；备注 / 体验要点 old/new 存截断文本；
    #   * 文件身份 = normcase(normpath(path))、链接身份 = url（不用 id）。
    _b3_db = _tmp("selfcheck_periods_b3.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_b3_db + _ext):
            os.remove(_b3_db + _ext)
    _HStoreRoute(_b3_db).ensure_schema()
    top10_mod.Top10Store(_b3_db).ensure_schema()
    _b3_con = sqlite3.connect(_b3_db)
    _b3_con.executescript(
        "CREATE TABLE IF NOT EXISTS dim_stock ("
        "code TEXT PRIMARY KEY, name TEXT, exchange TEXT, first_seen TEXT, last_seen TEXT, "
        "active INTEGER DEFAULT 1, list_date TEXT, delist_date TEXT, list_status TEXT);"
        "DELETE FROM dim_stock; DELETE FROM dim_report_period; DELETE FROM holder_period_stat;"
        "DELETE FROM top10_period_stat; DELETE FROM holder_num_revision;"
    )
    for _c, _n, _e in (("600519", "贵州茅台", "SH"), ("000858", "五粮液", "SZ"),
                       ("000001", "平安银行", "SZ")):
        _b3_con.execute(
            "INSERT INTO dim_stock(code,name,exchange,active,list_status) VALUES (?,?,?,1,'L')",
            (_c, _n, _e))
    for _e, _k, _y, _dl in (
        ("2026-12-31", "FY", 2026, "2027-04-30"),
        ("2026-09-30", "Q3", 2026, "2026-10-31"),
        ("2026-06-30", "H1", 2026, "2026-08-31"),
        ("2024-12-31", "FY", 2024, "2025-04-30"),
    ):
        _b3_con.execute(
            "INSERT INTO dim_report_period(end_date,kind,fiscal_year,deadline,created_at,note) "
            "VALUES (?,?,?,?,'2025-01-01 00:00:00','')", (_e, _k, _y, _dl))
    _b3_con.commit()

    def _b3_old_sig():
        """旧表指纹（B3-13 守门）：每张旧表的行数 + 首行/末行内容（只读）。"""
        out = {}
        for _t in ("dim_stock", "dim_report_period", "holder_period_stat",
                   "top10_period_stat", "holder_num_revision"):
            _rows = _b3_con.execute(f"SELECT * FROM {_t} ORDER BY 1").fetchall()
            out[_t] = (len(_rows), repr([tuple(r) for r in _rows[:1]]),
                       repr([tuple(r) for r in _rows[-1:]]))
        return out

    _b3_old_before = _b3_old_sig()
    _b3_con.close()

    _b3_files_dir = _tmp("selfcheck_periods_b3_files")
    os.makedirs(_b3_files_dir, exist_ok=True)

    def _b3_file(name, data):
        p = os.path.join(_b3_files_dir, name)
        with open(p, "wb") as fh:
            fh.write(data)
        return p

    _b3_p1 = _b3_file("贵州茅台2026年三季报.pdf", b"%PDF-1.4 b3 one")
    _b3_p2 = _b3_file("贵州茅台2026年三季报-更正.pdf", b"%PDF-1.4 b3 two")
    _b3_p3 = _b3_file("研报-目标价.pdf", b"%PDF-1.4 b3 three")
    _b3_p4 = _b3_file("导入-研报B.pdf", b"%PDF-1.4 b3 four")
    _b3_p5 = _b3_file("页面-公告A.pdf", b"%PDF-1.4 b3 page")

    _b3_hosted = _tmp("selfcheck_report_files_hosted_b3")
    _b3_store = pa_mod.PeriodArchiveStore(
        _b3_db, now_fn=lambda: "2026-12-21 10:00:00", hosted_root=_b3_hosted
    )
    _b3_store.ensure_schema()

    # ---- B3-1) D2：period_item_log（11 列 + 2 索引）
    _b3_con = sqlite3.connect(_b3_db)
    _b3_has_tbl = _b3_con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='period_item_log'"
    ).fetchone() is not None
    _b3_info = _b3_con.execute("PRAGMA table_info(period_item_log)").fetchall()
    _b3_cols = [r[1] for r in _b3_info]
    _b3_pk = [r[1] for r in _b3_info if r[5]]
    _b3_sql = _b3_con.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='period_item_log'"
    ).fetchone()[0]
    _b3_fk = _b3_con.execute("PRAGMA foreign_key_list(period_item_log)").fetchall()
    _b3_idx = sorted(r[0] for r in _b3_con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='period_item_log' "
        "AND name NOT LIKE 'sqlite_autoindex%'"))
    _b3_idx_cols = {n: [r[2] for r in _b3_con.execute(f"PRAGMA index_info({n})")] for n in _b3_idx}
    _b3_tabs_all = sorted(r[0] for r in _b3_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'period_%'"))
    _b3_idx_all = sorted(r[0] for r in _b3_con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name LIKE 'period_%' "
        "AND name NOT LIKE 'sqlite_autoindex%'"))
    _b3_pf_cols = [r[1] for r in _b3_con.execute("PRAGMA table_info(period_file)") if r[1] != "id"]
    _b3_pl_cols = [r[1] for r in _b3_con.execute("PRAGMA table_info(period_link)")]
    _b3_pn_cols = [r[1] for r in _b3_con.execute("PRAGMA table_info(period_note)")]
    _b3_con.close()
    check("B组·B3·schema·period_item_log 存在、11 列名单、seq 唯一主键 AUTOINCREMENT",
          (_b3_has_tbl, _b3_cols, _b3_pk, "AUTOINCREMENT" in _b3_sql),
          (True, ["seq", "at", "ts_code", "end_date", "entity", "action", "target", "field",
                  "old_value", "new_value", "summary"], ["seq"], True))
    check("B组·B3·schema·无外键（孤儿日志是特性）；无 actor / payload_json / kept_until 列",
          (_b3_fk, [c for c in ("actor", "payload_json", "kept_until") if c in _b3_cols]),
          ([], []))
    check("B组·B3·schema·2 个索引及列（idx_period_log_end(end_date,seq) / idx_period_log_code(ts_code,end_date)）",
          (_b3_idx, _b3_idx_cols),
          (["idx_period_log_code", "idx_period_log_end"],
           {"idx_period_log_code": ["ts_code", "end_date"],
            "idx_period_log_end": ["end_date", "seq"]}))
    check("B组·B3·schema·D2 只加 1 表 + 2 索引（阶段二后 period_% 共 6 表 10 索引）",
          (_b3_tabs_all, _b3_idx_all),
          (["period_eval_item", "period_file", "period_item_log", "period_link", "period_memo", "period_note"],
           ["idx_eval_item_pool", "idx_eval_item_stock", "idx_eval_item_veto",
            "idx_period_file_archive", "idx_period_file_sha", "idx_period_link_archive",
            "idx_period_log_code", "idx_period_log_end",
            "uq_period_file_path", "uq_period_link_url"]))
    check("B组·B3·schema·旧表结构不变（period_file 16 列 / period_link 10 列 / period_note 8 列含 thesis）",
          (len(_b3_pf_cols), _b3_pl_cols, _b3_pn_cols),
          (16,
           ["id", "ts_code", "end_date", "link_type", "title", "url", "pub_date", "added_at",
            "updated_at", "note"],
           ["ts_code", "end_date", "conclusion", "tags", "memo", "thesis", "created_at",
            "updated_at"]))
    _b3_store.ensure_schema()
    _b3_store.ensure_schema()
    _b3_store_again = pa_mod.PeriodArchiveStore(
        _b3_db, now_fn=lambda: "2026-12-21 10:00:00", hosted_root=_b3_hosted
    )
    _b3_store_again.ensure_schema()
    _b3_con = sqlite3.connect(_b3_db)
    _b3_tabs_again = sorted(r[0] for r in _b3_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'period_%'"))
    _b3_idx_again = sorted(r[0] for r in _b3_con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name LIKE 'period_%' "
        "AND name NOT LIKE 'sqlite_autoindex%'"))
    _b3_cols_again = [r[1] for r in _b3_con.execute("PRAGMA table_info(period_item_log)")]
    _b3_con.close()
    check("B组·B3·schema·ensure_schema 连跑幂等（表 / 索引 / 列集合不变，列不加倍）",
          (_b3_tabs_again == _b3_tabs_all, _b3_idx_again == _b3_idx_all,
           _b3_cols_again == _b3_cols),
          (True, True, True))

    # 旧库（无 period_item_log）：ensure_schema() 由 SCHEMA 自动补建（D2 零迁移成本）
    _b3_leg = _tmp("selfcheck_periods_b3_legacy.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_b3_leg + _ext):
            os.remove(_b3_leg + _ext)
    _b3_leg_con = sqlite3.connect(_b3_leg)
    _b3_leg_con.executescript(
        pa_mod.SCHEMA.split("CREATE TABLE IF NOT EXISTS period_item_log")[0])
    _b3_leg_con.execute(
        "INSERT INTO period_note(ts_code, end_date, conclusion, tags, memo, thesis, "
        "created_at, updated_at) VALUES ('600519','2026-09-30','ok','已读','旧档','旧要点',"
        "'2026-10-01 09:00:00','2026-10-02 10:00:00')")
    _b3_leg_con.commit()
    _b3_leg_tabs0 = sorted(r[0] for r in _b3_leg_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'period_%'"))
    _b3_leg_con.close()
    check("B组·B3·旧库·夹具 period_% 仅 3 表（无 period_item_log、无 2 个留痕索引）",
          _b3_leg_tabs0, ["period_file", "period_link", "period_note"])
    _b3_leg_store = pa_mod.PeriodArchiveStore(
        _b3_leg, now_fn=lambda: "2026-12-21 10:00:00",
        hosted_root=_tmp("selfcheck_report_files_hosted_b3_legacy"))
    _b3_leg_store.ensure_schema()
    _b3_leg_con = sqlite3.connect(_b3_leg)
    _b3_leg_tabs1 = sorted(r[0] for r in _b3_leg_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'period_%'"))
    _b3_leg_idx1 = sorted(r[0] for r in _b3_leg_con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='period_item_log' "
        "AND name NOT LIKE 'sqlite_autoindex%'"))
    _b3_leg_row = _b3_leg_con.execute(
        "SELECT memo, thesis FROM period_note WHERE ts_code='600519'").fetchone()
    _b3_leg_con.close()
    check("B组·B3·旧库·ensure_schema 自动补建 period_item_log + 2 索引 + period_memo（旧行保持）",
          (_b3_leg_tabs1, _b3_leg_idx1, tuple(_b3_leg_row)),
          (["period_eval_item", "period_file", "period_item_log", "period_link",
            "period_memo", "period_note"],
           ["idx_period_log_code", "idx_period_log_end"], ("旧档", "旧要点")))
    check("B组·B3·旧库·再跑 ensure_schema 幂等且 logs() 可读（空列表）",
          (_b3_leg_store.ensure_schema(), _b3_leg_store.logs("2026-09-30")), (None, []))

    # ---- 常量 / _log_clip / diff_archive 纯函数 ----
    check("B组·B3·常量·MAX_LOG_VALUE/MAX_LOG_SUMMARY/LOG_LIMIT/LOG_ENTITIES/LOG_ACTIONS（C组追加 period 与 4 个期次动作；阶段二追加 eval）",
          (pa_mod.MAX_LOG_VALUE, pa_mod.MAX_LOG_SUMMARY, pa_mod.LOG_LIMIT,
           pa_mod.LOG_ENTITIES, pa_mod.LOG_ACTIONS),
          (200, 200, 200, ("archive", "file", "link", "period", "eval"),
           ("create", "delete", "add", "remove", "update", "host", "unhost",
            "freeze", "reopen", "fetch", "backfill")))
    check("B组·B3·常量·LOG_ACTION_LABELS 逐字（新建/删除/添加/移除/修改/纳入托管/取消托管 + C组 封存/重开/拉取/回填）",
          pa_mod.LOG_ACTION_LABELS,
          {"create": "新建", "delete": "删除", "add": "添加", "remove": "移除",
           "update": "修改", "host": "纳入托管", "unhost": "取消托管",
           "freeze": "封存", "reopen": "重开", "fetch": "拉取", "backfill": "回填"})
    check("B组·B3·常量·LOG_FIELD_LABELS 十个字段中文逐字",
          pa_mod.LOG_FIELD_LABELS,
          {"conclusion": "结论", "tags": "标签", "memo": "备注", "thesis": "研报要点",
           "title": "标题", "doc_type": "类别", "pub_date": "发布日期", "note": "说明",
           "link_type": "链接类型", "storage": "存储方式"})
    check("B组·B3·_log_clip·折叠空白 / ≤200 原样 / 超长取 199+… / limit≤0 → '' / None → ''",
          (pa_mod._log_clip("  a   b\n c  "), pa_mod._log_clip("x" * 200) == "x" * 200,
           pa_mod._log_clip("x" * 201), pa_mod._log_clip("x" * 300, 10),
           pa_mod._log_clip("x" * 300, 0), pa_mod._log_clip(None), pa_mod._log_clip("a" * 300, 5)),
          ("a b c", True, "x" * 199 + "…", "x" * 9 + "…", "", "", "a" * 4 + "…"))
    _b3_d_old = pa_mod.ArchiveDetail("600519", "2026-09-30", conclusion="unchecked")
    _b3_d_new = pa_mod.ArchiveDetail("600519", "2026-09-30", conclusion="unchecked")
    check("B组·B3·diff_archive·完全相同（空档）→ []；old=None → 1 条 create（0 文件 0 链接）",
          (pa_mod.diff_archive(_b3_d_old, _b3_d_new, "600519", "2026-09-30"),
           [(e.entity, e.action, e.target, e.summary)
            for e in pa_mod.diff_archive(None, _b3_d_new, "600519", "2026-09-30")]),
          ([], [("archive", "create", "档案", "新建档案（文件 0 · 链接 0）")]))

    # ---- B3-2) 新建档案：恰 1 条 create（不逐条 add）
    _b3_links0 = [
        {"url": "https://static.cninfo.com.cn/b3/1.PDF", "title": "巨潮公告 1",
         "link_type": "cninfo"},
        {"url": "https://example.com/b3/2", "title": "研报链接 2", "link_type": "research"},
    ]
    _b3_files0 = [
        {"path": _b3_p1, "title": "三季报", "doc_type": "q3"},
        {"path": _b3_p2, "title": "三季报更正", "doc_type": "correction"},
    ]
    _b3_r1 = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="unchecked", tags=["已读", "关键期"],
        memo="初次建档备注", thesis="首次研报要点", files=_b3_files0, links=_b3_links0)
    _b3_l1 = _b3_store.logs("2026-09-30")
    check("B组·B3·B3-2 新建档案·SaveResult.logged==1、created==True、日志恰 1 条",
          (_b3_r1.logged, _b3_r1.created, _b3_r1.files, _b3_r1.links, len(_b3_l1)),
          (1, True, 2, 2, 1))
    _b3_e1 = _b3_l1[0]
    check("B组·B3·B3-2 新建档案·create 行逐字（entity/action/target/summary/ts_code/end_date）",
          (_b3_e1.entity, _b3_e1.action, _b3_e1.target, _b3_e1.summary,
           _b3_e1.ts_code, _b3_e1.end_date, _b3_e1.field, _b3_e1.old_value, _b3_e1.new_value),
          ("archive", "create", "档案", "新建档案（文件 2 · 链接 2）", "600519", "2026-09-30",
           "", "", ""))
    check("B组·B3·B3-2 新建档案·at = 本次 now（19 字 YYYY-MM-DD HH:MM:SS）；LogEntry.at 在末尾",
          (_b3_e1.at, len(_b3_e1.at), _b3_e1.at[4] == "-" and _b3_e1.at[10] == " "
           and _b3_e1.at[13] == ":" and _b3_e1.at[16] == ":",
           [f.name for f in dataclasses.fields(pa_mod.LogEntry)]),
          ("2026-12-21 10:00:00", 19, True,
           ["ts_code", "end_date", "entity", "action", "target", "field", "old_value",
            "new_value", "summary", "at"]))
    _b3_r_imp0 = _b3_store.save_archive(
        "000858", "2026-09-30", conclusion="ok",
        files=[
            {"path": _b3_p1, "title": "导入年报 A", "doc_type": "annual", "source": "import"},
            {"path": _b3_p2, "title": "导入年报 B", "doc_type": "annual", "source": "import"},
            {"path": _b3_p3, "title": "导入年报 C", "doc_type": "annual", "source": "import"},
        ],
        links=[])
    _b3_l_imp0 = _b3_store.logs("2026-09-30", ts_code="000858")
    check("B组·B3·B3-2 批量导入首建（3 文件 import）仍只 1 条 create（不逐条 add）",
          (_b3_r_imp0.logged, len(_b3_l_imp0), _b3_l_imp0[0].action, _b3_l_imp0[0].summary),
          (1, 1, "create", "新建档案（文件 3 · 链接 0）"))

    # ---- B3-3) 增量保存：结论 / 标签 / 备注 / 研报要点 各 1 条 update ----
    _b3_r2 = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", tags=["已读", "关键期", "有更正"],
        memo="二次核对：结论改为存疑", thesis="上调目标价至2500元",
        files=_b3_files0, links=_b3_links0)
    _b3_new2 = _b3_store.logs("2026-09-30", ts_code="600519")[:4]

    def _b3_pick(rows, field="", action=""):
        for _e in rows:
            if (not field or _e.field == field) and (not action or _e.action == action):
                return _e
        return None

    check("B组·B3·B3-3 增量保存·logged==4 且四字段各 1 条 update（conclusion/memo/tags/thesis）",
          (_b3_r2.logged, sorted(e.field for e in _b3_new2),
           all(e.action == "update" and e.entity == "archive" for e in _b3_new2)),
          (4, ["conclusion", "memo", "tags", "thesis"], True))
    _b3_c3 = _b3_pick(_b3_new2, field="conclusion")
    check("B组·B3·B3-3 结论 update·old/new 存中文标签 + summary 逐字",
          (_b3_c3.entity, _b3_c3.action, _b3_c3.target, _b3_c3.old_value, _b3_c3.new_value,
           _b3_c3.summary),
          ("archive", "update", "档案", "未核", "存疑", "核对结论：未核 → 存疑"))
    _b3_tg3 = _b3_pick(_b3_new2, field="tags")
    check("B组·B3·B3-3 标签 update·逗号串 old/new + summary 逐字",
          (_b3_tg3.entity, _b3_tg3.action, _b3_tg3.old_value, _b3_tg3.new_value, _b3_tg3.summary),
          ("archive", "update", "已读,关键期", "已读,关键期,有更正",
           "标签：已读,关键期 → 已读,关键期,有更正"))
    _b3_mm3 = _b3_pick(_b3_new2, field="memo")
    check("B组·B3·B3-3 备注 update·old/new 为原文（截断）+ summary「修改备注（旧 → 新 字）」",
          (_b3_mm3.entity, _b3_mm3.action, _b3_mm3.old_value, _b3_mm3.new_value, _b3_mm3.summary),
          ("archive", "update", "初次建档备注", "二次核对：结论改为存疑", "修改备注（6 → 11 字）"))
    _b3_ts3 = _b3_pick(_b3_new2, field="thesis")
    check("B组·B3·B3-3 研报要点 update·old/new 为原文 + summary「修改研报要点（… 字）」",
          (_b3_ts3.entity, _b3_ts3.action, _b3_ts3.old_value, _b3_ts3.new_value, _b3_ts3.summary),
          ("archive", "update", "首次研报要点", "上调目标价至2500元", "修改研报要点（6 → 11 字）"))
    _b3_r_clr = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", tags=[],
        memo="二次核对：结论改为存疑", thesis="上调目标价至2500元",
        files=_b3_files0, links=_b3_links0)
    _b3_clr = _b3_store.logs("2026-09-30", ts_code="600519")[0]
    check("B组·B3·B3-3 标签清空 → old 原串 → new「（无）」",
          (_b3_r_clr.logged, _b3_clr.field, _b3_clr.old_value, _b3_clr.new_value, _b3_clr.summary),
          (1, "tags", "已读,关键期,有更正", "（无）", "标签：已读,关键期,有更正 → （无）"))
    _b3_r_rst = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", tags=["已读", "关键期"],
        memo="二次核对：结论改为存疑", thesis="上调目标价至2500元",
        files=_b3_files0, links=_b3_links0)
    check("B组·B3·B3-3 标签从空恢复 → old「（无）」→ new 逗号串",
          (_b3_r_rst.logged, _b3_store.logs("2026-09-30", ts_code="600519")[0].old_value,
           _b3_store.logs("2026-09-30", ts_code="600519")[0].summary),
          (1, "（无）", "标签：（无） → 已读,关键期"))

    # ---- B3-4) 文件 diff：add（manual / import）、remove、同 path 改 4 字段 ----
    _b3_files3 = list(_b3_files0) + [
        {"path": _b3_p3, "title": "研报-目标价", "doc_type": "research"}]
    _b3_r_add = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", tags=["已读", "关键期"],
        memo="二次核对：结论改为存疑", thesis="上调目标价至2500元",
        files=_b3_files3, links=_b3_links0)
    _b3_add_row = _b3_store.logs("2026-09-30", ts_code="600519")[0]
    check("B组·B3·B3-4 新增 1 个 manual 文件 → logged==1、add 行逐字",
          (_b3_r_add.logged, _b3_add_row.entity, _b3_add_row.action, _b3_add_row.target,
           _b3_add_row.field, _b3_add_row.summary),
          (1, "file", "add", "研报-目标价", "", "添加文件：研报-目标价"))
    _b3_files4 = list(_b3_files3) + [
        {"path": _b3_p4, "title": "导入研报 B", "doc_type": "research", "source": "import"}]
    _b3_r_add2 = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", tags=["已读", "关键期"],
        memo="二次核对：结论改为存疑", thesis="上调目标价至2500元",
        files=_b3_files4, links=_b3_links0)
    _b3_add2_row = _b3_store.logs("2026-09-30", ts_code="600519")[0]
    check("B组·B3·B3-4 新增 import 文件 → add 行 summary 带「（批量导入）」",
          (_b3_r_add2.logged, _b3_add2_row.entity, _b3_add2_row.action, _b3_add2_row.target,
           _b3_add2_row.summary),
          (1, "file", "add", "导入研报 B", "添加文件（批量导入）：导入研报 B"))
    _b3_files_rm = list(_b3_files0) + [
        {"path": _b3_p4, "title": "导入研报 B", "doc_type": "research", "source": "import"}]
    _b3_r_rm = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", tags=["已读", "关键期"],
        memo="二次核对：结论改为存疑", thesis="上调目标价至2500元",
        files=_b3_files_rm, links=_b3_links0)
    _b3_rm_row = _b3_store.logs("2026-09-30", ts_code="600519")[0]
    check("B组·B3·B3-4 移除 1 个文件 → remove 行（target / summary = 旧 title）",
          (_b3_r_rm.logged, _b3_rm_row.entity, _b3_rm_row.action, _b3_rm_row.target,
           _b3_rm_row.field, _b3_rm_row.summary),
          (1, "file", "remove", "研报-目标价", "", "移除文件：研报-目标价"))
    _b3_files5 = [
        {"path": _b3_p1, "title": "三季报(新)", "doc_type": "semi",
         "pub_date": "2026-10-20", "note": "改过说明"},
        {"path": _b3_p2, "title": "三季报更正", "doc_type": "correction"},
        {"path": _b3_p4, "title": "导入研报 B", "doc_type": "research", "source": "import"},
    ]
    _b3_r_upd = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", tags=["已读", "关键期"],
        memo="二次核对：结论改为存疑", thesis="上调目标价至2500元",
        files=_b3_files5, links=_b3_links0)
    _b3_l_upd = _b3_store.logs("2026-09-30", ts_code="600519")[:4]
    check("B组·B3·B3-4 同 path 改 title/doc_type/pub_date/note → logged==4、每字段 1 条 update",
          (_b3_r_upd.logged, len(_b3_l_upd), sorted(e.field for e in _b3_l_upd),
           all(e.entity == "file" and e.action == "update" for e in _b3_l_upd)),
          (4, 4, ["doc_type", "note", "pub_date", "title"], True))
    check("B组·B3·B3-4 文件字段 update·target 用新 title、summary「修改文件{字段}：{title}」",
          [(e.field, e.target, e.summary) for e in reversed(_b3_l_upd)],
          [("title", "三季报(新)", "修改文件标题：三季报(新)"),
           ("doc_type", "三季报(新)", "修改文件类别：三季报(新)"),
           ("pub_date", "三季报(新)", "修改文件发布日期：三季报(新)"),
           ("note", "三季报(新)", "修改文件说明：三季报(新)")])
    _b3_dt4 = _b3_pick(_b3_l_upd, field="doc_type")
    _b3_pd4 = _b3_pick(_b3_l_upd, field="pub_date")
    _b3_nt4 = _b3_pick(_b3_l_upd, field="note")
    check("B组·B3·B3-4 类别 old/new 存中文（三季报 → 半年报）；pub_date / note 空 → 原文",
          (_b3_dt4.old_value, _b3_dt4.new_value, _b3_pd4.old_value, _b3_pd4.new_value,
           _b3_nt4.old_value, _b3_nt4.new_value),
          ("三季报", "半年报", "", "2026-10-20", "", "改过说明"))

    # ---- B3-5) 托管 linked→hosted（host）/ hosted→linked（unhost）/ 同时改字段 ----
    _b3_copy1 = _b3_store.host_file(
        _b3_p2, "600519", "2026-09-30", doc_type="correction", title="三季报更正")
    _b3_files_host = []
    for _f in _b3_files5:
        if _f["path"] == _b3_p2:
            _b3_files_host.append(dict(_f, storage="hosted", hosted_rel=_b3_copy1.hosted_rel,
                                       sha256=_b3_copy1.sha256))
        else:
            _b3_files_host.append(dict(_f))
    _b3_r_host = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", tags=["已读", "关键期"],
        memo="二次核对：结论改为存疑", thesis="上调目标价至2500元",
        files=_b3_files_host, links=_b3_links0)
    _b3_host_row = _b3_store.logs("2026-09-30", ts_code="600519")[0]
    check("B组·B3·B3-5 托管 linked→hosted（带 hosted_rel/sha256）→ 1 条 host 行逐字",
          (_b3_r_host.logged, _b3_host_row.entity, _b3_host_row.action, _b3_host_row.field,
           _b3_host_row.old_value, _b3_host_row.new_value, _b3_host_row.target,
           _b3_host_row.summary),
          (1, "file", "host", "storage", "链接", "托管", "三季报更正", "纳入托管：三季报更正"))
    _b3_files_unhost = []
    for _f in _b3_files_host:
        if _f["path"] == _b3_p2:
            _b3_files_unhost.append({
                "path": _f["path"], "title": _f["title"], "doc_type": _f["doc_type"],
                "pub_date": _f.get("pub_date", ""), "note": _f.get("note", ""),
                "storage": "linked"})
        else:
            _b3_files_unhost.append(dict(_f))
    _b3_r_unhost = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", tags=["已读", "关键期"],
        memo="二次核对：结论改为存疑", thesis="上调目标价至2500元",
        files=_b3_files_unhost, links=_b3_links0)
    _b3_unhost_row = _b3_store.logs("2026-09-30", ts_code="600519")[0]
    check("B组·B3·B3-5 取消托管 hosted→linked → 1 条 unhost 行逐字",
          (_b3_r_unhost.logged, _b3_unhost_row.entity, _b3_unhost_row.action,
           _b3_unhost_row.field, _b3_unhost_row.old_value, _b3_unhost_row.new_value,
           _b3_unhost_row.summary),
          (1, "file", "unhost", "storage", "托管", "链接", "取消托管：三季报更正"))
    _b3_copy2 = _b3_store.host_file(
        _b3_p2, "600519", "2026-09-30", doc_type="correction", title="三季报更正 v2")
    _b3_files_both = []
    for _f in _b3_files_unhost:
        if _f["path"] == _b3_p2:
            _b3_files_both.append(dict(_f, title="三季报更正 v2", storage="hosted",
                                       hosted_rel=_b3_copy2.hosted_rel, sha256=_b3_copy2.sha256))
        else:
            _b3_files_both.append(dict(_f))
    _b3_r_both = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", tags=["已读", "关键期"],
        memo="二次核对：结论改为存疑", thesis="上调目标价至2500元",
        files=_b3_files_both, links=_b3_links0)
    _b3_l_both = _b3_store.logs("2026-09-30", ts_code="600519")[:2]
    check("B组·B3·B3-5 同 path 同时改 title 与 storage → 2 条（update title + host）",
          (_b3_r_both.logged, sorted((e.action, e.field, e.summary) for e in _b3_l_both)),
          (2, [("host", "storage", "纳入托管：三季报更正 v2"),
               ("update", "title", "修改文件标题：三季报更正 v2")]))

    # ---- B3-6) 链接 diff：add / update（link_type 中文）/ remove ----
    _b3_links_a = list(_b3_links0) + [
        {"url": "https://example.com/b3/3", "title": "新增链接 3", "link_type": "other"}]
    _b3_r_la = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", tags=["已读", "关键期"],
        memo="二次核对：结论改为存疑", thesis="上调目标价至2500元",
        files=_b3_files_both, links=_b3_links_a)
    _b3_la_row = _b3_store.logs("2026-09-30", ts_code="600519")[0]
    check("B组·B3·B3-6 新增链接 → add 行（entity=link、target=标题、summary「添加链接：…」）",
          (_b3_r_la.logged, _b3_la_row.entity, _b3_la_row.action, _b3_la_row.target,
           _b3_la_row.summary),
          (1, "link", "add", "新增链接 3", "添加链接：新增链接 3"))
    _b3_links_b = [
        {"url": "https://static.cninfo.com.cn/b3/1.PDF", "title": "巨潮公告 1（改）",
         "link_type": "exchange", "pub_date": "2026-10-01", "note": "链接说明"},
        {"url": "https://example.com/b3/2", "title": "研报链接 2", "link_type": "research"},
        {"url": "https://example.com/b3/3", "title": "新增链接 3", "link_type": "other"},
    ]
    _b3_r_lb = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", tags=["已读", "关键期"],
        memo="二次核对：结论改为存疑", thesis="上调目标价至2500元",
        files=_b3_files_both, links=_b3_links_b)
    _b3_l_lb = _b3_store.logs("2026-09-30", ts_code="600519")[:4]
    check("B组·B3·B3-6 同 url 改 title/link_type/pub_date/note → logged==4、4 条 update",
          (_b3_r_lb.logged, sorted(e.field for e in _b3_l_lb),
           all(e.entity == "link" and e.action == "update" for e in _b3_l_lb)),
          (4, ["link_type", "note", "pub_date", "title"], True))
    check("B组·B3·B3-6 链接字段 summary「修改链接{字段中文}：{新 title}」逐条",
          [(e.field, e.summary) for e in reversed(_b3_l_lb)],
          [("title", "修改链接标题：巨潮公告 1（改）"),
           ("link_type", "修改链接链接类型：巨潮公告 1（改）"),
           ("pub_date", "修改链接发布日期：巨潮公告 1（改）"),
           ("note", "修改链接说明：巨潮公告 1（改）")])
    _b3_lt6 = _b3_pick(_b3_l_lb, field="link_type")
    check("B组·B3·B3-6 链接类别 old/new 存中文（巨潮 → 交易所）",
          (_b3_lt6.old_value, _b3_lt6.new_value, _b3_lt6.target),
          ("巨潮", "交易所", "巨潮公告 1（改）"))
    _b3_links_c = [_b3_links_b[0], _b3_links_b[2]]
    _b3_r_lc = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="doubt", tags=["已读", "关键期"],
        memo="二次核对：结论改为存疑", thesis="上调目标价至2500元",
        files=_b3_files_both, links=_b3_links_c)
    _b3_lc_row = _b3_store.logs("2026-09-30", ts_code="600519")[0]
    check("B组·B3·B3-6 移除链接 → remove 行（target / summary = 旧 title）",
          (_b3_r_lc.logged, _b3_lc_row.entity, _b3_lc_row.action, _b3_lc_row.target,
           _b3_lc_row.summary),
          (1, "link", "remove", "研报链接 2", "移除链接：研报链接 2"))

    # ---- B3-7) 原样再存（archive() 读回原样 save）→ 0 新行 ----
    _b3_det_noop = _b3_store.archive("600519", "2026-09-30")
    _b3_n_noop0 = len(_b3_store.logs("2026-09-30", ts_code="600519"))
    _b3_r_noop = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion=_b3_det_noop.conclusion, tags=_b3_det_noop.tags,
        memo=_b3_det_noop.memo, thesis=_b3_det_noop.thesis,
        files=_b3_det_noop.files, links=_b3_det_noop.links)
    check("B组·B3·B3-7 原样再存 → logged==0、日志条数不变（diff 以 path/url 为身份，不认 id）",
          (_b3_r_noop.logged, len(_b3_store.logs("2026-09-30", ts_code="600519")) == _b3_n_noop0,
           _b3_r_noop.files, _b3_r_noop.links),
          (0, True, 3, 2))

    # ---- B3-8) delete_archive / remove_file / remove_link ----
    _b3_det8 = _b3_store.archive("600519", "2026-09-30")
    _b3_vf = [f for f in _b3_det8.files if f.title == "导入研报 B"][0]
    _b3_rm_ok = _b3_store.remove_file(_b3_vf.id, ts_code="600519", end_date="2026-09-30")
    _b3_rf_row = _b3_store.logs("2026-09-30", ts_code="600519")[0]
    check("B组·B3·B3-8 remove_file（传 ts_code/end_date）→ 1 条 remove、target=旧标题",
          (_b3_rm_ok, _b3_rf_row.entity, _b3_rf_row.action, _b3_rf_row.target,
           _b3_rf_row.summary, _b3_rf_row.ts_code, _b3_rf_row.end_date),
          (True, "file", "remove", "导入研报 B", "移除文件：导入研报 B", "600519", "2026-09-30"))
    _b3_det8b = _b3_store.archive("600519", "2026-09-30")
    _b3_vf2 = [f for f in _b3_det8b.files if f.title == "三季报(新)"][0]
    _b3_rm_ok2 = _b3_store.remove_file(_b3_vf2.id)
    _b3_rf2_row = _b3_store.logs("2026-09-30", ts_code="600519")[0]
    check("B组·B3·B3-8 remove_file 只传 id（未传 ts_code/end_date）→ 留痕归属仍取自该行",
          (_b3_rm_ok2, _b3_rf2_row.entity, _b3_rf2_row.action, _b3_rf2_row.target,
           _b3_rf2_row.ts_code, _b3_rf2_row.end_date),
          (True, "file", "remove", "三季报(新)", "600519", "2026-09-30"))
    _b3_n_pre8 = len(_b3_store.logs("2026-09-30", ts_code="600519"))
    _b3_rm_miss = _b3_store.remove_file(999999, "600519", "2026-09-30")
    check("B组·B3·B3-8 remove_file 目标不存在 → False 且不写留痕",
          (_b3_rm_miss, len(_b3_store.logs("2026-09-30", ts_code="600519")) == _b3_n_pre8),
          (False, True))
    _b3_det8c = _b3_store.archive("600519", "2026-09-30")
    _b3_vl = [l for l in _b3_det8c.links if l.title == "新增链接 3"][0]
    _b3_rl_ok = _b3_store.remove_link(_b3_vl.id, "600519", "2026-09-30")
    _b3_rl_row = _b3_store.logs("2026-09-30", ts_code="600519")[0]
    check("B组·B3·B3-8 remove_link → 1 条 remove（entity=link、target=旧标题）",
          (_b3_rl_ok, _b3_rl_row.entity, _b3_rl_row.action, _b3_rl_row.target,
           _b3_rl_row.summary, _b3_rl_row.ts_code, _b3_rl_row.end_date),
          (True, "link", "remove", "新增链接 3", "移除链接：新增链接 3", "600519", "2026-09-30"))
    _b3_del_858 = _b3_store.delete_archive("000858", "2026-09-30")
    _b3_del_row = _b3_store.logs("2026-09-30", ts_code="000858")[0]
    check("B组·B3·B3-8 delete_archive → logged==1、total 不变（1+3+0）、delete 行逐字",
          (_b3_del_858.logged, _b3_del_858.total, _b3_del_858.note, _b3_del_858.files,
           _b3_del_858.links, _b3_del_row.entity, _b3_del_row.action, _b3_del_row.target,
           _b3_del_row.summary),
          (1, 4, 1, 3, 0, "archive", "delete", "档案", "删除档案（文件 3 · 链接 0）"))
    check("B组·B3·B3-8 删除档案后孤儿日志仍可查（000858：delete + create 2 条）",
          [(e.action, e.summary) for e in _b3_store.logs("2026-09-30", ts_code="000858")],
          [("delete", "删除档案（文件 3 · 链接 0）"), ("create", "新建档案（文件 3 · 链接 0）")])
    _b3_del_miss = _b3_store.delete_archive("000001", "2024-12-31")
    check("B组·B3·B3-8 删不存在的档案 → logged==0 / total==0 且不写留痕",
          (_b3_del_miss.logged, _b3_del_miss.total, _b3_store.logs("2024-12-31")), (0, 0, []))

    # ---- B3-9) 留痕与业务写同事务（原子：要么都成功要么都不留痕）----
    _b3_pre9 = _b3_store.archive("600519", "2026-09-30")
    _b3_n_pre9 = len(_b3_store.logs("2026-09-30", ts_code="600519"))
    _b3_bad_err = _pa_err(lambda: _b3_store.save_archive(
        "600519", "2026-09-30", conclusion="ok",
        files=[{"path": _b3_p1, "title": "坏文件", "doc_type": "???"}], links=[]))
    _b3_post9 = _b3_store.archive("600519", "2026-09-30")
    check("B组·B3·B3-9 入参校验失败（非法 doc_type）→ PeriodArchiveError、业务与留痕均未变",
          (_b3_bad_err, _b3_post9.conclusion == _b3_pre9.conclusion,
           _b3_post9.memo == _b3_pre9.memo, len(_b3_post9.files) == len(_b3_pre9.files),
           len(_b3_post9.links) == len(_b3_pre9.links),
           len(_b3_store.logs("2026-09-30", ts_code="600519")) == _b3_n_pre9),
          ("未知文件类别：???", True, True, True, True, True))
    _b3_con = sqlite3.connect(_b3_db)
    _b3_con.execute("ALTER TABLE period_item_log RENAME TO period_item_log_bak")
    _b3_con.commit()
    _b3_con.close()
    _b3_atomic_exc = ""
    try:
        _b3_store.save_archive(
            "600519", "2026-09-30", conclusion="ok", tags=_b3_pre9.tags,
            memo="原子性测试-不应落库", thesis=_b3_pre9.thesis,
            files=_b3_pre9.files, links=_b3_pre9.links)
    except Exception as _exc:  # noqa: BLE001
        _b3_atomic_exc = type(_exc).__name__
    _b3_after_atomic = _b3_store.archive("600519", "2026-09-30")
    _b3_con = sqlite3.connect(_b3_db)
    _b3_con.execute("ALTER TABLE period_item_log_bak RENAME TO period_item_log")
    _b3_con.commit()
    _b3_con.close()
    check("B组·B3·B3-9 留痕写入失败（写日志那步抛错）→ 业务写随事务一起回滚（结论/备注均未变）",
          (_b3_atomic_exc, _b3_after_atomic.conclusion, _b3_after_atomic.memo,
           _b3_after_atomic.conclusion == _b3_pre9.conclusion,
           _b3_after_atomic.memo == _b3_pre9.memo),
          ("OperationalError", _b3_pre9.conclusion, _b3_pre9.memo, True, True))
    _b3_det9b = _b3_store.archive("600519", "2026-09-30")
    check("B组·B3·B3-9 回滚后留痕条数未增、表恢复后保存又能正常留痕（结论+备注 2 条）",
          (len(_b3_store.logs("2026-09-30", ts_code="600519")) == _b3_n_pre9,
           _b3_store.save_archive(
               "600519", "2026-09-30", conclusion="ok", tags=_b3_det9b.tags,
               memo="原子性测试-不应落库", thesis=_b3_det9b.thesis,
               files=_b3_det9b.files, links=_b3_det9b.links).logged),
          (True, 2))
    _b3_bad_msg = ""
    try:
        with _b3_store._tx() as _b3_txc:
            _b3_store._write_log(
                _b3_txc,
                [pa_mod.LogEntry(ts_code="600519", end_date="2026-09-30",
                                 entity="archive", action="activate")],
                "2026-12-21 10:00:00")
    except pa_mod.PeriodArchiveError as _exc:
        _b3_bad_msg = str(_exc)
    check("B组·B3·B3-9 _write_log 非法 action → PeriodArchiveError「留痕事件无效：…」且事务回滚",
          (_b3_bad_msg, len(_b3_store.logs("2026-09-30", ts_code="600519")) == _b3_n_pre9 + 2),
          ("留痕事件无效：archive/activate", True))

    # ---- B3-10) 截断 / 隐私 ----
    _b3_pre10 = _b3_store.archive("600519", "2026-09-30")
    _b3_memo_len10 = len(_b3_pre10.memo)
    _b3_r10 = _b3_store.save_archive(
        "600519", "2026-09-30", conclusion=_b3_pre10.conclusion, tags=_b3_pre10.tags,
        memo="长" * 2000, thesis=_b3_pre10.thesis, files=_b3_pre10.files, links=_b3_pre10.links)
    _b3_row10 = _b3_store.logs("2026-09-30", ts_code="600519")[0]
    check("B组·B3·B3-10 备注 2000 字变更 → old/new ≤200 字、new 截断加 …（199 字+…）、summary ≤200",
          (_b3_r10.logged, _b3_row10.field, len(_b3_row10.old_value),
           len(_b3_row10.new_value), _b3_row10.new_value.endswith("…"),
           _b3_row10.new_value.count("长"), _b3_row10.summary),
          (1, "memo", _b3_memo_len10, 200, True, 199,
           f"修改备注（{_b3_memo_len10} → 2000 字）"))
    _b3_con = sqlite3.connect(_b3_db)
    _b3_rows_all = _b3_con.execute(
        "SELECT at, ts_code, end_date, entity, action, target, field, old_value, new_value, summary "
        "FROM period_item_log").fetchall()
    _b3_con.close()
    _b3_n_all = len(_b3_rows_all)
    _b3_blob = "\n".join("|".join(str(_x or "") for _x in _r) for _r in _b3_rows_all)
    _b3_maxcol = max(len(str(_x or "")) for _r in _b3_rows_all for _x in _r)
    check("B组·B3·B3-10 隐私·留痕全表不含 本地路径 / hosted_rel / URL 原文",
          (_b3_p1 in _b3_blob, _b3_p2 in _b3_blob, _b3_files_dir in _b3_blob,
           _b3_copy2.hosted_rel in _b3_blob, "static.cninfo.com.cn/b3/1.PDF" in _b3_blob,
           "example.com/b3/2" in _b3_blob, "example.com/b3/3" in _b3_blob),
          (False, False, False, False, False, False, False))
    check("B组·B3·B3-10 隐私·全表任一列 ≤200 字（2000 字备注全文不落表）、表内确有留痕行",
          (_b3_maxcol <= 200, _b3_maxcol, "长" * 2000 in _b3_blob, _b3_n_all >= 10),
          (True, 200, False, True))

    # ---- B3-11) logs() 查询：limit / ts_code / 降序 ----
    _b3_all_end = _b3_store.logs("2026-09-30")
    _b3_full_600 = _b3_store.logs("2026-09-30", ts_code="600519")
    _b3_lim2 = _b3_store.logs("2026-09-30", limit=2)
    check("B组·B3·B3-11 logs(limit=2) 回最近 2 条且 seq 降序（= 全量前 2 条、最新在前）",
          (len(_b3_lim2),
           [(e.summary, e.at) for e in _b3_lim2] == [(e.summary, e.at) for e in _b3_all_end[:2]],
           _b3_all_end[0].field),
          (2, True, "memo"))
    check("B组·B3·B3-11 logs(ts_code='600519') 只回该股；无留痕的 000001 回 []",
          (sorted({e.ts_code for e in _b3_full_600}), all(e.ts_code == "600519" for e in _b3_full_600),
           _b3_store.logs("2026-09-30", ts_code="000001")),
          (["600519"], True, []))
    check("B组·B3·B3-11 logs() 不传 ts_code 回本期全部（600519 + 000858 孤儿日志）",
          sorted({e.ts_code for e in _b3_all_end}), ["000858", "600519"])
    check("B组·B3·B3-11 logs(limit<=0) → []；limit 非法按 LOG_LIMIT；超总数 → 全量；非法期次报错",
          (_b3_store.logs("2026-09-30", limit=0), _b3_store.logs("2026-09-30", limit=-5),
           _b3_store.logs("2026-09-30", limit="x") == _b3_all_end,
           len(_b3_store.logs("2026-09-30", limit=99999)) == len(_b3_all_end),
           _pa_err(lambda: _b3_store.logs("2026/13/40"))),
          ([], [], True, True, "报告期格式无效：'2026/13/40'"))

    # ---- B3-12) 页面第 5 个 Tab「操作留痕」----
    _b3p_db = _tmp("selfcheck_periods_b3_page.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_b3p_db + _ext):
            os.remove(_b3p_db + _ext)
    _HStoreRoute(_b3p_db).ensure_schema()
    top10_mod.Top10Store(_b3p_db).ensure_schema()
    _b3p_con = sqlite3.connect(_b3p_db)
    _b3p_con.executescript(
        "CREATE TABLE IF NOT EXISTS dim_stock ("
        "code TEXT PRIMARY KEY, name TEXT, exchange TEXT, first_seen TEXT, last_seen TEXT, "
        "active INTEGER DEFAULT 1, list_date TEXT, delist_date TEXT, list_status TEXT);"
        "DELETE FROM dim_stock; DELETE FROM dim_report_period; DELETE FROM holder_period_stat;"
        "DELETE FROM top10_period_stat; DELETE FROM holder_num_revision;"
    )
    for _c, _n, _e in (("600519", "贵州茅台", "SH"), ("000858", "五粮液", "SZ")):
        _b3p_con.execute(
            "INSERT INTO dim_stock(code,name,exchange,active,list_status) VALUES (?,?,?,1,'L')",
            (_c, _n, _e))
    for _e, _k, _y, _dl in (
        ("2026-09-30", "Q3", 2026, "2026-10-31"),
        ("2026-06-30", "H1", 2026, "2026-08-31"),
        ("2024-12-31", "FY", 2024, "2025-04-30"),
    ):
        _b3p_con.execute(
            "INSERT INTO dim_report_period(end_date,kind,fiscal_year,deadline,created_at,note) "
            "VALUES (?,?,?,?,'2025-01-01 00:00:00','')", (_e, _k, _y, _dl))
    _b3p_con.commit()
    _b3p_con.close()
    _b3p_hosted = _tmp("selfcheck_report_files_hosted_b3_page")
    _b3p_store = pa_mod.PeriodArchiveStore(
        _b3p_db, now_fn=lambda: "2026-12-21 10:00:00", hosted_root=_b3p_hosted)
    _b3p_store.ensure_schema()
    _b3p_files = [{"path": _b3_p5, "title": "公告 A", "doc_type": "announcement"}]
    _b3p_links = [{"url": "https://example.com/pg/1", "title": "公告链接",
                   "link_type": "announcement"}]
    _b3p_r1 = _b3p_store.save_archive(
        "600519", "2026-09-30", conclusion="unchecked", memo="页面测试",
        files=_b3p_files, links=_b3p_links)
    _b3p_page = periods_page_mod.PeriodsPage(store=_b3p_store)
    app.processEvents()
    check("B组·B3·B3-12 页面·右栏 5 个 Tab、索引 4 为「操作留痕」（前 4 个不变、旧索引不改）",
          (_b3p_page.tabs.count(), _b3p_page.tabs.tabText(4),
           [_b3p_page.tabs.tabText(_i) for _i in range(4)]),
          (5, "操作留痕", ["股票档案", "数据集覆盖", "修订日志", "待办"]))
    _b3p_tip4 = _b3p_page.tabs.tabToolTip(4)
    check("B组·B3·B3-12 页面·Tab tooltip 写清分工（操作留痕=本应用写操作 / 修订日志=外部披露值修订）",
          ("操作留痕" in _b3p_tip4, "修订日志" in _b3p_tip4,
           "period_item_log" in _b3p_tip4, "holder_num_revision" in _b3p_page.tabs.tabToolTip(2)),
          (True, True, True, True))
    check("B组·B3·B3-12 页面·默认选中 2026-09-30（有档案期）→ 留痕 1 行；汇总文案逐字",
          (_b3p_page._selected_end, _b3p_r1.logged, _b3p_page.log_model.rowCount(),
           _b3p_page.lb_log_info.objectName(), _b3p_page.lb_log_info.text()),
          ("2026-09-30", 1, 1, "hint",
           "本期留痕 1 条（最多显示 200 条）· 保存 / 删除 / 移除 档案、封存 / 重开 / 拉取 / 回填 时自动记录"))
    check("B组·B3·B3-12 页面·首行 5 列值（时间 MM-DD HH:MM / 代码 / 对象 / 动作中文 / 摘要）",
          [_b3p_page.log_model.data(_b3p_page.log_model.index(0, _c)) for _c in range(5)],
          ["12-21 10:00", "600519", "档案", "新建", "新建档案（文件 1 · 链接 1）"])
    check("B组·B3·B3-12 页面·表头 5 列 + LOG_COLUMNS 常量（总宽 558 ≤ 右栏 560）",
          ([_b3p_page.log_model.headerData(_c, Qt.Horizontal) for _c in range(5)],
           _b3p_page.log_model.columnCount(), periods_page_mod.LOG_COLUMNS,
           sum(_w for _k, _l, _w in periods_page_mod.LOG_COLUMNS)),
          (["时间", "代码", "对象", "动作", "摘要"], 5,
           (("at", "时间", 112), ("ts_code", "代码", 60), ("target", "对象", 140),
            ("action", "动作", 56), ("summary", "摘要", 190)), 558))
    check("B组·B3·B3-12 页面·动作着色：create → 绿 #188038（页面 GREEN）、update → 深灰 #202124（DARK）",
          (_b3p_page.log_model.data(_b3p_page.log_model.index(0, 3), Qt.ForegroundRole),
           periods_page_mod.LOG_ACTION_COLORS["create"].name(), periods_page_mod.GREEN.name(),
           periods_page_mod.LOG_ACTION_COLORS["update"].name(), periods_page_mod.DARK.name(),
           periods_page_mod.LOG_ACTION_COLORS["delete"].name(),
           periods_page_mod.AMBER.name()),
          (periods_page_mod.GREEN, "#188038", "#188038", "#202124", "#202124", "#b06000",
           "#b06000"))
    check("B组·B3·B3-12 页面·对齐（时间/代码/动作居中，对象/摘要左对齐）+ tooltip 含动作全称/摘要/时间",
          ([_b3p_page.log_model.data(_b3p_page.log_model.index(0, _c), Qt.TextAlignmentRole)
            for _c in range(5)],
           _b3p_page.log_model.data(_b3p_page.log_model.index(0, 3), Qt.ToolTipRole)),
          ([int(Qt.AlignCenter), int(Qt.AlignCenter), int(Qt.AlignLeft | Qt.AlignVCenter),
            int(Qt.AlignCenter), int(Qt.AlignLeft | Qt.AlignVCenter)],
           "新建 · 档案\n新建档案（文件 1 · 链接 1）\n2026-12-21 10:00:00"))
    check("B组·B3·B3-12 页面·留痕表只读（NoSelection / 禁编辑 / 隐藏行号列 / 行高 26 / 前 4 列宽）",
          (_b3p_page.log_table.selectionMode()
           == periods_page_mod.QAbstractItemView.NoSelection,
           _b3p_page.log_table.editTriggers()
           == periods_page_mod.QAbstractItemView.NoEditTriggers,
           _b3p_page.log_table.verticalHeader().isVisible(),
           _b3p_page.log_table.verticalHeader().defaultSectionSize(),
           [_b3p_page.log_table.columnWidth(_i) for _i in range(4)]),
          (True, True, False, 26, [112, 60, 140, 56]))
    _b3p_r2 = _b3p_store.save_archive(
        "600519", "2026-09-30", conclusion="ok", memo="页面测试",
        files=_b3p_files, links=_b3p_links)
    _b3p_page.reload(keep_end="2026-09-30", hint=False)
    app.processEvents()
    check("B组·B3·B3-12 页面·保存后 reload 自动出现新行（最新在前，update → 深灰）",
          (_b3p_r2.logged, _b3p_page.log_model.rowCount(),
           _b3p_page.log_model.data(_b3p_page.log_model.index(0, 3)),
           _b3p_page.log_model.data(_b3p_page.log_model.index(0, 4)),
           _b3p_page.log_model.data(_b3p_page.log_model.index(0, 3), Qt.ForegroundRole),
           _b3p_page.lb_log_info.text()),
          (1, 2, "修改", "核对结论：未核 → 一致", periods_page_mod.DARK,
           "本期留痕 2 条（最多显示 200 条）· 保存 / 删除 / 移除 档案、封存 / 重开 / 拉取 / 回填 时自动记录"))
    _b3p_del = _b3p_store.delete_archive("600519", "2026-09-30")
    _b3p_page.reload(keep_end="2026-09-30", hint=False)
    app.processEvents()
    check("B组·B3·B3-12 页面·删除档案后 reload → 出现「删除」行（琥珀 #b06000、摘要含文件/链接数）",
          (_b3p_del.logged, _b3p_page.log_model.rowCount(),
           [_b3p_page.log_model.data(_b3p_page.log_model.index(0, _c)) for _c in range(5)],
           _b3p_page.log_model.data(_b3p_page.log_model.index(0, 3), Qt.ForegroundRole)),
          (1, 3, ["12-21 10:00", "600519", "档案", "删除", "删除档案（文件 1 · 链接 1）"],
           periods_page_mod.AMBER))
    _b3p_page.select_period("2026-06-30")
    check("B组·B3·B3-12 页面·无留痕期次 → 0 行 + 空态逐字",
          (_b3p_page.log_model.rowCount(), _b3p_page.lb_log_info.objectName(),
           _b3p_page.lb_log_info.text()),
          (0, "hint", "本期暂无操作留痕 · 保存 / 删除档案、封存 / 重开 / 拉取 / 回填后在此留痕"))
    _b3p_page._selected_end = ""
    _b3p_page._refresh_right_panel()
    check("B组·B3·B3-12 页面·未选中报告期 → 0 行 + 与其它 Tab 一致的空态",
          (_b3p_page.log_model.rowCount(), _b3p_page.lb_log_info.objectName(),
           _b3p_page.lb_log_info.text()),
          (0, "hint", "请先在左侧选择一个报告期"))
    _b3p_orig_logs = _b3p_store.logs

    def _b3p_boom_logs(*_a, **_kw):
        raise RuntimeError("simulated logs failure")

    _b3p_store.logs = _b3p_boom_logs
    try:
        _b3p_page.reload(keep_end="2026-06-30", hint=False)
        _b3p_err_state = (_b3p_page._log_error, _b3p_page.lb_log_info.objectName(),
                          _b3p_page.lb_log_info.text(), _b3p_page.log_model.rowCount(),
                          _b3p_page.period_model.rowCount())
    finally:
        _b3p_store.logs = _b3p_orig_logs
    check("B组·B3·B3-12 页面·logs() 抛异常 → 留痕 Tab errorHint 错误态且期次表不受影响（3 行）",
          _b3p_err_state,
          (True, "errorHint", "操作留痕读取失败 · 点【刷新】重试", 0, 3))
    _b3p_page.reload(keep_end="2026-09-30", hint=False)
    check("B组·B3·B3-12 页面·恢复后 reload 清错误态并重建 3 行留痕",
          (_b3p_page._log_error, _b3p_page.lb_log_info.objectName(),
           _b3p_page.lb_log_info.text(), _b3p_page.log_model.rowCount()),
          (False, "hint", "本期留痕 3 条（最多显示 200 条）· 保存 / 删除 / 移除 档案、封存 / 重开 / 拉取 / 回填 时自动记录", 3))
    _b3p_model = periods_page_mod.LogModel()
    _b3p_model.set_rows([
        {"ts_code": "600519", "end_date": "2026-09-30", "entity": "file", "action": "unhost",
         "target": "T", "field": "storage", "old_value": "托管", "new_value": "链接",
         "summary": "取消托管：T", "at": "2026-12-21 10:00:00"},
        {"ts_code": "600519", "end_date": "2026-09-30", "entity": "archive", "action": "zzz",
         "summary": "未知动作", "at": ""},
    ])
    check("B组·B3·B3-12 页面·LogModel 支持 dict 行；unhost → 琥珀；未知 action 原样显示（深灰）",
          (_b3p_model.rowCount(), _b3p_model.data(_b3p_model.index(0, 3)),
           _b3p_model.data(_b3p_model.index(0, 3), Qt.ForegroundRole),
           _b3p_model.data(_b3p_model.index(0, 4), Qt.ToolTipRole).splitlines()[0],
           len(_b3p_model.data(_b3p_model.index(0, 4), Qt.ToolTipRole).splitlines())),
          (2, "取消托管", periods_page_mod.AMBER, "取消托管 · T", 4))
    check("B组·B3·B3-12 页面·LogModel 空 at / 空对象 / 空摘要 → 「—」，未知 action 原样、着色深灰",
          ([_b3p_model.data(_b3p_model.index(1, _c)) for _c in range(5)],
           _b3p_model.data(_b3p_model.index(1, 3), Qt.ForegroundRole),
           _b3p_model.row_at(9), _b3p_model.row_at(0).action),
          (["—", "600519", "—", "zzz", "未知动作"], periods_page_mod.DARK, None, "unhost"))
    check("B组·B3·页面·LOG_ACTION_LABELS 与 core 同一对象（页面与 store 口径不分叉）",
          (periods_page_mod.LOG_ACTION_LABELS is pa_mod.LOG_ACTION_LABELS,
           periods_page_mod.LOG_LIMIT == pa_mod.LOG_LIMIT,
           periods_page_mod.LOG_LIMIT),
          (True, True, 200))
    _b3p_page.shutdown()
    _b3p_page.deleteLater()
    app.processEvents()

    # ---- B3-13) 守门：旧表未变 / 留痕只追加在 period_item_log / 隔离 ----
    _b3_con = sqlite3.connect(_b3_db)
    _b3_old_after = _b3_old_sig()
    _b3_pn_n = _b3_con.execute("SELECT COUNT(*) FROM period_note").fetchone()[0]
    _b3_pf_n = _b3_con.execute("SELECT COUNT(*) FROM period_file").fetchone()[0]
    _b3_pl_n = _b3_con.execute("SELECT COUNT(*) FROM period_link").fetchone()[0]
    _b3_log_n = _b3_con.execute("SELECT COUNT(*) FROM period_item_log").fetchone()[0]
    _b3_con.close()
    check("B组·B3·B3-13 守门·旧表（dim_stock/dim_report_period/holder_*/top10_*/holder_num_revision）全程未变",
          (_b3_old_after == _b3_old_before, _b3_old_after["dim_stock"][0],
           _b3_old_after["dim_report_period"][0]),
          (True, 3, 4))
    check("B组·B3·B3-13 守门·业务表仍是实际档案内容（1 档 / 1 文件 / 1 链接），留痕只在 period_item_log",
          (_b3_pn_n, _b3_pf_n, _b3_pl_n, _b3_log_n == _b3_n_all, _b3_log_n >= 10),
          (1, 1, 1, True, True))
    check("B组·B3·隔离·临时库 / 临时 hosted_root / 源目录均登记在 _temp_paths；仓库 data/report_files 仍不存在",
          (all(_p in _temp_paths for _p in (
              _b3_db, _b3_hosted, _b3_files_dir, _b3_leg, _b3p_db, _b3p_hosted)),
           os.path.exists(os.path.join(_a2_repo, "data", "report_files"))),
          (True, False))

    # ==== 11.11) 报告期档案 C 组（docs/46）：C1 写操作行 + 留痕 period + 跨页广播 + goto/apply_preset ====
    # 独立临时库 + 显式 hosted_root；零 DDL（P1-7 只扩常量与 store 方法）；全离线。
    from types import SimpleNamespace as _C1NS  # noqa: E402
    from ui import holders_page as _c1_hp_mod  # noqa: E402
    from ui.table_page import friendly_error as _c1_fe  # noqa: E402
    from PySide6.QtCore import QObject, Signal  # noqa: E402 —— 本段假 worker 需要
    from PySide6.QtWidgets import QWidget  # noqa: E402

    _c1_db = _tmp("selfcheck_periods_c1.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_c1_db + _ext):
            os.remove(_c1_db + _ext)
    _HStoreRoute(_c1_db).ensure_schema()
    top10_mod.Top10Store(_c1_db).ensure_schema()
    _c1_con = sqlite3.connect(_c1_db)
    _c1_con.executescript(
        "CREATE TABLE IF NOT EXISTS dim_stock ("
        "code TEXT PRIMARY KEY, name TEXT, exchange TEXT, first_seen TEXT, last_seen TEXT, "
        "active INTEGER DEFAULT 1, list_date TEXT, delist_date TEXT, list_status TEXT);"
        "DELETE FROM dim_stock; DELETE FROM dim_report_period; DELETE FROM holder_period_stat;"
        "DELETE FROM top10_period_stat; DELETE FROM holder_num_revision;"
    )
    for _c, _n, _e in (("600519", "贵州茅台", "SH"), ("000858", "五粮液", "SZ")):
        _c1_con.execute(
            "INSERT INTO dim_stock(code,name,exchange,active,list_status) VALUES (?,?,?,1,'L')",
            (_c, _n, _e))
    for _e, _k, _y, _dl in (
        ("2026-12-31", "FY", 2026, "2027-04-30"),
        ("2026-09-30", "Q3", 2026, "2026-10-31"),
        ("2026-06-30", "H1", 2026, "2026-08-31"),
        ("2024-12-31", "FY", 2024, "2025-04-30"),
        ("2024-06-30", "H1", 2024, "2024-08-31"),
    ):
        _c1_con.execute(
            "INSERT INTO dim_report_period(end_date,kind,fiscal_year,deadline,created_at,note) "
            "VALUES (?,?,?,?,'2025-01-01 00:00:00','')", (_e, _k, _y, _dl))
    for _e, _raw, _st, _fz in (("2026-09-30", 400, "stable", 0), ("2026-06-30", 390, "frozen", 1)):
        _c1_con.execute(
            "INSERT INTO holder_period_stat(end_date,fetched_at,run_id,pages,raw_rows,raw_codes,"
            "valid_codes,valid_shsz,bj_codes,null_codes,multi_codes,revised_codes,max_ann_date,"
            "state,frozen,new_after_freeze) VALUES (?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,0)",
            (_e, "2026-10-29 10:00:00", 7, 3, _raw, 5, 5, 5, 1, 2, 1, "2026-10-28", _st, _fz))
    _c1_con.execute(
        "INSERT INTO top10_period_stat(dataset,end_date,fetched_at,run_id,pages,raw_rows,"
        "raw_codes,shsz_codes,bj_codes,boards,multi_ann_codes,dup_name_codes,max_ann_date,"
        "complete,updated_at) VALUES (?,?,?,?,?,?,?,?,0,?,?,?,'2026-10-28',1,"
        "'2026-10-29 11:00:00')",
        ("floatholders", "2026-09-30", "2026-10-29 11:00:00", 5, 9, 40, 4, 4, 4, 1, 0))
    _c1_con.commit()
    _c1_con.close()
    _c1_hosted = _tmp("selfcheck_report_files_hosted_c1")
    _c1_store = pa_mod.PeriodArchiveStore(
        _c1_db, now_fn=lambda: "2026-12-21 10:00:00", hosted_root=_c1_hosted)
    _c1_store.ensure_schema()
    _c1_page = periods_page_mod.PeriodsPage(store=_c1_store)
    app.processEvents()
    _c1_changed: list[str] = []
    _c1_says: list[str] = []
    _c1_page.data_changed.connect(lambda s: _c1_changed.append(s))
    _c1_page.progress_text.connect(lambda s: _c1_says.append(s))

    # ---- C1-1) 写操作行：控件宽度 / 初始文案 / 状态字 ----
    check("C组·C1·写操作行·固定宽 72/96/104/88 合计 360 + 间距 24 = 384 ≤ 右栏最小 436",
          (_c1_page.btn_freeze.minimumWidth(), _c1_page.btn_freeze.maximumWidth(),
           _c1_page.btn_fetch.minimumWidth(), _c1_page.cb_write_ds.minimumWidth(),
           _c1_page.btn_backfill.minimumWidth(),
           _c1_page.btn_freeze.minimumWidth() + _c1_page.btn_fetch.minimumWidth()
           + _c1_page.cb_write_ds.minimumWidth() + _c1_page.btn_backfill.minimumWidth() + 3 * 8),
          (72, 72, 96, 104, 88, 384))
    check("C组·C1·写操作行·初始（2026-09-30 已拉取未封存/十大流通已回填）文案：封存 / 刷新户数 / 刷新 / 状态字",
          (_c1_page._selected_end, _c1_page.btn_freeze.text(), _c1_page.btn_freeze.isEnabled(),
           _c1_page.btn_fetch.text(), _c1_page.btn_fetch.isEnabled(),
           _c1_page.cb_write_ds.isEnabled(), _c1_page.btn_backfill.text(),
           _c1_page.btn_backfill.isEnabled(), _c1_page.lb_write_state.text()),
          ("2026-09-30", "封存", True, "刷新户数", True, True, "刷新", True, "写操作只影响本期"))
    check("C组·C1·写操作行·口径下拉 2 项（十大流通=floatholders / 十大股东=holders）",
          ([_c1_page.cb_write_ds.itemText(_i) for _i in range(_c1_page.cb_write_ds.count())],
           [_c1_page.cb_write_ds.itemData(_i) for _i in range(_c1_page.cb_write_ds.count())],
           _c1_page.cb_write_ds.currentData()),
          (["十大流通", "十大股东"], ["floatholders", "holders"], "floatholders"))
    check("C组·C1·写操作行·口径下拉 tooltip 写明只读写 top10_* 不动股东户数",
          ("只读写 top10_* 表，不动股东户数" in _c1_page.cb_write_ds.toolTip(),
           "十大流通股东 / 十大股东" in _c1_page.cb_write_ds.toolTip(),
           "只读写 holder_* 与 holder_period_stat，不动 top10_*" in _c1_page.btn_fetch.toolTip()),
          (True, True, True))

    # ---- C1-2) 联动（空闲）：重开文案 / 未拉取禁用 / 窗口外禁用 / 口径切换 ----
    _c1_page.select_period("2026-06-30")
    check("C组·C1·联动·已封存期 → 封存按钮变「重开」；拉取按钮「刷新户数」；无十大统计 →「回填」",
          (_c1_page.btn_freeze.text(), _c1_page.btn_freeze.isEnabled(),
           _c1_page.btn_fetch.text(), _c1_page.btn_backfill.text(),
           _c1_page.btn_backfill.isEnabled()),
          ("重开", True, "刷新户数", "回填", True))
    _c1_page.select_period("2024-12-31")
    check("C组·C1·联动·未拉取期 → 封存禁用+提示；拉取显示「拉取户数」可点",
          (_c1_page.btn_freeze.text(), _c1_page.btn_freeze.isEnabled(),
           _c1_page.btn_freeze.toolTip(), _c1_page.btn_fetch.text(),
           _c1_page.btn_fetch.isEnabled()),
          ("封存", False, "本期尚未拉取股东户数，无法封存（先点【拉取户数】）", "拉取户数", True))
    _c1_page.select_period("2024-06-30")
    check("C组·C1·联动·窗口外期（2024-06-30，第 9 个已完成季末）→ 回填禁用 + tooltip 逐字",
          (_c1_page.btn_backfill.isEnabled(), _c1_page.btn_backfill.toolTip()),
          (False, "不在十大股东回填窗口（最近 8 个已完成季末）内，不可回填"))
    _c1_page.select_period("2024-12-31")
    check("C组·C1·联动·窗口边界期（2024-12-31 = 第 8 个已完成季末，今日 2026-12-21）→ 回填可点",
          (_c1_page.btn_backfill.isEnabled(), _c1_page.btn_backfill.text()), (True, "回填"))
    _c1_page.select_period("2026-09-30")
    _c1_page.cb_write_ds.setCurrentIndex(_c1_page.cb_write_ds.findData("holders"))
    check("C组·C1·联动·切口径到十大股东（该口径未回填）→ 按钮文案「回填」仍可点",
          (_c1_page.btn_backfill.text(), _c1_page.btn_backfill.isEnabled(),
           "回填本期所选的十大口径（约 8–10 页 / 40–50 秒，可取消）" in _c1_page.btn_backfill.toolTip()),
          ("回填", True, True))
    _c1_page.cb_write_ds.setCurrentIndex(_c1_page.cb_write_ds.findData("floatholders"))
    check("C组·C1·联动·切回十大流通（已回填）→ 按钮文案「刷新」",
          (_c1_page.btn_backfill.text(), _c1_page._write_dataset()), ("刷新", "floatholders"))

    # ---- C1-3) 封存 / 重开：DB 生效 + 留痕 freeze/reopen + 广播 + 按钮文案切换 ----
    _c1_page._on_toggle_freeze()
    _c1_con = sqlite3.connect(_c1_db)
    _c1_st1 = _c1_con.execute(
        "SELECT state, frozen FROM holder_period_stat WHERE end_date='2026-09-30'").fetchone()
    _c1_con.close()
    check("C组·C1·封存·holder_period_stat 变为 frozen/1；hint 逐字；按钮变「重开」",
          (_c1_st1, _c1_page.lb_hint.objectName(), _c1_page.lb_hint.text(),
           _c1_page.btn_freeze.text()),
          (("frozen", 1), "hint",
           "2026-09-30 已封存 · 不参与自动刷新；手动刷新发现新修订会标「已封存·有修订」", "重开"))
    _c1_l1 = _c1_store.logs("2026-09-30", limit=1)
    check("C组·C1·封存·留痕 1 条：entity=period / action=freeze / ts_code 空 / target=整期 / summary 逐字 / at=now_fn",
          ((_c1_l1[0].entity, _c1_l1[0].action, _c1_l1[0].ts_code, _c1_l1[0].target,
            _c1_l1[0].summary, _c1_l1[0].at), _c1_l1[0].end_date, _c1_l1[0].field),
          (("period", "freeze", "", "整期", "封存 2026-09-30", "2026-12-21 10:00:00"),
           "2026-09-30", ""))
    check("C组·C1·封存·data_changed 广播 1 次（载荷 periods）", _c1_changed, ["periods"])
    check("C组·C1·封存·留痕 Tab 自动可见：首行 代码=— / 对象=整期 / 动作=封存（深灰）/ 摘要",
          ([_c1_page.log_model.data(_c1_page.log_model.index(0, _i)) for _i in range(5)],
           _c1_page.log_model.data(_c1_page.log_model.index(0, 3), Qt.ForegroundRole),
           _c1_page.lb_log_info.text().startswith("本期留痕 1 条（最多显示 200 条）")),
          (["12-21 10:00", "—", "整期", "封存", "封存 2026-09-30"],
           periods_page_mod.DARK, True))
    _c1_page._on_toggle_freeze()
    _c1_l1 = _c1_store.logs("2026-09-30", limit=1)
    _c1_con = sqlite3.connect(_c1_db)
    _c1_st2 = _c1_con.execute(
        "SELECT state, frozen FROM holder_period_stat WHERE end_date='2026-09-30'").fetchone()
    _c1_con.close()
    check("C组·C1·重开·回到采集中 frozen=0；hint 逐字；按钮回「封存」；留痕 action=reopen",
          (_c1_st2, _c1_page.lb_hint.text(), _c1_page.btn_freeze.text(),
           (_c1_l1[0].entity, _c1_l1[0].action, _c1_l1[0].summary), _c1_changed),
          (("collecting", 0), "2026-09-30 已重开 · 回到采集中，可重新刷新", "封存",
           ("period", "reopen", "重开 2026-09-30"), ["periods", "periods"]))
    check("C组·C1·留痕 Tab·动作中文（重开）与颜色（重开 → 深灰）",
          (_c1_page.log_model.data(_c1_page.log_model.index(0, 3)),
           _c1_page.log_model.data(_c1_page.log_model.index(0, 3), Qt.ForegroundRole)),
          ("重开", periods_page_mod.DARK))

    # ---- C1-4) 封存拒绝路径：未拉取 / set_frozen False / 异常（不留痕、不广播） ----
    _c1_page.select_period("2024-12-31")
    _c1_n0 = len(_c1_store.logs("2026-09-30", limit=999))
    _c1_page._on_toggle_freeze()
    check("C组·C1·封存·未拉取期调内部方法 → hint「尚未拉取，无法封存」，不留痕不广播",
          (_c1_page.lb_hint.text(), len(_c1_store.logs("2026-09-30", limit=999)), _c1_changed),
          ("2024-12-31 尚未拉取，无法封存", _c1_n0, ["periods", "periods"]))
    _c1_page.select_period("2026-09-30")
    from core.holder_num import HolderNumStore as _C1HStore  # noqa: E402
    _c1_orig_sf = _C1HStore.set_frozen
    _C1HStore.set_frozen = lambda self, end, frozen: False
    try:
        _c1_page._on_toggle_freeze()
        _c1_r1 = (_c1_page.lb_hint.text(), _c1_page.lb_hint.objectName())
    finally:
        _C1HStore.set_frozen = _c1_orig_sf
    check("C组·C1·封存·set_frozen 返回 False → hint「没有期次统计记录…」且不留痕",
          (_c1_r1, len(_c1_store.logs("2026-09-30", limit=999))),
          (("2026-09-30 没有期次统计记录，无法修改封存状态", "hint"), _c1_n0))

    def _c1_boom_freeze(self, end, frozen):
        raise RuntimeError("磁盘只读")

    _C1HStore.set_frozen = _c1_boom_freeze
    try:
        _c1_page._on_toggle_freeze()
        _c1_r2 = (_c1_page.lb_hint.objectName(), _c1_page.lb_hint.text())
    finally:
        _C1HStore.set_frozen = _c1_orig_sf
    check("C组·C1·封存·DB 异常（旧对话框未捕获）→ 新页 catch 成 errorHint「封存失败 · …」且不留痕",
          (_c1_r2[0], _c1_r2[1].startswith("2026-09-30 封存失败 · "),
           "磁盘只读" in _c1_r2[1],
           len(_c1_store.logs("2026-09-30", limit=999))),
          ("errorHint", True, True, _c1_n0))

    # 留痕失败不回退业务：log_period_event 抛异常 → 封存仍成功 + hint 尾缀「（留痕未记）」
    _c1_orig_lpe = _c1_store.log_period_event

    def _c1_log_boom(*a, **k):
        raise RuntimeError("log down")

    _c1_store.log_period_event = _c1_log_boom
    try:
        _c1_page._on_toggle_freeze()
        _c1_r3 = (_c1_page.lb_hint.text(), _c1_page.btn_freeze.text())
    finally:
        _c1_store.log_period_event = _c1_orig_lpe
    _c1_con = sqlite3.connect(_c1_db)
    _c1_st3 = _c1_con.execute(
        "SELECT state FROM holder_period_stat WHERE end_date='2026-09-30'").fetchone()[0]
    _c1_con.close()
    check("C组·C1·封存·留痕独立事务失败 → 业务仍生效（frozen）+ hint 尾缀「（留痕未记）」",
          (_c1_st3, _c1_r3[1], _c1_r3[0].endswith("（留痕未记）")),
          ("frozen", "重开", True))
    _c1_page._on_toggle_freeze()   # 回采集态，恢复基线
    _c1_changed.clear()
    _c1_says.clear()

    # ---- C1-5/6) 拉取户数：假 worker 注入（ui.holders_page.HolderFetchWorker）----
    class _C1FakeHolderWorker(QObject):
        done = Signal(object)
        failed = Signal(str)
        progress = Signal(str)
        plan: dict = {}

        def __init__(self, path, ends, fetcher=None):
            super().__init__()
            self._ends = list(ends)

        def run(self):
            end = self._ends[0]
            self.progress.emit(f"拉取股东户数 {end} · 第 1/1 期")
            if _C1FakeHolderWorker.plan.get("fail"):
                self.failed.emit(_C1FakeHolderWorker.plan["fail"])
                return
            self.done.emit([_C1NS(summary=f"{end} 拉取完成 · 有效 5 只 · 新增 0 行 · 修订 0 条")])

    def _c1_wait(page, timeout=3.0):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            app.processEvents()
            if not page._write_running and not page._threads:
                break
            time.sleep(0.01)
        app.processEvents()

    _c1_hp_orig = _c1_hp_mod.HolderFetchWorker
    _c1_hp_mod.HolderFetchWorker = _C1FakeHolderWorker
    _C1FakeHolderWorker.plan = {}
    _c1_l_before = len(_c1_store.logs("2026-09-30", limit=999))
    try:
        _c1_ok_start = _c1_page._start_fetch("2026-09-30")
        _c1_run_state = (_c1_page._write_running, _c1_page._write_kind, _c1_page._write_end,
                         _c1_page.btn_freeze.isEnabled(), _c1_page.btn_fetch.isEnabled(),
                         _c1_page.cb_write_ds.isEnabled(),
                         _c1_page.btn_new.isEnabled(), _c1_page.btn_refresh.isEnabled(),
                         _c1_page.btn_export.isEnabled(), _c1_page.ed_search.isEnabled(),
                         _c1_page.cb_year.isEnabled(), _c1_page.period_table.isEnabled(),
                         _c1_page.btn_check.isEnabled(), _c1_page.lb_write_state.text(),
                         _c1_page.lb_hint.text())
        _c1_wait(_c1_page)
    finally:
        _c1_hp_mod.HolderFetchWorker = _c1_hp_orig
    check("C组·C1·拉取·启动态：_write_running/kind=fetch；封存·拉取·口径·新建·刷新·导出·搜索·筛选·期次表·体检全禁",
          (_c1_ok_start, _c1_run_state[:13]),
          (True, (True, "fetch", "2026-09-30", False, False, False, False, False, False, False,
                  False, False, False)))
    check("C组·C1·拉取·启动状态字「拉取中…」+ 启动 hint 逐字",
          (_c1_run_state[13], _c1_run_state[14]),
          ("拉取中…", "正在拉取 2026-09-30 的股东户数（约 1–2 个请求，自动翻页）…"))
    _c1_l1 = _c1_store.logs("2026-09-30", limit=1)
    check("C组·C1·拉取成功·hint=IngestResult.summary；留痕 fetch（target=股东户数）；广播 1 次；态机复位",
          (_c1_page.lb_hint.text(), _c1_page._write_running, _c1_page.lb_write_state.text(),
           (_c1_l1[0].entity, _c1_l1[0].action, _c1_l1[0].target, _c1_l1[0].summary),
           _c1_changed, len(_c1_store.logs("2026-09-30", limit=999))),
          ("2026-09-30 拉取完成 · 有效 5 只 · 新增 0 行 · 修订 0 条", False, "写操作只影响本期",
           ("period", "fetch", "股东户数",
            "拉取 2026-09-30 · 2026-09-30 拉取完成 · 有效 5 只 · 新增 0 行 · 修订 0 条"),
           ["periods"], _c1_l_before + 1))
    check("C组·C1·拉取·完成后控件恢复（新建/刷新/搜索/筛选/期次表/体检回启用；导出回到空闲口径＝本期无档案→禁）+ 进度进状态栏",
          (_c1_page.btn_new.isEnabled(), _c1_page.btn_refresh.isEnabled(),
           _c1_page.btn_export.isEnabled(), _c1_page.ed_search.isEnabled(),
           _c1_page.cb_year.isEnabled(), _c1_page.period_table.isEnabled(),
           _c1_page.btn_check.isEnabled(), _c1_page.btn_freeze.isEnabled(),
           _c1_page.btn_fetch.isEnabled(), _c1_page.cb_write_ds.isEnabled(),
           any("拉取股东户数 2026-09-30" in s for s in _c1_says)),
          (True, True, False, True, True, True, True, True, True, True, True))
    check("C组·C1·拉取·留痕 Tab 首行动作「拉取」绿色（写数据）+ 对象「股东户数」",
          (_c1_page.log_model.data(_c1_page.log_model.index(0, 3)),
           _c1_page.log_model.data(_c1_page.log_model.index(0, 3), Qt.ForegroundRole),
           _c1_page.log_model.data(_c1_page.log_model.index(0, 2))),
          ("拉取", periods_page_mod.GREEN, "股东户数"))

    # 拉取失败：不留痕、不广播、态机复位
    _c1_changed.clear()
    _c1_says.clear()
    _c1_l_before = len(_c1_store.logs("2026-09-30", limit=999))
    _C1FakeHolderWorker.plan = {"fail": "网络超时"}
    _c1_hp_mod.HolderFetchWorker = _C1FakeHolderWorker
    try:
        _c1_page._start_fetch("2026-09-30")
        _c1_wait(_c1_page)
    finally:
        _c1_hp_mod.HolderFetchWorker = _c1_hp_orig
    check("C组·C1·拉取失败·hint「{end} 拉取失败 · friendly_error」；不留痕不广播；态机复位",
          (_c1_page.lb_hint.text(), _c1_page.lb_hint.objectName(), _c1_page._write_running,
           _c1_page.lb_write_state.text(), _c1_changed,
           len(_c1_store.logs("2026-09-30", limit=999)),
           _c1_page.btn_freeze.isEnabled(), _c1_page.btn_fetch.isEnabled()),
          (f"2026-09-30 拉取失败 · {_c1_fe('网络超时')}", "hint", False, "写操作只影响本期",
           [], _c1_l_before, True, True))

    # ---- C1-7) 回填：成功 / 取消 / 进度 / 互斥（假 Top10PeriodBackfillWorker）----
    class _C1FakeBackfillWorker(QObject):
        done = Signal(object)
        failed = Signal(str)
        progress = Signal(str)
        plan: dict = {}
        instances: list = []

        def __init__(self, path, dataset, end_date, poster=None):
            super().__init__()
            self._dataset = dataset
            self._end = end_date
            self._cancelled = False
            _C1FakeBackfillWorker.instances.append(self)

        def cancel(self):
            self._cancelled = True

        def run(self):
            self.progress.emit("第 1/9 页")
            t0 = time.monotonic()
            hold = float(_C1FakeBackfillWorker.plan.get("hold", 0.0))
            while time.monotonic() - t0 < hold:
                if _C1FakeBackfillWorker.plan.get("respect_cancel") and self._cancelled:
                    break
                time.sleep(0.005)
            if _C1FakeBackfillWorker.plan.get("fail"):
                self.failed.emit(_C1FakeBackfillWorker.plan["fail"])
                return
            if self._cancelled:
                self.failed.emit("已取消")
                return
            self.done.emit(_C1NS(pages=9, rows_fetched=40, elapsed_s=45.0, rows_new=0,
                                 rows_refreshed=0, boards_changed=0, scope=self._end))

    _c1_tp_orig = top10_page_mod.Top10PeriodBackfillWorker
    top10_page_mod.Top10PeriodBackfillWorker = _C1FakeBackfillWorker
    _c1_changed.clear()
    _c1_says.clear()
    _c1_l_before = len(_c1_store.logs("2026-09-30", limit=999))
    _C1FakeBackfillWorker.plan = {}
    _C1FakeBackfillWorker.instances = []
    try:
        _c1_bf_start = _c1_page._start_backfill("2026-09-30", "floatholders")
        _c1_wait(_c1_page)
    finally:
        top10_page_mod.Top10PeriodBackfillWorker = _c1_tp_orig
    _c1_l1 = _c1_store.logs("2026-09-30", limit=1)
    check("C组·C1·回填成功·hint「{end} 回填完成 · 9 页 · 40 行 · 45 s」；留痕 backfill（target=十大流通）；广播 1 次",
          (_c1_bf_start, _c1_page.lb_hint.text(), _c1_page._write_running,
           (_c1_l1[0].entity, _c1_l1[0].action, _c1_l1[0].target, _c1_l1[0].summary),
           _c1_changed, len(_c1_store.logs("2026-09-30", limit=999))),
          (True, "2026-09-30 回填完成 · 9 页 · 40 行 · 45 s", False,
           ("period", "backfill", "十大流通", "回填 2026-09-30 · 9 页 · 40 行 · 45 s"),
           ["periods"], _c1_l_before + 1))
    check("C组·C1·回填·worker 参数（口径 floatholders / 期次）+ 状态栏含「回填 十大流通 2026-09-30 · 第 1/9 页」",
          ((_C1FakeBackfillWorker.instances[0]._dataset,
            _C1FakeBackfillWorker.instances[0]._end),
           any(s.startswith("回填 十大流通 2026-09-30 · 第 1/9 页") for s in _c1_says)),
          (("floatholders", "2026-09-30"), True))
    check("C组·C1·回填·留痕 Tab 首行动作「回填」绿色 + 对象「十大流通」+ 摘要逐字",
          (_c1_page.log_model.data(_c1_page.log_model.index(0, 3)),
           _c1_page.log_model.data(_c1_page.log_model.index(0, 3), Qt.ForegroundRole),
           _c1_page.log_model.data(_c1_page.log_model.index(0, 2)),
           _c1_page.log_model.data(_c1_page.log_model.index(0, 4))),
          ("回填", periods_page_mod.GREEN, "十大流通", "回填 2026-09-30 · 9 页 · 40 行 · 45 s"))

    # 回填运行中 + 取消
    _c1_changed.clear()
    _c1_says.clear()
    _c1_l_before = len(_c1_store.logs("2026-09-30", limit=999))
    _C1FakeBackfillWorker.plan = {"hold": 0.6, "respect_cancel": True}
    _C1FakeBackfillWorker.instances = []
    top10_page_mod.Top10PeriodBackfillWorker = _C1FakeBackfillWorker
    try:
        _c1_page._start_backfill("2026-09-30", "floatholders")
        _c1_run_state2 = (_c1_page._write_running, _c1_page._write_kind,
                          _c1_page.btn_backfill.text(), _c1_page.btn_backfill.isEnabled(),
                          _c1_page.btn_backfill.toolTip(), _c1_page.lb_write_state.text(),
                          _c1_page.btn_freeze.isEnabled(), _c1_page.btn_fetch.isEnabled(),
                          _c1_page.cb_write_ds.isEnabled())
        _c1_page._on_backfill_clicked()      # 请求取消
        _c1_cancel_state = (_c1_page._cancel_requested,
                            _C1FakeBackfillWorker.instances[0]._cancelled,
                            _c1_page.btn_backfill.text(), _c1_page.btn_backfill.isEnabled(),
                            _c1_page.btn_backfill.toolTip(), _c1_page.lb_write_state.text(),
                            _c1_page.lb_hint.text())
        _c1_page._on_backfill_clicked()      # 取消中重复点：忽略（不抛）
        _c1_wait(_c1_page)
    finally:
        top10_page_mod.Top10PeriodBackfillWorker = _c1_tp_orig
    check("C组·C1·回填运行中：按钮「取消」可点、状态字「回填中… 可取消」、其余写控件禁用",
          _c1_run_state2,
          (True, "backfill", "取消", True, "点击取消：当前页返回后停止，本期不写入",
           "回填中… 可取消", False, False, False))
    check("C组·C1·回填取消请求：_cancel_requested / worker.cancel() 被调；按钮「取消中…」禁用；hint 逐字",
          _c1_cancel_state,
          (True, True, "取消中…", False, "正在取消：当前页返回后停止，本期不写入",
           "回填中… 可取消", "正在取消…（当前页返回后停止，本期不写入）"))
    check("C组·C1·回填已取消：hint「已取消 · {end} 未写入」；不留痕不广播；按钮回「刷新」；态机复位",
          (_c1_page.lb_hint.text(), _c1_page._write_running, _c1_page.lb_write_state.text(),
           _c1_page.btn_backfill.text(), _c1_page.btn_backfill.isEnabled(),
           _c1_changed, len(_c1_store.logs("2026-09-30", limit=999))),
          ("已取消 · 2026-09-30 未写入", False, "写操作只影响本期", "刷新", True, [],
           _c1_l_before))

    # 回填失败：失败文案、不留痕不广播
    _c1_changed.clear()
    _c1_l_before = len(_c1_store.logs("2026-09-30", limit=999))
    _C1FakeBackfillWorker.plan = {"fail": "接口 500"}
    top10_page_mod.Top10PeriodBackfillWorker = _C1FakeBackfillWorker
    try:
        _c1_page._start_backfill("2026-09-30", "holders")
        _c1_wait(_c1_page)
    finally:
        top10_page_mod.Top10PeriodBackfillWorker = _c1_tp_orig
    check("C组·C1·回填失败·hint「回填失败 · friendly_error」；不留痕不广播；复位",
          (_c1_page.lb_hint.text(), _c1_page._write_running, _c1_page.lb_write_state.text(),
           _c1_changed, len(_c1_store.logs("2026-09-30", limit=999))),
          (f"回填失败 · {_c1_fe('接口 500')}", False, "写操作只影响本期", [], _c1_l_before))

    # ---- C1-8) 互斥：写中禁体检 + 体检中禁写；窗口外程序调用拦截 ----
    _c1_l_before = len(_c1_store.logs("2026-09-30", limit=999))
    _c1_page.select_period("2024-06-30")
    _c1_w_out = (_c1_page._start_backfill("2024-06-30", "floatholders"), _c1_page.lb_hint.text(),
                 _c1_page._write_running)
    _c1_page.select_period("2026-09-30")
    check("C组·C1·互斥·窗口外期程序调用 _start_backfill → False + hint 逐字，不启动",
          _c1_w_out,
          (False, "2024-06-30 不在十大股东回填窗口内（最近 8 个已完成季末）", False))
    _C1FakeBackfillWorker.plan = {"hold": 0.5, "respect_cancel": True}
    top10_page_mod.Top10PeriodBackfillWorker = _C1FakeBackfillWorker
    try:
        _c1_page._start_backfill("2026-09-30", "floatholders")
        _c1_m1 = (_c1_page._start_check("all"), _c1_page.lb_hint.text(),
                  _c1_page._start_fetch("2026-09-30"), _c1_page._start_backfill("2026-09-30"),
                  _c1_page._on_toggle_freeze(), _c1_page.lb_hint.text())
        app.processEvents()
        _c1_page._on_backfill_clicked()
        _c1_wait(_c1_page)
    finally:
        top10_page_mod.Top10PeriodBackfillWorker = _c1_tp_orig
    check("C组·C1·互斥·写运行中 _start_check → False + hint「写操作进行中，完成后再试」；_start_fetch/_start_backfill/_on_toggle_freeze 均被拦",
          _c1_m1,
          (False, "写操作进行中，完成后再试", False, False, None, "写操作进行中，完成后再试"))
    check("C组·C1·互斥·写运行中被拦的写请求不留痕",
          len(_c1_store.logs("2026-09-30", limit=999)), _c1_l_before)
    _c1_page._check_running = True
    _c1_page._apply_write_ui()
    _c1_m2 = (_c1_page.btn_freeze.isEnabled(), _c1_page.btn_fetch.isEnabled(),
              _c1_page.btn_backfill.isEnabled(), _c1_page.cb_write_ds.isEnabled(),
              _c1_page.btn_freeze.toolTip(), _c1_page.btn_backfill.toolTip(),
              _c1_page._start_fetch("2026-09-30"), _c1_page._start_backfill("2026-09-30"),
              _c1_page.btn_check.text(), _c1_page.btn_check.isEnabled())
    _c1_page._check_running = False
    _c1_page._apply_write_ui()
    check("C组·C1·互斥·体检运行中→写操作四控件禁用 + 提示「体检进行中，完成后再试」；_start_fetch/_start_backfill False；体检按钮「取消」可点",
          _c1_m2,
          (False, False, False, False, "体检进行中，完成后再试", "体检进行中，完成后再试",
           False, False, "取消", True))
    check("C组·C1·互斥·体检复位后写操作控件恢复可用",
          (_c1_page.btn_freeze.isEnabled(), _c1_page.btn_fetch.isEnabled(),
           _c1_page.btn_backfill.isEnabled(), _c1_page.cb_write_ds.isEnabled()),
          (True, True, True, True))

    # ---- C1-9) 跨页广播扇出（fake 宿主）+ 三页真实 refresh_from_peer / data_changed ----
    class _C1FakeBroadcastPage:
        def __init__(self, name, log, boom=False, emit_back=False):
            self.name = name
            self.log = log
            self.boom = boom
            self.emit_back = emit_back

        def refresh_from_peer(self, source):
            self.log.append((self.name, source))
            if self.boom:
                raise RuntimeError("peer boom")
            if self.emit_back:
                _c1_fake_win._broadcast_data_changed("loop")

    class _C1FakeWin:
        pass

    _c1_fake_calls: list = []
    _c1_fake_win = _C1FakeWin()
    _c1_fake_win._broadcasting = False
    _c1_fake_win._pages = {
        "periods": _C1FakeBroadcastPage("periods", _c1_fake_calls),
        "holders": _C1FakeBroadcastPage("holders", _c1_fake_calls),
        "top10": _C1FakeBroadcastPage("top10", _c1_fake_calls),
        "boom": _C1FakeBroadcastPage("boom", _c1_fake_calls, boom=True),
        "loop": _C1FakeBroadcastPage("loop", _c1_fake_calls, emit_back=True),
        "plain": object(),
    }
    _C1FakeWin._broadcast_data_changed = MainWindow._broadcast_data_changed
    _c1_fake_win._broadcast_data_changed("periods")
    check("C组·C1·广播扇出·跳过 source 自己；只调有 refresh_from_peer 的页；单页异常不打断；重入被 guard 挡下；_broadcasting 复位",
          (sorted(_c1_fake_calls),
           _c1_fake_win._broadcasting,
           [c for c in _c1_fake_calls if c[0] == "periods"]),
          (sorted([("holders", "periods"), ("top10", "periods"), ("boom", "periods"),
                   ("loop", "periods")]),
           False, []))
    check("C组·C1·广播·重入 guard：扇出中再调用直接返回（loop 页仅被调 1 次）",
          [c[0] for c in _c1_fake_calls].count("loop"), 1)

    _c1_calls2: list = []
    _c1_orig_reload = _c1_page.reload

    def _c1_spy_reload(keep_end=None, hint=True):
        _c1_calls2.append((keep_end, hint))
        return _c1_orig_reload(keep_end=keep_end, hint=hint)

    _c1_page.reload = _c1_spy_reload
    try:
        _c1_page.refresh_from_peer("holders")
        _c1_r_a = list(_c1_calls2)
        _c1_calls2.clear()
        _c1_page._write_running = True
        _c1_page.refresh_from_peer("holders")
        _c1_r_b = list(_c1_calls2)
        _c1_page._write_running = False
        _c1_page._check_running = True
        _c1_page.refresh_from_peer("holders")
        _c1_r_c = list(_c1_calls2)
    finally:
        _c1_page._check_running = False
        _c1_page.reload = _c1_orig_reload
    check("C组·C1·PeriodsPage.refresh_from_peer·空闲→ reload(keep_end=当前期, hint=False)；写/体检运行中→ 直接 return",
          (_c1_r_a, _c1_r_b, _c1_r_c),
          ([("2026-09-30", False)], [], []))
    check("C组·C1·广播接口·三页都有 data_changed（Signal）与 refresh_from_peer（callable）",
          (hasattr(_c1_hp_mod.HoldersPage, "data_changed"),
           callable(getattr(_c1_hp_mod.HoldersPage, "refresh_from_peer", None)),
           hasattr(top10_page_mod.Top10Page, "data_changed"),
           callable(getattr(top10_page_mod.Top10Page, "refresh_from_peer", None)),
           hasattr(periods_page_mod.PeriodsPage, "data_changed"),
           callable(getattr(periods_page_mod.PeriodsPage, "refresh_from_peer", None))),
          (True, True, True, True, True, True))
    # 真实页面：holders 拉取完成发 data_changed；top10 回填完成发 data_changed；接收只读不反发
    _c1_hp_changed: list = []
    _c1_hp = _c1_hp_mod.HoldersPage(store=_HStoreRoute(_c1_db))
    _c1_hp.data_changed.connect(lambda s: _c1_hp_changed.append(s))
    _c1_hp._on_fetch_done([])
    _c1_hp.refresh_from_peer("periods")
    check("C组·C1·HoldersPage._on_fetch_done 发 data_changed('holders')；refresh_from_peer 不反发",
          _c1_hp_changed, ["holders"])
    if hasattr(_c1_hp, "shutdown"):
        _c1_hp.shutdown()
    _c1_hp.deleteLater()
    app.processEvents()
    _c1_tp_changed: list = []
    _c1_tp = top10_page_mod.Top10Page(store=top10_mod.Top10Store(_c1_db))
    _c1_tp.data_changed.connect(lambda s: _c1_tp_changed.append(s))
    _c1_tp._backfill = ("cur", "floatholders", "2026-09-30")
    _c1_tp._backfill_cancel_requested = False
    _c1_tp._on_backfill_done(_C1NS(pages=9, rows_fetched=40, elapsed_s=45.0, rows_new=0,
                                   rows_refreshed=0, boards_changed=0, scope="2026-09-30"))
    _c1_tp.refresh_from_peer("periods")
    check("C组·C1·Top10Page._on_backfill_done 发 data_changed('top10')；refresh_from_peer 不反发",
          _c1_tp_changed, ["top10"])
    if hasattr(_c1_tp, "shutdown"):
        _c1_tp.shutdown()
    _c1_tp.deleteLater()
    app.processEvents()

    # ---- C1-10) apply_preset：清筛选 + 选期 + 设口径 ----
    _c1_page.cb_year.setCurrentIndex(_c1_page.cb_year.findData("2024"))
    _c1_page.cb_kind.setCurrentIndex(_c1_page.cb_kind.findData("FY"))
    _c1_page.cb_status.setCurrentIndex(_c1_page.cb_status.findData("gap"))
    _c1_page.chk_archive.setChecked(True)
    _c1_page.ed_stock.setText("600519")
    _c1_page.ed_search.setText("不存在关键词zzz")
    _c1_page.select_period("2024-12-31")
    _c1_preset = _c1_page.apply_preset(end_date="2026-09-30", dataset="holders")
    check("C组·C1·apply_preset·清全部筛选（年份/类型/状态/仅有档案/股票/搜索）+ 选中 2026-09-30 + 口径切 holders",
          (_c1_preset, _c1_page.cb_year.currentData() or "", _c1_page.cb_kind.currentData() or "",
           _c1_page.cb_status.currentData() or "", _c1_page.chk_archive.isChecked(),
           _c1_page.ed_stock.text(), _c1_page.ed_search.text(),
           _c1_page._tag_filter, _c1_page._selected_end,
           _c1_page.cb_write_ds.currentData()),
          (True, "", "", "", False, "", "", "", "2026-09-30", "holders"))
    _c1_preset_none = (_c1_page.apply_preset(end_date="1999-12-31"),
                       _c1_page.lb_hint.text())
    check("C组·C1·apply_preset·不存在的期 → False + hint「未找到报告期 …」",
          _c1_preset_none, (False, "未找到报告期 1999-12-31"))
    _c1_page.select_period("2026-06-30")
    _c1_preset_empty = (_c1_page.apply_preset(), _c1_page._selected_end)
    check("C组·C1·apply_preset·空 end_date → 不选期返回 True（保留当前期 2026-06-30）",
          _c1_preset_empty, (True, "2026-06-30"))
    _c1_page.select_period("2026-09-30")
    _c1_page.apply_preset(end_date="2026-09-30", dataset="floatholders")
    check("C组·C1·apply_preset·dataset 非法值不覆盖当前口径（仍 floatholders）",
          _c1_page.cb_write_ds.currentData(), "floatholders")

    # ---- C1-11) goto_operation 扩参（真实 MainWindow，临时 store 注入）----
    _c1_pd_orig = periods_page_mod.default_store
    periods_page_mod.default_store = lambda: _c1_store
    _c1_win = None
    try:
        _c1_win = MainWindow()
        app.processEvents()
        _c1_g1 = _c1_win.goto_operation("periods", end_date="2026-06-30")
        _c1_wpage = _c1_win._pages.get("periods")
        _c1_g_state = (_c1_g1, _c1_win.stack.currentWidget() is _c1_wpage,
                       _c1_wpage._selected_end if _c1_wpage is not None else "",
                       _c1_wpage.cb_write_ds.currentData() if _c1_wpage is not None else "")
        _c1_win.goto_operation("periods", end_date="2026-09-30", dataset="holders")
        _c1_g_state2 = (_c1_win._pages["periods"]._selected_end,
                        _c1_win._pages["periods"].cb_write_ds.currentData())
        _c1_g3 = _c1_win.goto_operation("no_such_op")
        _c1_g4 = _c1_win.goto_operation("periods")
    finally:
        if _c1_win is not None:
            _c1_win.close()
            _c1_win.deleteLater()
            app.processEvents()
        periods_page_mod.default_store = _c1_pd_orig
    check("C组·C1·goto_operation·goto_operation('periods', end_date='2026-06-30') → 落页并预选 2026-06-30",
          _c1_g_state[:3], (True, True, "2026-06-30"))
    check("C组·C1·goto_operation·带 dataset='holders' → 落页并设口径 holders、选期 2026-09-30",
          _c1_g_state2, ("2026-09-30", "holders"))
    check("C组·C1·goto_operation·不存在 op → False；仅 op_id（旧调用形态）仍 True",
          (_c1_g3, _c1_g4), (False, True))
    # 既有 preset_code 路径保持兼容：未绑定方法 + 假 op_list / _pages
    _c1_preset_seen: list = []
    _c1_fake_page = QWidget()
    _c1_fake_page.preset_code = lambda code: _c1_preset_seen.append(code)

    class _C1OpItem:
        def data(self, role):
            return "fakeop"

    class _C1OpList:
        def count(self):
            return 1

        def item(self, row):
            return _C1OpItem()

        def setCurrentRow(self, row):
            pass

    class _C1FakeGotoWin:
        pass

    _c1_gw = _C1FakeGotoWin()
    _c1_gw.op_list = _C1OpList()
    _c1_gw._pages = {"fakeop": _c1_fake_page}
    _c1_gw._broadcasting = False
    _c1_g5 = MainWindow.goto_operation(_c1_gw, "fakeop", code="600519")
    _c1_fake_page.deleteLater()
    app.processEvents()
    check("C组·C1·goto_operation·向后兼容：无 apply_preset 的页仍走 preset_code(code)",
          (_c1_g5, _c1_preset_seen), (True, ["600519"]))

    # ---- C1-12) 留痕 store 方法 log_period_event：白名单 / 截断 / 非法期次 ----
    _c1_before = len(_c1_store.logs("2026-09-30", limit=999))
    _c1_ok = _c1_store.log_period_event(
        "2026-09-30", "backfill", target="十大股东",
        summary="回填 2026-09-30 · " + "长" * 300)
    _c1_tail = _c1_store.logs("2026-09-30", limit=1)[0]
    check("C组·C1·log_period_event·成功 True；summary 经 _log_clip 截到 200 字（199+…）；ts_code 空 / entity period",
          (_c1_ok, len(_c1_tail.summary), _c1_tail.summary.endswith("…"),
           _c1_tail.entity, _c1_tail.ts_code, _c1_tail.target,
           len(_c1_store.logs("2026-09-30", limit=999))),
          (True, 200, True, "period", "", "十大股东", _c1_before + 1))
    _c1_bad1 = _pa_err(lambda: _c1_store.log_period_event("2026-09-30", "activate"))
    _c1_bad2 = _pa_err(lambda: _c1_store.log_period_event("2026-09-30", "create"))
    _c1_bad3 = _pa_err(lambda: _c1_store.log_period_event("2026/13/40", "freeze"))
    check("C组·C1·log_period_event·非法 action（activate / 档案动作 create）→ 留痕事件无效且 0 行；非法期次报错",
          (_c1_bad1, _c1_bad2, _c1_bad3, len(_c1_store.logs("2026-09-30", limit=999))),
          ("留痕事件无效：period/activate", "留痕事件无效：period/create",
           "报告期格式无效：'2026/13/40'", _c1_before + 1))
    _c1_upd = _c1_store.log_period_event(
        "2026-09-30", "update", target="期级备注", field="memo",
        old_value="", new_value="本期补录", summary="修改期级备注")
    _c1_u = _c1_store.logs("2026-09-30", limit=1)[0]
    check("C组·C1·log_period_event·update（A2 预留）：field=memo / old_value 空 / new_value / target=期级备注",
          (_c1_upd, _c1_u.entity, _c1_u.action, _c1_u.target, _c1_u.field,
           _c1_u.old_value, _c1_u.new_value),
          (True, "period", "update", "期级备注", "memo", "", "本期补录"))
    check("C组·C1·LOG_ACTION_COLORS·freeze/reopen → 深灰 DARK；fetch/backfill → 绿 GREEN（保持写→绿 / 改→深灰语义）",
          (periods_page_mod.LOG_ACTION_COLORS["freeze"].name(),
           periods_page_mod.LOG_ACTION_COLORS["reopen"].name(),
           periods_page_mod.LOG_ACTION_COLORS["fetch"].name(),
           periods_page_mod.LOG_ACTION_COLORS["backfill"].name()),
          (periods_page_mod.DARK.name(), periods_page_mod.DARK.name(),
           periods_page_mod.GREEN.name(), periods_page_mod.GREEN.name()))

    # ---- C1-13) 守门：P1-7 零 DDL（C3 后为 5 表 7 显式索引）；文案同步 4 处；隔离 ----
    _c1_con = sqlite3.connect(_c1_db)
    _c1_tabs = sorted(r[0] for r in _c1_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'period_%'"))
    _c1_idxs = sorted(r[0] for r in _c1_con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name LIKE 'period_%' "
        "AND name NOT LIKE 'sqlite_autoindex%'"))
    _c1_con.close()
    check("C组·C1·守门·P1-7 零 DDL（阶段二后复核）：period_% 为 6 表 10 显式索引",
          (_c1_tabs, _c1_idxs),
          (["period_eval_item", "period_file", "period_item_log", "period_link", "period_memo", "period_note"],
           ["idx_eval_item_pool", "idx_eval_item_stock", "idx_eval_item_veto",
            "idx_period_file_archive", "idx_period_file_sha", "idx_period_link_archive",
            "idx_period_log_code", "idx_period_log_end",
            "uq_period_file_path", "uq_period_link_url"]))
    _c1_footer = periods_page_mod.FOOTER_TEXT
    _c1_footer_expect = ("本页管 期次 / 档案 / 写操作（封存·重开·拉取·回填）；"
                         "托管副本存于 data/report_files/，请与 data/rating.db 一起备份")
    check("C组·C1·文案·FOOTER_TEXT 新逐字 + 长度 ≤140 + 含 data/report_files 与 data/rating.db + 以「一起备份」结尾",
          (_c1_footer == _c1_footer_expect,
           len(_c1_footer) <= 140, "data/report_files" in _c1_footer,
           "data/rating.db" in _c1_footer, _c1_footer.endswith("一起备份"),
           _c1_page.lb_footer.text() == _c1_footer),
          (True, True, True, True, True, True))
    check("C组·C1·文案·覆盖 Tab 提示已改为「本页上方『本期写操作』」；留痕 Tab tooltip 追加封存/重开/拉取/回填（三关键词仍在）",
          ("回填 / 拉取已可在本页上方「本期写操作」进行" in _c1_page.lb_coverage_note.text(),
           "封存 / 重开 / 拉取 / 回填" in _c1_page.tabs.tabToolTip(4),
           all(k in _c1_page.tabs.tabToolTip(4) for k in ("操作留痕", "修订日志", "period_item_log"))),
          (True, True, True))
    check("C组·C1·隔离·临时库/hosted_root 均在 _temp_paths；仓库 data/report_files 不存在",
          (all(_p in _temp_paths for _p in (_c1_db, _c1_hosted)),
           os.path.exists(os.path.join(_a2_repo, "data", "report_files"))),
          (True, False))
    _c1_page.shutdown()
    _c1_page.deleteLater()
    app.processEvents()

    # ==== 11.12) 报告期档案 C 组 C2：两处【报告期管理】跳转（goto_operation）+ tooltip（旧对话框 C3 已退场）====
    _c2_hp = _c1_hp_mod.HoldersPage(store=_HStoreRoute(_c1_db))
    app.processEvents()
    _c2_tp = top10_page_mod.Top10Page(store=top10_mod.Top10Store(_c1_db))
    app.processEvents()

    check("C组·C2·股东变化·【报告期管理】tooltip 改为「去新页…（自动选中当前报告期）」逐字",
          _c2_hp.btn_periods.toolTip(),
          "去【报告期管理】页：查看期次状态、拉取/刷新、封存/重开、修订日志（自动选中当前报告期）")
    _c2_tip = _c2_tp.btn_periods.toolTip()
    check("C组·C2·十大股东·【报告期管理】tooltip 追加第 3 行「点击后在新页选中该期次与当前口径」，旧三关键词保留",
          (_c2_tip.splitlines(),
           all(k in _c2_tip for k in ("报告期", "三视角", "不是只针对当前这只股票"))),
          (["查看各报告期覆盖与回填状态、按期回填/刷新（只读写 top10_* 表）",
            "三视角都可用：按「报告期 × 口径」操作，不是只针对当前这只股票",
            "点击后在新页选中该期次与当前口径"], True))

    def _c2_bind_window(page, fake):
        """类级替换 page.window()（离屏单页没有 MainWindow 宿主），返回类以便改写/还原。"""
        cls = type(page)
        cls.window = lambda self: fake
        return cls

    def _c2_unbind_window(cls):
        try:
            delattr(cls, "window")
        except AttributeError:
            pass

    # ---- C2-1) 股东变化：有 goto_operation → 跳转；_busy → return；无宿主 → 不做事不报错 ----
    _c2_hcalls: list = []

    class _C2HostOK:
        def goto_operation(self, op_id, code="", **kw):
            _c2_hcalls.append((op_id, code, kw))
            return True

    _c2_hp._cur_end = "2026-06-30"
    _c2_hcls = _c2_bind_window(_c2_hp, _C2HostOK())
    try:
        _c2_hp.open_period_dialog()
        _c2_h1 = list(_c2_hcalls)
        _c2_hp._busy = True
        _c2_hp.open_period_dialog()
        _c2_h2 = list(_c2_hcalls)
        _c2_hp._busy = False
        _c2_hcls.window = lambda self: object()
        _c2_hp.open_period_dialog()
        _c2_h3 = list(_c2_hcalls)
    finally:
        _c2_unbind_window(_c2_hcls)
        _c2_hp._busy = False
    check("C组·C2·股东变化·点【报告期管理】→ 跳转 ('periods', end_date=当前期 2026-06-30)",
          _c2_h1, [("periods", "", {"end_date": "2026-06-30"})])
    check("C组·C2·股东变化·_busy=True 时 open_period_dialog 直接 return（不跳转）",
          _c2_h2, _c2_h1)
    check("C组·C2·股东变化·宿主无 goto_operation（单页离线构造）→ 不跳转、不抛异常（C3 旧对话框已退场）",
          _c2_h3, _c2_h1)

    # ---- C2-2) 十大股东：跳转带 dataset；_busy → return；无宿主 → 不做事不报错 ----
    _c2_tcalls: list = []

    class _C2THostOK:
        def goto_operation(self, op_id, code="", **kw):
            _c2_tcalls.append((op_id, code, kw))
            return True

    _c2_tp._cur_end = "2026-09-30"
    _c2_tp._dataset = "floatholders"
    _c2_tcls = _c2_bind_window(_c2_tp, _C2THostOK())
    try:
        _c2_tp.open_period_dialog()
        _c2_t1 = list(_c2_tcalls)
        _c2_tp._busy = True
        _c2_tp.open_period_dialog()
        _c2_t2 = list(_c2_tcalls)
        _c2_tp._busy = False
        _c2_tp._dataset = "holders"
        _c2_tp._cur_end = "2026-06-30"
        _c2_tp.open_period_dialog()
        _c2_t3 = list(_c2_tcalls)[-1]
        _c2_t3_all = list(_c2_tcalls)
        _c2_tcls.window = lambda self: object()
        _c2_tp.open_period_dialog()
        _c2_t4 = list(_c2_tcalls)
    finally:
        _c2_unbind_window(_c2_tcls)
        _c2_tp._busy = False
    check("C组·C2·十大股东·点【报告期管理】→ 跳转 ('periods', end_date=当前期 2026-09-30, dataset=当前口径 floatholders)",
          _c2_t1, [("periods", "", {"end_date": "2026-09-30", "dataset": "floatholders"})])
    check("C组·C2·十大股东·口径切到 holders → 跳转带 dataset='holders' 与当前期 2026-06-30",
          _c2_t3, ("periods", "", {"end_date": "2026-06-30", "dataset": "holders"}))
    check("C组·C2·十大股东·_busy=True 时 open_period_dialog 直接 return（不跳转）",
          _c2_t2, _c2_t1)
    check("C组·C2·十大股东·宿主无 goto_operation → 不跳转、不抛异常（C3 旧对话框已退场）",
          _c2_t4, _c2_t3_all)

    # ---- C2-3) 真实 MainWindow 集成：从两页点按钮落到 periods 页并选中当前期 / 口径；无广播环 ----
    _c2_pd_orig = periods_page_mod.default_store
    _c2_hd_orig = _c1_hp_mod.default_store
    _c2_td_orig = top10_page_mod.default_store
    periods_page_mod.default_store = lambda: _c1_store
    _c1_hp_mod.default_store = lambda: _HStoreRoute(_c1_db)
    top10_page_mod.default_store = lambda: top10_mod.Top10Store(_c1_db)
    _c2_win = None
    try:
        _c2_win = MainWindow()
        app.processEvents()
        _c2_ok_h = _c2_win.goto_operation("holders")
        _c2_hw = _c2_win._pages.get("holders")
        _c2_hw._cur_end = "2026-06-30"
        _c2_hw.open_period_dialog()
        app.processEvents()
        _c2_pw = _c2_win._pages.get("periods")
        _c2_r1 = (_c2_ok_h, _c2_hw is not None, _c2_pw is not None,
                  _c2_win.stack.currentWidget() is _c2_pw,
                  _c2_pw._selected_end if _c2_pw is not None else "",
                  _c2_win._broadcasting)
        _c2_ok_t = _c2_win.goto_operation("top10")
        _c2_tw = _c2_win._pages.get("top10")
        _c2_tw._cur_end = "2026-09-30"
        _c2_tw._dataset = "holders"
        _c2_tw.open_period_dialog()
        app.processEvents()
        _c2_r2 = (_c2_ok_t, _c2_tw is not None,
                  _c2_win.stack.currentWidget() is _c2_pw,
                  _c2_pw._selected_end if _c2_pw is not None else "",
                  _c2_pw.cb_write_ds.currentData() if _c2_pw is not None else "",
                  _c2_win._broadcasting)
    finally:
        if _c2_win is not None:
            _c2_win.close()
            _c2_win.deleteLater()
            app.processEvents()
        periods_page_mod.default_store = _c2_pd_orig
        _c1_hp_mod.default_store = _c2_hd_orig
        top10_page_mod.default_store = _c2_td_orig
    check("C组·C2·集成·MainWindow 内从股东变化点【报告期管理】→ 当前页=periods、选中 2026-06-30、_broadcasting 未卡死",
          _c2_r1, (True, True, True, True, "2026-06-30", False))
    check("C组·C2·集成·MainWindow 内从十大股东点【报告期管理】→ 当前页=periods、选中 2026-09-30 且口径切到 holders",
          _c2_r2, (True, True, True, "2026-09-30", "holders", False))

    if hasattr(_c2_hp, "shutdown"):
        _c2_hp.shutdown()
    if hasattr(_c2_tp, "shutdown"):
        _c2_tp.shutdown()
    _c2_hp.deleteLater()
    _c2_tp.deleteLater()
    app.processEvents()


    # ==== 11.13) 报告期档案 C 组 C3：A2 期级备注（period_memo）+ 旧对话框退场守门 ====
    from pathlib import Path as _C3Path  # noqa: E402
    import importlib.util as _c3_ilu  # noqa: E402
    import inspect as _c3_inspect  # noqa: E402

    _c3_db = _tmp("selfcheck_periods_c3.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_c3_db + _ext):
            os.remove(_c3_db + _ext)
    _HStoreRoute(_c3_db).ensure_schema()
    top10_mod.Top10Store(_c3_db).ensure_schema()
    _c3_con = sqlite3.connect(_c3_db)
    _c3_con.executescript(
        "CREATE TABLE IF NOT EXISTS dim_stock ("
        "code TEXT PRIMARY KEY, name TEXT, exchange TEXT, first_seen TEXT, last_seen TEXT, "
        "active INTEGER DEFAULT 1, list_date TEXT, delist_date TEXT, list_status TEXT);"
        "DELETE FROM dim_stock; DELETE FROM dim_report_period; DELETE FROM holder_period_stat;"
        "DELETE FROM holder_num_revision;"
    )
    _c3_con.execute(
        "INSERT INTO dim_stock(code,name,exchange,active,list_status) VALUES ('600519','贵州茅台','SH',1,'L')")
    for _e, _k, _y, _dl in (("2026-09-30", "Q3", 2026, "2026-10-31"),
                            ("2026-06-30", "H1", 2026, "2026-08-31")):
        _c3_con.execute(
            "INSERT INTO dim_report_period(end_date,kind,fiscal_year,deadline,created_at,note) "
            "VALUES (?,?,?,?,'2025-01-01 00:00:00','')", (_e, _k, _y, _dl))
    _c3_con.execute(
        "INSERT INTO holder_period_stat(end_date,fetched_at,run_id,pages,raw_rows,raw_codes,"
        "valid_codes,valid_shsz,bj_codes,null_codes,multi_codes,revised_codes,max_ann_date,"
        "state,frozen,new_after_freeze) VALUES "
        "('2026-09-30','2026-10-29 10:00:00',7,3,400,5,5,5,0,1,2,1,'2026-10-28','stable',0,0)")
    _c3_con.commit()

    def _c3_old_sig():
        out = {}
        for _t in ("dim_stock", "dim_report_period", "holder_period_stat"):
            _rows = _c3_con.execute(f"SELECT * FROM {_t} ORDER BY 1").fetchall()
            out[_t] = (len(_rows), repr([tuple(r) for r in _rows]))
        return out

    _c3_old_before = _c3_old_sig()
    _c3_con.close()
    _c3_hosted = _tmp("selfcheck_report_files_hosted_c3")
    _c3_store = pa_mod.PeriodArchiveStore(
        _c3_db, now_fn=lambda: "2026-12-21 11:00:00", hosted_root=_c3_hosted)
    _c3_store.ensure_schema()

    # ---- C3-1) A2 数据层：period_memo 表 / 常量 / memo_of / set_memo ----
    _c3_con = sqlite3.connect(_c3_db)
    _c3_tabs = sorted(r[0] for r in _c3_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'period_%'"))
    _c3_has_memo = _c3_con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='period_memo'").fetchone() is not None
    _c3_info = _c3_con.execute("PRAGMA table_info(period_memo)").fetchall()
    _c3_cols = [r[1] for r in _c3_info]
    _c3_pk = [r[1] for r in _c3_info if r[5]]
    _c3_fk = _c3_con.execute("PRAGMA foreign_key_list(period_memo)").fetchall()
    _c3_idx_all = sorted(r[0] for r in _c3_con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name LIKE 'period_%' "
        "AND name NOT LIKE 'sqlite_autoindex%'"))
    _c3_con.close()
    check("C组·C3·A2·period_memo 存在（3 列 / end_date 主键 / 无外键）；period_% 共 6 表 10 显式索引（autoindex 不计）",
          (_c3_has_memo, _c3_cols, _c3_pk, _c3_fk, _c3_tabs, len(_c3_idx_all)),
          (True, ["end_date", "memo", "updated_at"], ["end_date"], [],
           ["period_eval_item", "period_file", "period_item_log", "period_link", "period_memo", "period_note"], 10))
    check("C组·C3·A2·常量 MAX_PERIOD_MEMO=500；clean_period_memo 去首尾空白、500 字通过、501 字报错逐字",
          (pa_mod.MAX_PERIOD_MEMO, pa_mod.clean_period_memo("  补录说明  "),
           len(pa_mod.clean_period_memo("长" * 500)),
           _pa_err(lambda: pa_mod.clean_period_memo("长" * 501))),
          (500, "补录说明", 500, "期级备注过长（≤500 字）"))

    # 旧库（无 period_memo）：SCHEMA 切掉 period_memo 段 → ensure_schema 幂等补建，旧行保持
    _c3_leg = _tmp("selfcheck_periods_c3_legacy.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_c3_leg + _ext):
            os.remove(_c3_leg + _ext)
    _c3_leg_con = sqlite3.connect(_c3_leg)
    _c3_leg_con.executescript(
        pa_mod.SCHEMA.split("CREATE TABLE IF NOT EXISTS period_memo")[0])
    _c3_leg_con.execute(
        "INSERT INTO period_note(ts_code,end_date,conclusion,tags,memo,thesis,created_at,updated_at) "
        "VALUES ('600519','2026-09-30','ok','已读','旧备注','旧要点','2026-10-01 09:00:00','2026-10-02 10:00:00')")
    _c3_leg_con.commit()
    _c3_leg_tabs0 = sorted(r[0] for r in _c3_leg_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'period_%'"))
    _c3_leg_con.close()
    _c3_leg_store = pa_mod.PeriodArchiveStore(
        _c3_leg, now_fn=lambda: "2026-12-21 11:00:00",
        hosted_root=_tmp("selfcheck_report_files_hosted_c3_legacy"))
    _c3_leg_store.ensure_schema()
    _c3_leg_con = sqlite3.connect(_c3_leg)
    _c3_leg_tabs1 = sorted(r[0] for r in _c3_leg_con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'period_%'"))
    _c3_leg_row = _c3_leg_con.execute(
        "SELECT memo, thesis FROM period_note WHERE ts_code='600519'").fetchone()
    _c3_leg_con.close()
    check("C组·C3·A2·旧库（无 period_memo）ensure_schema 自动补建 period_memo 且旧行保持；再跑幂等",
          (_c3_leg_tabs0, _c3_leg_tabs1, tuple(_c3_leg_row), _c3_leg_store.ensure_schema()),
          (["period_file", "period_item_log", "period_link", "period_note"],
           ["period_eval_item", "period_file", "period_item_log", "period_link",
            "period_memo", "period_note"],
           ("旧备注", "旧要点"), None))

    check("C组·C3·A2·memo_of 无行返回空串；非法期次报错「报告期格式无效」",
          (_c3_store.memo_of("2026-09-30"), _pa_err(lambda: _c3_store.memo_of("2026/13/40"))),
          ("", "报告期格式无效：'2026/13/40'"))
    _c3_r1 = _c3_store.set_memo("2026-09-30", "  本期补录：口径调整  ")
    _c3_con = sqlite3.connect(_c3_db)
    _c3_row1 = _c3_con.execute(
        "SELECT end_date, memo, updated_at FROM period_memo WHERE end_date='2026-09-30'").fetchone()
    _c3_con.close()
    check("C组·C3·A2·set_memo 往返：返回 True、去首尾空白、updated_at=now_fn；memo_of 读回",
          (_c3_r1, _c3_store.memo_of("2026-09-30"), _c3_row1),
          (True, "本期补录：口径调整", ("2026-09-30", "本期补录：口径调整", "2026-12-21 11:00:00")))
    _c3_bad = _pa_err(lambda: _c3_store.set_memo("2026-09-30", "长" * 501))
    check("C组·C3·A2·set_memo 501 字报错逐字且原备注不变",
          (_c3_bad, _c3_store.memo_of("2026-09-30")),
          ("期级备注过长（≤500 字）", "本期补录：口径调整"))
    _c3_bad2 = _pa_err(lambda: _c3_store.set_memo("2026/13/40", "x"))
    check("C组·C3·A2·set_memo 非法期次报错", _c3_bad2, "报告期格式无效：'2026/13/40'")
    _c3_store.set_memo("2026-09-30", "第一行\n第二行")
    check("C组·C3·A2·多行备注保留内部换行", _c3_store.memo_of("2026-09-30"), "第一行\n第二行")
    _c3_clear = _c3_store.set_memo("2026-09-30", "   ")
    _c3_con = sqlite3.connect(_c3_db)
    _c3_cnt = _c3_con.execute("SELECT COUNT(*) FROM period_memo").fetchone()[0]
    _c3_con.close()
    check("C组·C3·A2·空串（含纯空白）= 删除该行：返回 True、memo_of 空、表 0 行",
          (_c3_clear, _c3_store.memo_of("2026-09-30"), _c3_cnt), (True, "", 0))
    check("C组·C3·A2·set_memo 不写留痕（0 行）", len(_c3_store.logs("2026-09-30", limit=999)), 0)

    # ---- C3-2) A2 页面：覆盖 Tab 期级备注行 +【编辑期级备注】+ 留痕 update/memo ----
    _c3_page = periods_page_mod.PeriodsPage(store=_c3_store)
    app.processEvents()
    _c3_changed: list[str] = []
    _c3_page.data_changed.connect(lambda s: _c3_changed.append(s))
    check("C组·C3·A2·页面·初始覆盖 Tab「期级备注：—」+ tooltip；按钮文案「编辑期级备注」可用",
          (_c3_page._selected_end, _c3_page.lb_period_memo.text(), _c3_page.lb_period_memo.toolTip(),
           _c3_page.btn_edit_memo.text(), _c3_page.btn_edit_memo.isEnabled()),
          ("2026-09-30", "期级备注：—",
           "本期暂无期级备注 · 点右侧【编辑期级备注】填写（≤500 字）",
           "编辑期级备注", True))

    class _C3FakeInput:
        calls: list = []
        reply: tuple = ("", True)

        @staticmethod
        def getMultiLineText(parent, title, label, text=""):
            _C3FakeInput.calls.append((title, label, text))
            return _C3FakeInput.reply

    _c3_qi_orig = periods_page_mod.QInputDialog
    periods_page_mod.QInputDialog = _C3FakeInput
    try:
        _C3FakeInput.calls = []
        _C3FakeInput.reply = ("本期补录：口径调整", True)
        _c3_page._on_edit_memo_clicked()
        _c3_e1 = (_c3_page.lb_hint.objectName(), _c3_page.lb_hint.text(),
                  _c3_page.lb_period_memo.text(), _c3_page.lb_period_memo.toolTip(),
                  list(_C3FakeInput.calls))
        _c3_l1 = _c3_store.logs("2026-09-30", limit=1)[0]
        _c3_e1_log = (_c3_l1.entity, _c3_l1.action, _c3_l1.target, _c3_l1.field,
                      _c3_l1.old_value, _c3_l1.new_value, _c3_l1.summary, _c3_l1.ts_code)
        _c3_e1_model = (_c3_page.log_model.data(_c3_page.log_model.index(0, 3)),
                        _c3_page.log_model.data(_c3_page.log_model.index(0, 3), Qt.ForegroundRole),
                        _c3_page.log_model.data(_c3_page.log_model.index(0, 4)),
                        _c3_page.lb_log_info.text().startswith("本期留痕 1 条（最多显示 200 条）"))
    finally:
        periods_page_mod.QInputDialog = _c3_qi_orig
    check("C组·C3·A2·编辑保存：对话框标题/提示逐字（回填旧备注）→ hint「期级备注已保存」→ 覆盖 Tab 行与 tooltip 更新",
          (_c3_e1[0], _c3_e1[1], _c3_e1[2], _c3_e1[3], _c3_e1[4]),
          ("hint", "2026-09-30 期级备注已保存", "期级备注：本期补录：口径调整", "本期补录：口径调整",
           [("期级备注", "2026-09-30 整期说明（≤500 字）：", "")]))
    check("C组·C3·A2·编辑留痕：entity=period / action=update / target=期级备注 / field=memo / old 空 / new / summary=修改期级备注 / ts_code 空",
          _c3_e1_log,
          ("period", "update", "期级备注", "memo", "", "本期补录：口径调整", "修改期级备注", ""))
    check("C组·C3·A2·留痕 Tab 首行=修改（深灰）+ 摘要；汇总含「本期留痕 1 条」；不广播 data_changed",
          _c3_e1_model, ("修改", periods_page_mod.DARK, "修改期级备注", True))
    check("C组·C3·A2·编辑备注不发 data_changed（其它页无需刷新）", _c3_changed, [])

    periods_page_mod.QInputDialog = _C3FakeInput
    try:
        _C3FakeInput.calls = []
        _C3FakeInput.reply = ("不应写入", False)
        _c3_page._on_edit_memo_clicked()
        _c3_e2 = (_C3FakeInput.calls[0][2], _c3_store.memo_of("2026-09-30"),
                  len(_c3_store.logs("2026-09-30", limit=999)))
        _C3FakeInput.reply = ("本期补录：口径调整", True)
        _c3_page._on_edit_memo_clicked()
        _c3_e3 = (_c3_page.lb_hint.text(), len(_c3_store.logs("2026-09-30", limit=999)))
        _C3FakeInput.reply = ("", True)
        _c3_page._on_edit_memo_clicked()
        _c3_e4 = (_c3_page.lb_hint.objectName(), _c3_page.lb_hint.text(),
                  _c3_page.lb_period_memo.text(), _c3_store.memo_of("2026-09-30"))
        _c3_l4 = _c3_store.logs("2026-09-30", limit=1)[0]
        _c3_e4_log = (_c3_l4.action, _c3_l4.old_value, _c3_l4.new_value, _c3_l4.summary)
        _C3FakeInput.reply = ("长" * 501, True)
        _c3_page._on_edit_memo_clicked()
        _c3_e5 = (_c3_page.lb_hint.objectName(), _c3_page.lb_hint.text(),
                  _c3_store.memo_of("2026-09-30"), len(_c3_store.logs("2026-09-30", limit=999)))
    finally:
        periods_page_mod.QInputDialog = _c3_qi_orig
    check("C组·C3·A2·取消编辑（ok=False）→ 不改库、不留痕；对话框回填旧备注",
          _c3_e2, ("本期补录：口径调整", "本期补录：口径调整", 1))
    check("C组·C3·A2·未改动（同值再保存）→ hint「期级备注未变化」、不留痕",
          _c3_e3, ("2026-09-30 期级备注未变化", 1))
    check("C组·C3·A2·清空保存：hint「期级备注已清除」、Tab 回「期级备注：—」、留痕 summary=清除期级备注 / old→空",
          (_c3_e4[0], _c3_e4[1], _c3_e4[2], _c3_e4[3], _c3_e4_log),
          ("hint", "2026-09-30 期级备注已清除", "期级备注：—", "",
           ("update", "本期补录：口径调整", "", "清除期级备注")))
    check("C组·C3·A2·超长 501 字 → errorHint 逐字、库不变、不留痕",
          (_c3_e5[0], _c3_e5[1], _c3_e5[2], _c3_e5[3]),
          ("errorHint", "期级备注过长（≤500 字）", "", 2))

    # 写/体检运行中：按钮禁用 + tooltip；程序调用被拦
    _c3_page._write_running = True
    _c3_page._apply_write_ui()
    _c3_w1 = (_c3_page.btn_edit_memo.isEnabled(), _c3_page.btn_edit_memo.toolTip())
    periods_page_mod.QInputDialog = _C3FakeInput
    try:
        _C3FakeInput.calls = []
        _c3_page._on_edit_memo_clicked()
        _c3_w2 = (_c3_page.lb_hint.text(), list(_C3FakeInput.calls))
    finally:
        periods_page_mod.QInputDialog = _c3_qi_orig
    _c3_page._write_running = False
    _c3_page._check_running = True
    _c3_page._apply_write_ui()
    _c3_w3 = (_c3_page.btn_edit_memo.isEnabled(), _c3_page.btn_edit_memo.toolTip())
    _c3_page._check_running = False
    _c3_page._apply_write_ui()
    _c3_w4 = (_c3_page.btn_edit_memo.isEnabled(), _c3_page.btn_edit_memo.toolTip())
    check("C组·C3·A2·写操作进行中→按钮禁用 tooltip「写操作进行中，完成后再试」；程序调用被拦（不开输入框）",
          (_c3_w1, _c3_w2),
          ((False, "写操作进行中，完成后再试"), ("写操作进行中，完成后再试", [])))
    check("C组·C3·A2·体检进行中→按钮禁用 tooltip「体检进行中，完成后再试」；结束后恢复可用",
          (_c3_w3, _c3_w4),
          ((False, "体检进行中，完成后再试"),
           (True, "为本期写一条整期说明（≤500 字；存 period_memo 表，不改 dim_report_period.note）")))

    # 异常路径：set_memo 抛错 → errorHint；留痕失败 → 备注仍保存 + hint 尾缀「（留痕未记）」
    _c3_orig_set = _c3_store.set_memo
    _c3_store.set_memo = lambda e, m: (_ for _ in ()).throw(RuntimeError("磁盘只读"))
    periods_page_mod.QInputDialog = _C3FakeInput
    try:
        _C3FakeInput.reply = ("异常路径", True)
        _c3_page._on_edit_memo_clicked()
        _c3_x1 = (_c3_page.lb_hint.objectName(),
                  _c3_page.lb_hint.text().startswith("2026-09-30 期级备注保存失败 · "),
                  _c3_store.memo_of("2026-09-30"))
    finally:
        _c3_store.set_memo = _c3_orig_set
    _c3_orig_lpe = _c3_store.log_period_event
    _c3_store.log_period_event = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("log down"))
    try:
        _C3FakeInput.reply = ("留痕故障仍保存", True)
        _c3_page._on_edit_memo_clicked()
        _c3_x2 = (_c3_page.lb_hint.text(), _c3_store.memo_of("2026-09-30"))
    finally:
        periods_page_mod.QInputDialog = _c3_qi_orig
        _c3_store.log_period_event = _c3_orig_lpe
    check("C组·C3·A2·set_memo 异常 → errorHint「期级备注保存失败 · …」，库不变",
          _c3_x1, ("errorHint", True, ""))
    check("C组·C3·A2·留痕独立事务失败 → 备注仍保存 + hint 尾缀「（留痕未记）」",
          (_c3_x2, _c3_store.memo_of("2026-09-30")),
          (("2026-09-30 期级备注已保存（留痕未记）", "留痕故障仍保存"), "留痕故障仍保存"))
    _c3_page.shutdown()
    _c3_page.deleteLater()
    app.processEvents()

    # ---- C3-3) 旧表未动 + 旧对话框退场守门 ----
    _c3_con = sqlite3.connect(_c3_db)
    _c3_old_after = _c3_old_sig()
    _c3_note_col = [r[1] for r in _c3_con.execute("PRAGMA table_info(dim_report_period)")]
    _c3_note_vals = [tuple(r) for r in _c3_con.execute("SELECT note FROM dim_report_period")]
    _c3_log_cols = [r[1] for r in _c3_con.execute("PRAGMA table_info(period_item_log)")]
    _c3_con.close()
    check("C组·C3·A2·守门·旧表指纹不变（dim_stock / dim_report_period 含 note / holder_period_stat）；period_item_log 仍 11 列",
          (_c3_old_after == _c3_old_before, "note" in _c3_note_col,
           all(v == ("",) for v in _c3_note_vals), len(_c3_log_cols)),
          (True, True, True, 11))
    _c3_repo = _a2_repo
    check("C组·C3·退场·ui/holder_period_dialog.py 已删除（文件不存在 + importlib 找不到）",
          (os.path.exists(os.path.join(_c3_repo, "ui", "holder_period_dialog.py")),
           _c3_ilu.find_spec("ui.holder_period_dialog")),
          (False, None))
    from ui import top10_period_dialog as _c3_t10pd  # noqa: E402
    _c3_t10_src = _c3_inspect.getsource(_c3_t10pd)
    check("C组·C3·退场·top10_period_dialog 只留 helper：无 Top10PeriodDialog / Top10PeriodModel / QDialog，仍导出 period_state/period_cell/period_tooltip/PERIOD_COLUMNS/PERIOD_KEYS/STATE_COLORS",
          (hasattr(_c3_t10pd, "Top10PeriodDialog"), hasattr(_c3_t10pd, "Top10PeriodModel"),
           "QDialog" in _c3_t10_src, len(_c3_t10_src.splitlines()) <= 150,
           all(hasattr(_c3_t10pd, n) for n in (
               "period_state", "period_cell", "period_tooltip", "PERIOD_COLUMNS",
               "PERIOD_KEYS", "STATE_COLORS", "STATE_FULL", "STATE_SAMPLE",
               "STATE_NONE", "STATE_RUNNING"))),
          (False, False, False, True, True))
    _c3_hp_src = _C3Path(_c3_repo, "ui", "holders_page.py").read_text(encoding="utf-8")
    _c3_tp_src = _C3Path(_c3_repo, "ui", "top10_page.py").read_text(encoding="utf-8")
    _c3_pp_src = _C3Path(_c3_repo, "ui", "periods_page.py").read_text(encoding="utf-8")
    check("C组·C3·退场·holders_page / top10_page 不再 import 或实例化旧对话框（仅注释提及历史）；periods_page 修订模型注释改口",
          ("from ui.holder_period_dialog import" in _c3_hp_src,
           "HolderPeriodDialog(" in _c3_hp_src,
           "import Top10PeriodDialog" in _c3_tp_src,
           "Top10PeriodDialog(" in _c3_tp_src,
           "沿用原 holder_period_dialog.REVISION_COLUMNS" in _c3_pp_src),
          (False, False, False, False, True))
    check("C组·C3·隔离·临时库/hosted_root 均在 _temp_paths；仓库 data/report_files 不存在",
          (all(_p in _temp_paths for _p in (_c3_db, _c3_hosted, _c3_leg)),
           os.path.exists(os.path.join(_c3_repo, "data", "report_files"))),
          (True, False))

    # 12) 日志系统：分级、落盘、轮转参数、未捕获异常钩子
    info = applog.setup_logging(level="DEBUG", log_dir=logtmp, console=False)
    check("日志初始化幂等", applog.setup_logging(level="ERROR", log_dir=logtmp)["level"], info["level"])
    check("日志级别解析小写", applog.resolve_level("debug"), logging.DEBUG)
    check("日志级别解析数字", applog.resolve_level(30), logging.WARNING)
    check("日志级别非法值回退", applog.resolve_level("not-a-level"), logging.INFO)
    check("日志保留天数", info["keep_days"], 14)
    check("日志文件已创建", os.path.exists(info["file"]), True)

    rotating = [h for h in logging.getLogger("zb").handlers
                if isinstance(h, logging.handlers.TimedRotatingFileHandler)]
    check("轮转 handler 唯一", len(rotating), 1)
    check("轮转周期为午夜", rotating[0].when, "MIDNIGHT")
    check("轮转保留 14 份", rotating[0].backupCount, 14)
    check("日志编码 utf-8", rotating[0].encoding.lower(), "utf-8")

    marker = "自检日志标记-7f3a"
    applog.get_logger("selfcheck").warning(marker)
    rotating[0].flush()
    with open(info["file"], encoding="utf-8") as fh:
        body = fh.read()
    check("日志内容落盘", marker in body, True)
    check("日志含级别与模块名", "WARNING" in body and "zb.selfcheck" in body, True)

    # 级别过滤：DEBUG 级 logger 上，INFO 会被记录；切到 ERROR 后 INFO 不再追加
    applog.reset_for_tests()
    quiet = applog.setup_logging(level="ERROR", log_dir=logtmp, console=False)
    before = os.path.getsize(quiet["file"])
    applog.get_logger("selfcheck").info("这条不该落盘-8b21")
    for h in logging.getLogger("zb").handlers:
        h.flush()
    check("低级别被过滤不落盘", os.path.getsize(quiet["file"]), before)

    check("已安装未捕获异常钩子", sys.excepthook.__name__, "_hook")
    applog.reset_for_tests()

    # 14) 数据体检（docs/16）：交易日历 + 连续性 + 逐日完整性，**全部 0 请求**。
    #     支点是一条恒等式：应有行数 = 股票池 − 全天停牌 − 退市日股 − 无基础表代码。
    #     三个减项都是口径而非容错 —— 少减任何一个，真实库 60 天里会报 60 天。
    tmp_hc = _tmp("selfcheck_health.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_hc + ext):
            os.remove(tmp_hc + ext)
    sth = store_mod.RatingStore(tmp_hc)
    sth.ensure_schema()

    cal = sth.sync_trade_cal([
        {"cal_date": "2026-11-16", "is_open": 1},
        {"cal_date": "2026-11-17", "is_open": 1},
        {"cal_date": "2026-11-18", "is_open": 1},
        {"cal_date": "2026-11-19", "is_open": 1},
        {"cal_date": "2026-11-20", "is_open": 1},
        {"cal_date": "2026-11-21", "is_open": 0},     # 周六
        {"cal_date": "2026-11-22", "is_open": 0},     # 周日
        {"cal_date": "2026-11-23", "is_open": 1},
    ])
    check("日历写入 8 天（含 2 个休市日）", cal["written"], 8)
    check("日历开市 6 天", cal["open"], 6)
    check("日历覆盖整个区间", sth.trade_cal_covers("2026-11-16", "2026-11-23"), True)
    check("日历不覆盖更早的区间", sth.trade_cal_covers("2026-11-10", "2026-11-23"), False)
    check("开市日不含周末", sth.trade_days("2026-11-16", "2026-11-23"),
          ["2026-11-16", "2026-11-17", "2026-11-18",
           "2026-11-19", "2026-11-20", "2026-11-23"])
    check("日历重写幂等", sth.sync_trade_cal(
        [{"cal_date": "2026-11-16", "is_open": 1}])["written"], 1)

    class _BRow:
        """`sync_stock_basic` 只按属性取值，不做类型检查（见其 docstring）。"""

        def __init__(self, code, list_date="", delist_date="", status="L"):
            self.code = code
            self.name = code
            self.exchange = "SZ"
            self.list_date = list_date
            self.delist_date = delist_date
            self.list_status = status

    sth.sync_stock_basic([
        _BRow("000001", "2020-01-01"),
        _BRow("000002", "2020-01-01", "2026-11-19", "D"),   # 11-19 退市
        _BRow("201872"),                                    # 无 list_date：不可校验
    ])

    def hrow(day, code):
        # close 取 1000：`daily_of` 的 pre_close 固定差 0.05，用 10 元会正好卡在
        # 深度层 0.5% 的阈值上，把结构层的断言搅乱。
        # mv / up / down 必须给全 —— 留空会触发「字段缺失」，那是另一个检查项。
        return daily_of(day, code, 1000.0, 1.0, mv=100.0, up=1100.0, down=900.0)

    # 11-16 两只都有；11-17 000001 全天停牌 → 只剩 1 行，且**不写指标** → 半完成日
    sth.save_daily("2026-11-16",
                   [hrow("2026-11-16", "000001"), hrow("2026-11-16", "000002")],
                   suspended=[])
    sth.save_daily("2026-11-17", [hrow("2026-11-17", "000002")],
                   suspended=[{"code": "000001", "suspend_type": "S",
                               "suspend_timing": None}])
    # 11-18 000002 在池里却没行情 → 差 −1（"缺行"，与"缺天"是不同的病）
    sth.save_daily("2026-11-18", [hrow("2026-11-18", "000001")], suspended=[])
    # 11-19 是 000002 的退市日：池里算它、当天不交易 → 恒等式必须减掉
    sth.save_daily("2026-11-19", [hrow("2026-11-19", "000001")], suspended=[])
    # 11-20 整天不入库 → 缺天
    # 11-23 000002 已退市，池里只剩 000001 + 201872
    sth.save_daily("2026-11-23", [hrow("2026-11-23", "000001")], suspended=[])

    class _TsRow:
        def __init__(self, code, mv=100.0):
            self.code = code
            self.close = 1000.0
            self.turnover_rate = 1.0
            self.turnover_rate_f = 1.0
            self.pe = 10.0
            self.pe_ttm = 10.0
            self.pb = 1.0
            self.total_mv = mv
            self.circ_mv = mv
            self.dv_ttm = None
            self.volume_ratio = None

    for d in ("2026-11-16", "2026-11-18", "2026-11-19", "2026-11-23"):
        sth.save_ts_daily(d, [_TsRow("000001")])

    cont = sth.daily_continuity("2026-11-16", "2026-11-23")
    check("连续性 · 日历已覆盖", cont["covered"], True)
    check("连续性 · 应有 6 个交易日", cont["expect"], 6)
    check("连续性 · 缺的正是 11-20", cont["missing"], ["2026-11-20"])
    check("连续性 · 无多余日期", cont["extra"], [])
    check("连续性 · 台账与日线无差集",
          (cont["ledger_only"], cont["data_only"]), ([], []))

    comp = {c["day"]: c for c in sth.daily_completeness("2026-11-16", "2026-11-23")}
    check("完整性 · 11-16（池3−停0−退0−无基础1=2）",
          (comp["2026-11-16"]["pool"], comp["2026-11-16"]["expect"],
           comp["2026-11-16"]["rows"], comp["2026-11-16"]["ok"]), (3, 2, 2, True))
    check("完整性 · 11-17 停牌已从应有里减掉",
          (comp["2026-11-17"]["suspend"], comp["2026-11-17"]["expect"],
           comp["2026-11-17"]["rows"]), (1, 1, 1))
    check("完整性 · 11-17 只缺指标", comp["2026-11-17"]["flags"], ["无指标"])
    check("完整性 · 11-18 少 1 行",
          (comp["2026-11-18"]["diff"], comp["2026-11-18"]["flags"]), (-1, ["缺行"]))
    check("完整性 · 11-19 退市日不算缺行",
          (comp["2026-11-19"]["delist"], comp["2026-11-19"]["expect"],
           comp["2026-11-19"]["flags"]), (1, 1, []))
    check("完整性 · 11-20 整日缺失", comp["2026-11-20"]["flags"], ["缺失"])
    check("完整性 · 11-23 退市后池子只剩 2 只",
          (comp["2026-11-23"]["pool"], comp["2026-11-23"]["expect"]), (2, 1))

    hl = sth.daily_health("2026-11-16", "2026-11-23")
    check("体检 · 整体不通过", hl["ok"], False)
    check("体检 · 需补交易日合集", hl["need_days"], ["2026-11-18", "2026-11-20"])
    check("体检 · 半完成日单独列（不混进需补）", hl["half"], ["2026-11-17"])
    check("体检 · 预计请求数（2 天×5 + 1 天×1）", hl["need_cost"], 11)
    check("体检 · 问题天数", len(hl["bad"]), 3)

    # 日历没覆盖到区间两端时：说不出"这天该有"，宁可不说也不能瞎报
    wide = sth.daily_health("2026-11-10", "2026-11-23")
    check("日历未覆盖 · 不报缺天", wide["continuity"]["missing"], [])
    check("日历未覆盖 · 有警告", bool(wide["continuity"]["warning"]), True)

    # 休市日却有数据 → 多余日期
    sth.save_daily("2026-11-21", [hrow("2026-11-21", "000001")], suspended=[])
    check("休市日的数据被报出来",
          sth.daily_continuity("2026-11-16", "2026-11-23")["extra"], ["2026-11-21"])

    # 深度层：唯一能发现「未记录的除权」的判据
    tmp_dp = _tmp("selfcheck_deep.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_dp + ext):
            os.remove(tmp_dp + ext)
    stp = store_mod.RatingStore(tmp_dp)
    stp.ensure_schema()

    def drow(day, close, pre, factor=1.0):
        return DailyRow(code="000001", trade_date=day, open=close, high=close + 1.0,
                        low=close - 1.0, close=close, pre_close=pre,
                        change=close - pre, pct_chg=(close / pre - 1) * 100,
                        vol=100.0, amount=1.0, adj_factor=factor, total_mv=1.0,
                        l1_code="", l2_code="",
                        up_limit=close * 1.1, down_limit=close * 0.9)

    stp.save_daily("2026-11-16", [drow("2026-11-16", 10.0, 9.9)], suspended=[])
    stp.save_daily("2026-11-17", [drow("2026-11-17", 10.2, 10.0)], suspended=[])
    stp.save_daily("2026-11-18", [drow("2026-11-18", 10.4, 10.2)], suspended=[])
    d0 = stp.daily_deep("2026-11-16", "2026-11-18")
    check("深度层 · 数据自洽时四项全 0",
          (d0["pre_close"], d0["ohlc"], d0["pct_chg"], d0["limit"]), (0, 0, 0, 0))
    # 11-19 因子翻倍但前收盘没按 2 倍调整 = 除权漏记
    stp.save_daily("2026-11-19", [drow("2026-11-19", 5.2, 10.4, 2.0)], suspended=[])
    check("深度层 · 抓到未记录的除权",
          stp.daily_deep("2026-11-16", "2026-11-19")["pre_close"], 1)
    check("深度层 · 开关生效",
          "deep" in sth.daily_health("2026-11-16", "2026-11-23", deep=True), True)

    for tmp in (tmp_hc, tmp_dp):
        for ext in ("", "-wal", "-shm"):
            if os.path.exists(tmp + ext):
                os.remove(tmp + ext)

    # 13) 控制台阻塞的回归：2026-11-16 事故——cmd 开启「快速编辑」被点中后，
    #     进程向控制台写字符会被内核挂起。旧实现日志同步写 stdout，取数线程
    #     卡在 StreamHandler.emit，done 信号永不发出，界面一直转圈。
    #     现在日志只入队，由 zb-log-console 线程写；这里用一个永不返回的流复现。
    class _BlockingStream(io.TextIOBase):
        def __init__(self) -> None:
            self.writes = 0

        def write(self, s):            # noqa: ANN001, ANN201 - 模拟流
            self.writes += 1
            time.sleep(600)            # 相当于被系统挂起，永不返回
            return len(s)

        def flush(self) -> None:
            pass

    applog.reset_for_tests()
    real_stdout = sys.stdout
    blocker = _BlockingStream()
    sys.stdout = blocker
    try:
        cinfo = applog.setup_logging(level="INFO", log_dir="", console=True)
        clog = applog.get_logger("selfcheck")
        t0 = time.perf_counter()
        for i in range(200):
            clog.info("控制台阻塞回归 %s", i)
        blocked_cost = time.perf_counter() - t0
        for _ in range(50):           # 等 pump 线程取走第一条后卡在 write 上
            if blocker.writes:
                break
            time.sleep(0.02)
    finally:
        sys.stdout = real_stdout

    check("控制台日志异步化", cinfo.get("console_async"), True)
    check("空日志目录不落文件（Path('') 不是 '.'）", (cinfo.get("dir"), cinfo.get("file")), ("", ""))
    check("stdout 被挂起时 200 条日志不阻塞", blocked_cost < 0.5, True)
    check("挂起只卡住泵线程", blocker.writes, 1)
    applog.reset_for_tests()

    # 13.5) Tushare token 配置：环境变量优先，其次本地 config/local.json；
    #       不得再读 ~/.workbuddy/mcp.json 这类工具私有路径。
    import core.swmap as swmap_mod
    _tok_cfg = Path(_tmp("selfcheck_token.json"))
    _tok_cfg.write_text('{"tushare_token": "filetok"}', encoding="utf-8")
    _tok_env_bak = os.environ.get("TUSHARE_TOKEN")
    _tok_path_bak = swmap_mod.CONFIG_PATH
    try:
        swmap_mod.CONFIG_PATH = _tok_cfg
        os.environ["TUSHARE_TOKEN"] = "envtok"
        check("token 配置·环境变量优先", swmap_mod.load_token(), "envtok")
        os.environ.pop("TUSHARE_TOKEN", None)
        check("token 配置·回退本地 config/local.json", swmap_mod.load_token(), "filetok")
        swmap_mod.CONFIG_PATH = Path(_tmp("no_such_dir")) / "local.json"
        try:
            swmap_mod.load_token()
            _tok_missing = ""
        except Exception as exc:  # noqa: BLE001
            _tok_missing = str(exc)
        check("token 配置·缺失时提示本地配置模板",
              "config/local.example.json" in _tok_missing, True)
    finally:
        swmap_mod.CONFIG_PATH = _tok_path_bak
        if _tok_env_bak is None:
            os.environ.pop("TUSHARE_TOKEN", None)
        else:
            os.environ["TUSHARE_TOKEN"] = _tok_env_bak
        try:
            _tok_cfg.unlink()
        except OSError:
            pass

    # 14) 实时行情（core/quote）：解析与三态判定是纯函数，离线可测。
    #     口径来自 docs/17 §3.4 —— 停牌绝不给涨跌幅（现价 0 会算出 −100%），
    #     涨跌停按「先 ST、再板块」取幅度。这两条错了不会报错，只会给出错数据。
    from core import quote as quote_mod

    def _sina(code: str, name: str, open_: str, pre: str, price: str,
              high: str, low: str, vol: str, amount: str,
              day: str, clock: str, status: str):
        """按 34 字段布局造一条新浪返回体（字段位置与实盘一致）。"""
        fields = ["0"] * 33
        fields[0], fields[1], fields[2], fields[3] = name, open_, pre, price
        fields[4], fields[5], fields[8], fields[9] = high, low, vol, amount
        fields[30], fields[31], fields[32] = day, clock, status
        return quote_mod.parse_sina_payload(code, ",".join(fields))

    live = _sina("300750", "宁德时代", "205.30", "205.02", "205.82",
                 "206.00", "204.10", "1234567", "253000000.00",
                 "2026-12-07", "11:30:00", "00")
    check("行情 · 正常股判 VALID", live.status, quote_mod.VALID)
    check("行情 · 涨跌幅用源端昨收现算", round(live.pct or 0, 4), round((205.82 - 205.02) / 205.02 * 100, 4))

    halt = _sina("603213", "镇洋发展", "0.000", "14.750", "0.000",
                 "0.000", "0.000", "0", "0.00", "2026-12-07", "11:30:00", "03")
    check("行情 · 状态码 03 判停牌", halt.status, quote_mod.SUSPENDED)
    check("行情 · 停牌不给涨跌幅（不是 −100%）", halt.pct, None)

    # 现价==昨收 且量 0：状态码缺失（腾讯源没有）时只能靠这条兜住
    halt2 = _sina("688496", "*ST清越", "0.580", "0.580", "0.580",
                  "0.580", "0.580", "0", "0.00", "2026-12-07", "11:30:00", "")
    check("行情 · 现价==昨收且量 0 判停牌", halt2.status, quote_mod.SUSPENDED)
    check("行情 · 该停牌股涨跌幅也是 None", halt2.pct, None)

    check("行情 · 空串判无效", quote_mod.parse_sina_payload("600000", "").status, quote_mod.INVALID)
    check("行情 · 昨收 0 判无效",
          _sina("600000", "浦发银行", "0", "0.000", "10.33", "10.4", "10.2",
                "100", "1000", "2026-12-07", "11:30:00", "00").status,
          quote_mod.INVALID)

    check("涨跌停 · 主板 10%", quote_mod.limit_ratio("600000", "浦发银行"), 0.10)
    check("涨跌停 · 创业板 20%", quote_mod.limit_ratio("300750", "宁德时代"), 0.20)
    check("涨跌停 · 科创板 20%", quote_mod.limit_ratio("688981", "中芯国际"), 0.20)
    check("涨跌停 · 北交所 30%", quote_mod.limit_ratio("920023", "田野股份"), 0.30)
    # 口径已按 2026-12-07 全市场实测改为「只看板块」：这批数据里 ST 没有 5% 档
    # （主板 ST 最大 |pct| 10.09%、139 只中落 10% 限价 2 只 / 落 5% 限价 1 只）
    check("涨跌停 · 主板 ST 也是 10%", quote_mod.limit_ratio("600053", "*ST九鼎"), 0.10)
    check("涨跌停 · 科创板 *ST 是 20%", quote_mod.limit_ratio("688496", "*ST清越"), 0.20)

    up_board = _sina("600001", "邯郸钢铁", "10.50", "10.00", "11.00",
                     "11.00", "10.40", "100", "1000", "2026-12-07", "11:30:00", "00")
    just_below = _sina("600002", "齐鲁石化", "10.50", "10.00", "10.99",
                       "11.00", "10.40", "100", "1000", "2026-12-07", "11:30:00", "00")
    check("涨跌停 · 现价==涨停价判涨停", up_board.is_limit_up, True)
    check("涨跌停 · 差一分不判涨停", just_below.is_limit_up, False)

    # 兜底容差必须随价格放大：4.07 元的票一分钱 = 0.25pp，涨停落在 10.07%
    # —— 固定 0.05pp 的容差会把这只**合法**涨停误杀（实测全市场有 9 只这种）
    cheap = _sina("600004", "白云机场", "4.30", "4.07", "4.48",
                  "4.48", "4.30", "100", "1000", "2026-12-07", "11:30:00", "00")
    check("涨跌停 · 低价股 10.07% 仍判涨停", cheap.is_limit_up, True)
    # 价格越过跌停价，但 |pct| 15% 远超该档 10% + 容差 → r 取错/源端异常，不判触板
    beyond = _sina("600005", "武钢股份", "9.00", "10.00", "8.50",
                   "9.00", "8.50", "100", "1000", "2026-12-07", "11:30:00", "00")
    check("涨跌停 · 越过跌停价但越界 15% 不判跌停", beyond.is_limit_down, False)
    check("涨跌停 · 该股跌停价仍是 9.00", beyond.down_limit, 9.00)

    stat = quote_mod.IndustryStat(l1_code="280000", l1_name="汽车")
    for quote in (up_board, just_below, halt, halt2):
        stat.absorb(quote)
    stat.finalize()
    check("行业 · 停牌不进有效只数以外的统计", stat.suspended, 2)
    check("行业 · 有效只数 = 正常 + 停牌", stat.valid, 4)
    # 中位数只在**有效个股**里算：两只正常股 +10.00% / +9.90% → 9.95，
    # 两只停牌股不参与（参与的话会被 0% 或 None 拉低，那正是要避免的错口径）
    check("行业 · 涨跌幅中位数只含有效股", round(stat.pct_med or 0, 2), 9.95)
    check("行业 · 领涨股是最高的那只", stat.leader_name, "邯郸钢铁")

    summary = quote_mod.build_summary([up_board, just_below, halt])
    check("概览 · 停牌不进上涨家数", summary.up, 2)
    check("概览 · 停牌单列", summary.suspended, 1)
    check("概览 · 涨停家数", summary.limit_up, 1)
    check("概览 · 万亿口径", quote_mod.fmt_total_amount(1.02e12), "1.02 万亿")
    check("概览 · 亿口径", quote_mod.fmt_total_amount(9.7e11), "9,700.00 亿")

    # 15) 全市场实时行情：快照落库（core/quote_store）+ 页面口径（ui/swquote_page）。
    #     **全部离线**：落库走临时库（绝不碰 data/quote.db），界面注入合成快照、不起网络。
    #     这一组的关键不变量是三条口径：
    #       a. 库里只存源端原值 → 读回来 pct 仍为 property 现算；
    #       b. 停牌股 status 必须原样读回（重新 finalize 会把它判成 VALID，界面随即 −100%）；
    #       c. 全批失败绝不覆盖上一份可用快照。
    import csv as _csv

    # 前面第 12 组测过 applog 的 reset_for_tests，这里恢复一次落盘配置：
    # 否则本组的 log.warning 会经 logging.lastResort 直接打到 stderr，污染自检输出。
    applog.reset_for_tests()
    applog.setup_logging(level="DEBUG", log_dir=logtmp, console=False)

    tmp_qs = _tmp("selfcheck_quote_store.db")
    tmp_ui = _tmp("selfcheck_quote_ui.db")
    for base in (tmp_qs, tmp_ui):
        for ext in ("", "-wal", "-shm"):
            if os.path.exists(base + ext):
                os.remove(base + ext)
    qstore = quote_store_mod.QuoteStore(tmp_qs)

    def _sq(code, name, open_="1.00", pre="10.00", price="10.00", high="10.50", low="9.90",
            vol="1000", amount="1000000", status="00", l1c="480000", l1n="银行"):
        """造一只带申万归属的合成快照（字段布局与实盘返回体一致）。"""
        quote = _sina(code, name, open_, pre, price, high, low, vol, amount,
                      "2026-12-07", "14:03:52", status)
        quote.l1_code, quote.l1_name = l1c, l1n
        quote.l2_name, quote.l3_name = "股份制银行Ⅱ", "银行"
        return quote

    normal_q = _sq("600000", "浦发银行", pre="10.00", price="10.33")
    up_q = _sq("600001", "邯郸钢铁", pre="10.00", price="11.00", high="11.00")
    halt_q = _sq("603213", "镇洋发展", open_="0.000", pre="14.750", price="0.000",
                 high="0.000", low="0.000", vol="0", amount="0.00", status="03",
                 l1c="220000", l1n="基础化工")
    bad_q = quote_mod.parse_sina_payload("600002", "")      # 空返回体 → INVALID
    bad_q.l1_code, bad_q.l1_name = "", ""

    snap_q1 = quote_mod.Snapshot(quotes=[up_q, halt_q, bad_q], batch_total=1, batch_ok=1,
                                 elapsed=3.8, data_date="2026-12-07",
                                 data_time="14:03:52", source="sina")
    res1 = qstore.save_snapshot(snap_q1, trigger="manual")
    check("快照库 · 首次落库成功", res1.ok, True)
    check("快照库 · 落库行数", res1.rows, 3)
    check("快照库 · integrity_check", qstore.integrity_check(), "ok")

    loaded1 = qstore.load_latest()
    check("快照库 · load_latest 非空", loaded1 is not None, True)
    got1 = {quote.code: quote for quote in (loaded1.quotes if loaded1 else [])}
    check("快照库 · round-trip 六字段",
          [(got1[c].code, got1[c].name, got1[c].price, got1[c].pre_close,
            got1[c].status, got1[c].l1_name) for c in ("600001", "603213")],
          [("600001", "邯郸钢铁", 11.0, 10.0, quote_mod.VALID, "银行"),
           ("603213", "镇洋发展", 0.0, 14.75, quote_mod.SUSPENDED, "基础化工")])
    check("快照库 · 涨跌幅由 property 现算（库里无 pct 列）",
          round(got1["600001"].pct or 0, 4), 10.0)
    check("快照库 · 停牌 status 未被 finalize 改写", got1["603213"].status,
          quote_mod.SUSPENDED)
    check("快照库 · 停牌 pct 仍为 None", got1["603213"].pct, None)
    check("快照库 · 无效 status 未被改写", got1["600002"].status, quote_mod.INVALID)
    check("快照库 · 首轮 prev 为空", qstore.load_prev(), None)
    check("快照库 · log 1 行", len(qstore.recent_refreshes()), 1)
    check("快照库 · 库大小为正", qstore.stats()["size_kb"] > 0, True)

    snap_q2 = quote_mod.Snapshot(quotes=[up_q, halt_q, bad_q], batch_total=2, batch_ok=2,
                                 elapsed=4.1, data_date="2026-12-07",
                                 data_time="14:05:11", source="sina")
    check("快照库 · 第二次落库成功", qstore.save_snapshot(snap_q2).ok, True)
    prev1 = qstore.load_prev()
    check("快照库 · prev 非空", prev1 is not None, True)
    check("快照库 · prev 等于第一次快照",
          (prev1.total if prev1 else None,
           prev1.data_time if prev1 else None,
           [(quote.code, quote.price, quote.status) for quote in (prev1.quotes if prev1 else [])]),
          (3, "14:03:52",
           [(quote.code, quote.price, quote.status) for quote in (loaded1.quotes if loaded1 else [])]))
    check("快照库 · log 随 save 递增", len(qstore.recent_refreshes()), 2)
    check("快照库 · latest 已更新为第二次",
          (qstore.load_latest() or loaded1).data_time, "14:05:11")

    all_failed_q = quote_mod.Snapshot(quotes=[bad_q], batch_total=2, batch_ok=0,
                                      batch_failed=2, errors=["超时"])
    skipped = qstore.save_snapshot(all_failed_q)
    check("快照库 · 全批失败 ok=False", (skipped.ok, skipped.rows), (False, 0))
    check("快照库 · 全批失败有可读原因", skipped.error, "全部批次失败，保留上一份快照")
    kept = qstore.load_latest()
    check("快照库 · 全批失败时 latest 内容不变",
          (kept.total if kept else None, kept.data_time if kept else None),
          (3, "14:05:11"))
    check("快照库 · 全批失败不加 log 行", len(qstore.recent_refreshes()), 2)
    check("快照库 · stats 三张表行数",
          (qstore.stats()["rows"], qstore.stats()["prev_rows"], qstore.stats()["log_rows"]),
          (3, 3, 2))

    # 页面：空态 → 注入合成快照 → 表头/标题/筛选/搜索/无匹配/导出 → 再起一页验启动恢复
    ui_store = quote_store_mod.QuoteStore(tmp_ui)
    qpage = swquote_page_mod.SwQuotePage(store=quote_store_mod.QuoteStore(tmp_ui))
    check("行情页 · 空态行数", len(qpage._rows_all), 0)
    check("行情页 · 空态文案", qpage.lb_stat.text(), swquote_page_mod.EMPTY_TEXT)
    check("行情页 · 空态那一页", qpage.stack.currentWidget() is qpage.empty_box, True)

    snap_ui = quote_mod.Snapshot(quotes=[normal_q, up_q, halt_q, bad_q],
                                 batch_total=1, batch_ok=1, elapsed=3.8,
                                 data_date="2026-12-07", data_time="14:03:52",
                                 source="sina")
    qpage.apply_snapshot(snap_ui)
    app.processEvents()
    check("行情页 · 默认 11 列", qpage.model.columnCount(), 11)
    check("行情页 · 表头顺序",
          [qpage.model.headerData(i, Qt.Horizontal) for i in range(11)],
          ["代码", "名称", "现价", "涨跌幅", "涨跌额", "今开", "最高",
           "最低", "成交额", "状态", "一级行业"])
    check("行情页 · 表标题共 N 只", qpage.lb_stat.text(), "共 4 只")
    check("行情页 · 概览涨停家数", qpage._summary.limit_up, 1)
    check("行情页 · 停牌行 pct 为 None",
          [quote.pct for quote in qpage._quotes if quote.status == quote_mod.SUSPENDED], [None])

    qpage.cb_status.setCurrentIndex(qpage.cb_status.findData("limit_up"))
    qpage._search_timer.stop()
    qpage._apply_filters()
    check("行情页 · 涨停筛选命中数 == 概览涨停数",
          len(qpage._rows_filtered), qpage._summary.limit_up)

    qpage.clear_filters()
    qpage.ed_search.setText("600000")
    qpage._search_timer.stop()
    qpage._apply_filters()
    check("行情页 · 搜索 600000 命中 1", len(qpage._rows_filtered), 1)

    qpage.ed_search.setText("zzz不存在zzz")
    qpage._search_timer.stop()
    qpage._apply_filters()
    app.processEvents()
    check("行情页 · 无匹配命中 0", len(qpage._rows_filtered), 0)
    check("行情页 · 无匹配文案专用", qpage.lb_no_match.text().startswith("无匹配个股"), True)
    check("行情页 · 无匹配不显示暂无数据",
          qpage.lb_stat.text().startswith("命中 0 /"), True)
    check("行情页 · 切到无匹配那一页", qpage.stack.currentWidget() is qpage.no_match_box, True)

    qpage.clear_filters()
    qpage.ed_search.setText("6000")
    qpage._search_timer.stop()
    qpage._apply_filters()
    hits_ui = len(qpage._rows_filtered)
    out_csv = _tmp("selfcheck_quote_export.csv")
    written = qpage.export_csv(out_csv)
    with open(written, "r", encoding="utf-8-sig", newline="") as fh:
        csv_rows = list(_csv.reader(fh))
    check("行情页 · 导出表头列数", len(csv_rows[0]), 11)
    check("行情页 · 导出行数 == 命中数", len(csv_rows) - 1, hits_ui)
    check("行情页 · 导出无千分位", any("," in cell for cell in csv_rows[1]), False)

    # 回归：价格区间是六条件之一，【清空条件】必须把它一起复位。
    # 漏掉的后果不是"少清一项"而是把用户锁死 —— 命中 0 停在无匹配态，
    # 唯一的自救按钮点了没反应（QA 实测过：价格 2000~3000 后两个清空按钮都失灵）。
    qpage.clear_filters()
    qpage.ed_price_lo.setText("2000")
    qpage.ed_price_hi.setText("3000")
    qpage._search_timer.stop()
    qpage._apply_filters()
    app.processEvents()
    check("行情页 · 价格区间能筛空", len(qpage._rows_filtered), 0)
    check("行情页 · 价格筛空后进无匹配态",
          qpage.stack.currentWidget() is qpage.no_match_box, True)
    qpage.no_match_btn.click()             # 真实入口：无匹配态的【清空条件】
    app.processEvents()
    check("行情页 · 清空条件复位价格下限", qpage.ed_price_lo.text(), "")
    check("行情页 · 清空条件复位价格上限", qpage.ed_price_hi.text(), "")
    check("行情页 · 清空条件后条件对象归 None", qpage._criteria, None)
    check("行情页 · 清空条件后命中全量", len(qpage._rows_filtered), 4)
    check("行情页 · 清空条件后表标题回「共 N 只」", qpage.lb_stat.text(), "共 4 只")
    check("行情页 · 清空条件后回表格", qpage.stack.currentWidget() is qpage.table, True)
    check("行情页 · 清空后无条件摘要", qpage.status_payload()["criteria"], "")
    # 筛选行的【清空】按钮走同一个槽，再验一次（两个入口不能分叉）
    qpage.ed_price_lo.setText("2000")
    qpage._search_timer.stop()
    qpage._apply_filters()
    check("行情页 · 单边价格上限也能筛空", len(qpage._rows_filtered), 0)
    qpage.btn_clear_filter.click()
    app.processEvents()
    check("行情页 · 筛选行清空复位价格", (qpage.ed_price_lo.text(), qpage.ed_price_hi.text()),
          ("", ""))
    check("行情页 · 筛选行清空后条件对象归 None", qpage._criteria, None)
    check("行情页 · 筛选行清空后命中全量", len(qpage._rows_filtered), 4)
    check("行情页 · 筛选行清空后表标题回「共 N 只」", qpage.lb_stat.text(), "共 4 只")
    check("行情页 · 筛选行清空后回表格", qpage.stack.currentWidget() is qpage.table, True)

    # 回归：落库异常一律不外抛（QA 实测：只捕 sqlite3.Error 时 RuntimeError 会逃出
    # save_snapshot → worker 整体失败 → 取数成功却不展示）
    real_connect = quote_store_mod.sqlite3.connect

    def _boom(*_args, **_kwargs):
        raise RuntimeError("模拟驱动异常")

    quote_store_mod.sqlite3.connect = _boom
    try:
        exploded = qstore.save_snapshot(snap_q2)
    finally:
        quote_store_mod.sqlite3.connect = real_connect
    check("快照库 · 非 sqlite 异常不外抛", (exploded.ok, exploded.rows), (False, 0))
    check("快照库 · 该异常带类型名与原文", exploded.error, "RuntimeError: 模拟驱动异常")
    check("快照库 · 驱动异常时 latest 未变",
          (qstore.load_latest() or loaded1).data_time, "14:05:11")
    check("快照库 · 驱动异常后同实例仍可写",
          qstore.save_snapshot(snap_q2).ok, True)

    # 启动恢复：把同一份快照写进临时库，再起一页应直接有数据
    ui_store.save_snapshot(snap_ui, trigger="manual")
    qpage2 = swquote_page_mod.SwQuotePage(store=quote_store_mod.QuoteStore(tmp_ui))
    app.processEvents()
    check("行情页 · 启动恢复行数", len(qpage2._rows_all), 4)
    check("行情页 · 启动恢复标上次快照",
          qpage2.lb_time.text().startswith("上次快照"), True)
    check("行情页 · 启动恢复后仍 11 列", qpage2.model.columnCount(), 11)
    qpage.deleteLater()
    qpage2.deleteLater()

    # 16) 申万行业二三级：三层聚合（core.quote）+ 补列迁移（core.quote_store）+
    #     四态视图（ui.swlive_page）。**全部离线**：行情是合成快照，库是临时老库。
    #
    #     这一组盯住三条不变量：
    #       a. 三层行数 = 映射表组数（31/131/336），三层七项合计 = 全市场；
    #       b. 层级按**分类码**归属，且 valid 永不超过 mapped；
    #       c. 老库打开后自动补 l2_code/l3_code 并回填，重复打开不再改结构。
    sw3 = get_map()
    codes3 = [code for code, _name in sw3.stock_options()]
    # 前三只停牌（现价==昨收且量 0），最后一只无效（昨收 0），其余按 3 值循环涨跌平
    synth: list = []
    for index, code in enumerate(codes3):
        if index < 3:
            synth.append(_sina(code, "停牌股", "10.00", "10.00", "10.00",
                               "10.00", "10.00", "0", "0.00",
                               "2026-12-07", "15:00:00", "03"))
            continue
        if index == len(codes3) - 1:
            synth.append(_sina(code, "无效股", "0.000", "0.000", "0.000",
                               "0.000", "0.000", "0", "0.00",
                               "2026-12-07", "15:00:00", "00"))
            continue
        pct = (1.5, -2.0, 0.0)[index % 3]
        price = 10.0 * (1 + pct / 100.0)
        synth.append(_sina(code, f"样本{index}", "10.00", "10.00", f"{price:.2f}",
                           "10.00", "10.00", "1000", "1000000",
                           "2026-12-07", "15:00:00", "00"))
    hit3 = quote_mod.attach_sw(synth, sw3)
    check("三层 · 合成快照全部命中映射", hit3, len(codes3))

    d3 = quote_mod.build_all_level_stats(synth, sw3)
    sum3 = quote_mod.build_summary(synth)
    check("三层 · 一级行数", len(d3["l1"]), 31)
    check("三层 · 二级行数", len(d3["l2"]), 131)
    check("三层 · 三级行数", len(d3["l3"]), 336)
    check("三层 · 返回三个键", sorted(d3), ["l1", "l2", "l3"])

    for level in ("l1", "l2", "l3"):
        rows3 = d3[level]
        check(f"三层 · {level} 上涨合计 = 全市场", sum(r.up for r in rows3), sum3.up)
        check(f"三层 · {level} 下跌合计 = 全市场", sum(r.down for r in rows3), sum3.down)
        check(f"三层 · {level} 平盘合计 = 全市场", sum(r.flat for r in rows3), sum3.flat)
        check(f"三层 · {level} 停牌合计 = 全市场", sum(r.suspended for r in rows3), sum3.suspended)
        check(f"三层 · {level} 涨停合计 = 全市场", sum(r.limit_up for r in rows3), sum3.limit_up)
        check(f"三层 · {level} 跌停合计 = 全市场", sum(r.limit_down for r in rows3), sum3.limit_down)
        check(f"三层 · {level} 成交额合计", round(sum(r.amount for r in rows3) / 1e8, 4),
              round(sum3.amount / 1e8, 4))
        check(f"三层 · {level} 映射合计 = 映射表行数",
              sum(r.mapped for r in rows3), len(codes3))
        check(f"三层 · {level} 无 valid>mapped", sum(1 for r in rows3 if r.valid > r.mapped), 0)
        check(f"三层 · {level} 层级标记正确", {r.level for r in rows3}, {level})

    # 层级归属按码：每个三级行的上级码必须能在二级表里找到，且一级码对得上
    l2_by_code = {r.code: r for r in d3["l2"]}
    check("三层 · 三级上级都能在二级表里找到",
          all(r.parent_code in l2_by_code for r in d3["l3"]), True)
    check("三层 · 三级与上级的一级归属一致",
          all(r.l1_code == l2_by_code[r.parent_code].l1_code for r in d3["l3"]), True)
    check("三层 · 一级行没有上级",
          all(not r.parent_code for r in d3["l1"]), True)

    # 小样本：独苗三级必须被标记；大行业不能被标
    check("三层 · 独苗三级全部标小样本",
          all(r.small_sample for r in d3["l3"] if r.mapped == 1), True)
    biggest3 = max(d3["l3"], key=lambda r: r.valid)
    check("三层 · 最大三级不标小样本", biggest3.small_sample, False)
    check("三层 · 小样本判据就是有效成分 ≤5",
          all(r.small_sample == (0 < r.valid <= 5) for r in d3["l3"]), True)

    # 兼容：老签名仍返回一级，且与三层里的 l1 完全一致
    legacy = quote_mod.build_industry_stats(synth, sw3)
    check("三层 · build_industry_stats 返回一级",
          [r.code for r in legacy], [r.code for r in d3["l1"]])

    # ---- 老库补列迁移（临时库，绝不碰 data/quote.db）----
    #     回填必须用**映射表里真实存在的代码**：snap_q2 的 600001/600002 是虚构样本，
    #     映射表查不到，用它测「已回填」会得到假阴性。
    mig_quotes = []
    for code_m in codes3[:3]:
        mig_quotes.append(_sina(code_m, "迁移样本", "10.00", "10.00", "10.10",
                                "10.20", "9.90", "1000", "1000000",
                                "2026-12-07", "15:00:00", "00"))
    quote_mod.attach_sw(mig_quotes, sw3)
    mig_snap = quote_mod.Snapshot(quotes=mig_quotes, batch_total=1, batch_ok=1,
                                  elapsed=1.0, data_date="2026-12-07",
                                  data_time="15:00:00", source="sina")

    tmp_old = _tmp("selfcheck_quote_migrate.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_old + ext):
            os.remove(tmp_old + ext)
    seed = quote_store_mod.QuoteStore(tmp_old)
    seed.save_snapshot(mig_snap)
    raw = sqlite3.connect(tmp_old)
    for table in ("fact_quote_latest", "fact_quote_prev"):
        raw.execute(f"ALTER TABLE {table} DROP COLUMN l2_code")
        raw.execute(f"ALTER TABLE {table} DROP COLUMN l3_code")
    raw.commit()
    old_cols = [row[1] for row in raw.execute("PRAGMA table_info(fact_quote_latest)")]
    raw.close()
    check("迁移 · 还原成老结构（无码列）", ("l2_code" in old_cols, "l3_code" in old_cols),
          (False, False))

    mig1 = quote_store_mod.QuoteStore(tmp_old)
    migrated = mig1.load_latest()
    check("迁移 · 老库仍能读出全部行",
          (migrated.total if migrated else None), len(mig_quotes))
    expect_codes = {q.code: (q.l2_code, q.l3_code) for q in mig_quotes}
    check("迁移 · 旧行按映射表回填了正确的码",
          {q.code: (q.l2_code, q.l3_code) for q in (migrated.quotes if migrated else [])},
          expect_codes)
    conn_m = sqlite3.connect(tmp_old)
    new_cols = [row[1] for row in conn_m.execute("PRAGMA table_info(fact_quote_latest)")]
    conn_m.close()
    check("迁移 · 两列都补出来了", ("l2_code" in new_cols, "l3_code" in new_cols),
          (True, True))
    check("迁移 · 列数与 COLUMNS 一致", len(new_cols), len(quote_store_mod.COLUMNS))
    mig2 = quote_store_mod.QuoteStore(tmp_old)
    check("迁移 · 幂等（再开一次行数不变）",
          (mig2.load_latest() or migrated).total, len(mig_quotes))
    conn_n = sqlite3.connect(tmp_old)
    again_cols = [row[1] for row in conn_n.execute("PRAGMA table_info(fact_quote_latest)")]
    conn_n.close()
    check("迁移 · 幂等（列数不再增长）", len(again_cols), len(quote_store_mod.COLUMNS))

    # ---- 四态视图 ----
    check("行业页 · 一级列宽合计 1048",
          sum(w for _k, _t, w in swlive_page_mod.INDUSTRY_COLUMNS_L1), 1048)
    check("行业页 · 二三级列宽合计 944",
          (sum(w for _k, _t, w in swlive_page_mod.INDUSTRY_COLUMNS_L2),
           sum(w for _k, _t, w in swlive_page_mod.INDUSTRY_COLUMNS_L3)), (944, 944))
    check("行业页 · 二三级都是 12 列",
          (len(swlive_page_mod.INDUSTRY_COLUMNS_L2),
           len(swlive_page_mod.INDUSTRY_COLUMNS_L3)), (12, 12))
    l3_titles = [t for _k, t, _w in swlive_page_mod.INDUSTRY_COLUMNS_L3]
    check("行业页 · 三级表头首列", l3_titles[0], "三级行业")
    check("行业页 · 三级有「上级行业」", "上级行业" in l3_titles, True)
    check("行业页 · 三级去掉「领跌股」", "领跌股" in l3_titles, False)

    spage = swlive_page_mod.SwLivePage()
    spage._stats = d3
    spage._quotes = synth
    spage._use_view(swlive_page_mod.VIEW_L1, reset_sort=True)
    check("行业页 · 一级 31 行", len(spage._rows_all), 31)
    check("行业页 · 档位按钮带数量",
          [b.text() for b in spage.level_buttons.values()], ["一级 31", "二级 131", "三级 336"])
    check("行业页 · 一级按钮选中", spage.level_buttons["l1"].isChecked(), True)
    # 用 isHidden 而不是 isVisible：页面在自检里没有 show()，isVisible 恒为 False
    check("行业页 · 一级不显示返回按钮", spage.btn_back.isHidden(), True)

    spage._switch_level(swlive_page_mod.VIEW_L2)
    check("行业页 · 档位切二级 131 行", len(spage._rows_all), 131)
    check("行业页 · 二级默认按中位数排", spage._sort_key, "pct_med")
    spage._switch_level(swlive_page_mod.VIEW_L3)
    check("行业页 · 档位切三级 336 行", len(spage._rows_all), 336)
    check("行业页 · 三级默认按成交额排", spage._sort_key, "amount")

    # 逐级下钻：三级 → 个股，个股必须全部属于该三级，且只数等于它的有效成分
    spage._switch_level(swlive_page_mod.VIEW_L1)
    top1 = spage.model_l1.row_at(0)
    spage._on_drill(spage.model_l1.index(0, 0), swlive_page_mod.VIEW_L1)
    check("行业页 · 下钻一级看二级",
          len(spage._rows_all), sum(1 for r in d3["l2"] if r.l1_code == top1.code))
    top2 = spage.model_l2.row_at(0)
    spage._on_drill(spage.model_l2.index(0, 0), swlive_page_mod.VIEW_L2)
    check("行业页 · 下钻二级看三级",
          len(spage._rows_all), sum(1 for r in d3["l3"] if r.parent_code == top2.code))
    top3 = spage.model_l3.row_at(0)
    spage._on_drill(spage.model_l3.index(0, 0), swlive_page_mod.VIEW_L3)
    check("行业页 · 二级下钻切到个股", spage._view, "stock")
    check("行业页 · 个股全部属于该三级",
          all(q.l3_code == top3.code for q in spage._rows_all), True)
    check("行业页 · 个股数 = 该三级有效成分", len(spage._rows_all), top3.valid)
    check("行业页 · 面包屑到最深一级", [x[2] for x in spage._path],
          [top1.name, top2.name, top3.name])
    check("行业页 · 下钻后显示返回按钮", spage.btn_back.isHidden(), False)

    spage.go_back()
    check("行业页 · Esc 退到三级", (spage._view, len(spage._path)), ("l3", 2))
    spage.go_back()
    check("行业页 · Esc 退到二级", (spage._view, len(spage._path)), ("l2", 1))
    spage.go_back()
    check("行业页 · Esc 退回一级", (spage._view, len(spage._path)), ("l1", 0))
    spage.go_back()
    check("行业页 · 一级再按 Esc 无副作用", (spage._view, len(spage._path)), ("l1", 0))

    # 面包屑：先下钻两级，再点第二段应回到该一级下的二级
    spage._switch_level(swlive_page_mod.VIEW_L2)
    spage._on_drill(spage.model_l2.index(0, 0), swlive_page_mod.VIEW_L2)
    spage._on_crumb_clicked("1")
    check("行业页 · 面包屑点第二段回到二级", (spage._view, len(spage._path)), ("l2", 1))
    spage._on_crumb_clicked("0")
    check("行业页 · 面包屑点根回到一级", (spage._view, len(spage._path)), ("l1", 0))

    # 最小成分过滤：改变行集合，不改变统计口径
    spage._switch_level(swlive_page_mod.VIEW_L3)
    spage.cb_min_valid.setCurrentIndex(spage.cb_min_valid.findData(10))
    check("行业页 · 成分≥10 命中行数",
          len(spage._rows_filtered), sum(1 for r in d3["l3"] if r.valid >= 10))
    check("行业页 · 成分过滤后仍是一级口径的行集合",
          len(spage._rows_all), 336)
    spage.cb_min_valid.setCurrentIndex(0)
    check("行业页 · 复位后回到 336 行", len(spage._rows_filtered), 336)

    # 搜索只匹配本层名称/码，不匹配上级名（否则三级搜「白酒」会带出啤酒）
    spage.ed_search.setText("白酒")
    spage._search_timer.stop()
    spage._apply_search()
    check("行业页 · 三级搜白酒只命中白酒Ⅲ",
          [r.name for r in spage._rows_filtered], ["白酒Ⅲ"])
    spage.ed_search.clear()
    spage._apply_search()

    # 小样本 `*` 只加在小样本行上
    small3 = [r for r in d3["l3"] if r.small_sample and r.pct_med is not None]
    check("行业页 · 小样本涨跌幅带 *",
          swlive_page_mod.format_industry_cell("pct_med", small3[0]).endswith("*"), True)
    check("行业页 · 大行业涨跌幅不带 *",
          swlive_page_mod.format_industry_cell("pct_med", biggest3).endswith("*"), False)
    check("行业页 · 上级行业列取 parent_name",
          swlive_page_mod.format_industry_cell("parent", d3["l3"][0]), d3["l3"][0].parent_name)
    spage.deleteLater()

    # ---- 策略筛选（docs/29）：公共 CSV 文件库 + 分页策略链（纯本地、零联网） ----
    from core.strategy_filter import (
        AdapterField as _SAdapterField,
        TargetAdapter as _STargetAdapter,
        CsvError as _SCsvError,
        StepInvalid as _SStepInvalid,
        MAX_CSV_BYTES as _SMAX_B,
        MAX_CSV_ROWS as _SMAX_R,
        normalize_code as _s_norm_code,
        normalize_text as _s_norm_text,
        parse_csv as _s_parse,
        resolve_column as _s_resolve_col,
        scan_column as _s_scan_col,
        run_chain as _s_run_chain,
    )
    from core.strategy_store import (
        StrategyStore as _SStore,
        target_label as _s_target_label,
    )
    from core.api import COLUMNS as _R_COLUMNS
    from ui.rating_page import (
        RATING_ADAPTER as _S_ADAPTER,
        RatingPage as _SratingPage,
    )
    from ui.tsdaily_page import (
        COLUMNS as _TS_COLUMNS,
        TSDAILY_ADAPTER as _S_TSADAPTER,
    )
    _S_SWADAPTER = swquote_page_mod.SWQUOTE_ADAPTER
    from ui import strategy_panel as _spmod
    from ui.strategy_panel import (
        StrategyPanel as _SPanel,
        StepEditDialog as _SStepDlg,
    )
    from PySide6.QtWidgets import QMessageBox as _SQMB, QPushButton as _SQPB

    # 1) 代码归一化 / 文本规范化
    check("编码归一化 · 纯 6 位", _s_norm_code("600519"), "600519")
    check("编码归一化 · 后缀 .SH", _s_norm_code("600519.SH"), "600519")
    check("编码归一化 · 前缀小写", _s_norm_code("sh600519"), "600519")
    check("编码归一化 · 前缀分隔符", _s_norm_code("SH.600519"), "600519")
    check("编码归一化 · 后缀分隔符", _s_norm_code("600519-SH"), "600519")
    check("编码归一化 · 下划线分隔", _s_norm_code("SH_600519"), "600519")
    check("编码归一化 · 1 位补零", _s_norm_code("1"), "000001")
    check("编码归一化 · 3 位补零", _s_norm_code("847"), "000847")
    check("编码归一化 · 带空白与引号", _s_norm_code(' "600519" '), "600519")
    check("编码归一化 · 未知市场后缀拒绝", _s_norm_code("600519.XSHG"), None)
    check("编码归一化 · 超 6 位拒绝", _s_norm_code("1234567"), None)
    check("编码归一化 · 非数字拒绝", _s_norm_code("abc"), None)
    check("编码归一化 · 空值", _s_norm_code("  "), None)
    check("文本归一化 · NFKC Ⅱ→II", _s_norm_text(" 股份制银行Ⅱ　"), "股份制银行II")
    check("文本归一化 · 全角字母括号", _s_norm_text("（ＡＢＣ）"), "(ABC)")
    check("文本归一化 · 压缩空白", _s_norm_text("  汽车   整车 "), "汽车 整车")
    check("文本归一化 · 大小写敏感", _s_norm_text("ABC") == _s_norm_text("abc"), False)

    # 2) CSV 解析：编码 / 分隔符 / 表头 / 空行 / 界限 / 统计
    _raw_u = "代码,名称,备注\n600519,贵州茅台,\n000001,平安银行,银行\n\n"
    _tb = _s_parse(_raw_u.encode("utf-8"), has_header=True)
    check("CSV 自动编码 utf-8", _tb.encoding, "utf-8")
    check("CSV 自动分隔符逗号", _tb.delimiter, ",")
    check("CSV 含表头列名", _tb.columns, ["代码", "名称", "备注"])
    check("CSV 数据行数（空行不计）", len(_tb.rows), 2)
    check("CSV 空行计数", _tb.empty_lines, 1)
    _raw_g = "代码;名称\n600519;贵州茅台\n".encode("gbk")
    _tbg = _s_parse(_raw_g, has_header=True)
    check("CSV 自动探测 gb18030", _tbg.encoding, "gb18030")
    check("CSV 自动探测分号", _tbg.delimiter, ";")
    check("CSV gb18030 值解码", _tbg.rows[0][1], "贵州茅台")
    _tbnh = _s_parse("600519,茅台\n000001,平安\n".encode("utf-8"), has_header=False)
    check("CSV 无标题行列名按序号", _tbnh.columns, ["第 1 列", "第 2 列"])
    check("CSV 无标题行首行是数据", len(_tbnh.rows), 2)
    check("CSV 无标题行样本值", _tbnh.sample_value(1), "茅台")
    check("CSV 自定义 Tab 分隔", _s_parse("a\tb\n1\t2\n".encode(), has_header=True, delimiter="\t").columns, ["a", "b"])
    check("CSV 自定义竖线分隔", _s_parse("a|b\n1|2\n".encode(), has_header=True, delimiter="|").rows, [["1", "2"]])
    # 开头 # 注释行跳过（股票筛选页旧导出可直接导入）
    _tbc = _s_parse(
        "# 方向=突破60日新高; 判定日=2026-11-10~2026-12-08\n代码,名称\n600519,贵州茅台\n".encode("utf-8"),
        has_header=True,
    )
    check("CSV 跳过开头 # 注释行 · 列名", _tbc.columns, ["代码", "名称"])
    check("CSV 跳过开头 # 注释行 · 行数", len(_tbc.rows), 1)
    check("CSV 跳过开头 # 注释行 · 计数", _tbc.comment_lines, 1)
    check("CSV 注释行不干扰分隔符探测", _tbc.delimiter, ",")
    _tbc2 = _s_parse(
        "# 注释一\n\n# 注释二, 带逗号\n代码,名称\n600519,贵州茅台\n".encode("utf-8"),
        has_header=True,
    )
    check("CSV 多行注释/空行", (_tbc2.comment_lines, _tbc2.empty_lines, _tbc2.columns[0]),
          (2, 1, "代码"))
    _tbc3 = _s_parse("# 注释\n600519,茅台\n000001,平安\n".encode("utf-8"), has_header=False)
    check("CSV 无标题行也跳过开头注释", (len(_tbc3.rows), _tbc3.rows[0][0]), (2, "600519"))
    try:
        _s_parse(b"a,b\n", has_header=True, delimiter=",,")
        _bad_d = False
    except _SCsvError:
        _bad_d = True
    check("CSV 非法分隔符报错", _bad_d, True)
    try:
        _s_parse(b"x" * (_SMAX_B + 1))
        _big_msg = ""
    except _SCsvError as _exc:
        _big_msg = str(_exc)
    check("CSV 超 20MB 拒绝", "超过上限" in _big_msg, True)
    try:
        _s_parse(("a\n" * (_SMAX_R + 2)).encode())
        _rows_msg = ""
    except _SCsvError as _exc:
        _rows_msg = str(_exc)
    check("CSV 超 20 万行拒绝", "超过上限" in _rows_msg, True)

    # 重名列与列引用
    _tbdup = _s_parse("代码,名称,代码\n1,贵州茅台,600519\n".encode(), has_header=True)
    check("CSV 重名列可读标签",
          (_tbdup.column_label(0), _tbdup.column_label(2)), ("代码（第 1 列）", "代码（第 3 列）"))
    check("CSV 重名列按序号消歧", _s_resolve_col(_tbdup, 2, "代码"), 2)
    try:
        _s_resolve_col(_tbdup, None, "代码")
        _dup_msg = ""
    except _SStepInvalid as _exc:
        _dup_msg = str(_exc)
    check("CSV 重名列无序号判失效", "重复" in _dup_msg, True)
    try:
        _s_resolve_col(_tb, 0, "不存在")
        _miss_msg = ""
    except _SStepInvalid as _exc:
        _miss_msg = str(_exc)
    check("CSV 列不存在判失效", "不存在" in _miss_msg, True)

    # 列统计：归一化去重 / 未识别 / 文本 NFKC
    _tbdirty = _s_parse("代码\n600519.SH\n1\nabc\n9999999\n".encode(), has_header=True)
    _sd = _s_scan_col(_tbdirty, 0, "code")
    check("列统计 · 代码归一化去重", _sd.values, frozenset({"600519", "000001"}))
    check("列统计 · 未识别行数", _sd.unrecognized, 2)
    _tbtext = _s_parse("行业\n股份制银行Ⅱ\n股份制银行II\n\n".encode(), has_header=True)
    _stt = _s_scan_col(_tbtext, 0, "text")
    check("列统计 · 文本 NFKC 去重", (_stt.distinct, _stt.empty), (1, 0))

    # 3) 公共 CSV 文件库 / 按页策略链 / 步骤列快照（与公共库文件解耦）
    import json as _sjson
    _sdir = _tmp("selfcheck_strategy")
    shutil.rmtree(_sdir, ignore_errors=True)
    _sst = _SStore(_sdir)
    _f_pool = _tmp("selfcheck_pool.csv")
    with open(_f_pool, "w", encoding="utf-8-sig") as _fh:
        _fh.write("股票代码,证券名称,所属行业\n600519.SH,贵州茅台,食品饮料\n1,平安银行,银行\n002594,比亚迪,汽车\n坏代码,无效行,其他\n")
    _ia = _sst.import_csv(_f_pool, name="自选池.csv")
    check("策略存储 · 导入行/列", (_ia["rows"], _ia["columns"]), (4, 3))
    check("策略存储 · 导入编码", _ia["encoding"], "utf-8-sig")
    check("公共文件库 · 落盘在根目录 library.json",
          os.path.isfile(os.path.join(_sdir, "library.json")), True)
    check("公共文件库 · 托管副本落在公共 csv 目录",
          os.path.isfile(os.path.join(_sdir, "csv", _ia["id"] + ".csv")), True)
    check("公共文件库 · 不再按页存 csv",
          os.path.exists(os.path.join(_sdir, "rating", "csv")), False)
    check("公共文件库 · 不记录作用列",
          any(k in _ia for k in ("column", "column_name", "field", "op")), False)
    _f_ex = _tmp("selfcheck_exclude.csv")
    with open(_f_ex, "w", encoding="utf-8") as _fh:
        _fh.write("代码,名称\n002594,比亚迪\n")
    _ib = _sst.import_csv(_f_ex, name="排除池.csv")
    _f_ind = _tmp("selfcheck_industry.csv")
    with open(_f_ind, "w", encoding="utf-8") as _fh:
        _fh.write("行业\n银行\n汽车\n")
    _ic = _sst.import_csv(_f_ind, name="行业池.csv")
    _f_l2 = _tmp("selfcheck_l2.csv")
    with open(_f_l2, "w", encoding="utf-8") as _fh:
        _fh.write("二级行业\n白酒Ⅱ\n")
    _id2 = _sst.import_csv(_f_l2, name="二级池.csv")
    _f_semi = _tmp("selfcheck_semicolon.csv")
    with open(_f_semi, "w", encoding="utf-8") as _fh:
        _fh.write("代码;名称\n600519;贵州茅台\n")
    _ie = _sst.import_csv(_f_semi, name="分号文件.csv", has_header=True, delimiter=",")
    check("策略存储 · 导入条目数", len(_sst.library()), 5)
    check("策略存储 · 引用初始为空", _sst.references(_ia["id"]), [])
    # 同名再导入＝替换（保持 id）；未引用删除
    _f_same = _tmp("selfcheck_same.csv")
    with open(_f_same, "w", encoding="utf-8") as _fh:
        _fh.write("代码\n600519\n")
    _i_same1 = _sst.import_csv(_f_same, name="同名测试.csv")
    with open(_f_same, "w", encoding="utf-8") as _fh:
        _fh.write("代码\n000001\n002594\n")
    _i_same2 = _sst.import_csv(_f_same, name="同名测试.csv")
    check("策略存储 · 同名导入替换且 id 不变", (_i_same2["id"], _i_same2["rows"]), (_i_same1["id"], 2))
    check("策略存储 · 同名导入不多出条目", len(_sst.library()), 6)
    _sst.delete_csv(_i_same1["id"])
    check("策略存储 · 删除未引用条目", (_sst.item(_i_same1["id"]), len(_sst.library())), (None, 5))

    _srows = [
        RankRow("600519", "贵州茅台", "SH", 8, 7, 5, 7, 6, 9, "559", "食品饮料", "340000", "白酒Ⅱ", "340500"),
        RankRow("000001", "平安银行", "SZ", 9, 9, 5, 9, 9, 9, "-4", "银行", "480000", "股份制银行Ⅱ", "480100"),
        RankRow("002594", "比亚迪", "SZ", 7, 3, 8, 3, 9, 7, "1", "汽车", "280000", "乘用车", "280500"),
        RankRow("601633", "长城汽车", "SH", 8, 3, 4, 7, 10, 10, "--", "汽车", "280000", "乘用车", "280500"),
        RankRow("900901", "云赛B股", "SH", 5, 5, 5, 5, 5, 5, "0", "计算机", "710000", "", ""),
        RankRow("430047", "诺思兰德", "BJ", 6, 6, 6, 6, 6, 6, "0", "医药生物", "370000", "化学制药", "370300"),
    ]
    _steps_abc = [
        {"op": "include", "csv_id": _ia["id"], "column_name": "股票代码", "column_index": 0, "field": "code", "enabled": True},
        {"op": "exclude", "csv_id": _ib["id"], "column_name": "代码", "column_index": 0, "field": "code", "enabled": True},
        {"op": "include", "csv_id": _ic["id"], "column_name": "行业", "column_index": 0, "field": "industry", "enabled": True},
    ]
    _saved = _sst.save_chain("rating", {"enabled": True, "steps": _steps_abc})
    check("策略存储 · 保存自动补步骤 id",
          (all(s["id"].startswith("s_") for s in _saved["steps"]), len({s["id"] for s in _saved["steps"]})),
          (True, 3))
    check("策略存储 · 保存总开关", _saved["enabled"], True)
    check("策略存储 · 步骤只存来源与快照元信息（无 override）",
          sorted(_saved["steps"][0].keys()),
          sorted(["id", "op", "csv_id", "csv_name", "column_name", "column_index",
                  "field", "enabled", "snapshot"]))

    # 列快照：保存时抽取所选作用列，独立文件、与公共库文件解耦
    _sstep_a, _sstep_b, _sstep_c = _saved["steps"]
    _snap_a = os.path.join(_sdir, "rating", "steps", _sstep_a["id"] + ".json")
    check("列快照 · 保存时生成独立快照文件", os.path.isfile(_snap_a), True)
    check("列快照 · 落在本页 steps 目录而非公共 csv 目录",
          (os.path.isdir(os.path.join(_sdir, "rating", "steps")),
           os.path.exists(os.path.join(_sdir, "rating", "csv"))), (True, False))
    with open(_snap_a, encoding="utf-8") as _fh:
        _snap_doc_a = _sjson.load(_fh)
    check("列快照 · 记录所选列原始去重值",
          (_snap_doc_a.get("values"), _snap_doc_a.get("total_rows"), _snap_doc_a.get("empty")),
          (["600519.SH", "1", "002594", "坏代码"], 4, 0))
    check("列快照 · 记录来源列与文件信息",
          (_snap_doc_a["source"]["csv_name"], _snap_doc_a["source"]["column_name"],
           _snap_doc_a["source"]["csv_id"]),
          ("自选池.csv", "股票代码", _ia["id"]))
    check("列快照 · 步骤配置不内嵌列值",
          ("values" in _sstep_a or "values" in _sstep_a["snapshot"]), False)
    check("列快照 · 步骤元信息含数量与摘要",
          (_sstep_a["snapshot"].get("count"), bool(_sstep_a["snapshot"].get("sha256"))),
          (4, True))
    check("列快照 · 元信息含提取时间", bool(_sstep_a["snapshot"].get("at")), True)
    # 保存时清理孤儿快照文件（已不存在步骤的快照一律删除）
    _stray = os.path.join(_sdir, "rating", "steps", "s_orphan00.json")
    with open(_stray, "w", encoding="utf-8") as _fh:
        _fh.write("{}")
    _saved = _sst.save_chain("rating", {"enabled": True, "steps": _saved["steps"]})
    _sstep_a, _sstep_b, _sstep_c = _saved["steps"]
    check("列快照 · 保存时清理未引用步骤的快照文件", os.path.exists(_stray), False)

    _r1 = _sst.apply_chain("rating", _srows, _S_ADAPTER)
    check("策略链 · 交集/排除/交集命中 1 只", [r.code for r in _r1.rows], ["000001"])
    check("策略链 · 状态 active", (_r1.state, _r1.active), ("active", True))
    check("策略链 · 每步计数",
          [(o.before, o.after, o.matched) for o in _r1.steps], [(6, 3, 3), (3, 2, 1), (2, 1, 1)])
    check("策略链 · 摘要", _r1.chain_text(), "策略筛选 3 步（6 → 3 → 2 → 1）")
    check("策略链 · 统计来自快照（归一化有效值/未识别）",
          (_r1.steps[0].stats.distinct, _r1.steps[0].stats.unrecognized), (3, 1))
    check("策略链 · 来源名/列名取自快照",
          (_r1.steps[0].csv_name, _r1.steps[0].column_label), ("自选池.csv", "股票代码"))

    # 顺序不改变最终结果，只影响每步中间计数
    _r_ab = _s_run_chain(_srows, {"enabled": True, "steps": [_sstep_a, _sstep_b]},
                         _S_ADAPTER, _sst.resolve_step)
    _r_ba = _s_run_chain(_srows, {"enabled": True, "steps": [_sstep_b, _sstep_a]},
                         _S_ADAPTER, _sst.resolve_step)
    check("策略链 · 顺序无关（最终集合）", [r.code for r in _r_ab.rows], [r.code for r in _r_ba.rows])
    check("策略链 · 顺序只影响中间计数",
          (_r_ab.chain_text(), _r_ba.chain_text()),
          ("策略筛选 2 步（6 → 3 → 2）", "策略筛选 2 步（6 → 5 → 2）"))
    _r_off = _s_run_chain(_srows, {"enabled": False, "steps": [_sstep_a, _sstep_b, _sstep_c]},
                          _S_ADAPTER, _sst.resolve_step)
    check("策略链 · 总开关关闭不筛选", (_r_off.state, len(_r_off.rows)), ("off", 6))
    _steps_dis = [dict(_sstep_a, enabled=False), _sstep_b, _sstep_c]
    _r_dis = _s_run_chain(_srows, {"enabled": True, "steps": _steps_dis},
                          _S_ADAPTER, _sst.resolve_step)
    check("策略链 · 停用一步跳过", [r.code for r in _r_dis.rows], ["000001", "601633"])
    check("策略链 · 停用步状态", (_r_dis.steps[0].status, _r_dis.executed), ("disabled", 2))

    # 列表字段为空（B 股无二级行业）：视为不在集合
    _step_l2 = {"op": "include", "csv_id": _id2["id"], "column_name": "二级行业",
                "column_index": 0, "field": "l2_name", "enabled": True}
    _l2_saved = _sst.save_chain("rating", {"enabled": True, "steps": [_step_l2]})
    _r_l2i = _sst.apply_chain("rating", _srows, _S_ADAPTER)
    check("策略链 · 列表空字段保留不命中", [r.code for r in _r_l2i.rows], ["600519"])
    _sst.save_chain("rating", {"enabled": True, "steps": [dict(_l2_saved["steps"][0], op="exclude")]})
    _r_l2e = _sst.apply_chain("rating", _srows, _S_ADAPTER)
    check("策略链 · 列表空字段排除仍保留", len(_r_l2e.rows), 5)
    check("策略链 · 排除后仍含 B 股", any(r.code == "900901" for r in _r_l2e.rows), True)
    # 恢复 3 步链（上一条单步链保存时已清理其余步骤的快照，这里会自动按公共库重建）
    _saved = _sst.save_chain("rating", {"enabled": True, "steps": [_sstep_a, _sstep_b, _sstep_c]})
    _sstep_a, _sstep_b, _sstep_c = _saved["steps"]
    check("列快照 · 快照缺失时保存可按公共库补建", [r.code for r in _sst.apply_chain("rating", _srows, _S_ADAPTER).rows], ["000001"])

    # 文件级解析在导入时确定；旧步骤级 override 不进入步骤、不影响快照提取
    check("文件级解析 · 分号文件按导入设置解析（列不存在）",
          (_sst.item(_ie["id"])["delimiter"], _sst.item(_ie["id"])["has_header"]), (",", True))
    _step_ov = {"op": "include", "csv_id": _ie["id"], "column_name": "代码",
                "column_index": 0, "field": "code", "enabled": True,
                "override": {"encoding": None, "delimiter": ";", "has_header": None}}
    try:
        _sst.build_snapshot(_step_ov)
        _ov_ignored = False
    except _SStepInvalid as _exc:
        _ov_ignored = "不存在" in str(_exc)
    check("文件级解析 · 旧步骤 override 被忽略（提取仍按文件设置）", _ov_ignored, True)
    try:
        _sst.save_chain("rating", {"enabled": True, "steps": [_step_ov]})
        _ov_save = ""
    except _SStepInvalid as _exc:
        _ov_save = str(_exc)
    check("文件级解析 · 列失效的步骤不允许保存", "不存在" in _ov_save, True)
    check("文件级解析 · 保存失败不改动既有链", len(_sst.chain("rating")["steps"]), 3)
    _ie2 = _sst.import_csv(_f_semi, name="分号文件2.csv", has_header=True, delimiter=";")
    _s_semi = _sst.save_chain("rating", {"enabled": True, "steps": [
        {"op": "include", "csv_id": _ie2["id"], "column_name": "代码",
         "column_index": 0, "field": "code", "enabled": True},
    ]})
    _src_sv = _sst.resolve_step(_s_semi["steps"][0], _S_ADAPTER)
    check("文件级解析 · 分号正确解析",
          (_src_sv.effective["delimiter"], _src_sv.values),
          (";", frozenset({"600519"})))
    _ie3 = _sst.import_csv(_f_pool, name="无标题测试.csv", has_header=False)
    _s_nh = _sst.save_chain("rating", {"enabled": True, "steps": [
        {"op": "include", "csv_id": _ie3["id"], "column_name": "",
         "column_index": 1, "field": "name", "enabled": True},
    ]})
    _src_nh = _sst.resolve_step(_s_nh["steps"][0], _S_ADAPTER)
    check("文件级解析 · 无标题行按列序号",
          (_src_nh.effective["has_header"], _src_nh.column_label, _src_nh.stats.total_rows),
          (False, "第 2 列", 5))
    for _x in (_ie2, _ie3):
        _sst.delete_csv(_x["id"])
    _saved = _sst.save_chain("rating", {"enabled": True, "steps": [_sstep_a, _sstep_b, _sstep_c]})
    _sstep_a, _sstep_b, _sstep_c = _saved["steps"]

    # 持久化 / 重载 / 损坏配置容错 / 开关
    _sst_re = _SStore(_sdir)
    check("策略存储 · 重载后链一致", _sst_re.chain("rating"), _sst.chain("rating"))
    check("策略存储 · 重载后公共库一致", len(_sst_re.library()), len(_sst.library()))
    check("列快照 · 重载后仍可求值（与公共库文件无关）",
          [r.code for r in _sst_re.apply_chain("rating", _srows, _S_ADAPTER).rows], ["000001"])
    check("策略存储 · 总开关关闭落盘", _sst.set_chain_enabled("rating", False), True)
    check("策略存储 · 关闭后步骤保留",
          (_sst.chain("rating")["enabled"], len(_sst.chain("rating")["steps"])), (False, 3))
    check("策略存储 · 未配置页面不建条目", _sst.set_chain_enabled("unknown", False), False)
    check("策略存储 · 未知页面不存在", _sst.target_exists("unknown"), False)
    _sst.set_chain_enabled("rating", True)
    _sbad = _tmp("selfcheck_strategy_bad")
    shutil.rmtree(_sbad, ignore_errors=True)
    os.makedirs(os.path.join(_sbad, "rating"), exist_ok=True)
    with open(os.path.join(_sbad, "rating", "chains.json"), "w", encoding="utf-8") as _fh:
        _fh.write("{broken")
    with open(os.path.join(_sbad, "library.json"), "w", encoding="utf-8") as _fh:
        _fh.write("not json")
    _sbadst = _SStore(_sbad)
    check("策略存储 · 坏配置不崩（链为空）", _sbadst.chain("rating"), {"enabled": False, "steps": []})
    check("策略存储 · 坏配置不崩（公共库为空）", _sbadst.library(), [])
    check("策略存储 · 引用统计（快照来源）",
          [len(_sst.references(x["id"])) for x in (_ia, _ib, _ic)], [1, 1, 1])
    _ref_b = _sst.references(_ib["id"])[0]
    check("策略存储 · 引用明细",
          (_ref_b["target"], _ref_b["target_label"], _ref_b["step_no"], _ref_b["op"]),
          ("rating", "诊股评分", 2, "exclude"))

    # 3.1) 公共文件库跨页共享；作用列快照各页独立；策略链按页隔离
    _sst_ts = _SStore(_sdir, "tsdaily")
    _TS_ADAPTER = _STargetAdapter(
        key="tsdaily", label="每日指标",
        fields=(
            _SAdapterField("code", "代码", "code", "code"),
            _SAdapterField("name", "名称", "text", "name"),
        ),
    )
    check("跨页共享 · 新页看到同一公共文件库",
          len(_sst_ts.library()) == len(_sst.library()) and _sst_ts.item(_ia["id"]) is not None, True)
    check("跨页共享 · 新页链为空", _sst_ts.chain("tsdaily"), {"enabled": False, "steps": []})
    check("跨页共享 · 新页无链配置", _sst_ts.target_exists("tsdaily"), False)
    _ts_steps = [{"op": "include", "csv_id": _ia["id"], "column_name": "证券名称",
                  "column_index": 1, "field": "name", "enabled": True}]
    _ts_saved = _sst_ts.save_chain("tsdaily", {"enabled": True, "steps": _ts_steps})
    _r_ts = _sst_ts.apply_chain("tsdaily", _srows, _TS_ADAPTER)
    check("跨页共享 · 同一文件他页选另一作用列直接可用",
          [r.code for r in _r_ts.rows], ["600519", "000001", "002594"])
    check("跨页共享 · 不需重复导入（公共库条目不变）", len(_sst_ts.library()), len(_sst.library()))
    check("跨页共享 · 他页链不改变本页结果",
          [r.code for r in _sst.apply_chain("rating", _srows, _S_ADAPTER).rows], ["000001"])
    check("跨页共享 · 作用列快照按页各存一份",
          (os.path.isfile(os.path.join(_sdir, "tsdaily", "steps", _ts_saved["steps"][0]["id"] + ".json")),
           os.path.isfile(_snap_a)), (True, True))
    _refs_a = _sst.references(_ia["id"])
    check("跨页共享 · 来源引用统计含两页",
          (len(_refs_a), sorted({r["target"] for r in _refs_a})),
          (2, ["rating", "tsdaily"]))
    check("跨页共享 · 引用中文页名", sorted({r["target_label"] for r in _refs_a}),
          sorted(["诊股评分", "每日指标"]))
    check("跨页共享 · 页名映射", _s_target_label("rating"), "诊股评分")
    check("跨页共享 · 未知页名回退 key", _s_target_label("other"), "other")
    try:
        _sst_ts.save_chain("rating", {"enabled": True, "steps": []})
        _iso_save = False
    except ValueError:
        _iso_save = True
    check("策略链隔离 · 跨页保存链被拒绝", _iso_save, True)
    try:
        _sst_ts.apply_chain("rating", _srows, _S_ADAPTER)
        _iso_apply = False
    except ValueError:
        _iso_apply = True
    check("策略链隔离 · 跨页求值被拒绝", _iso_apply, True)
    check("策略链隔离 · 跨页总开关返回 False", _sst_ts.set_chain_enabled("rating", True), False)
    try:
        _SStore(_sdir, "../evil")
        _iso_tgt_ok = True
    except ValueError:
        _iso_tgt_ok = False
    check("策略链隔离 · 非法 target key 被拒绝", _iso_tgt_ok, False)
    check("策略链隔离 · 链文件按页落盘",
          (os.path.isfile(os.path.join(_sdir, "rating", "chains.json")),
           os.path.isfile(os.path.join(_sdir, "tsdaily", "chains.json"))),
          (True, True))

    # 导入源分离：导入即复制到公共库，删除/修改源文件不影响后续提取快照
    _f_src = _tmp("selfcheck_ts_source.csv")
    with open(_f_src, "w", encoding="utf-8") as _fh:
        _fh.write("代码,名称\n600519,贵州茅台\n")
    _src_item = _sst_ts.import_csv(_f_src, name="源分离测试.csv")
    check("导入源分离 · 托管副本落在公共 csv 目录",
          os.path.isfile(os.path.join(_sdir, "csv", _src_item["id"] + ".csv")), True)
    os.remove(_f_src)
    check("导入源分离 · 删除源 CSV 文件", os.path.exists(_f_src), False)
    check("导入源分离 · 删源后托管副本仍在",
          os.path.isfile(os.path.join(_sdir, "csv", _src_item["id"] + ".csv")), True)
    _src_step = {"op": "include", "csv_id": _src_item["id"], "column_name": "代码",
                 "column_index": 0, "field": "code", "enabled": True}
    _src_pay = _sst_ts.build_snapshot(_src_step)
    check("导入源分离 · 删源后仍可提取列快照", _src_pay["values"], ["600519"])
    check("导入源分离 · 删源后仍可按快照解析",
          _sst_ts.resolve_payload(_src_step, _src_pay, _TS_ADAPTER).values,
          frozenset({"600519"}))

    # 删除公共库文件：已保存步骤使用各自列快照，不受影响
    _ts_steps_del = [
        {"op": "include", "csv_id": _ia["id"], "column_name": "证券名称",
         "column_index": 1, "field": "name", "enabled": True},
        {"op": "include", "csv_id": _src_item["id"], "column_name": "代码",
         "column_index": 0, "field": "code", "enabled": True},
    ]
    _ts_saved_del = _sst_ts.save_chain("tsdaily", {"enabled": True, "steps": _ts_steps_del})
    _r_ts_before = _sst_ts.apply_chain("tsdaily", _srows, _TS_ADAPTER)
    _src_snap_path = os.path.join(
        _sdir, "tsdaily", "steps", _ts_saved_del["steps"][1]["id"] + ".json"
    )
    check("删除公共文件 · 步骤快照文件独立存在于本页 steps 目录",
          os.path.isfile(_src_snap_path), True)
    _sst_ts.delete_csv(_src_item["id"])
    _r_ts2 = _sst_ts.apply_chain("tsdaily", _srows, _TS_ADAPTER)
    check("删除公共文件 · 已保存步骤不受影响（仍用快照）",
          (_r_ts2.state, _r_ts2.invalid, _r_ts2.executed,
           [r.code for r in _r_ts2.rows]),
          ("active", 0, 2, ["600519"]))
    check("删除公共文件 · 结果与删除前一致",
          [r.code for r in _r_ts2.rows], [r.code for r in _r_ts_before.rows])
    check("删除公共文件 · 快照文件仍在", os.path.isfile(_src_snap_path), True)
    # 恢复他页链为单步（来源 _ia）
    _sst_ts.save_chain("tsdaily", {"enabled": True, "steps": _ts_saved["steps"]})

    # 4) 诊断评分页接入（自动生效 / 面板条件叠加 / 清除筛选停用链 / 读库保持链）
    _srating = _SratingPage()
    _srating._strategy = _sst
    _srating._rows_all = list(_srows)
    _srating._recompute()
    check("评分页策略 · 重算自动套用链", [r.code for r in _srating._rows_filtered], ["000001"])
    check("评分页策略 · 按钮带状态", _srating.btn_strategy.text(), "策略筛选·3步生效")
    check("评分页策略 · 状态行明示", _srating.lb_strategy_state.text(), "策略筛选：生效 3 步")
    _srating.ed_keyword.setText("平安")
    _srating.apply_filter()
    check("评分页策略 · 面板条件与链叠加", [r.code for r in _srating._rows_filtered], ["000001"])
    check("评分页策略 · 提示含条件与链",
          ("含「平安」" in _srating.lb_hint.text() and "策略筛选 3 步" in _srating.lb_hint.text(), True),
          (True, True))
    _srating.ed_keyword.clear()
    _srating.apply_filter()
    check("评分页策略 · 清关键词后链仍生效", [r.code for r in _srating._rows_filtered], ["000001"])
    _srating.clear_filters()
    check("评分页策略 · 清除筛选回到全量", len(_srating._rows_filtered), 6)
    check("评分页策略 · 清除筛选把链置未生效", _sst.chain("rating")["enabled"], False)
    check("评分页策略 · 清除筛选保留步骤", len(_sst.chain("rating")["steps"]), 3)
    check("评分页策略 · 按钮明示未生效",
          (_srating.btn_strategy.text(), "未生效" in _srating.lb_strategy_state.text()),
          ("策略筛选·未生效", True))
    check("评分页策略 · 提示说明链未生效", "策略筛选已置为未生效" in _srating.lb_hint.text(), True)
    _sst.set_chain_enabled("rating", True)
    _srating._on_read_done({
        "snap_date": "2026-12-15",
        "fetched_at": "2026-12-15 10:00:00",
        "rows": list(_srows),
    })
    check("评分页策略 · 读库后链仍自动生效", [r.code for r in _srating._rows_filtered], ["000001"])
    check("评分页策略 · 读库不改写链开关", _sst.chain("rating")["enabled"], True)
    check("评分页策略 · 读库后按钮生效", _srating.btn_strategy.text(), "策略筛选·3步生效")

    # 4.1) 三页适配器对齐：字段 = 输出列表的全部列（标签 = 导出表头），全部按字符串匹配
    check("适配器 · 评分页字段 = 列表全部列（标签与导出表头一致）",
          [f.label for f in _S_ADAPTER.fields],
          [label for _key, label in _R_COLUMNS])
    check("适配器 · 评分页字段数", len(_S_ADAPTER.fields), len(_R_COLUMNS))
    check("适配器 · 评分页全部按导出字符串取值",
          all(f.getter is not None for f in _S_ADAPTER.fields), True)
    check("适配器 · 评分页仅代码列走代码归一化",
          [(f.key, f.kind) for f in _S_ADAPTER.fields if f.kind != "text"],
          [("code", "code")])
    check("适配器 · 评分页历史字段键保持稳定",
          [f.key for f in _S_ADAPTER.fields][:5],
          ["code", "name", "exchange", "avgScore", "techScore"])
    check("适配器 · 每日指标 key/label",
          (_S_TSADAPTER.key, _S_TSADAPTER.label), ("tsdaily", "每日指标"))
    check("适配器 · 每日指标字段 = 列表全部列（键/标签与导出表头一致）",
          [(f.key, f.label) for f in _S_TSADAPTER.fields],
          [(k, label) for k, label, _w in _TS_COLUMNS])
    check("适配器 · 每日指标全部按导出字符串取值",
          all(f.getter is not None for f in _S_TSADAPTER.fields), True)
    check("适配器 · 每日指标仅代码列走代码归一化",
          [(f.key, f.kind) for f in _S_TSADAPTER.fields if f.kind != "text"],
          [("code", "code")])
    check("适配器 · 全市场行情 key/label",
          (_S_SWADAPTER.key, _S_SWADAPTER.label), ("swquote", "全市场实时行情"))
    check("适配器 · 全市场行情字段 = 列表全部列（键/标签与导出表头一致）",
          [(f.key, f.label) for f in _S_SWADAPTER.fields],
          [(k, title) for k, title, _w, _v in swquote_page_mod.COLUMNS])
    check("适配器 · 全市场行情全部按导出字符串取值",
          all(f.getter is not None for f in _S_SWADAPTER.fields), True)
    check("适配器 · 全市场行情仅代码列走代码归一化",
          [(f.key, f.kind) for f in _S_SWADAPTER.fields if f.kind != "text"],
          [("code", "code")])
    check("策略页名映射 · 全市场实时行情",
          _s_target_label("swquote"), "全市场实时行情")

    _sdir_tp = _tmp("selfcheck_strategy_ts_page")
    shutil.rmtree(_sdir_tp, ignore_errors=True)
    _sst_tp = _SStore(_sdir_tp, "tsdaily")
    _f_tp_inc = _tmp("selfcheck_ts_page_inc.csv")
    with open(_f_tp_inc, "w", encoding="utf-8") as _fh:
        _fh.write("代码\n600519.SH\n1\n")
    _i_tp_inc = _sst_tp.import_csv(_f_tp_inc, name="指标页保留.csv")
    _f_tp_ex = _tmp("selfcheck_ts_page_ex.csv")
    with open(_f_tp_ex, "w", encoding="utf-8") as _fh:
        _fh.write("名称\n平安银行\n")
    _i_tp_ex = _sst_tp.import_csv(_f_tp_ex, name="指标页排除.csv")
    _sst_tp.save_chain("tsdaily", {"enabled": True, "steps": [
        {"op": "include", "csv_id": _i_tp_inc["id"], "column_name": "代码",
         "column_index": 0, "field": "code", "enabled": True},
        {"op": "exclude", "csv_id": _i_tp_ex["id"], "column_name": "名称",
         "column_index": 0, "field": "name", "enabled": True},
    ]})

    _stpage = TsDailyPage()
    _stpage._strategy = _sst_tp
    _stpage._rows_all = list(trows)
    _stpage._trade_date = "2026-11-16"
    _stpage._criteria = None
    _stpage._recompute()
    app.processEvents()
    check("每日指标页策略 · 重算自动套用链",
          [r.code for r in _stpage._rows_filtered], ["600519"])
    check("每日指标页策略 · 基准行是链前结果", len(_stpage._rows_base), 6)
    check("每日指标页策略 · 按钮带状态", _stpage.btn_strategy.text(), "策略筛选·2步生效")
    check("每日指标页策略 · 状态标签明示", _stpage.lb_strategy_state.text(), "策略筛选：生效 2 步")
    check("每日指标页策略 · 状态标签可见", _stpage.lb_strategy_state.isHidden(), False)
    check("每日指标页策略 · 表格视图同源", [r.code for r in _stpage._rows_view], ["600519"])
    check("每日指标页策略 · 状态栏 hits 为筛后",
          (_stpage.status_payload()["rows"], _stpage.status_payload()["hits"]), (6, 1))
    # 取数/读库后 lb_hint 会被结果文案覆盖，策略状态标签必须独立保留
    _stpage._hint("已取 2026-11-16 · 6 只 · 1.0s")
    check("每日指标页策略 · 取数提示不覆盖状态标签",
          (_stpage.lb_strategy_state.text(), _stpage.btn_strategy.text()),
          ("策略筛选：生效 2 步", "策略筛选·2步生效"))
    # 面板条件叠加：关键词「600」命中 600519/600036，再经链留 600519
    _stpage.ed_kw.setText("600")
    _stpage.apply_filter()
    check("每日指标页策略 · 面板条件与链叠加",
          [r.code for r in _stpage._rows_filtered], ["600519"])
    check("每日指标页策略 · 提示含条件与链",
          ("命中 1 / 6 只" in _stpage.lb_hint.text()
           and "策略筛选 2 步" in _stpage.lb_hint.text(), True),
          (True, True))
    # 被链筛空：关键词「银行」命中平安银行，链排除平安银行 → 0
    _stpage.ed_kw.setText("银行")
    _stpage.apply_filter()
    check("每日指标页策略 · 链筛空为 0", len(_stpage._rows_filtered), 0)
    check("每日指标页策略 · 筛空提示指向策略筛选",
          "策略筛选后为 0" in _stpage.lb_hint.text(), True)
    _stpage.ed_kw.clear()
    _stpage.apply_filter()
    check("每日指标页策略 · 清关键词后链仍生效",
          [r.code for r in _stpage._rows_filtered], ["600519"])
    # 面板以本页 target/中文页名打开，标题、步骤数与共享库一致
    _tpanel = _SPanel(None, "tsdaily", "每日指标", _S_TSADAPTER, _sst_tp,
                      base_rows=_stpage._rows_base)
    check("每日指标页策略面板 · 标题含中文页名",
          _tpanel.windowTitle(), "策略筛选 — 每日指标")
    check("每日指标页策略面板 · 载入本页 2 步", _tpanel.tbl_steps.rowCount(), 2)
    _tpanel.deleteLater()
    # 重置：条件复位 + 链置为未生效（步骤保留）
    _stpage.reset_filter()
    check("每日指标页策略 · 重置回到全量", len(_stpage._rows_filtered), 6)
    check("每日指标页策略 · 重置把链置未生效", _sst_tp.chain("tsdaily")["enabled"], False)
    check("每日指标页策略 · 重置保留步骤", len(_sst_tp.chain("tsdaily")["steps"]), 2)
    check("每日指标页策略 · 重置后按钮明示未生效",
          (_stpage.btn_strategy.text(), "未生效" in _stpage.lb_strategy_state.text()),
          ("策略筛选·未生效", True))
    check("每日指标页策略 · 重置提示说明链未生效",
          "策略筛选已置为未生效" in _stpage.lb_hint.text(), True)
    _sst_tp.set_chain_enabled("tsdaily", True)
    _stpage._recompute()
    check("每日指标页策略 · 重新启用后恢复生效",
          [r.code for r in _stpage._rows_filtered], ["600519"])
    # 快照缺失：仅该步失效跳过，其余继续；界面标黄不静默
    _tp_chain = _sst_tp.chain("tsdaily")
    _tp_step1_id = _tp_chain["steps"][0]["id"]
    _tp_snap1 = os.path.join(_sdir_tp, "tsdaily", "steps", _tp_step1_id + ".json")
    os.remove(_tp_snap1)
    _stpage._recompute()
    check("每日指标页策略 · 快照缺失降级仍生效",
          (_stpage._chain_result.state, _stpage._chain_result.executed,
           _stpage._chain_result.invalid),
          ("degraded", 1, 1))
    check("每日指标页策略 · 降级按钮/标签明示",
          (_stpage.btn_strategy.text(),
           "1 步失效已跳过" in _stpage.lb_strategy_state.text()),
          ("策略筛选·1步生效", True))
    check("每日指标页策略 · 降级标签用 warnHint",
          _stpage.lb_strategy_state.objectName(), "warnHint")
    check("每日指标页策略 · 失效步骤跳过，其余继续筛",
          [r.code for r in _stpage._rows_filtered],
          [r.code for r in _stpage._rows_all if r.name != "平安银行"])
    _sst_tp.save_chain("tsdaily", {"enabled": True, "steps": _tp_chain["steps"]})
    _stpage._recompute()
    check("每日指标页策略 · 补建快照后恢复两步生效",
          (_stpage._chain_result.state, [r.code for r in _stpage._rows_filtered]),
          ("active", ["600519"]))
    check("每日指标页策略 · 列快照落在本页 steps 目录",
          os.path.isfile(os.path.join(_sdir_tp, "tsdaily", "steps",
                                      _tp_chain["steps"][0]["id"] + ".json")), True)
    # 空数据（未取数）时链对空列表求值不崩，状态仍明示
    _stpage._rows_all = []
    _stpage._criteria = None
    _stpage._recompute()
    check("每日指标页策略 · 空数据求值不崩且按钮仍明示",
          (_stpage._rows_filtered, _stpage.btn_strategy.text()),
          ([], "策略筛选·2步生效"))
    _stpage.deleteLater()
    shutil.rmtree(_sdir_tp, ignore_errors=True)

    # 5) 面板与合并操作面板（offscreen 构造，不弹真实文件框）
    _spanel = _SPanel(None, "rating", "诊股评分", _S_ADAPTER, _sst, base_rows=_srating._rows_base)
    _spanel.saved.connect(_srating._on_strategy_saved)
    check("策略面板 · 载入已保存链（启用/步数）",
          (len(_spanel._steps), _spanel.chk_enabled.isChecked()), (3, True))
    check("策略面板 · 步骤表 3 行", _spanel.tbl_steps.rowCount(), 3)
    check("策略面板 · 效果列含计数", "→" in (_spanel.tbl_steps.item(0, 5).text()
                                             if _spanel.tbl_steps.item(0, 5) else ""), True)
    check("策略面板 · 公共文件库表行数", _spanel.tbl_csv.rowCount(), len(_sst.library()))
    _ops_w = _spanel.tbl_csv.cellWidget(0, 6)
    check("策略面板 · 公共库操作仅预览/删除",
          [b.text() for b in _ops_w.findChildren(_SQPB)], ["预览", "删除"])
    _sops0 = _spanel.tbl_steps.cellWidget(0, 6)
    check("策略面板 · 步骤操作含刷新与删除",
          [b.text() for b in _sops0.findChildren(_SQPB)],
          ["↑", "↓", "编辑", "刷新", "删除"])
    check("策略面板 · 无单独导入按钮", hasattr(_spanel, "btn_import"), False)
    _spanel.ed_search.setText("行业池")
    check("策略面板 · 搜索过滤公共库", _spanel.tbl_csv.rowCount(), 1)
    _spanel.ed_search.clear()
    check("策略面板 · 清空搜索恢复全量", _spanel.tbl_csv.rowCount(), len(_sst.library()))
    _spanel._on_step_enabled_toggled(0, False)
    check("策略面板 · 未保存停用步入草稿", _spanel._steps[0]["enabled"], False)
    _spanel._on_step_enabled_toggled(0, True)
    _spanel._save()
    check("策略面板 · 保存写盘（启用/步数）",
          (_sst.chain("rating")["enabled"], len(_sst.chain("rating")["steps"])), (True, 3))
    check("策略面板 · 保存后页面自动重算", [r.code for r in _srating._rows_filtered], ["000001"])
    check("策略面板 · 保存提示", "策略筛选已保存" in _srating.lb_hint.text(), True)

    _sdlg = _SStepDlg(None, _S_ADAPTER, _sst, _srating._rows_base, step=_spanel._steps[0])
    check("步骤编辑 · 有效步骤可确定", _sdlg.btn_ok.isEnabled(), True)
    check("步骤编辑 · 预览含当前列表命中", "当前列表命中" in _sdlg.lb_info.text(), True)
    check("步骤编辑 · 预览来自已保存列快照", "已保存列快照" in _sdlg.lb_info.text(), True)
    check("步骤编辑 · 引用已有文件解析设置只读", _sdlg.cb_enc.isEnabled(), False)
    _sdlg._on_accept()
    _sout = _sdlg.result_step()
    check("步骤编辑 · 回传字段/列/规则",
          (_sout["field"], _sout["column_name"], _sout["op"]), ("code", "股票代码", "include"))
    check("步骤编辑 · 步骤不含步骤级解析覆盖", "override" in _sout, False)
    check("步骤编辑 · 未改来源时不重建列快照", _sdlg.result_payload(), None)
    check("步骤编辑 · 保留既有快照元信息",
          _sout["snapshot"].get("count"), _spanel._steps[0]["snapshot"].get("count"))
    _sdlg.reject()

    # 步骤编辑：改选作用列时生成新快照载荷（不写盘，确定后交由面板草稿）
    _sdlg_chg = _SStepDlg(None, _S_ADAPTER, _sst, _srating._rows_base, step=_spanel._steps[0])
    _new_col_idx = _sdlg_chg.cb_col.findData(1)
    if _new_col_idx >= 0:
        _sdlg_chg.cb_col.setCurrentIndex(_new_col_idx)
    check("步骤编辑 · 改选列后进入待提取快照预览",
          "提取本步快照" in _sdlg_chg.lb_info.text(), True)
    _sdlg_chg._on_accept()
    _pay_chg = _sdlg_chg.result_payload()
    check("步骤编辑 · 改选列后回传新快照载荷",
          (_pay_chg is not None and _pay_chg.get("values") is not None,
           (_sdlg_chg.result_step() or {}).get("column_index")),
          (True, 1))
    check("步骤编辑 · 新快照元信息写回步骤",
          bool((_sdlg_chg.result_step() or {}).get("snapshot", {}).get("sha256")), True)
    _sdlg_chg.reject()

    # 合并操作面板：在添加步骤对话框内导入本地 CSV → 自动解析 → 选列 → 确定即入公共库并提取快照
    _f_merge = _tmp("selfcheck_merge.csv")
    with open(_f_merge, "w", encoding="utf-8-sig") as _fh:
        _fh.write("代码,名称,行业\n600519,贵州茅台,食品饮料\n000001,平安银行,银行\n")
    _RealFD = _spmod.QFileDialog
    _lib_before = len(_sst.library())

    class _FakeFD:
        @staticmethod
        def getOpenFileName(*_a, **_k):
            return (_f_merge, "CSV")

    _spmod.QFileDialog = _FakeFD
    try:
        _sdlg_m = _SStepDlg(None, _S_ADAPTER, _sst, _srating._rows_base)
        _imp_idx = _sdlg_m.cb_csv.findData(_sdlg_m.IMPORT_SENTINEL)
        check("合并面板 · 含导入本地文件入口", _imp_idx >= 0, True)
        _sdlg_m.cb_csv.setCurrentIndex(_imp_idx)
        check("合并面板 · 选择文件后进入待导入模式",
              (_sdlg_m._is_import, _sdlg_m.cb_csv.currentData()),
              (True, _sdlg_m.PENDING_SENTINEL))
        check("合并面板 · 自动探测编码与分隔符",
              (_sdlg_m.cb_enc.currentText(), _sdlg_m.delim.delimiter()), ("utf-8-sig", ","))
        check("合并面板 · 解析设置可编辑", _sdlg_m.cb_enc.isEnabled(), True)
        check("合并面板 · 作用列已填充", _sdlg_m.cb_col.count(), 3)
        check("合并面板 · 待导入尚未写盘", len(_sst.library()), _lib_before)
        check("合并面板 · 预览含待导入提示", "待导入文件" in _sdlg_m.lb_info.text(), True)
        _mname = os.path.basename(_f_merge)
        _sdlg_m._on_accept()
        _mstep = _sdlg_m.result_step()
        _mpay = _sdlg_m.result_payload()
        check("合并面板 · 确定后生成步骤", _mstep is not None, True)
        _mitem = _sst.find_by_name(_mname)
        check("合并面板 · 确定后写入公共文件库",
              (_mitem is not None, len(_sst.library())), (True, _lib_before + 1))
        check("合并面板 · 步骤引用新文件 id",
              (_mstep is not None and _mstep["csv_id"] == _mitem["id"]), True)
        check("合并面板 · 确定时同时提取列快照载荷",
              (_mpay is not None, (_mpay or {}).get("values")),
              (True, ["600519", "000001"]))
        check("合并面板 · 步骤带快照元信息（不内嵌值）",
              ((_mstep or {}).get("snapshot", {}).get("count"),
               "values" in (_mstep or {})),
              (2, False))
        check("合并面板 · 托管副本在公共 csv 目录",
              os.path.isfile(os.path.join(_sdir, "csv", _mitem["id"] + ".csv")), True)
        check("合并面板 · 公共库文件他页可直接选列解析",
              len(_sst_ts.library()) == len(_sst.library())
              and _sst_ts.preview_table(_mitem["id"], None)[2].column_count == 3, True)
        _sdlg_m.reject()
    finally:
        _spmod.QFileDialog = _RealFD
        try:
            os.remove(_f_merge)
        except OSError:
            pass
        _m_item2 = _sst.find_by_name(os.path.basename(_f_merge))
        if _m_item2 is not None:
            _sst.delete_csv(str(_m_item2["id"]))

    # 6) 替换文件不联动已保存步骤；【刷新】手动更新；删除公共库文件不影响步骤
    _ch_now = _sst.chain("rating")
    _ca, _cb, _cc = _ch_now["steps"]
    _r_before_repl = _sst.apply_chain("rating", _srows, _S_ADAPTER)
    check("替换文件前 · 基准命中", [r.code for r in _r_before_repl.rows], ["000001"])
    _f_ind2 = _tmp("selfcheck_industry_new.csv")
    with open(_f_ind2, "w", encoding="utf-8") as _fh:
        _fh.write("行业\n食品饮料\n")
    _ic_new = _sst.replace_csv(_ic["id"], _f_ind2)
    check("策略存储 · 替换保持 id 与显示名", (_ic_new["id"], _ic_new["name"]), (_ic["id"], "行业池.csv"))
    check("策略存储 · 替换后元数据更新", (_ic_new["rows"], _ic_new["columns"]), (1, 1))
    _r_after_repl = _sst.apply_chain("rating", _srows, _S_ADAPTER)
    check("替换文件 · 已保存步骤不自动联动",
          (_r_after_repl.state, [r.code for r in _r_after_repl.rows]),
          ("active", ["000001"]))
    check("替换文件 · 原快照文件保留",
          os.path.isfile(os.path.join(_sdir, "rating", "steps", _cc["id"] + ".json")), True)

    # 手动刷新快照：按公共库当前文件重新提取后保存生效
    _pay_c = _sst.build_snapshot(_cc)
    check("刷新快照 · 从公共库当前文件提取新值", _pay_c["values"], ["食品饮料"])
    _sst.save_chain("rating", {"enabled": True, "steps": [_ca, _cb, _cc]},
                    snapshots={_cc["id"]: _pay_c})
    _r_refreshed = _sst.apply_chain("rating", _srows, _S_ADAPTER)
    check("刷新快照 · 保存后按新快照求值", [r.code for r in _r_refreshed.rows], ["600519"])
    _ch_now = _sst.chain("rating")
    _ca, _cb, _cc = _ch_now["steps"]
    check("刷新快照 · 步骤元信息更新",
          _cc["snapshot"].get("count"), 1)

    _f_ex2 = _tmp("selfcheck_exclude_new.csv")
    with open(_f_ex2, "w", encoding="utf-8") as _fh:
        _fh.write("编号,称呼\n002594,比亚迪\n")
    _ib2 = _sst.replace_csv(_ib["id"], _f_ex2)
    check("策略存储 · 替换保持 id 与显示名（排除池）",
          (_ib2["id"], _ib2["name"]), (_ib["id"], "排除池.csv"))
    try:
        _sst.build_snapshot(_cb)
        _rf_msg = ""
    except _SStepInvalid as _exc:
        _rf_msg = str(_exc)
    check("刷新快照 · 原列不在新文件时明确报错", "不存在" in _rf_msg, True)
    _r_after_b = _sst.apply_chain("rating", _srows, _S_ADAPTER)
    check("替换文件 · 列失效也不影响已保存步骤",
          (_r_after_b.state, [r.code for r in _r_after_b.rows]), ("active", ["600519"]))

    # 通过面板删除公共 CSV：确认框列出跨页来源（中文页名），说明不影响已保存步骤
    check("策略存储 · 删除前来源引用可见", len(_sst.references(_ia["id"])), 2)
    _captured = {}
    _RealMB = _spmod.QMessageBox

    class _FakeMB:
        Yes = _SQMB.Yes
        No = _SQMB.No

        @staticmethod
        def question(_parent, _title, body, *_a, **_k):
            _captured["body"] = body
            return _SQMB.Yes

        @staticmethod
        def warning(*_a, **_k):
            return _SQMB.Ok

        @staticmethod
        def information(*_a, **_k):
            return _SQMB.Ok

    _spmod.QMessageBox = _FakeMB
    try:
        _spanel2 = _SPanel(None, "rating", "诊股评分", _S_ADAPTER, _sst, base_rows=list(_srows))
        _spanel2._delete_csv(_ia["id"])
    finally:
        _spmod.QMessageBox = _RealMB
    _del_body = _captured.get("body", "")
    check("删除公共文件 · 确认框列出两页中文页名",
          ("诊股评分" in _del_body and "每日指标" in _del_body), True)
    check("删除公共文件 · 确认框说明不影响已保存步骤", "不影响已保存步骤" in _del_body, True)
    check("删除公共文件 · 确认框不再提示步骤失效", "自动失效" in _del_body, False)
    check("策略存储 · 删除条目与托管文件",
          (_sst.item(_ia["id"]),
           os.path.exists(os.path.join(_sdir, "csv", _ia["id"] + ".csv"))),
          (None, False))
    _r_del = _sst.apply_chain("rating", _srows, _S_ADAPTER)
    check("策略链 · CSV 删除后步骤仍生效（使用快照）",
          (_r_del.state, _r_del.invalid, [r.code for r in _r_del.rows]),
          ("active", 0, ["600519"]))
    _r_ts_del = _sst_ts.apply_chain("tsdaily", _srows, _TS_ADAPTER)
    check("跨页删除 · 他页步骤同样不受影响",
          (_r_ts_del.state, _r_ts_del.invalid, [r.code for r in _r_ts_del.rows]),
          ("active", 0, ["600519", "000001", "002594"]))
    check("删除公共文件 · 面板步骤仍显示来源且标注已删",
          _spanel2.tbl_steps.item(0, 3).text(), "自选池.csv（公共库已删）")
    # 来源已删的步骤仍可打开编辑（沿用已保存快照，不强制要求文件存在）
    _sdlg_del = _SStepDlg(None, _S_ADAPTER, _sst, list(_srows), step=_spanel2._steps[0])
    check("来源已删 · 编辑步骤可打开并沿用快照预览",
          (_sdlg_del.btn_ok.isEnabled(), "已保存列快照" in _sdlg_del.lb_info.text()),
          (True, True))
    _sdlg_del._on_accept()
    check("来源已删 · 仅改规则/启停不重建快照",
          (_sdlg_del.result_payload(),
           (_sdlg_del.result_step() or {}).get("snapshot", {}).get("count")),
          (None, 4))
    _sdlg_del.reject()

    # 快照文件缺失/损坏：仅该步失效并明示，其余步骤继续；全部失效回到不筛选
    _snap_b = os.path.join(_sdir, "rating", "steps", _cb["id"] + ".json")
    os.remove(_snap_b)
    _r_miss = _sst.apply_chain("rating", _srows, _S_ADAPTER)
    check("快照缺失 · 仅该步失效并跳过",
          (_r_miss.state, _r_miss.invalid, _r_miss.executed, _r_miss.steps[1].status),
          ("degraded", 1, 2, "invalid"))
    check("快照缺失 · 原因可读", "快照" in _r_miss.steps[1].reason, True)
    check("快照缺失 · 其余步骤继续", [r.code for r in _r_miss.rows], ["600519"])
    _spanel3 = _SPanel(None, "rating", "诊股评分", _S_ADAPTER, _sst, base_rows=list(_srows))
    check("策略面板 · 失效步骤明示（不静默）",
          (_spanel3.lb_state.objectName(), "失效" in _spanel3.lb_state.text()),
          ("warnHint", True))
    # 修复：把排除池换回可用文件并重建快照
    _ib_back = _sst.import_csv(_f_ex, name="排除池.csv")
    check("恢复 · 同名导入保持原 id", _ib_back["id"], _ib["id"])
    _pay_b = _sst.build_snapshot(_cb)
    check("恢复 · 重新提取被删快照", _pay_b["values"], ["002594"])
    _sst.save_chain("rating", {"enabled": True, "steps": [_ca, _cb, _cc]},
                    snapshots={_cb["id"]: _pay_b})
    check("恢复 · 链重新生效",
          _sst.apply_chain("rating", _srows, _S_ADAPTER).state, "active")
    _ch_now = _sst.chain("rating")
    _ca, _cb, _cc = _ch_now["steps"]
    # 损坏快照 + 其余步骤停用 → 全部失效回到不筛选
    with open(_snap_b, "w", encoding="utf-8") as _fh:
        _fh.write("{broken")
    _ch_all = _sst.chain("rating")
    _ch_all["steps"][0]["enabled"] = False
    _ch_all["steps"][2]["enabled"] = False
    _sst.save_chain("rating", _ch_all)
    _r_allinv = _sst.apply_chain("rating", _srows, _S_ADAPTER)
    check("策略链 · 全部失效回到不筛选",
          (_r_allinv.state, _r_allinv.active, len(_r_allinv.rows), _r_allinv.invalid),
          ("all_invalid", False, 6, 1))

    # 7) 步骤删除清理 + 面板刷新快照（独立临时库）
    _sdir2 = _tmp("selfcheck_strategy_ui")
    shutil.rmtree(_sdir2, ignore_errors=True)
    _sst2 = _SStore(_sdir2)
    _f_ui = _tmp("selfcheck_ui_list.csv")
    with open(_f_ui, "w", encoding="utf-8") as _fh:
        _fh.write("代码,行业\n600519.SH,食品饮料\n000001,银行\n")
    _iui = _sst2.import_csv(_f_ui, name="界面清单.csv")
    _ui_saved = _sst2.save_chain("rating", {"enabled": True, "steps": [
        {"op": "include", "csv_id": _iui["id"], "column_name": "代码",
         "column_index": 0, "field": "code", "enabled": True},
        {"op": "exclude", "csv_id": _iui["id"], "column_name": "行业",
         "column_index": 1, "field": "industry", "enabled": True},
    ]})
    _p3 = _SPanel(None, "rating", "诊股评分", _S_ADAPTER, _sst2, base_rows=list(_srows))
    _sid_del = _ui_saved["steps"][0]["id"]
    _sid_keep = _ui_saved["steps"][1]["id"]
    _snap_del = os.path.join(_sdir2, "rating", "steps", _sid_del + ".json")
    _snap_keep = os.path.join(_sdir2, "rating", "steps", _sid_keep + ".json")
    check("步骤清理 · 保存后两步各有快照文件",
          (os.path.isfile(_snap_del), os.path.isfile(_snap_keep)), (True, True))
    _p3._delete_step(0)
    check("步骤清理 · 草稿删除未保存不改磁盘", os.path.isfile(_snap_del), True)
    _p3._save()
    _ch2 = _sst2.chain("rating")
    check("步骤清理 · 保存后步骤配置移除（只剩 1 步）",
          [s["id"] for s in _ch2["steps"]], [_sid_keep])
    check("步骤清理 · 对应列快照文件一并删除", os.path.exists(_snap_del), False)
    check("步骤清理 · 其余步骤快照保留", os.path.isfile(_snap_keep), True)
    _ops_w3 = _p3.tbl_steps.cellWidget(0, 6)
    check("步骤清理 · 步骤表行数同步", _p3.tbl_steps.rowCount(), 1)

    # 面板【刷新】按钮：替换公共库文件后手动刷新快照
    _p4 = _SPanel(None, "rating", "诊股评分", _S_ADAPTER, _sst2, base_rows=list(_srows))
    check("面板刷新 · 刷新前按旧快照求值（剔除 2 只留 4）", _p4._result.kept, 4)
    _f_ui2 = _tmp("selfcheck_ui_list_new.csv")
    with open(_f_ui2, "w", encoding="utf-8") as _fh:
        _fh.write("代码,行业\n600519.SH,食品饮料\n")
    _sst2.replace_csv(_iui["id"], _f_ui2)
    _p4._recalc()
    check("面板刷新 · 替换公共库文件后未刷新仍按旧快照", _p4._result.kept, 4)
    _p4._refresh_snapshot(0)
    check("面板刷新 · 点刷新后按新快照求值（留 5 只）", _p4._result.kept, 5)
    check("面板刷新 · 刷新计入待保存草稿", _p4._is_dirty(), True)
    _p4._refresh_snapshot(0)
    check("面板刷新 · 刷新成功提示", "刷新第 1 步快照" in _p4.lb_msg.text(), True)
    with open(_snap_keep, encoding="utf-8") as _fh:
        _snap_keep_doc = _sjson.load(_fh)
    check("面板刷新 · 未保存前磁盘快照未变（保存后生效）",
          _snap_keep_doc.get("values"), ["食品饮料", "银行"])
    _p4._save()
    with open(_snap_keep, encoding="utf-8") as _fh:
        _snap_keep_doc2 = _sjson.load(_fh)
    check("面板刷新 · 保存后磁盘快照更新", _snap_keep_doc2.get("values"), ["食品饮料"])
    check("面板刷新 · 保存后重载求值按新快照",
          _SStore(_sdir2).apply_chain("rating", _srows, _S_ADAPTER).kept, 5)

    # 草稿新步骤：保存前用内存快照求值，保存后落盘
    _p5 = _SPanel(None, "rating", "诊股评分", _S_ADAPTER, _sst2, base_rows=list(_srows))
    _new_step = {
        "id": "s_draft001", "op": "include", "csv_id": _iui["id"],
        "csv_name": "界面清单.csv", "column_name": "代码", "column_index": 0,
        "field": "code", "enabled": True, "snapshot": {},
    }
    _pay_new = _sst2.build_snapshot(_new_step)
    _new_step["snapshot"] = _sst2.snapshot_meta(_pay_new)
    _p5._steps.append(_new_step)
    _p5._draft_snapshots["s_draft001"] = _pay_new
    _p5._refresh_steps_table()
    check("草稿步骤 · 未保存先用内存快照求值", _p5._result.steps[-1].status, "ok")
    check("草稿步骤 · 尚未写快照文件",
          os.path.isfile(os.path.join(_sdir2, "rating", "steps", "s_draft001.json")), False)
    _p5._save()
    check("草稿步骤 · 保存后写入快照文件",
          os.path.isfile(os.path.join(_sdir2, "rating", "steps", "s_draft001.json")), True)
    check("草稿步骤 · 保存后链含 2 步",
          len(_sst2.chain("rating")["steps"]), 2)

    # 全部列按导出字符串匹配（含数值列）
    _scol_dir = _tmp("selfcheck_strategy_cols")
    shutil.rmtree(_scol_dir, ignore_errors=True)
    _sst_c = _SStore(_scol_dir)
    _f_score = _tmp("selfcheck_score.csv")
    with open(_f_score, "w", encoding="utf-8") as _fh:
        _fh.write("综合评分\n9\n")
    _i_score = _sst_c.import_csv(_f_score, name="评分池.csv")
    _sst_c.save_chain("rating", {"enabled": True, "steps": [
        {"op": "include", "csv_id": _i_score["id"], "column_name": "综合评分",
         "column_index": 0, "field": "avgScore", "enabled": True},
    ]})
    _r_score = _sst_c.apply_chain("rating", _srows, _S_ADAPTER)
    check("全列匹配 · 数值列按导出字符串命中（综合评分 9）",
          [r.code for r in _r_score.rows], ["000001"])
    _f_score2 = _tmp("selfcheck_score2.csv")
    with open(_f_score2, "w", encoding="utf-8") as _fh:
        _fh.write("综合评分\n9.0\n")
    _i_score2 = _sst_c.import_csv(_f_score2, name="评分池2.csv")
    _sst_c.save_chain("rating", {"enabled": True, "steps": [
        {"op": "include", "csv_id": _i_score2["id"], "column_name": "综合评分",
         "column_index": 0, "field": "avgScore", "enabled": True},
    ]})
    check("全列匹配 · 字符串精确（9.0 不命中导出的 9）",
          _sst_c.apply_chain("rating", _srows, _S_ADAPTER).kept, 0)
    _f_sup = _tmp("selfcheck_up.csv")
    with open(_f_sup, "w", encoding="utf-8") as _fh:
        _fh.write("上升\n559\n-4\n")
    _i_sup = _sst_c.import_csv(_f_sup, name="上升池.csv")
    _sst_c.save_chain("rating", {"enabled": True, "steps": [
        {"op": "include", "csv_id": _i_sup["id"], "column_name": "上升",
         "column_index": 0, "field": "goUp", "enabled": True},
    ]})
    check("全列匹配 · 非典型文本列（上升）可筛",
          [r.code for r in _sst_c.apply_chain("rating", _srows, _S_ADAPTER).rows],
          ["600519", "000001"])

    # 8) 全市场实时行情页接入策略筛选
    _sdir_sw = _tmp("selfcheck_strategy_swquote")
    shutil.rmtree(_sdir_sw, ignore_errors=True)
    _sst_sw = _SStore(_sdir_sw, "swquote")
    _f_sw_st = _tmp("selfcheck_sw_status.csv")
    with open(_f_sw_st, "w", encoding="utf-8-sig") as _fh:
        _fh.write("状态\n正常\n涨停\n")
    _i_sw_st = _sst_sw.import_csv(_f_sw_st, name="状态池.csv")
    _f_sw_nm = _tmp("selfcheck_sw_name.csv")
    with open(_f_sw_nm, "w", encoding="utf-8-sig") as _fh:
        _fh.write("名称\n邯郸钢铁\n")
    _i_sw_nm = _sst_sw.import_csv(_f_sw_nm, name="名称排除.csv")
    _sst_sw.save_chain("swquote", {"enabled": True, "steps": [
        {"op": "include", "csv_id": _i_sw_st["id"], "column_name": "状态",
         "column_index": 0, "field": "status", "enabled": True},
        {"op": "exclude", "csv_id": _i_sw_nm["id"], "column_name": "名称",
         "column_index": 0, "field": "name", "enabled": True},
    ]})
    _sw_ui = _tmp("selfcheck_strategy_swquote.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_sw_ui + _ext):
            os.remove(_sw_ui + _ext)
    _swpage = swquote_page_mod.SwQuotePage(store=quote_store_mod.QuoteStore(_sw_ui))
    _swpage._strategy = _sst_sw
    _swpage._chain_result = None
    _swpage._update_strategy_ui()
    check("全市场页策略 · 空态也明示已保存链状态",
          _swpage.btn_strategy.text(), "策略筛选·2步生效")
    _swpage.apply_snapshot(snap_ui)
    app.processEvents()
    check("全市场页策略 · 自动套用本页链",
          [q.code for q in _swpage._rows_filtered], ["600000"])
    check("全市场页策略 · 基准行是链前结果", len(_swpage._rows_base), 4)
    check("全市场页策略 · 按钮带状态", _swpage.btn_strategy.text(), "策略筛选·2步生效")
    check("全市场页策略 · 状态标签明示", _swpage.lb_strategy_state.text(), "策略筛选：生效 2 步")
    check("全市场页策略 · 状态标签可见", _swpage.lb_strategy_state.isHidden(), False)
    check("全市场页策略 · 入口在顶部工具条（非底部提示行）",
          (_swpage.panel.isAncestorOf(_swpage.btn_strategy),
           _swpage.panel.isAncestorOf(_swpage.lb_strategy_state),
           _swpage.output.isAncestorOf(_swpage.btn_strategy)),
          (True, True, False))
    check("全市场页策略 · 状态栏 rows/hits",
          (_swpage.status_payload()["rows"], _swpage.status_payload()["hits"]), (4, 1))
    check("全市场页策略 · 状态栏 criteria 含链摘要",
          "策略筛选 2 步" in _swpage.status_payload()["criteria"], True)
    check("全市场页策略 · 表标题含链摘要",
          "策略筛选 2 步" in _swpage.lb_stat.text(), True)
    _swpage._hint("刷新完成 · 数据时间 14:03:52")
    check("全市场页策略 · 刷新提示不覆盖状态标签",
          (_swpage.lb_strategy_state.text(), "策略筛选 2 步" in _swpage.lb_stat.text()),
          ("策略筛选：生效 2 步", True))
    _swpage.ed_search.setText("600001")
    _swpage._search_timer.stop()
    _swpage._apply_filters()
    app.processEvents()
    check("全市场页策略 · 面板条件与链叠加",
          (len(_swpage._rows_base), len(_swpage._rows_filtered)), (1, 0))
    check("全市场页策略 · 链筛空提示指向策略筛选",
          ("策略筛选后为 0" in _swpage.lb_no_match.text()
           and "面板条件命中 1 只" in _swpage.lb_no_match.text()), True)
    _swpage.clear_filters()
    app.processEvents()
    check("全市场页策略 · 清空回到全量", len(_swpage._rows_filtered), 4)
    check("全市场页策略 · 清空把链置未生效", _sst_sw.chain("swquote")["enabled"], False)
    check("全市场页策略 · 清空保留步骤", len(_sst_sw.chain("swquote")["steps"]), 2)
    check("全市场页策略 · 清空后按钮明示未生效",
          (_swpage.btn_strategy.text(), "未生效" in _swpage.lb_strategy_state.text()),
          ("策略筛选·未生效", True))
    check("全市场页策略 · 清空后状态栏 criteria 不含链",
          _swpage.status_payload()["criteria"], "")
    _sst_sw.set_chain_enabled("swquote", True)
    _swpage._recompute()
    check("全市场页策略 · 重新启用后恢复",
          (_swpage._chain_result.state, [q.code for q in _swpage._rows_filtered]),
          ("active", ["600000"]))
    _sw_chain = _sst_sw.chain("swquote")
    _sw_snap1 = os.path.join(_sdir_sw, "swquote", "steps", _sw_chain["steps"][0]["id"] + ".json")
    check("全市场页策略 · 列快照落在本页 steps 目录", os.path.isfile(_sw_snap1), True)
    os.remove(_sw_snap1)
    _swpage._recompute()
    check("全市场页策略 · 快照缺失降级",
          (_swpage._chain_result.state, _swpage._chain_result.executed,
           _swpage._chain_result.invalid), ("degraded", 1, 1))
    check("全市场页策略 · 降级标签用 warnHint",
          (_swpage.lb_strategy_state.objectName(),
           "1 步失效已跳过" in _swpage.lb_strategy_state.text()), ("warnHint", True))
    check("全市场页策略 · 失效步骤跳过后继续排除",
          [q.code for q in _swpage._rows_filtered],
          ["600000", "603213", "600002"])
    _sst_sw.save_chain("swquote", {"enabled": True, "steps": _sw_chain["steps"]})
    _swpage._recompute()
    check("全市场页策略 · 补建快照后恢复两步生效",
          (_swpage._chain_result.state, [q.code for q in _swpage._rows_filtered]),
          ("active", ["600000"]))
    _f_sw_price = _tmp("selfcheck_sw_price.csv")
    with open(_f_sw_price, "w", encoding="utf-8-sig") as _fh:
        _fh.write("现价\n10.33\n11.00\n")
    _i_sw_price = _sst_sw.import_csv(_f_sw_price, name="现价池.csv")
    _sst_sw.save_chain("swquote", {"enabled": True, "steps": [
        {"op": "include", "csv_id": _i_sw_price["id"], "column_name": "现价",
         "column_index": 0, "field": "price", "enabled": True},
    ]})
    _swpage._recompute()
    check("全市场页策略 · 数值列按导出字符串命中（现价）",
          [q.code for q in _swpage._rows_filtered], ["600000", "600001"])
    check("全市场页策略 · 链摘要（现价 1 步）",
          (_swpage.btn_strategy.text(), _swpage._chain_result.chain_text()),
          ("策略筛选·1步生效", "策略筛选 1 步（4 → 2）"))
    _swpanel = _SPanel(None, "swquote", "全市场实时行情", _S_SWADAPTER, _sst_sw,
                       base_rows=list(_swpage._rows_base))
    check("全市场页策略面板 · 标题含中文页名",
          _swpanel.windowTitle(), "策略筛选 — 全市场实时行情")
    check("全市场页策略面板 · 载入本页 1 步", _swpanel.tbl_steps.rowCount(), 1)
    _swpanel.deleteLater()
    _swpage._rows_all = []
    _swpage._criteria = None
    _swpage._recompute()
    check("全市场页策略 · 空数据求值不崩且按钮仍明示",
          (_swpage._rows_filtered, _swpage.btn_strategy.text()),
          ([], "策略筛选·1步生效"))
    _swpage.deleteLater()
    shutil.rmtree(_sdir_sw, ignore_errors=True)
    shutil.rmtree(_scol_dir, ignore_errors=True)
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_sw_ui + _ext):
            os.remove(_sw_ui + _ext)

    # 9) 股票筛选页接入策略筛选
    from core.screen_query import ScreenMeta as _ScrMeta
    _scr_hits = [
        _Hit(code="600001", name="甲股", price=10.0, pct=1.2, brk_date="2026-12-01",
             amp=2.0, ref=9.8, vol=123400.0, amount=1230000.0,
             l1_code="710000", l1_name="计算机", l2_code="710100", l2_name="IT服务Ⅱ",
             samples=60, sample_pct=100.0, brk_gap=1, first_brk_date="2026-12-01",
             since_first=5.0, diff_first=0.48, day_hits=2, src="hist"),
        _Hit(code="600002", name="乙股", price=20.0, pct=-1.0, brk_date="2026-12-02",
             amp=1.0, ref=19.5, vol=80000.0, amount=500000.0,
             l1_code="710000", l1_name="计算机", l2_code="710200", l2_name="软件开发Ⅱ",
             samples=60, sample_pct=100.0, brk_gap=0, first_brk_date="2026-12-02",
             since_first=-2.0, diff_first=-0.40, day_hits=1, src="hist"),
        _Hit(code="600003", name="丙股", price=30.0, pct=2.5, brk_date="2026-12-01",
             amp=3.0, ref=28.5, vol=20000.0, amount=100000.0,
             l1_code="480000", l1_name="银行", l2_code="480100", l2_name="国有大型银行Ⅱ",
             samples=60, sample_pct=100.0, brk_gap=1, first_brk_date="2026-12-01",
             since_first=8.0, diff_first=2.20, day_hits=3, src="hist"),
    ]
    check("筛选页策略 · 适配器全 19 列", len(_sp.SCREEN_ADAPTER.fields), 19)
    check("筛选页策略 · 字段顺序与导出列一致",
          [f.key for f in _sp.SCREEN_ADAPTER.fields], _sp.SCREEN_FIELD_KEYS)
    check("筛选页策略 · 字段标签与导出表头一致",
          [f.label for f in _sp.SCREEN_ADAPTER.fields],
          [("前N日最高收" if k == "ref" else _sp.COL_TITLE[k])
           for k in _sp.SCREEN_FIELD_KEYS])
    check("筛选页策略 · 数值列按导出字符串取值（收盘/现价）",
          _sp.SCREEN_ADAPTER.field("price").value_of(_scr_hits[0]), "10.00")
    check("筛选页策略 · 格式化列按导出字符串取值（涨跌幅）",
          _sp.SCREEN_ADAPTER.field("pct").value_of(_scr_hits[0]), "+1.20%")
    check("筛选页策略 · 成交量/额按导出格式取值",
          (_sp.SCREEN_ADAPTER.field("vol").value_of(_scr_hits[0]),
           _sp.SCREEN_ADAPTER.field("amount").value_of(_scr_hits[0])),
          ("12.34万手", "12.30亿"))
    check("筛选页策略 · 缺失值按导出破折号",
          _sp.SCREEN_ADAPTER.field("l1").value_of(_Hit(code="000001")), "—")
    check("筛选页策略 · TARGET_LABELS 含中文页名", _s_target_label("screen"), "股票筛选")

    _sdir_scr = _tmp("selfcheck_strategy_screen")
    shutil.rmtree(_sdir_scr, ignore_errors=True)
    _sst_scr = _SStore(_sdir_scr, "screen")
    _fs_scr_a = _tmp("selfcheck_screen_inc.csv")
    with open(_fs_scr_a, "w", encoding="utf-8-sig") as _fh:
        _fh.write("名称\n甲股\n丙股\n")
    _i_scr_a = _sst_scr.import_csv(_fs_scr_a, name="保留名单.csv")
    _fs_scr_b = _tmp("selfcheck_screen_ex.csv")
    with open(_fs_scr_b, "w", encoding="utf-8-sig") as _fh:
        _fh.write("名称\n丙股\n")
    _i_scr_b = _sst_scr.import_csv(_fs_scr_b, name="排除名单.csv")
    _sst_scr.save_chain("screen", {"enabled": True, "steps": [
        {"op": "include", "csv_id": _i_scr_a["id"], "column_name": "名称",
         "column_index": 0, "field": "name", "enabled": True},
        {"op": "exclude", "csv_id": _i_scr_b["id"], "column_name": "名称",
         "column_index": 0, "field": "name", "enabled": True},
    ]})
    # 同样跳过真实库探测（见上：只读连接也会触碰 data/rating.db 的 -shm/-wal）
    _sp_orig = _sp.ScreenPage._probe_data_end
    _sp.ScreenPage._probe_data_end = lambda self: None
    try:
        _scrpage = _sp.ScreenPage()
    finally:
        _sp.ScreenPage._probe_data_end = _sp_orig
    _scrpage._strategy = _sst_scr
    _scrpage._chain_result = None
    _scrpage._update_strategy_ui()
    check("筛选页策略 · ref 适配器标签随当前 N（前60日最高收）",
          _scrpage._strategy_adapter.field_label("ref"), "前60日最高收")
    _scrpage.sp_n.setValue(20)
    check("筛选页策略 · ref 标签随 N 更新（前20日最高收）",
          _scrpage._strategy_adapter.field_label("ref"), "前20日最高收")
    _scrpage.cb_dir.setCurrentIndex(1)
    check("筛选页策略 · ref 标签随方向更新（前20日最低收）",
          _scrpage._strategy_adapter.field_label("ref"), "前20日最低收")
    _scrpage.cb_dir.setCurrentIndex(0)
    _scrpage.sp_n.setValue(60)
    check("筛选页策略 · 空态也明示已保存链状态",
          _scrpage.btn_strategy.text(), "策略筛选·2步生效")
    check("筛选页策略 · 入口在顶部工具条（非底部提示行）",
          (_scrpage.panel.isAncestorOf(_scrpage.btn_strategy),
           _scrpage.panel.isAncestorOf(_scrpage.lb_strategy_state),
           _scrpage.output.isAncestorOf(_scrpage.btn_strategy)),
          (True, True, False))
    _scr_cond = _sp.ScreenCondition(
        direction=_sp.DIR_HIGH, m_days=10, n_days=60, include_live=False,
        min_samples_pct=80,
    )
    _scr_meta = _ScrMeta(
        data_start="2026-11-28", data_end="2026-12-02",
        calendar=["2026-11-28", "2026-12-01", "2026-12-02"],
        pool=3, judge_idx=[1, 2],
    )
    _scr_res = _sp.ScreenResult(
        hits=list(_scr_hits), cond=_scr_cond, meta=_scr_meta, elapsed=1.2,
        scanned_days=70, scanned_rows=200, small_count=0,
    )
    _scrpage._on_done(_scr_res)
    app.processEvents()
    check("筛选页策略 · 扫描完成后自动套用本页链",
          [h.code for h in _scrpage._rows_filtered], ["600001"])
    check("筛选页策略 · 基准行是链前结果", len(_scrpage._rows_base), 3)
    check("筛选页策略 · 按钮带状态", _scrpage.btn_strategy.text(), "策略筛选·2步生效")
    check("筛选页策略 · 状态标签明示",
          (_scrpage.lb_strategy_state.text(), _scrpage.lb_strategy_state.isHidden()),
          ("策略筛选：生效 2 步", False))
    check("筛选页策略 · 状态栏 rows/hits",
          (_scrpage.status_payload()["rows"], _scrpage.status_payload()["hits"]), (3, 1))
    check("筛选页策略 · 状态栏 criteria 含链摘要",
          "策略筛选 2 步" in _scrpage.status_payload()["criteria"], True)
    check("筛选页策略 · 表标题含链摘要",
          ("命中 1 / 3 只" in _scrpage.lb_stat.text()
           and "策略筛选 2 步" in _scrpage.lb_stat.text()), True)
    check("筛选页策略 · 摘要条含链摘要",
          "策略筛选 2 步" in _scrpage.lb_summary.text(), True)
    _scrpage._hint("扫描完成 · 命中 3 只")
    check("筛选页策略 · 提示不覆盖状态标签",
          (_scrpage.btn_strategy.text(), _scrpage.lb_strategy_state.isHidden()),
          ("策略筛选·2步生效", False))
    _scrpage.ed_kw.setText("乙")
    _scrpage._apply_memory_filters()
    app.processEvents()
    check("筛选页策略 · 关键词与链叠加（基准 1 只）", len(_scrpage._rows_base), 1)
    check("筛选页策略 · 链筛空保持表格空态（不改状态栈）",
          _scrpage.stack.currentIndex(), 0)
    check("筛选页策略 · 链筛空表标题文案",
          ("命中 0 / 3 只" in _scrpage.lb_stat.text()
           and "面板条件命中 1 只" in _scrpage.lb_stat.text()
           and "策略筛选后为 0" in _scrpage.lb_stat.text()), True)
    check("筛选页策略 · 链筛空状态栏 hits=0 rows=3",
          (_scrpage.status_payload()["rows"], _scrpage.status_payload()["hits"]), (3, 0))
    _scrpage.ed_kw.clear()
    _scrpage._apply_memory_filters()
    check("筛选页策略 · 关键词清空后恢复链结果",
          [h.code for h in _scrpage._rows_filtered], ["600001"])

    _scr_chain = _sst_scr.chain("screen")
    _scr_snap1 = os.path.join(
        _sdir_scr, "screen", "steps", _scr_chain["steps"][0]["id"] + ".json"
    )
    check("筛选页策略 · 列快照落在本页 steps 目录", os.path.isfile(_scr_snap1), True)
    os.remove(_scr_snap1)
    _scrpage._recompute()
    check("筛选页策略 · 快照缺失降级",
          (_scrpage._chain_result.state, _scrpage._chain_result.executed,
           _scrpage._chain_result.invalid), ("degraded", 1, 1))
    check("筛选页策略 · 降级标签用 warnHint",
          (_scrpage.lb_strategy_state.objectName(),
           "1 步失效已跳过" in _scrpage.lb_strategy_state.text()), ("warnHint", True))
    check("筛选页策略 · 失效步骤跳过后继续排除",
          [h.code for h in _scrpage._rows_filtered], ["600001", "600002"])
    _sst_scr.save_chain("screen", {"enabled": True, "steps": _scr_chain["steps"]})
    _scrpage._recompute()
    check("筛选页策略 · 补建快照后恢复两步生效",
          (_scrpage._chain_result.state, [h.code for h in _scrpage._rows_filtered]),
          ("active", ["600001"]))
    _scrpanel = _SPanel(None, "screen", "股票筛选", _scrpage._strategy_adapter, _sst_scr,
                        base_rows=list(_scrpage._rows_base))
    check("筛选页策略面板 · 标题含中文页名",
          _scrpanel.windowTitle(), "策略筛选 — 股票筛选")
    check("筛选页策略面板 · 载入本页 2 步", _scrpanel.tbl_steps.rowCount(), 2)
    _scrpanel.deleteLater()

    _fs_scr_pct = _tmp("selfcheck_screen_pct.csv")
    with open(_fs_scr_pct, "w", encoding="utf-8-sig") as _fh:
        _fh.write("涨跌幅\n+1.20%\n+2.50%\n")
    _i_scr_pct = _sst_scr.import_csv(_fs_scr_pct, name="涨幅池.csv")
    _sst_scr.save_chain("screen", {"enabled": True, "steps": [
        {"op": "include", "csv_id": _i_scr_pct["id"], "column_name": "涨跌幅",
         "column_index": 0, "field": "pct", "enabled": True},
    ]})
    _scrpage._recompute()
    check("筛选页策略 · 格式化列按导出字符串命中（涨跌幅）",
          [h.code for h in _scrpage._rows_filtered], ["600001", "600003"])
    check("筛选页策略 · 链摘要（1 步 3→2）",
          (_scrpage.btn_strategy.text(), _scrpage._chain_result.chain_text()),
          ("策略筛选·1步生效", "策略筛选 1 步（3 → 2）"))
    _scrpage._on_clear()
    app.processEvents()
    check("筛选页策略 · 清空条件把链置未生效",
          _sst_scr.chain("screen")["enabled"], False)
    check("筛选页策略 · 清空保留步骤", len(_sst_scr.chain("screen")["steps"]), 1)
    check("筛选页策略 · 清空立即撤销链效果", len(_scrpage._rows_filtered), 3)
    check("筛选页策略 · 清空后按钮明示未生效",
          (_scrpage.btn_strategy.text(), "未生效" in _scrpage.lb_strategy_state.text()),
          ("策略筛选·未生效", True))
    check("筛选页策略 · 清空提示写明链已停用（步骤保留）",
          ("条件已恢复默认" in _scrpage.lb_hint.text()
           and "策略筛选已置为未生效（步骤保留）" in _scrpage.lb_hint.text()), True)
    check("筛选页策略 · 清空后状态栏 criteria 不含链",
          "策略筛选" in _scrpage.status_payload()["criteria"], False)
    _sst_scr.set_chain_enabled("screen", True)
    _scrpage._recompute()
    check("筛选页策略 · 重新启用后恢复链效果",
          (_scrpage._chain_result.state, [h.code for h in _scrpage._rows_filtered]),
          ("active", ["600001", "600003"]))
    _scrpage._rows_all = []
    _scrpage._result = None
    _scrpage._criteria = None
    _scrpage._recompute()
    check("筛选页策略 · 空数据求值不崩且按钮仍明示",
          (_scrpage._rows_filtered, _scrpage.btn_strategy.text()),
          ([], "策略筛选·1步生效"))
    _scrpage.deleteLater()
    shutil.rmtree(_sdir_scr, ignore_errors=True)
    _spanel.deleteLater()
    _spanel2.deleteLater()
    _spanel3.deleteLater()
    _p3.deleteLater()
    _p4.deleteLater()
    _p5.deleteLater()
    shutil.rmtree(_sdir, ignore_errors=True)
    shutil.rmtree(_sdir2, ignore_errors=True)
    shutil.rmtree(_sbad, ignore_errors=True)

    # ================================================================
    # 股东户数报告期规整 + 股东变化页（docs/31 / docs/32）：全部离线、临时库
    # ================================================================
    import csv as _csv  # noqa: E402

    from core import report_period as _rp  # noqa: E402
    from core.holder_num import (  # noqa: E402
        HolderError as _HNumError,
        HolderNumStore as _HStore,
        FetchResult as _HFetchResult,
        RawRecord as _HRaw,
        fetch_period_raw as _h_fetch,
        normalize_raw_records as _h_norm,
        parse_holder_num as _h_parse,
        resolve_records as _h_resolve,
    )
    import ui.holders_page as _hp_mod  # noqa: E402
    from ui.holders_page import (  # noqa: E402
        COLUMNS as _HCOL,
        HolderCriteria as _HCrit,
        HolderFetchWorker as _HFetchWorker,
        HolderModel as _HModel,
        HoldersPage as _HoldersPage,
        fmt_int as _h_fmt_int,
        fmt_pct as _h_fmt_pct,
        fmt_signed as _h_fmt_signed,
        holder_export_cell as _h_exp,
        period_warning_text as _h_warn,
    )

    # ---- 报告期纯函数（core/report_period.py）
    check(
        "报告期·季末分类",
        [_rp.kind_of(x) for x in ("20260331", "2026-06-30", "2026/09/30", "20261231", "2026-11-30", "2026-10-31")],
        ["Q1", "H1", "Q3", "FY", "PARTIAL", "PARTIAL"],
    )
    check(
        "报告期·法定披露截止",
        [_rp.deadline_of(x) for x in ("2026-03-31", "2026-06-30", "2026-09-30", "2025-12-31", "2026-11-30")],
        ["2026-04-30", "2026-08-31", "2026-10-31", "2026-04-30", ""],
    )
    check(
        "报告期·日期规整",
        (_rp.to_iso("20260930"), _rp.to_compact("2026-09-30"), _rp.add_days("2026-10-31", 30)),
        ("2026-09-30", "20260930", "2026-11-30"),
    )
    try:
        _rp.to_iso("not-a-date")
        _bad_iso = ""
    except ValueError:
        _bad_iso = "ValueError"
    check("报告期·非法日期抛 ValueError", _bad_iso, "ValueError")
    check(
        "报告期·季末序列（单年 4 个）",
        _rp.quarter_ends(2016, 2016),
        ["2016-03-31", "2016-06-30", "2016-09-30", "2016-12-31"],
    )
    check(
        "报告期·截至日已完成季末",
        _rp.completed_quarter_ends("2026-12-18", limit=2),
        ["2026-09-30", "2026-06-30"],
    )
    check("报告期·日差", _rp.days_between("2026-09-01", "2026-11-15"), 75)

    _ts = _rp.transition_state
    _d1 = _ts(_rp.STATE_NOT_FETCHED, changed=True, streak=0, today="2026-12-18",
              deadline="2026-10-31", has_rows=True)
    check("状态机·历史期首次拉取直接稳定", (_d1.state, _d1.no_change_streak, _d1.stable_since),
          ("stable", 1, "2026-12-18"))
    _d2 = _ts(_rp.STATE_COLLECTING, changed=True, streak=5, today="2026-12-18",
              deadline="2027-04-30", has_rows=True)
    check("状态机·未过截止且有变更→采集中并清零", (_d2.state, _d2.no_change_streak), ("collecting", 0))
    _d3 = _ts(_rp.STATE_COLLECTING, changed=False, streak=0, today="2026-12-18",
              deadline="2026-10-31", has_rows=True)
    check("状态机·过截止首次无变化仍采集", (_d3.state, _d3.no_change_streak), ("collecting", 1))
    _d4 = _ts(_rp.STATE_COLLECTING, changed=False, streak=1, today="2026-12-18",
              deadline="2026-10-31", has_rows=True)
    check("状态机·连续 2 次无变化转稳定", (_d4.state, _d4.no_change_streak, _d4.stable_since),
          ("stable", 2, "2026-12-18"))
    _d5 = _ts(_rp.STATE_STABLE, changed=False, streak=1, today="2026-12-20",
              deadline="2026-10-31", stable_since="2026-12-18", has_rows=True)
    check("状态机·稳定未满 60 天不自动封存", (_d5.state, _d5.no_change_streak), ("stable", 2))
    _d6 = _ts(_rp.STATE_STABLE, changed=False, streak=1, today="2027-02-25",
              deadline="2026-10-31", stable_since="2026-12-01", has_rows=True)
    check("状态机·稳定满 60 天自动封存", (_d6.state, _d6.stable_since), ("frozen", "2026-12-01"))
    _d7 = _ts(_rp.STATE_FROZEN, changed=True, streak=2, today="2027-02-25",
              deadline="2026-10-31", has_rows=True)
    check("状态机·封存后保持封存", _d7.state, "frozen")
    _d8 = _ts(_rp.STATE_COLLECTING, changed=True, streak=0, today="2027-02-10",
              deadline="", has_rows=True)
    check("状态机·非季末始终采集中", _d8.state, "collecting")
    _d9 = _ts(_rp.STATE_NOT_FETCHED, changed=False, streak=0, today="2026-12-18",
              deadline="2026-10-31", has_rows=False)
    check("状态机·空期不标稳定", _d9.state, "not_fetched")

    _pair_src = [
        {"end_date": "2026-09-30", "kind": "Q3", "state": "stable", "valid_shsz": 5222},
        {"end_date": "2026-06-30", "kind": "H1", "state": "stable", "valid_shsz": 5209},
        {"end_date": "2026-11-30", "kind": "PARTIAL", "state": "stable", "valid_shsz": 1022},
        {"end_date": "2026-03-31", "kind": "Q1", "state": "collecting", "valid_shsz": 5100},
        {"end_date": "2025-12-31", "kind": "FY", "state": "frozen", "valid_shsz": 5000},
        {"end_date": "2024-12-31", "kind": "FY", "state": "stable", "valid_shsz": 3000},
    ]
    check("默认对比对·季末+稳定/封存+覆盖率≥80%", _rp.default_pair(_pair_src, 5582),
          ("2026-09-30", "2026-06-30"))
    check("默认对比对·无映射池时以最大覆盖为基准", _rp.default_pair(_pair_src[:2], 0),
          ("2026-09-30", "2026-06-30"))
    check("默认对比对·仅部分披露期不入选",
          _rp.default_pair([{"end_date": "2026-11-30", "kind": "PARTIAL", "state": "stable",
                             "valid_shsz": 1022}], 5582), ("", ""))

    # ---- 解析与规整纯函数（core/holder_num.py）
    check(
        "股东解析·空值/占位不填 0",
        [_h_parse(v) for v in (None, "", "  ", "-", "--", "nan", "None", "null", True, False)],
        [None] * 10,
    )
    check(
        "股东解析·整数/浮点/千分位/0",
        [_h_parse(v) for v in (406492, 406492.0, "406492", " 406,492 ", "0", 0)],
        [406492, 406492, 406492, 406492, 0, 0],
    )
    _h_norm_src = [
        _HRaw("000001.SZ", "20260930", "2026-10-20", 100),
        _HRaw("000001.sz", "2026-09-30", "2026-10-20", 120),   # 同键后到者胜
        _HRaw("000001.SZ", "2026-06-30", "2026-10-21", 130),   # 期次不匹配
        _HRaw("", "2026-09-30", "2026-10-22", 140),            # 缺代码
        _HRaw("000002.SZ", "2026-09-30", "", "150"),           # 缺公告日
        _HRaw("000003.SZ", "2026-09-30", "2026-10-23", "1,000"),
    ]
    _h_norm_out = _h_norm(_h_norm_src, "2026-09-30")
    check(
        "原始行清洗·期次/缺键/同键去重/数值转换",
        [(r.ts_code, r.end_date, r.ann_date, r.holder_num) for r in _h_norm_out],
        [("000001.SZ", "2026-09-30", "2026-10-20", 120),
         ("000003.SZ", "2026-09-30", "2026-10-23", 1000)],
    )
    _r1 = _h_resolve([
        _HRaw("A", "2026-09-30", "2026-09-29", None),
        _HRaw("A", "2026-09-30", "2026-10-30", 281998),
    ])
    check(
        "值解析·先空后补取最新非空",
        (_r1.ann_date, _r1.holder_num, _r1.status, _r1.versions, _r1.distinct_values, _r1.conflict),
        ("2026-10-30", 281998, "ok", 2, 1, False),
    )
    _r2 = _h_resolve([_HRaw("A", "2026-09-30", "2026-09-29", None)])
    check("值解析·只有空公告→status=null 且不填 0",
          (_r2.status, _r2.holder_num, _r2.ann_date, _r2.distinct_values),
          ("null", None, "2026-09-29", 0))
    _r3 = _h_resolve([
        _HRaw("A", "2026-09-30", "2026-06-30", 600160),
        _HRaw("A", "2026-09-30", "2026-07-03", 635458),
        _HRaw("A", "2026-09-30", "2026-07-08", 635458),
        _HRaw("A", "2026-09-30", "2026-08-22", 635458),
    ])
    check(
        "值解析·同值多次公告只算 1 个不同值（4 公告 2 值）",
        (_r3.holder_num, _r3.ann_date, _r3.versions, _r3.distinct_values, _r3.conflict),
        (635458, "2026-08-22", 4, 2, False),
    )
    _r4 = _h_resolve([
        _HRaw("A", "2026-09-30", "2026-10-20", 100),
        _HRaw("A", "2026-09-30", "2026-10-20", 120),
    ])
    check("值解析·同日不同值标冲突并取后到值", (_r4.conflict, _r4.holder_num, _r4.distinct_values),
          (True, 120, 2))
    _r5 = _h_resolve([
        _HRaw("A", "2026-09-30", "2026-10-30", 200),
        _HRaw("A", "2026-09-30", "2026-09-29", None),
        _HRaw("A", "2026-09-30", "2026-10-28", 100),
    ])
    check("值解析·与输入顺序无关（按公告日排序）",
          (_r5.holder_num, _r5.ann_date, _r5.versions, _r5.distinct_values),
          (200, "2026-10-30", 3, 2))

    # ---- 分页取数（stk_holdernumber 5500 上限必须翻页）
    _h_calls = []

    def _h_poster_paged(api_name, params):
        _h_calls.append((api_name, dict(params)))
        if not params.get("offset"):
            items = [[f"{600000 + i:06d}.SH", "20261028", "20260930", 1000 + i] for i in range(5500)]
        else:
            items = [["605500.SH", "20261028", "20260930", 2000],
                     ["605501.SH", "20261028", "20260930", None]]
        return {"code": 0, "data": {"fields": ["ts_code", "ann_date", "end_date", "holder_num"],
                                    "items": items}}

    _h_res = _h_fetch("2026-09-30", poster=_h_poster_paged)
    check("分页取数·满 5500 行续翻 offset", (len(_h_calls), _h_res.pages, len(_h_res.rows)),
          (2, 2, 5502))
    check("分页取数·首页不带 offset、次页 offset=5500",
          (_h_calls[0][0], _h_calls[0][1], _h_calls[1][1].get("offset")),
          ("stk_holdernumber", {"enddate": "20260930"}, 5500))
    check("分页取数·尾页空值仍为 None", _h_res.rows[-1].holder_num, None)
    _h_calls1 = []

    def _h_poster_one(api_name, params):
        _h_calls1.append(dict(params))
        return {"code": 0, "data": {"fields": ["ts_code", "ann_date", "end_date", "holder_num"],
                                    "items": [["000001.SZ", "20261028", "20260930", "406492"]]}}

    _h_res1 = _h_fetch("2026-09-30", poster=_h_poster_one)
    check("分页取数·不足上限只请求 1 次",
          (len(_h_calls1), "offset" in _h_calls1[0], _h_res1.pages, _h_res1.rows[0].holder_num),
          (1, False, 1, 406492))

    # ---- 存储：入库幂等 / 修订审计 / 时点查询 / 封存重开
    _tmp_h = _tmp("selfcheck_holders.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_tmp_h + _ext):
            os.remove(_tmp_h + _ext)
    _h_now = lambda: "2026-12-18 10:00:00"  # noqa: E731
    _hs = _HStore(_tmp_h, now_fn=_h_now)
    _hs.ensure_schema()
    check("股东库·期次主数据按季末预置", len(_hs.list_periods()), len(_rp.quarter_ends()))
    check("股东库·初始期次全为未拉取",
          {p.state for p in _hs.list_periods()}, {"not_fetched"})
    check("股东库·无数据时默认对为空", _hs.default_pair(5582), ("", ""))

    _h_batch1 = [
        _HRaw("000001.SZ", "2026-09-30", "2026-10-20", 450712),
        _HRaw("000001.SZ", "2026-09-30", "2026-10-28", 406492),
        _HRaw("000002.SZ", "2026-09-30", "2026-10-25", 500000),
        _HRaw("000002.SZ", "2026-09-30", "2026-10-26", 500000),
        _HRaw("001246.SZ", "2026-09-30", "2026-09-29", None),
        _HRaw("001246.SZ", "2026-09-30", "2026-10-30", 281998),
        _HRaw("600000.SH", "2026-09-30", "2026-10-15", 100000),
        _HRaw("920001.BJ", "2026-09-30", "2026-10-15", 12345),
        _HRaw("000003.SZ", "2026-09-30", "2026-10-15", None),
    ]
    _rq3 = _hs.ingest_period(
        "20260930", fetcher=lambda _end: _HFetchResult(list(_h_batch1), 2)
    )
    check("股东库·首次入库计数",
          (_rq3.rows_fetched, _rq3.rows_inserted, _rq3.raw_updated, _rq3.cur_changed,
           _rq3.revisions_added, _rq3.pages),
          (9, 9, 0, 6, 0, 2))
    _pq3 = _rq3.period
    check("股东库·期次统计（沪深/北交所/空值/多公告）",
          (_pq3.raw_rows, _pq3.raw_codes, _pq3.valid_codes, _pq3.valid_shsz, _pq3.bj_codes,
           _pq3.null_codes, _pq3.multi_codes, _pq3.revised_codes, _pq3.max_ann_date),
          (9, 6, 5, 4, 1, 1, 3, 0, "2026-10-30"))
    check("股东库·历史期首次拉取直接稳定",
          (_pq3.kind, _pq3.deadline, _pq3.state, _pq3.no_change_streak, _pq3.stable_since),
          ("Q3", "2026-10-31", "stable", 1, "2026-12-18"))

    _as_of = _hs.as_of("2026-09-30", "2026-10-25")
    check("时点查询·只用 ann_date≤as_of",
          (_as_of.get("000001.SZ"), _as_of.get("000002.SZ"), _as_of.get("001246.SZ")),
          ((450712, "2026-10-20"), (500000, "2026-10-25"), (None, "2026-09-29")))
    check("时点查询·as_of 前无公告为空", _hs.as_of("2026-09-30", "2026-09-01"), {})
    check("时点查询·as_of=最新等于当前口径",
          _hs.as_of("2026-09-30", "2026-12-31").get("000001.SZ"), (406492, "2026-10-28"))
    check("修订日志·首次入库不记修订", _hs.revisions("2026-09-30"), [])

    _rq3_again = _hs.ingest_period(
        "2026-09-30", fetcher=lambda _end: _HFetchResult(list(_h_batch1), 2)
    )
    check("幂等重拉·无新增/无修订/无变更",
          (_rq3_again.rows_inserted, _rq3_again.raw_updated, _rq3_again.cur_changed,
           _rq3_again.revisions_added, _rq3_again.period.raw_rows),
          (0, 0, 0, 0, 9))
    check("幂等重拉·稳定期无变化计数累加",
          (_rq3_again.period.state, _rq3_again.period.no_change_streak), ("stable", 2))

    _h_batch2 = list(_h_batch1) + [
        _HRaw("000001.SZ", "2026-09-30", "2026-11-10", 410000),
        _HRaw("000002.SZ", "2026-09-30", "2026-11-05", 500000),
        _HRaw("001246.SZ", "2026-09-30", "2026-11-02", 281998),
    ]
    _rq3_rev = _hs.ingest_period(
        "2026-09-30", fetcher=lambda _end: _HFetchResult(list(_h_batch2), 2)
    )
    check("修订批次·新增行与有效修订分离",
          (_rq3_rev.rows_inserted, _rq3_rev.cur_changed, _rq3_rev.revisions_added),
          (3, 3, 1))
    check("修订批次·稳定期发现变更退回采集中",
          (_rq3_rev.period.state, _rq3_rev.period.no_change_streak,
           _rq3_rev.period.stable_since, _rq3_rev.period.revised_codes),
          ("collecting", 0, "", 1))
    _revs = _hs.revisions("2026-09-30")
    check("修订日志·数值修订一条（旧→新）",
          [(r.ts_code, r.old_ann_date, r.old_num, r.new_ann_date, r.new_num, r.kind)
           for r in _revs],
          [("000001.SZ", "2026-10-28", 406492, "2026-11-10", 410000, "revise")])
    check("修订日志·中文类型", _revs[0].kind_label, "数值修订")
    _hconn = sqlite3.connect(_tmp_h)
    check(
        "当前层·同值重复公告不记修订（000002）",
        _hconn.execute(
            "SELECT versions, distinct_values, revision_count, holder_num, ann_date "
            "FROM cur_holder_num WHERE ts_code='000002.SZ' AND end_date='2026-09-30'"
        ).fetchone(),
        (3, 1, 0, 500000, "2026-11-05"),
    )
    check(
        "当前层·首发空值后补非空不记修订（首次解析即取非空）",
        _hconn.execute(
            "SELECT versions, distinct_values, revision_count, holder_num, ann_date "
            "FROM cur_holder_num WHERE ts_code='001246.SZ' AND end_date='2026-09-30'"
        ).fetchone(),
        (3, 1, 0, 281998, "2026-11-02"),
    )
    check(
        "当前层·多值版本数与修订次数",
        _hconn.execute(
            "SELECT versions, distinct_values, revision_count, holder_num "
            "FROM cur_holder_num WHERE ts_code='000001.SZ' AND end_date='2026-09-30'"
        ).fetchone(),
        (3, 3, 1, 410000),
    )
    _hconn.close()

    def _h_boom(_end):
        raise RuntimeError("boom")

    try:
        _hs.ingest_period("2026-09-30", fetcher=_h_boom)
        _h_err = ""
    except _HNumError as _exc:
        _h_err = str(_exc)
    check("拉取失败·包装为 HolderError 并保留原因", "boom" in _h_err, True)
    _h_p_after_fail = _hs.get_period("2026-09-30")
    _hconn = sqlite3.connect(_tmp_h)
    _h_fail_runs = _hconn.execute(
        "SELECT COUNT(*) FROM holder_ingest_run WHERE end_date='2026-09-30' AND status='failed'"
    ).fetchone()[0]
    _hconn.close()
    check("拉取失败·不破坏已有数据与状态",
          (_h_p_after_fail.raw_rows, _h_p_after_fail.state, _h_fail_runs),
          (12, "collecting", 1))

    check("封存·设置成功", _hs.set_frozen("2026-09-30", True), True)
    check("封存·状态与标记", (_hs.get_period("2026-09-30").state,
                              _hs.get_period("2026-09-30").frozen), ("frozen", 1))
    _h_batch3 = list(_h_batch2) + [
        _HRaw("000001.SZ", "2026-09-30", "2026-12-01", 420000),
    ]
    _rq3_frozen = _hs.ingest_period(
        "2026-09-30", fetcher=lambda _end: _HFetchResult(list(_h_batch3), 2)
    )
    check("封存后刷新·保持封存并标记封存后新修订",
          (_rq3_frozen.period.state, _rq3_frozen.period.frozen,
           _rq3_frozen.period.new_after_freeze, _rq3_frozen.period.state_label),
          ("frozen", 1, 1, "已封存·有修订"))
    check("封存后刷新·修订照常记日志", (_rq3_frozen.revisions_added,
                                        len(_hs.revisions("2026-09-30"))), (1, 2))
    _rq3_frozen2 = _hs.ingest_period(
        "2026-09-30", fetcher=lambda _end: _HFetchResult(list(_h_batch3), 2)
    )
    check("封存后重复刷新·无变化保留新修订标记",
          (_rq3_frozen2.rows_inserted, _rq3_frozen2.revisions_added,
           _rq3_frozen2.period.new_after_freeze),
          (0, 0, 1))
    check("重开·回到采集中并清理稳定计数",
          (_hs.set_frozen("2026-09-30", False),
           _hs.get_period("2026-09-30").state,
           _hs.get_period("2026-09-30").frozen,
           _hs.get_period("2026-09-30").new_after_freeze,
           _hs.get_period("2026-09-30").no_change_streak,
           _hs.get_period("2026-09-30").stable_since),
          (True, "collecting", 0, 0, 0, ""))

    # 先空后补（fill_null）与同值再公告（不记修订）
    _hs.ingest_period(
        "2026-06-30",
        fetcher=lambda _end: _HFetchResult([_HRaw("000010.SZ", "2026-06-30", "2026-08-01", None)], 1),
    )
    _r6_fill = _hs.ingest_period(
        "2026-06-30",
        fetcher=lambda _end: _HFetchResult([
            _HRaw("000010.SZ", "2026-06-30", "2026-08-01", None),
            _HRaw("000010.SZ", "2026-06-30", "2026-08-20", 12345),
        ], 1),
    )
    _rev6 = _hs.revisions("2026-06-30")
    check("空值补数·旧空→新值记 fill_null",
          (_r6_fill.revisions_added, [(r.old_ann_date, r.old_num, r.new_ann_date, r.new_num, r.kind)
                                      for r in _rev6]),
          (1, [("2026-08-01", None, "2026-08-20", 12345, "fill_null")]))
    _r6_same = _hs.ingest_period(
        "2026-06-30",
        fetcher=lambda _end: _HFetchResult([
            _HRaw("000010.SZ", "2026-06-30", "2026-08-01", None),
            _HRaw("000010.SZ", "2026-06-30", "2026-08-20", 12345),
            _HRaw("000010.SZ", "2026-06-30", "2026-09-01", 12345),
        ], 1),
    )
    check("同值再公告·不新增修订但版本 +1",
          (_r6_same.revisions_added, len(_hs.revisions("2026-06-30")),
           _hs.as_of("2026-06-30", "2026-12-31").get("000010.SZ")),
          (0, 1, (12345, "2026-09-01")))

    # ---- 两期对比行 + 页面筛选（独立临时库，固定 2026-12-18）
    _tmp_h2 = _tmp("selfcheck_holders_change.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_tmp_h2 + _ext):
            os.remove(_tmp_h2 + _ext)
    _hs2 = _HStore(_tmp_h2, now_fn=_h_now)
    _hs2.ingest_period(
        "2026-06-30",
        fetcher=lambda _end: _HFetchResult([
            _HRaw("000001.SZ", "2026-06-30", "2026-08-10", 500),
            _HRaw("000002.SZ", "2026-06-30", "2026-08-10", 500),
            _HRaw("000004.SZ", "2026-06-30", "2026-08-10", 50),
            _HRaw("000005.SZ", "2026-06-30", "2026-08-10", 100),
            _HRaw("920001.BJ", "2026-06-30", "2026-08-10", 100),
        ], 1),
    )
    _hs2.ingest_period(
        "2026-09-30",
        fetcher=lambda _end: _HFetchResult([
            _HRaw("000001.SZ", "2026-09-30", "2026-10-20", 400),
            _HRaw("000002.SZ", "2026-09-30", "2026-10-20", 500),
            _HRaw("000003.SZ", "2026-09-30", "2026-10-20", 300),
            _HRaw("000004.SZ", "2026-09-30", "2026-10-20", 150),
            _HRaw("000005.SZ", "2026-09-30", "2026-10-20", None),
            _HRaw("920001.BJ", "2026-09-30", "2026-10-20", 120),
        ], 1),
    )
    _hrows = _hs2.build_change_rows("2026-09-30", "2026-06-30", include_bj=False, with_industry=False)
    _hby = {r.code: r for r in _hrows}
    check("对比行·默认剔除北交所", sorted(_hby), ["000001", "000002", "000003", "000004", "000005"])
    check("对比行·减少（-20%）不标异常",
          (_hby["000001"].cur_num, _hby["000001"].prev_num, _hby["000001"].change_num,
           _hby["000001"].pct, _hby["000001"].abnormal, _hby["000001"].note),
          (400, 500, -100, -20.0, False, ""))
    check("对比行·持平（0%）不标异常",
          (_hby["000002"].change_num, _hby["000002"].pct, _hby["000002"].abnormal), (0, 0.0, False))
    check("对比行·上期缺失标异常",
          (_hby["000003"].change_num, _hby["000003"].pct, _hby["000003"].abnormal,
           _hby["000003"].note),
          (None, None, True, "异常：上期缺失"))
    check("对比行·上期<100 户与 |变化率|>100% 双标记",
          (_hby["000004"].change_num, _hby["000004"].pct, _hby["000004"].note),
          (100, 200.0, "异常：上期<100户 · |变化率|>100%"))
    check("对比行·本期缺失标异常",
          (_hby["000005"].cur_num, _hby["000005"].change_num, _hby["000005"].abnormal,
           _hby["000005"].note),
          (None, None, True, "异常：本期缺失"))
    check("对比行·日期与公告日溯源",
          (_hby["000001"].end_date, _hby["000001"].prev_end_date,
           _hby["000001"].cur_ann_date, _hby["000001"].prev_ann_date),
          ("2026-09-30", "2026-06-30", "2026-10-20", "2026-08-10"))
    _hrows_bj = _hs2.build_change_rows("2026-09-30", "2026-06-30", include_bj=True, with_industry=False)
    check("对比行·含北交所时多 1 只", (len(_hrows_bj), any(r.code == "920001" for r in _hrows_bj)),
          (6, True))
    _hrows_ind = _hs2.build_change_rows("2026-09-30", "2026-06-30", with_industry=True)
    _hind = next(r for r in _hrows_ind if r.code == "000001")
    check("对比行·申万名称与行业来自本地映射", (bool(_hind.name), bool(_hind.l1_name)), (True, True))

    check("股东页·列数 11 且总宽 ≤1006", (len(_HCOL), sum(w for _k, _t, w in _HCOL) <= 1006),
          (11, True))
    check("股东页·展示格式（千分位/符号/百分号）",
          (_h_fmt_int(1234567), _h_fmt_int(None), _h_fmt_signed(1234), _h_fmt_signed(-1234),
           _h_fmt_signed(0), _h_fmt_pct(12.34), _h_fmt_pct(-9.806), _h_fmt_pct(0), _h_fmt_pct(None)),
          ("1,234,567", "—", "+1,234", "-1,234", "0", "+12.34%", "-9.81%", "0.00%", "—"))
    check("股东页·导出数值列不带千分位/百分号",
          (_h_exp(_hby["000001"], "cur_num"), _h_exp(_hby["000001"], "change_num"),
           _h_exp(_hby["000001"], "pct"), _h_exp(_hby["000003"], "prev_num"),
           _h_exp(_hby["000004"], "note")),
          ("400", "-100", "-20.00", "", "异常：上期<100户 · |变化率|>100%"))
    _hc = _HCrit(exclude_abnormal=True)
    check("股东条件·默认无附加条件", (_hc.is_noop(), _hc.label()), (True, ""))
    check("股东条件·默认排除异常与变化率闭区间边界",
          (_hc.match(_hby["000004"]) is False,
           _HCrit(pct_min=-20.0, pct_max=-20.0, exclude_abnormal=False).match(_hby["000001"]),
           _HCrit(pct_min=-20.0, pct_max=-20.0, exclude_abnormal=False).match(_hby["000002"])),
          (True, True, False))
    check("股东条件方向·减少/增加/持平/缺失",
          (_HCrit(direction="down", exclude_abnormal=False).match(_hby["000001"]),
           _HCrit(direction="up", exclude_abnormal=False).match(_hby["000004"]),
           _HCrit(direction="flat", exclude_abnormal=False).match(_hby["000002"]),
           _HCrit(direction="flat", exclude_abnormal=False).match(_hby["000003"])),
          (True, True, True, False))
    _hp_type = type(_hs2.get_period("2026-09-30"))
    check("股东警示·采集中/部分披露/封存有新修订/稳定无警示",
          ("披露中，对比结果暂不稳定" in _h_warn(
              _hp_type("2026-09-30", "Q3", 2026, "2026-10-31", raw_rows=10, valid_shsz=5,
                       state="collecting"), None),
           "部分披露，不建议横向对比" in _h_warn(
               None, _hp_type("2026-11-30", "PARTIAL", 2026, "", raw_rows=10, valid_shsz=5,
                               state="collecting")),
           "新修订" in _h_warn(
               _hp_type("2026-09-30", "Q3", 2026, "2026-10-31", raw_rows=10, valid_shsz=5,
                        state="frozen", frozen=1, new_after_freeze=1), None),
           _h_warn(_hs2.get_period("2026-09-30"), None)),
          (True, True, True, ""))

    # ---- 股东变化页（注入临时库；默认不联网）
    _orig_default_store = _hp_mod.default_store
    _hp_mod.default_store = lambda: _hs2
    _hpage = _HoldersPage()
    check("股东页·默认选中最近两期（默认对不可用时回退）",
          (_hpage._cur_end, _hpage._prev_end), ("2026-09-30", "2026-06-30"))
    check("股东页·期次下拉文案含类型/状态/覆盖",
          _hpage.cb_cur.currentText(), "2026-09-30 · 三季报 · 已稳定 · 沪深 4 只")
    check("股东页·默认排除异常值（命中 2 / 5）",
          (len(_hpage._rows_all), len(_hpage._rows_filtered),
           [r.code for r in _hpage._rows_view]),
          (5, 2, ["000001", "000002"]))
    check("股东页·提示行统计（命中/日期/减少/增加/持平）", _hpage.lb_hint.text(),
          "命中 2 / 5 只 · 2026-09-30 vs 2026-06-30 · 减少 1 / 增加 0 / 持平 1")
    check("股东页·表标题与状态栏",
          (_hpage.lb_stat.text(), _hpage.status_payload()),
          ("命中 2 / 5 只",
           {"label": "股东户数", "snap_at": "2026-09-30 vs 2026-06-30",
            "rows": 5, "hits": 2, "criteria": ""}))
    check("股东页·稳定期无警示（warnHint 隐藏）",
          (_hpage.lb_warn.objectName(), _hpage.lb_warn.isHidden()), ("warnHint", True))
    check("股东页·表格模型展示与行序号",
          (_hpage.model.rowCount(), _hpage.model.headerData(0, Qt.Vertical, Qt.DisplayRole),
           _hpage.model.data(_hpage.model.index(0, 2), Qt.DisplayRole),
           _hpage.model.data(_hpage.model.index(0, 4), Qt.DisplayRole),
           _hpage.model.data(_hpage.model.index(0, 5), Qt.DisplayRole)),
          (2, "1", "400", "-100", "-20.00%"))
    check("股东页·颜色：减少红 / 持平灰",
          (_hpage.model.data(_hpage.model.index(0, 5), Qt.ForegroundRole).name(),
           _hpage.model.data(_hpage.model.index(1, 5), Qt.ForegroundRole).name()),
          ("#c62828", "#5f6368"))
    _hm2 = _HModel()
    _hm2.set_rows(_hrows[:2], offset=200)
    check("股东页·分页偏移行序号从 201 起", _hm2.headerData(0, Qt.Vertical, Qt.DisplayRole), "201")

    _hpage.chk_excl.setChecked(False)
    check("股东页·取消排除异常值后 5 只全显",
          ([r.code for r in _hpage._rows_filtered], _hpage._criteria.label(),
           _hpage.status_payload()["criteria"]),
          (["000001", "000002", "000003", "000004", "000005"], "含异常值", "含异常值"))
    check("股东页·取消排除后统计（减少/增加/持平）", _hpage.lb_hint.text(),
          "命中 5 / 5 只 · 2026-09-30 vs 2026-06-30 · 减少 1 / 增加 1 / 持平 1")

    for _val, _expect_codes in (("down", ["000001"]), ("up", ["000004"]), ("flat", ["000002"])):
        _hpage.cb_dir.setCurrentIndex(_hpage.cb_dir.findData(_val))
        check(f"股东页·户数变化方向 {_val}", [r.code for r in _hpage._rows_filtered], _expect_codes)
    _hpage.cb_dir.setCurrentIndex(0)

    _hpage.ed_pct_min.setText("-20")
    _hpage.ed_pct_max.setText("-20")
    check("股东页·变化率闭区间边界 (-20, -20)",
          [r.code for r in _hpage._rows_filtered], ["000001"])
    _hpage.ed_pct_min.clear()
    _hpage.ed_pct_max.clear()

    _hpage.ed_kw.setText("000002")
    check("股东页·关键词匹配代码", [r.code for r in _hpage._rows_filtered], ["000002"])
    _hname = next((r.name for r in _hpage._rows_all if r.name), "")
    if _hname:
        _hpage.ed_kw.setText(_hname[:2])
        check("股东页·关键词匹配名称", any(r.name == _hname for r in _hpage._rows_filtered), True)
    _hpage.ed_kw.clear()

    _hpage.btn_reset.click()
    check("股东页·重置恢复默认条件",
          (len(_hpage._rows_filtered), _hpage._criteria.label(), _hpage.chk_excl.isChecked(),
           _hpage.cb_l1.currentIndex(), _hpage.cb_dir.currentIndex(), _hpage.ed_kw.text(),
           _hpage.lb_hint.text()),
          (2, "", True, 0, 0, "", "条件已重置 · 共 5 只"))

    _hl1_row = next((r for r in _hpage._rows_all if r.l1_code and not r.abnormal), None)
    if _hl1_row is not None:
        _hl1_idx = _hpage.cb_l1.findData(_hl1_row.l1_code)
        _hpage.cb_l1.setCurrentIndex(_hl1_idx)
        _hl2_n = len(get_map().l2_options(_hl1_row.l1_code, with_count=False))
        _hl1_expect = {r.code for r in _hpage._rows_all
                       if r.l1_code == _hl1_row.l1_code and not r.abnormal}
        check("股东页·一级行业筛选与二级联动收敛",
              (_hpage.cb_l2.count() == _hl2_n + 1,
               {r.code for r in _hpage._rows_filtered} == _hl1_expect,
               _hl1_row.l1_name in _hpage._criteria.label()),
              (True, True, True))
        _hpage.btn_reset.click()
    check("股东页·重置后二级恢复全量",
          _hpage.cb_l2.count() == len(get_map().l2_options("", with_count=False)) + 1, True)

    _hpage._on_header_clicked(5)   # 变化率列：当前升序 → 切降序
    check("股东页·表头点击切换降序", [r.code for r in _hpage._rows_view], ["000002", "000001"])
    _hpage._on_header_clicked(5)   # 切回升序（默认）
    check("股东页·表头再点回升序", [r.code for r in _hpage._rows_view], ["000001", "000002"])

    _exp_h = _tmp("selfcheck_holders.csv")
    _h_out = _hpage.export_csv(_exp_h)
    with open(_exp_h, "r", encoding="utf-8-sig", newline="") as _fh:
        _h_csv = list(_csv.reader(_fh))
    check("股东页·CSV 导出路径与 BOM", (_h_out == _exp_h, Path(_exp_h).read_bytes()[:3]),
          (True, b"\xef\xbb\xbf"))
    check("股东页·CSV 表头为 11 列中文标题",
          _h_csv[0], [label for _key, label, _w in _HCOL])
    check("股东页·CSV 行数与排序一致",
          [r[0] for r in _h_csv[1:]], ["000001", "000002"])
    check("股东页·CSV 数值列为纯数字/空",
          (_h_csv[1][2], _h_csv[1][3], _h_csv[1][4], _h_csv[1][5], _h_csv[1][6], _h_csv[1][7],
           _h_csv[1][10]),
          ("400", "500", "-100", "-20.00", "2026-09-30", "2026-10-20", ""))

    _hpage.cb_cur.setCurrentIndex(_hpage.cb_cur.findData("2026-06-30"))
    check("股东页·切换报告期自动让开对比期",
          (_hpage._cur_end, _hpage._prev_end), ("2026-06-30", "2026-09-30"))
    check("股东页·切换后按新两期重建对比行",
          (len(_hpage._rows_all), {r.code for r in _hpage._rows_all}),
          (4, {"000001", "000002", "000004", "000005"}))
    _hpage.cb_cur.setCurrentIndex(_hpage.cb_cur.findData("2026-09-30"))
    check("股东页·切回默认对比对",
          (_hpage._cur_end, _hpage._prev_end, len(_hpage._rows_all)),
          ("2026-09-30", "2026-06-30", 5))
    _hpage.read_local()
    check("股东页·读取本地零请求提示",
          (_hpage.lb_hint.text().startswith("已读取本地"), len(_hpage._rows_filtered)),
          (True, 2))

    # 空库页面：空态引导 + 占位期次下拉
    _tmp_he = _tmp("selfcheck_holders_empty.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_tmp_he + _ext):
            os.remove(_tmp_he + _ext)
    _he = _HStore(_tmp_he, now_fn=_h_now)
    _he.ensure_schema()
    _hp_mod.default_store = lambda: _he
    _hempty = _HoldersPage()
    check("股东页·空库空态与拉取引导",
          (len(_hempty._rows_all), _hempty.lb_stat.text(),
           "尚未拉取" in _hempty.lb_hint.text(), "拉取数据" in _hempty.lb_hint.text()),
          (0, _HoldersPage.EMPTY_STAT, True, True))
    check("股东页·空库期次下拉仍有近期季末占位",
          (_hempty.cb_cur.count() >= 2, _hempty.cb_prev.count() >= 2, _hempty._cur_end != ""),
          (True, True, True))
    check("股东页·空库状态栏 rows=0 且无警示",
          (_hempty.status_payload()["rows"], _hempty.lb_warn.isHidden()), (0, True))
    _hempty.deleteLater()
    _hp_mod.default_store = _orig_default_store

    # 后台拉取线程（注入 fake fetcher，逐期入库）
    _tmp_hw = _tmp("selfcheck_holders_worker.db")
    for _ext in ("", "-wal", "-shm"):
        if os.path.exists(_tmp_hw + _ext):
            os.remove(_tmp_hw + _ext)
    _hw_res = []
    _hworker = _HFetchWorker(
        _tmp_hw, ["2026-06-30", "2026-09-30"],
        fetcher=lambda end: _HFetchResult([_HRaw("000001.SZ", end, "2026-10-20", 400)], 1),
    )
    _hworker.done.connect(lambda r: _hw_res.append(r))
    _hworker.run()
    _hw_store = _HStore(_tmp_hw, now_fn=_h_now)
    check("股东拉取线程·逐期入库并外发结果",
          ([r.end_date for r in _hw_res[0]] if _hw_res else [],
           len(_hw_store.list_periods(only_fetched=True))),
          (["2026-06-30", "2026-09-30"], 2))

    _hpage.deleteLater()

    # ============ 结构化导入 / 批量建档 / 删除档案同删磁盘文件（离线注入假 poster） ============
    import core.period_import as pi_mod
    import ui.period_batch_dialog as pbd_mod
    import ui.period_import_worker as piw_mod
    from datetime import date as _pi_date

    _pi_today = _pi_date(2026, 12, 20)
    _pi_calls: list[tuple[str, dict]] = []
    _pi_mb: dict = {"calls": [], "yes": True}

    class _PiMB:
        """本段专用确认框替身（避开后文同名 _FakeMB 覆盖）。"""

        Yes = QMessageBox.Yes
        No = QMessageBox.No
        Ok = QMessageBox.Ok

        @staticmethod
        def question(_parent, title="", body="", buttons=None, default=None):
            _pi_mb["calls"].append((title, body, buttons, default))
            return QMessageBox.Yes if _pi_mb["yes"] else QMessageBox.No

        @staticmethod
        def warning(*_a, **_k):
            return QMessageBox.Ok

        @staticmethod
        def information(*_a, **_k):
            return QMessageBox.Ok

    def _pi_ask(yes, fn, *args, **kwargs):
        _pi_mb["calls"] = []
        _pi_mb["yes"] = bool(yes)
        orig_page = periods_page_mod.QMessageBox
        orig_dlg = pa_dlg_mod.QMessageBox
        periods_page_mod.QMessageBox = _PiMB
        pa_dlg_mod.QMessageBox = _PiMB
        try:
            res = fn(*args, **kwargs)
        finally:
            periods_page_mod.QMessageBox = orig_page
            pa_dlg_mod.QMessageBox = orig_dlg
        return res, list(_pi_mb["calls"])

    def _pi_fake(api, params, _calls=_pi_calls):
        _calls.append((api, params))
        if api == "disclosure_date":
            return [{"ts_code": "600519.SH", "ann_date": "20261031", "end_date": "20260930",
                     "pre_date": "20261023", "actual_date": "20261031", "modify_date": None}]
        if api == "fina_indicator":
            return [{"ann_date": "20261031", "end_date": "20260930", "eps": 51.53,
                     "roe": 24.995, "grossprofit_margin": 91.18, "netprofit_yoy": 12.3,
                     "debt_to_assets": 12.3}]
        if api == "income":
            return [{"ann_date": "20261031", "end_date": "20260930",
                     "total_revenue": 130971000000.0, "revenue": 130000000000.0,
                     "operate_profit": 90000000000.0, "n_income_attr_p": 65000000000.0,
                     "rd_exp": 100000000.0}]
        if api == "balancesheet":
            return [{"ann_date": "20261031", "end_date": "20260930",
                     "total_assets": 300000000000.0, "total_liab": 50000000000.0,
                     "total_hldr_eqy_exc_min_int": 250000000000.0,
                     "money_cap": 200000000000.0}]
        if api == "cashflow":
            return [{"ann_date": "20261031", "end_date": "20260930",
                     "n_cashflow_act": 50000000000.0, "free_cashflow": 40000000000.0}]
        if api == "dividend":
            return [{"end_date": "20260930", "ann_date": "20261031", "div_proc": "实施",
                     "cash_div_tax": 25.0, "stk_div": 0.0, "ex_date": "20261220"}]
        if api == "report_rc":
            return [{"report_date": "20261031", "org_name": "示例证券",
                     "report_title": "三季报点评", "rating": "买入", "tp": 1800.0,
                     "eps": 55.0, "pe": 25.0, "np": 70000000000.0}]
        if api == "anns_d":
            return [{"ann_date": "20261031", "title": "2026年第三季度报告",
                     "url": "https://example.com/ann/1.pdf"},
                    {"ann_date": "20261031", "title": "关于会计政策变更的公告",
                     "url": "https://example.com/ann/2.pdf"}]
        if api == "research_report":
            return [{"trade_date": "20261101", "title": "贵州茅台三季报点评",
                     "report_type": "点评", "author": "张三", "inst_csname": "示例证券",
                     "url": "https://example.com/rr/1.pdf"}]
        if api == "stk_surv":
            return [{"surv_date": "20261020", "rece_mode": "电话会议", "rece_org": "机构调研"}]
        if api == "stk_holdernumber":
            return [{"end_date": "20260930", "holder_num": 200000}]
        if api == "top10_holders":
            return [{"end_date": "20260930", "holder_name": "中国贵州茅台酒厂", "hold_ratio": 54.07},
                    {"end_date": "20260930", "holder_name": "香港中央结算", "hold_ratio": 7.2}]
        if api == "top10_floatholders":
            return [{"end_date": "20260930", "holder_name": "中国贵州茅台酒厂", "hold_ratio": 54.07}]
        return []

    _pi_b = pi_mod.fetch_period_info("600519.SH", "2026-09-30", poster=_pi_fake, today=_pi_today)
    check("结构化导入·13 个来源逐源解析（全部成功）",
          (len(_pi_b.results), _pi_b.ok_count, _pi_b.empty_count, _pi_b.denied_count,
           _pi_b.error_count, _pi_b.ts_code, _pi_b.end_date),
          (13, 13, 0, 0, 0, "600519", "2026-09-30"))
    check("结构化导入·公告/研报链接类型、标题、日期与去重",
          (len(_pi_b.links), [(l.link_type, l.title, l.pub_date) for l in _pi_b.links]),
          (3, [("announcement", "2026年第三季度报告", "2026-10-31"),
               ("announcement", "关于会计政策变更的公告", "2026-10-31"),
               ("research", "贵州茅台三季报点评", "2026-11-01")]))
    check("结构化导入·备注（披露/财务/三表/分红/股东）与研报要点分段排版",
          ("【披露日程】" in _pi_b.memo and "实际披露 2026-10-31" in _pi_b.memo
           and "EPS(元) 51.53" in _pi_b.memo and "营业总收入 1,309.71 亿" in _pi_b.memo
           and "总资产 3,000.00 亿" in _pi_b.memo and "经营现金流净额 500.00 亿" in _pi_b.memo
           and "现金分红(税前) 25.0000" in _pi_b.memo and "股东户数 200,000" in _pi_b.memo
           and "【盈利预测（券商）】" in _pi_b.thesis and "评级 买入" in _pi_b.thesis
           and "目标价 1,800.00" in _pi_b.thesis and "《贵州茅台三季报点评》" in _pi_b.thesis
           and len(_pi_b.memo) <= pa_mod.MAX_MEMO and len(_pi_b.thesis) <= pa_mod.MAX_THESIS,
           _pi_b.render().startswith("结构化导入 · 600519 · 2026-09-30"),
           "【公告｜anns_d】成功（2 行）" in _pi_b.render(),
           "【财务指标｜fina_indicator】成功（1 行）" in _pi_b.render()),
          (True, True, True, True))
    _pi_params = dict(_pi_calls)
    check("结构化导入·请求参数（Tushare 代码后缀/报告期 period/三表 report_type=1/时间窗口）",
          (_pi_params.get("top10_holders"), _pi_params.get("disclosure_date"),
           _pi_params.get("fina_indicator"), _pi_params.get("income"),
           (_pi_params.get("anns_d") or {}).get("start_date"),
           (_pi_params.get("anns_d") or {}).get("end_date"),
           (_pi_params.get("anns_d") or {}).get("ts_code")),
          ({"ts_code": "600519.SH", "period": "20260930"},
           {"ts_code": "600519.SH", "end_date": "20260930"},
           {"ts_code": "600519.SH", "period": "20260930"},
           {"ts_code": "600519.SH", "period": "20260930", "report_type": "1"},
           "20260915", "20261220", "600519.SH"))
    check("结构化导入·三表/指标只认目标报告期行（end_date 过滤防御）",
          (pi_mod._parse_fina(
               [{"end_date": "20260630", "ann_date": "20260830", "debt_to_assets": 1.0},
                {"end_date": "20260930", "ann_date": "20261031", "debt_to_assets": 2.0},
                {"end_date": "20231231", "ann_date": "20261231", "debt_to_assets": 9.0}],
               {"end": "2026-09-30"}).lines,
           pi_mod._parse_fin_table(pi_mod._INCOME_SPEC)(
               [{"end_date": "20260630", "ann_date": "20260830", "total_revenue": 1e8},
                {"end_date": "20260930", "ann_date": "20261031", "total_revenue": 2e8}],
               {"end": "2026-09-30"}).lines,
           pi_mod._parse_fin_table(pi_mod._INCOME_SPEC)(
               [{"end_date": "20260630", "ann_date": "20261231", "total_revenue": 1e8},
                {"end_date": "20260930", "ann_date": "20261031", "total_revenue": 2e8}],
               {"end": "2026-09-30"}).lines),
          (("资产负债率(%) 2.00%", "公告日 2026-10-31"),
           ("营业总收入 2.00 亿",), ("营业总收入 2.00 亿",)))

    def _pi_deny(api, params):
        if api in ("anns_d", "research_report"):
            raise pi_mod.TushareDenied("抱歉，您没有访问该接口的权限", code="40203")
        if api == "income":
            raise pi_mod.PeriodImportError("网络请求失败：timeout")
        if api == "disclosure_date":
            return [{"ann_date": "20261031", "end_date": "20260930", "actual_date": "20261031"}]
        return []

    _pi_b2 = pi_mod.fetch_period_info("600519", "2026-09-30", poster=_pi_deny, today=_pi_today)
    check("结构化导入·无权限/失败单源降级不中断（denied=2 error=1 链接 0）",
          (_pi_b2.ok_count, _pi_b2.empty_count, _pi_b2.denied_count, _pi_b2.error_count,
           len(_pi_b2.links), _pi_b2.summary_text(),
           "无权限" in _pi_b2.render(), "【公告】" not in _pi_b2.memo,
           "【披露日程】" in _pi_b2.memo),
          (1, 9, 2, 1, 0, "成功 1 · 无数据 9 · 无权限 2 · 失败 1 · 链接 0 条",
           True, True, True))

    def _pi_cancel_name():
        try:
            pi_mod.fetch_period_info("600519", "2026-09-30", poster=_pi_fake,
                                     should_cancel=lambda: True, today=_pi_today)
        except pi_mod.PeriodImportCancelled:
            return "cancelled"
        return "none"

    check("结构化导入·取消抛 PeriodImportCancelled", _pi_cancel_name(), "cancelled")
    check("结构化导入·代码归一/后缀换算/超长截断",
          (pi_mod.normalize_ts_code("600519"), pi_mod.normalize_ts_code("600519.SH"),
           pi_mod.normalize_ts_code("sh600519"), pi_mod.normalize_ts_code("600519.SZ"),
           pi_mod.normalize_ts_code("510300"), pi_mod.to_tushare_code("600519"),
           len(pi_mod.clip_text("x" * 3000, 200)) == 200,
           pi_mod.clip_text("x" * 3000, 200).endswith("…（已截断）")),
          ("600519", "600519", "600519", "", "", "600519.SH", True, True))

    _pi_parse = pi_mod.parse_code_csv(
        "\ufeff代码,名称\n600519,贵州茅台\n000858.SZ\nsh600519\n300750\n\n510300\n")
    check("批量建档·CSV 解析（表头/后缀推断/重复/无效行/空行）",
          ([e.ts_code for e in _pi_parse.entries],
           [e.raw for e in _pi_parse.errors], _pi_parse.duplicates,
           _pi_parse.total_rows, _pi_parse.header_skipped),
          (["600519", "000858", "300750"], ["510300"], 1, 5, True))
    _pi_parse2 = pi_mod.parse_code_csv(
        pi_mod.decode_csv_bytes("股票代码，备注\n000858，测试\n".encode("gbk")))
    check("批量建档·GBK 编码与全角逗号清单可读",
          ([e.ts_code for e in _pi_parse2.entries], _pi_parse2.header_skipped),
          (["000858"], True))

    # ---- 弹窗：自动导入 / 预览排版 / 写入表单 / 去重 / 追回 / 保存 ----
    _a2_wipe()
    _pi_dlg = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-09-30", import_poster=_pi_fake)
    _pi_dlg.cb_stock.setCurrentIndex(_pi_dlg.cb_stock.findData("600519"))
    check("结构化导入·新建态按钮可用与文案",
          (_pi_dlg.btn_import.isEnabled(), _pi_dlg.btn_import.text(),
           _pi_dlg._code_from_combo()),
          (True, "自动导入结构化信息", "600519"))
    _pi_b3 = pi_mod.fetch_period_info("600519", "2026-09-30", poster=_pi_fake, today=_pi_today)
    _pi_st1 = _pi_dlg.apply_import(_pi_b3)
    check("结构化导入·写入备注/要点/链接并展示预览",
          (_pi_st1["memo_written"], _pi_st1["thesis_written"], _pi_st1["links_added"],
           len(_pi_dlg.links), "【披露日程】" in _pi_dlg.ed_memo.toPlainText(),
           "【盈利预测（券商）】" in _pi_dlg.ed_thesis.toPlainText(),
           "结构化导入 · 600519 · 2026-09-30" in _pi_dlg.ed_import_preview.toPlainText(),
           _pi_dlg.is_dirty(), _pi_dlg.ed_memo.toPlainText() == _pi_b3.memo),
          (True, True, 3, 3, True, True, True, True, True))
    _pi_st2 = _pi_dlg.apply_import(_pi_b3)
    check("结构化导入·重复导入链接去重、备注/要点覆盖不叠加",
          (_pi_st2["links_added"], len(_pi_dlg.links),
           _pi_dlg.ed_memo.toPlainText() == _pi_b3.memo,
           _pi_dlg.ed_thesis.toPlainText() == _pi_b3.thesis),
          (0, 3, True, True))
    _pi_dlg.ed_memo.setPlainText("手工备注")
    _pi_dlg.apply_import(_pi_b3)
    check("结构化导入·手工改过备注后再次导入改为追加（不超上限）",
          (_pi_dlg.ed_memo.toPlainText().startswith("手工备注\n\n【披露日程】"),
           len(_pi_dlg.ed_memo.toPlainText()) <= pa_mod.MAX_MEMO,
           _pi_dlg.ed_thesis.toPlainText() == _pi_b3.thesis),
          (True, True, True))
    _pi_dlg.ed_memo.setPlainText(_pi_b3.memo)
    _pi_saved = _pi_dlg.save()
    _pi_det = _a2_store.archive("600519", "2026-09-30")
    check("结构化导入·保存落库（备注/要点/3 链接）",
          (_pi_saved, _pi_det is not None,
           (_pi_det.memo if _pi_det else "") == _pi_b3.memo,
           (_pi_det.thesis if _pi_det else "") == _pi_b3.thesis,
           [(l.link_type, l.url) for l in (_pi_det.links if _pi_det else [])]),
          (True, True, True, True,
           [("announcement", "https://example.com/ann/1.pdf"),
            ("announcement", "https://example.com/ann/2.pdf"),
            ("research", "https://example.com/rr/1.pdf")]))
    _pi_worker = piw_mod.PeriodImportWorker("600519", "2026-09-30", poster=_pi_fake)
    _pi_wres: list = []
    _pi_worker.done.connect(lambda b: _pi_wres.append(b))
    _pi_worker.run()
    check("结构化导入·worker 同步执行返回 bundle",
          (len(_pi_wres), _pi_wres[0].ok_count if _pi_wres else -1), (1, 13))
    _pi_dlg_edit = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-09-30", ts_code="600519")
    check("结构化导入·编辑态按钮禁用",
          (_pi_dlg_edit._edit_mode, _pi_dlg_edit.btn_import.isEnabled(),
           "新建档案" in _pi_dlg_edit.btn_import.toolTip()),
          (True, False, True))
    _pi_dlg_edit.reject()
    _pi_dlg_close = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-09-30")
    _pi_dlg_close._import_running = True
    _pi_dlg_close._import_worker = None
    _pi_dlg_close.reject()
    _pi_close_flag = _pi_dlg_close._close_after_import
    _pi_dlg_close._on_import_failed({"code": "E04", "message": "已取消导入"})
    check("结构化导入·导入中关闭先取消、取消完成后关闭",
          (_pi_close_flag, _pi_dlg_close._close_after_import, _pi_dlg_close.result() == 0),
          (True, False, True))
    _pi_dlg.deleteLater()
    _pi_dlg_edit.deleteLater()
    _pi_dlg_close.deleteLater()

    # ---- 删除档案：跨档共享原文件保留、最后引用删除 ----
    _a2_wipe()
    _pi_shared = _a2_file("shared_del.pdf", b"%PDF-1.4 shared")
    _pi_other = _a2_file("other_del.pdf", b"%PDF-1.4 other")
    _a2_store.save_archive("600519", "2026-09-30", conclusion="ok",
                           files=[pa_mod.make_file_entry(_pi_shared)])
    _a2_store.save_archive("000858", "2026-09-30", conclusion="ok",
                           files=[pa_mod.make_file_entry(_pi_shared),
                                  pa_mod.make_file_entry(_pi_other)])
    _pi_del_shared = _a2_store.delete_archive("600519", "2026-09-30")
    check("删除档案·跨档共享原文件保留（shared=1 removed=0）",
          (_pi_del_shared.originals_shared, _pi_del_shared.originals_removed,
           _pi_del_shared.disk_removed, os.path.exists(_pi_shared)),
          (1, 0, 0, True))
    _pi_del_last = _a2_store.delete_archive("000858", "2026-09-30")
    check("删除档案·最后引用删除原文件（2 份）",
          (_pi_del_last.originals_shared, _pi_del_last.originals_removed,
           _pi_del_last.disk_removed, os.path.exists(_pi_shared), os.path.exists(_pi_other)),
          (0, 2, 2, False, False))
    _pi_del_miss = _a2_store.delete_archive("600519", "2026-09-30")
    check("删除档案·不存在的档案返回零结果",
          (_pi_del_miss.total, _pi_del_miss.disk_removed), (0, 0))

    # ---- 批量建档：弹窗解析 / 核心批量 / worker / 页面回执 ----
    _a2_wipe()
    _pi_pb = pbd_mod.BatchArchiveDialog(_a2_store, "2026-09-30")
    _pi_pb.load_text("代码,名称\n600519,贵州茅台\n000858\n300750\n999999\n600519\n")
    check("批量建档·弹窗解析与预览（表头/无后缀/重复/无效行）",
          (_pi_pb.codes, _pi_pb.parse_result.duplicates, len(_pi_pb.parse_result.errors),
           _pi_pb.parse_result.header_skipped, _pi_pb.table.rowCount(),
           _pi_pb.btn_start.isEnabled(), _pi_pb.auto_import),
          (["600519", "000858", "300750"], 1, 1, True, 4, True, True))
    _pi_csv_path = os.path.join(_a2_dir, "batch_gbk.csv")
    Path(_pi_csv_path).write_bytes("股票代码,备注\n300750，测试\n".encode("gbk"))
    _pi_pb2 = pbd_mod.BatchArchiveDialog(_a2_store, "2026-06-30")
    _pi_ok_file = _pi_pb2.load_file(_pi_csv_path)
    check("批量建档·弹窗读 GBK 文件与全角逗号清单",
          (_pi_ok_file, _pi_pb2.codes, _pi_pb2.parse_result.header_skipped),
          (True, ["300750"], True))
    _pi_pb2._on_start()
    check("批量建档·弹窗确认返回代码清单与开关",
          (_pi_pb2.result_codes, _pi_pb2.result_auto_import, _pi_pb2.result() == 1),
          (["300750"], True, True))
    _pi_pb.deleteLater()
    _pi_pb2.deleteLater()

    _a2_wipe()
    _pi_br = pi_mod.batch_create_archives(
        _a2_store, "2026-09-30", ["600519", "000858", "300750"],
        poster=_pi_fake, today=_pi_today)
    check("批量建档·默认自动导入并逐只落库",
          (_pi_br.created, _pi_br.skipped, _pi_br.failed, _pi_br.empty,
           [(e.ts_code, e.status, e.links) for e in _pi_br.entries],
           len(_a2_store.archives("2026-09-30"))),
          (3, 0, 0, 0,
           [("600519", "created", 3), ("000858", "created", 3), ("300750", "created", 3)], 3))
    _pi_det_b = _a2_store.archive("600519", "2026-09-30")
    check("批量建档·落库内容与 bundle 一致",
          (_pi_det_b.memo == _pi_b.memo, _pi_det_b.thesis == _pi_b.thesis,
           [(l.link_type, l.url) for l in _pi_det_b.links]),
          (True, True,
           [("announcement", "https://example.com/ann/1.pdf"),
            ("announcement", "https://example.com/ann/2.pdf"),
            ("research", "https://example.com/rr/1.pdf")]))
    _pi_br2 = pi_mod.batch_create_archives(
        _a2_store, "2026-09-30", ["600519", "000858"], poster=_pi_fake, today=_pi_today)
    check("批量建档·已有档案跳过不覆盖",
          (_pi_br2.created, _pi_br2.skipped, [e.status for e in _pi_br2.entries],
           [e.message for e in _pi_br2.entries]),
          (0, 2, ["skipped", "skipped"], ["该期已有档案", "该期已有档案"]))
    _pi_br3 = pi_mod.batch_create_archives(
        _a2_store, "2026-06-30", ["000001"], auto_import=False, poster=lambda a, p: [])
    _pi_det_ni = _a2_store.archive("000001", "2026-06-30")
    check("批量建档·关闭自动导入只建档案（标签待读、零请求）",
          (_pi_br3.created, _pi_det_ni.tags, _pi_det_ni.memo, len(_pi_det_ni.links)),
          (1, ["待读"], "", 0))
    _pi_br4 = pi_mod.batch_create_archives(
        _a2_store, "2025-12-31", ["000001"], poster=lambda a, p: [], today=_pi_today)
    check("批量建档·导入为空不建空档案",
          (_pi_br4.created, _pi_br4.empty, _pi_br4.entries[0].status,
           _a2_store.archive("000001", "2025-12-31")),
          (0, 1, "empty", None))
    _pi_br5 = pi_mod.batch_create_archives(
        _a2_store, "2026-03-31", ["600519", "000858"], poster=_pi_fake,
        should_cancel=lambda: True, today=_pi_today)
    check("批量建档·取消返回 cancelled 且未建档",
          (_pi_br5.cancelled, _pi_br5.created, [e.status for e in _pi_br5.entries],
           _a2_store.archive("600519", "2026-03-31")),
          (True, 0, ["cancelled", "cancelled"], None))
    _a2_wipe()
    _pi_bwres: list = []
    _pi_bw = piw_mod.PeriodBatchWorker(_a2_store, "2026-09-30", ["600519"], auto_import=False)
    _pi_bw.done.connect(lambda r: _pi_bwres.append(r))
    _pi_bw.run()
    check("批量建档·worker 同步执行返回 BatchResult",
          (len(_pi_bwres), _pi_bwres[0].created if _pi_bwres else -1), (1, 1))

    _a2_wipe()
    _pi_page = periods_page_mod.PeriodsPage(store=_a2_store)
    _pi_page.select_period("2026-09-30")
    check("批量建档·页面按钮可用与提示",
          (_pi_page.btn_batch.isEnabled(), _pi_page.btn_batch.text(),
           "自动导入" in _pi_page.btn_batch.toolTip()),
          (True, "批量建档…", True))
    check("批量建档·空清单不启动并提示",
          (_pi_page._start_batch([]), _pi_page.lb_hint.text()),
          (False, "清单为空，未启动批量建档"))
    _pi_page._batch_running = True
    _pi_page._apply_batch_ui()
    _pi_running_text = (_pi_page.btn_batch.text(), _pi_page.btn_batch.isEnabled())
    _pi_refuse = _pi_page._start_batch(["600519"])
    _pi_page._on_batch_clicked()
    _pi_cancel_state = (_pi_page._batch_cancel_requested, _pi_page.btn_batch.text(),
                        _pi_page.btn_batch.isEnabled())
    _pi_page._batch_running = False
    _pi_page._batch_cancel_requested = False
    _pi_page._apply_batch_ui()
    check("批量建档·运行中按钮三态/拒绝并发/点击请求取消",
          (_pi_running_text, _pi_refuse, _pi_cancel_state),
          (("取消批量建档", True), False, (True, "取消中…", False)))
    _pi_pgres = pi_mod.batch_create_archives(
        _a2_store, "2026-09-30", ["600519"], poster=_pi_fake, today=_pi_today)
    _pi_ask(True, _pi_page._on_batch_done, _pi_pgres)
    check("批量建档·页面完成回执/刷新档案表/记录最近结果",
          (_pi_page.lb_hint.text(), _pi_page.lb_hint.toolTip(), len(_pi_page._archives),
           _pi_page._last_batch_result is _pi_pgres, _pi_page._batch_running,
           _pi_page.btn_batch.text()),
          ("批量建档 2026-09-30：已建档 1", _pi_pgres.detail_text(), 1, True, False,
           "批量建档…"))
    _pi_page._batch_running = True
    _pi_page._on_batch_failed({"code": "E03", "message": "网络断了"})
    check("批量建档·页面失败提示",
          (_pi_page._batch_running, _pi_page.lb_hint.objectName(), _pi_page.lb_hint.text()),
          (False, "errorHint", "批量建档失败 · 网络断了"))

    _pi_del_pg_file = _a2_file("pg_del_linked.pdf", b"%PDF-1.4 pgdel")
    _a2_store.save_archive("000858", "2026-09-30", conclusion="ok",
                           files=[pa_mod.make_file_entry(_pi_del_pg_file)])
    _pi_page.reload(keep_end="2026-09-30", hint=False)
    _pi_page.select_period("2026-09-30")
    _pi_sel = _pi_page.select_archive("000858")
    _pi_pg_del_ok, _pi_pg_del_calls = _pi_ask(True, _pi_page.delete_archive)
    check("删除档案·页面确认文案含原文件将删除",
          (_pi_pg_del_ok, _pi_pg_del_calls[0][1]),
          (True,
           "删除 000858 五粮液 在 2026-09-30 的档案：文件 1 · 链接 0 · 备注 无？\n"
           "将同时删除登记的磁盘文件：原文件 1 个；被其它档案共用引用的文件保留。此操作不可撤销"))
    check("删除档案·页面回执（原文件 1 已删）",
          (_pi_page.lb_hint.text(), os.path.exists(_pi_del_pg_file),
           _a2_store.archive("000858", "2026-09-30")),
          ("已删除 000858 · 2026-09-30 的档案（磁盘文件已删 1 份：原文件 1；共 2 条记录）",
           False, None))
    _pi_page.shutdown()
    _pi_page.deleteLater()

    # ---- 策略评估·阶段一：纯函数（块/标签/口径行）+ 弹窗表单（不改库结构） ----
    check("策略评估·纯函数池别与开关",
          (ps_mod.pool_tag("core"), ps_mod.pool_tag(""),
           ps_mod.pool_from_tags(["白酒", "策略:待核池"]),
           ps_mod.strategy_enabled("", {}), ps_mod.strategy_enabled("watch", {})),
          ("策略:核心池", "", "insufficient", False, True))
    _ps_block = ps_mod.build_strategy_block(
        "2026-09-30", "watch",
        {"T01": {"status": "pending", "note": "客户级证据 0/5 类"},
         "T02": {"status": "pass", "note": "红旗 0"},
         "T03": {"status": "veto", "note": ""},
         "T04": {"status": "na", "note": "无应收"},
         "T99": {"status": "pass", "note": "非法项忽略"}},
    )
    _ps_lines = _ps_block.split("\n")
    check("策略评估·策略块格式（头部/五项/未评不出行/长度≤400）",
          (_ps_lines[0], _ps_lines[1], _ps_lines[2], _ps_lines[3], _ps_lines[4],
           "T99" in _ps_block, "T05" in _ps_block, len(_ps_lines),
           len(_ps_block) <= ps_mod.MEMO_BLOCK_MAX,
           ps_mod.build_strategy_block("2026-09-30", "", {})),
          ("#策略评估 v1｜期=2026-09-30｜池=观察池",
           "[T01] 待核 | 客户级证据 0/5 类", "[T02] 通过 | 红旗 0",
           "[T03] 否决", "[T04] 不适用 | 无应收", False, False, 5, True, ""))
    _ps_long = ps_mod.build_strategy_block(
        "2026-09-30", "core",
        {c: {"status": "pending", "note": "长" * 40} for c, _l in ps_mod.P0_ITEMS},
        max_len=120,
    )
    _ps_tiny = ps_mod.build_strategy_block(
        "2026-09-30", "core",
        {"T01": {"status": "pending", "note": "长" * 40}}, max_len=10,
    )
    check("策略评估·策略块超长压缩（≤max_len 且保留头部/单行化）",
          (len(_ps_long) <= 120, _ps_long.startswith("#策略评估 v1"),
           _ps_long.count("[T0"), len(_ps_tiny) <= 10,
           ps_mod.build_strategy_block(
               "2026-09-30", "core", {"T01": {"status": "pending", "note": " a\nb "}})),
          (True, True, 5, True,
           "#策略评估 v1｜期=2026-09-30｜池=核心池\n[T01] 待核 | a b"))
    _ps_body = "正文第一段\n\n正文第二段"
    _ps_m1, _ps_l1 = ps_mod.merge_memo_strategy_block(_ps_body, _ps_block)
    _ps_m2, _ps_l2 = ps_mod.merge_memo_strategy_block(
        _ps_m1, _ps_block.replace("观察池", "核心池"))
    _ps_sb, _ps_sr = ps_mod.strip_strategy_block(_ps_m1)
    _ps_m3, _ps_l3 = ps_mod.merge_memo_strategy_block(_ps_m1, "")
    check("策略评估·策略块合并/替换/剥离（块恒在头部，正文不动）",
          (_ps_m1.startswith(_ps_block), _ps_m1.endswith("正文第二段"), _ps_l1,
           _ps_m2.startswith("#策略评估 v1｜期=2026-09-30｜池=核心池"),
           _ps_m2.count("#策略评估"), _ps_m2.endswith("正文第二段"), _ps_l2,
           _ps_sb == _ps_block, _ps_sr == _ps_body, (_ps_m3, _ps_l3)),
          (True, True, 0, True, 1, True, 0, True, True, (_ps_body, 0)))
    _ps_m4, _ps_l4 = ps_mod.merge_memo_strategy_block("正" * 2000, _ps_block)
    check("策略评估·备注超长只截正文尾部、策略块完整",
          (len(_ps_m4) <= pa_mod.MAX_MEMO, _ps_m4.startswith(_ps_block),
           _ps_m4[: len(_ps_block)] == _ps_block, _ps_l4 > 0),
          (True, True, True, True))
    _ps_parsed = ps_mod.parse_strategy_block(_ps_m1)
    check("策略评估·策略块解析往返",
          (_ps_parsed["pool"], _ps_parsed["items"].get("T01"),
           _ps_parsed["items"].get("T02"), _ps_parsed["items"].get("T03"),
           ps_mod.parse_strategy_block("纯正文")["pool"],
           ps_mod.parse_strategy_block("纯正文")["items"]),
          ("watch", {"status": "pending", "note": "客户级证据 0/5 类"},
           {"status": "pass", "note": "红旗 0"}, {"status": "veto", "note": ""},
           "", {}))
    _ps_tags = ps_mod.sync_strategy_tags(
        ["白酒", "待读", "策略:核心池", "V-自循环"], "watch",
        {"T01": {"status": "pending", "note": ""},
         "T03": {"status": "veto", "note": ""},
         "T02": {"status": "pass", "note": ""}})
    check("策略评估·标签同步（保留用户标签/换池别/只给待核否决挂旗标）",
          (_ps_tags, ps_mod.sync_strategy_tags([], "core", {"T02": {"status": "pass"}}),
           ps_mod.sync_strategy_tags(["策略:核心池", "V-真实性"], "", {})),
          (["白酒", "待读", "策略:观察池", "V-真实性", "V-受益权"],
           ["策略:核心池"], []))
    _ps_many = [f"标{i}" for i in range(20)]
    _ps_tag_err = _a2_err(lambda: ps_mod.sync_strategy_tags(_ps_many, "core", {}))
    check("策略评估·标签超 20 个抛错不静默丢弃",
          ("最多 20" in _ps_tag_err,
           len(ps_mod.sync_strategy_tags(_ps_many[:19], "core", {}))),
          (True, 20))
    _ps_line = ps_mod.build_params_line(ps_mod.DEFAULT_PARAMS)
    _ps_pm1, _ps_pml1 = ps_mod.merge_period_params("期级正文", _ps_line)
    _ps_line2 = ps_mod.build_params_line(
        {**ps_mod.DEFAULT_PARAMS, "lev_mode": "half_median"})
    _ps_pm2, _ps_pml2 = ps_mod.merge_period_params(_ps_pm1, _ps_line2)
    _ps_pm3, _ps_pml3 = ps_mod.merge_period_params("期" * 490, _ps_line)
    _ps_strip_line, _ps_strip_rest = ps_mod.strip_params_line(_ps_pm1)
    check("策略评估·期级口径行生成/合并/替换/超长截断",
          (_ps_line.startswith("【策略评估口径 v1】"), len(_ps_line),
           ps_mod.parse_params_text(_ps_pm1) == ps_mod.DEFAULT_PARAMS,
           ps_mod.parse_params_text("无关文本\n" + _ps_line2)["lev_mode"],
           ps_mod.parse_params_text(
               "【策略评估口径 v1】lev_mode=bogus；os_den=revenue")["lev_mode"],
           ps_mod.parse_params_text(
               "【策略评估口径 v1】lev_mode=bogus；os_den=revenue")["os_den"],
           _ps_pm1 == _ps_line + "\n期级正文", _ps_pml1,
           _ps_pm2.count("【策略评估口径"), _ps_pml2, _ps_pm2.startswith(_ps_line2),
           len(_ps_pm3) <= pa_mod.MAX_PERIOD_MEMO, _ps_pm3.startswith(_ps_line),
           _ps_pml3 > 0, _ps_strip_line == _ps_line, _ps_strip_rest == "期级正文"),
          (True, 130, True, "half_median", "below_median", "revenue",
           True, 0, 1, 0, True, True, True, True, True, True))

    # ---- 策略评估·弹窗：默认态 / 未写入拦截 / 写入 / 口径落库 / 编辑态恢复 / 导入保留块 ----
    _a2_wipe()
    _ps_dlg = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-09-30", import_poster=_pi_fake)
    _ps_dlg.cb_stock.setCurrentIndex(_ps_dlg.cb_stock.findData("600519"))
    check("策略评估·弹窗新建态默认（未设置/未评/口径默认/预览占位）",
          (_ps_dlg.cb_strategy_pool.currentData(),
           [_ps_dlg._strategy_status[c].currentData() for c, _l in ps_mod.P0_ITEMS],
           _ps_dlg._collect_strategy_params() == ps_mod.DEFAULT_PARAMS,
           _ps_dlg.ed_strategy_preview.toPlainText(),
           _ps_dlg._strategy_snapshot == _ps_dlg._strategy_widget_key(),
           _ps_dlg._params_applied, _ps_dlg.btn_strategy_apply.isEnabled()),
          ("", ["", "", "", "", ""], True, "（未填策略评估）", True, False, True))
    _ps_dlg.cb_strategy_pool.setCurrentIndex(
        _ps_dlg.cb_strategy_pool.findData("watch"))
    _ps_dlg._strategy_status["T01"].setCurrentIndex(
        _ps_dlg._strategy_status["T01"].findData("pending"))
    _ps_dlg._strategy_note["T01"].setText("客户级证据 0/5 类")
    _ps_dlg._strategy_status["T02"].setCurrentIndex(
        _ps_dlg._strategy_status["T02"].findData("pass"))
    _ps_dlg._strategy_note["T02"].setText("红旗 0")
    _ps_pv = _ps_dlg.ed_strategy_preview.toPlainText()
    _ps_save_blocked = _ps_dlg.save()
    check("策略评估·控件改动未写入时保存被拦截、预览同步",
          (_ps_pv.split("\n")[0], "[T01] 待核 | 客户级证据 0/5 类" in _ps_pv,
           _ps_save_blocked, "尚未写入" in _ps_dlg.lb_hint.text(),
           _a2_store.archive("600519", "2026-09-30") is None),
          ("#策略评估 v1｜期=2026-09-30｜池=观察池", True, False, True, True))
    _ps_ap1 = _ps_dlg._on_strategy_apply()
    _ps_memo1 = _ps_dlg.ed_memo.toPlainText()
    check("策略评估·写入策略块（备注头部/标签/口径挂起/提示）",
          (_ps_ap1, _ps_memo1.startswith("#策略评估 v1｜期=2026-09-30｜池=观察池"),
           "[T01] 待核 | 客户级证据 0/5 类" in _ps_memo1,
           _ps_dlg.tags, _ps_dlg._params_applied, _ps_dlg._period_params_target,
           ("策略块" in _ps_dlg.lb_hint.text()
            and "保存后生效" in _ps_dlg.lb_hint.text()),
           _ps_dlg._strategy_snapshot == _ps_dlg._strategy_widget_key()),
          (True, True, True, ["策略:观察池", "V-真实性"], True, _ps_line, True, True))
    _ps_dlg._param_combos["lev_mode"].setCurrentIndex(
        _ps_dlg._param_combos["lev_mode"].findData("half_median"))
    _ps_ap_blocked = _ps_dlg.save()
    _ps_ap2 = _ps_dlg._on_strategy_apply()
    _ps_saved2 = _ps_dlg.save()
    _ps_det = _a2_store.archive("600519", "2026-09-30")
    _ps_pm_saved = _a2_store.memo_of("2026-09-30")
    check("策略评估·口径改动后须重写入；保存落库（备注块/标签/期级口径）",
          (_ps_ap_blocked, _ps_ap2, _ps_saved2, _ps_det is not None,
           (_ps_det.memo if _ps_det else "").startswith(
               "#策略评估 v1｜期=2026-09-30｜池=观察池\n"
               "[T01] 待核 | 客户级证据 0/5 类\n[T02] 通过 | 红旗 0"),
           (list(_ps_det.tags) if _ps_det else []),
           _ps_pm_saved == _ps_line2, _ps_dlg._params_applied),
          (False, True, True, True, True, ["策略:观察池", "V-真实性"], True, True))
    _ps_dlg.deleteLater()
    _ps_dlg2 = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-09-30", ts_code="600519")
    check("策略评估·编辑态恢复（池别/五项/口径/预览）",
          (_ps_dlg2.cb_strategy_pool.currentData(),
           _ps_dlg2._strategy_status["T01"].currentData(),
           _ps_dlg2._strategy_note["T01"].text(),
           _ps_dlg2._strategy_status["T02"].currentData(),
           _ps_dlg2._collect_strategy_params()["lev_mode"],
           _ps_dlg2.ed_strategy_preview.toPlainText().startswith(
               "#策略评估 v1｜期=2026-09-30｜池=观察池"),
           _ps_dlg2._strategy_snapshot == _ps_dlg2._strategy_widget_key(),
           _ps_dlg2._params_applied),
          ("watch", "pending", "客户级证据 0/5 类", "pass", "half_median",
           True, True, False))
    _ps_dlg2._force_close = True
    _ps_dlg2.reject()
    _ps_dlg2.deleteLater()
    _ps_dlg3 = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-06-30", import_poster=_pi_fake)
    _ps_dlg3.cb_stock.setCurrentIndex(_ps_dlg3.cb_stock.findData("600519"))
    _ps_dlg3.cb_strategy_pool.setCurrentIndex(
        _ps_dlg3.cb_strategy_pool.findData("core"))
    _ps_dlg3._strategy_status["T05"].setCurrentIndex(
        _ps_dlg3._strategy_status["T05"].findData("veto"))
    _ps_ap3 = _ps_dlg3._on_strategy_apply()
    _ps_imp = _ps_dlg3.apply_import(_pi_b3)
    _ps_memo3 = _ps_dlg3.ed_memo.toPlainText()
    check("策略评估·自动导入后策略块仍在头部不被截断",
          (_ps_ap3, _ps_imp.get("memo_written"),
           _ps_memo3.startswith("#策略评估 v1｜期=2026-06-30｜池=核心池"),
           _ps_memo3.count("#策略评估"), "【披露日程】" in _ps_memo3,
           len(_ps_memo3) <= pa_mod.MAX_MEMO, _ps_dlg3.tags),
          (True, True, True, 1, True, True, ["策略:核心池", "V-融资风险"]))
    _a2_store.set_memo("2026-03-31", "期" * 490)
    _ps_dlg4 = pa_dlg_mod.ArchiveDialog(_a2_store, "2026-03-31", import_poster=_pi_fake)
    _ps_dlg4.cb_stock.setCurrentIndex(_ps_dlg4.cb_stock.findData("600519"))
    _ps_dlg4.cb_strategy_pool.setCurrentIndex(
        _ps_dlg4.cb_strategy_pool.findData("watch"))
    _ps_apply_blocked = _ps_dlg4._on_strategy_apply()
    check("策略评估·期级备注超 500 字时拒绝写入口径（不静默截断）",
          (_ps_apply_blocked, "超 500 字" in _ps_dlg4.lb_hint.text(),
           _ps_dlg4.ed_memo.toPlainText(),
           _a2_store.memo_of("2026-03-31") == "期" * 490,
           _ps_dlg4._params_applied),
          (False, True, "", True, False))
    _ps_dlg3.deleteLater()
    _ps_dlg4.deleteLater()
    _a2_store.set_memo("2026-03-31", "")


    # ============ 策略评估·阶段二（数值评估：取数 / median 按需 / 22 项 / 落库 / 回写 / 弹窗 / worker） ============
    import copy as _pe_copy

    import core.period_eval as pe_mod
    import ui.period_eval_worker as pew_mod
    import core.swmap as _pe_swmap_mod

    def _pe_err(fn):
        try:
            fn()
        except pe_mod.PeriodEvalError as exc:
            return str(exc)
        return ""

    _pe_con = sqlite3.connect(_a2_db)
    for _t in ("period_eval_item", "fact_fina_period", "stat_ind_median"):
        _pe_con.execute(f"DELETE FROM {_t}")
    _pe_con.execute("DELETE FROM period_item_log WHERE entity='eval'")
    _pe_con.execute(
        "INSERT OR IGNORE INTO dim_report_period(end_date,kind,fiscal_year,deadline,created_at,note) "
        "VALUES ('2024-12-31','FY',2024,'2025-04-30','','')")
    _pe_con.commit()
    _pe_con.close()

    check("策略评估·阶段二·清单与常量（22 项 P0 5/P1 10/P2 7、can_veto 全 0、is_fy/eval_periods、口径键）",
          (pe_mod.EVAL_VERSION, len(pe_mod.ITEM_SPECS), len(pe_mod.P0_CODES),
           len(pe_mod.P1_CODES), len(pe_mod.P2_CODES),
           sorted({int(s.can_veto) for s in pe_mod.ITEM_SPECS}),
           len(pe_mod.T_TO_ITEM),
           pe_mod.is_fy("2024-12-31"), pe_mod.is_fy("2025-09-30"),
           pe_mod.eval_periods("2024-12-31"),
           pe_mod.median_params_key(ps_mod.DEFAULT_PARAMS),
           pe_mod.params_key_of(ps_mod.DEFAULT_PARAMS) != pe_mod.median_params_key(ps_mod.DEFAULT_PARAMS),
           "fv=v1" in pe_mod.params_key_of(ps_mod.DEFAULT_PARAMS)),
          ("v1", 22, 5, 10, 7, [0], 5, True, False,
           ("2024-12-31", "2023-12-31", "2022-12-31"),
           "ex_fin=1|ex_st=1|rng=0_100|ind=sw_l2", True, True))

    _pe_all_pass = {c: "pass" for c in pe_mod.P0_CODES + pe_mod.P1_CODES}
    _pe_p1_fail = dict(_pe_all_pass, F02_OSPROFIT="fail")
    _pe_p0_pending = dict(_pe_all_pass, T01_TRUTH="pending", Q07_GATE="pending")
    _pe_p0_veto = dict(_pe_all_pass, T03_ATTR="veto")
    check("策略评估·阶段二·derive_pool 四池与闸门顺序（core/watch/insufficient/excluded）",
          (pe_mod.derive_pool(_pe_all_pass), pe_mod.derive_pool(_pe_p1_fail),
           pe_mod.derive_pool(_pe_p0_pending), pe_mod.derive_pool(_pe_p0_veto)),
          (("core", {"closed": True, "gate_fail_at": "", "gate_pending_at": ""}),
           ("watch", {"closed": False, "gate_fail_at": "Gate3 兑现", "gate_pending_at": ""}),
           ("insufficient", {"closed": False, "gate_fail_at": "",
                             "gate_pending_at": "Gate1 真实性"}),
           ("excluded", {"closed": False, "gate_fail_at": "P0 否决", "gate_pending_at": ""})))

    # ---- 假 poster（合成数据：可预测全部 22 项；同时验证 report_type / end_date 过滤）----
    _pe_calls: list[tuple[str, dict, str]] = []

    def _pe_income(end):
        return [
            {"ts_code": "600519.SH", "ann_date": "20250430", "end_date": end, "report_type": "1",
             "total_revenue": 200e8, "revenue": 200e8, "operate_profit": 60e8, "ebit": 62e8,
             "fin_exp_int_exp": 1e8, "oth_income": 5e8, "n_income": 50e8, "n_income_attr_p": 48e8},
            {"ts_code": "600519.SH", "ann_date": "20250429", "end_date": end, "report_type": "6",
             "total_revenue": 1.0, "revenue": 1.0, "n_income": 1.0, "n_income_attr_p": 1.0},
            {"ts_code": "600519.SH", "ann_date": "20251101", "end_date": "20250331",
             "report_type": "1", "total_revenue": 9e8, "revenue": 9e8, "n_income": 9e8},
        ]

    def _pe_balance(end):
        return [
            {"ts_code": "600519.SH", "ann_date": "20250430", "end_date": end, "report_type": "1",
             "total_assets": 300e8, "total_liab": 90e8, "total_hldr_eqy_exc_min_int": 200e8,
             "total_hldr_eqy_inc_min_int": 210e8, "minority_int": 10e8, "money_cap": 80e8,
             "goodwill": 0.0, "intan_assets": 10e8, "cip": 5e8, "fix_assets": 62e8,
             "use_right_assets": 2e8, "inventories": 20e8, "accounts_receiv": 15e8,
             "notes_receiv": 2e8, "oth_receiv": 1e8, "contract_liab": 3e8,
             "acct_payable": 20e8, "notes_payable": 2e8, "adv_receipts": 1e8,
             "st_borr": 10e8, "lt_borr": 5e8, "bond_payable": 0.0, "st_bonds_payable": 0.0,
             "non_cur_liab_due_1y": 0.0, "lease_liab": 1e8},
            {"ts_code": "600519.SH", "ann_date": "20250429", "end_date": end, "report_type": "6",
             "total_assets": 1.0, "total_liab": 1.0, "total_hldr_eqy_exc_min_int": 0.0,
             "minority_int": 0.0, "st_borr": 1.0},
        ]

    def _pe_cash(end):
        return [
            {"ts_code": "600519.SH", "ann_date": "20250430", "end_date": end, "report_type": "1",
             "n_cashflow_act": 55e8, "free_cashflow": 30e8, "c_pay_acq_const_fiolta": 12e8,
             "c_fr_sale_sg": 190e8, "c_recp_borrow": 5e8, "c_prepay_amt_borr": 2e8,
             "c_pay_dist_dpcp_int_exp": 15e8, "decr_inventories": 1e8,
             "incr_oper_payable": 2e8, "decr_oper_payable": 1e8},
        ]

    def _pe_ind(end):
        return [{"ts_code": "600519.SH", "ann_date": "20250430", "end_date": end,
                 "debt_to_assets": 30.0, "ocf_to_or": 27.5, "profit_dedt": 46e8,
                 "interestdebt": 15.2e8, "netdebt": 0.0, "ebit_to_interest": None}]

    def _pe_div(end):
        return [
            {"ts_code": "600519.SH", "end_date": end, "ann_date": "20250601",
             "div_proc": "预案", "cash_div_tax": 3.0, "base_share": 100000.0},
            {"ts_code": "600519.SH", "end_date": end, "ann_date": "20250510",
             "div_proc": "实施", "cash_div_tax": 2.5},
            {"ts_code": "600519.SH", "end_date": end, "ann_date": "20250510",
             "div_proc": "实施", "cash_div_tax": 2.0, "base_share": 100000.0},
            {"ts_code": "600519.SH", "end_date": "20240930", "ann_date": "20241201",
             "div_proc": "实施", "cash_div_tax": 9.9, "base_share": 100000.0},
        ]

    def _pe_bz(end):
        return [
            {"ts_code": "600519.SH", "end_date": end, "bz_item": "境外",
             "bz_sales": 120e8, "bz_cost": 55e8, "bz_profit": 65e8, "curr_type": "CNY"},
            {"ts_code": "600519.SH", "end_date": end, "bz_item": "境内",
             "bz_sales": 80e8, "bz_cost": 50e8, "bz_profit": 30e8, "curr_type": "CNY"},
            {"ts_code": "600519.SH", "end_date": end, "bz_item": "合计",
             "bz_sales": 200e8, "bz_cost": 105e8, "bz_profit": 95e8, "curr_type": "CNY"},
        ]

    def _pe_fake(api, params, fields="", _calls=_pe_calls):
        _calls.append((api, dict(params), fields))
        compact = str(params.get("period") or params.get("end_date") or "")
        end = f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}" if len(compact) >= 8 else compact
        if api == "income":
            return _pe_income(end)
        if api == "balancesheet":
            return _pe_balance(end)
        if api == "cashflow":
            return _pe_cash(end)
        if api == "fina_indicator":
            return _pe_ind(end)
        if api == "dividend":
            return _pe_div(end)
        if api == "fina_mainbz":
            return _pe_bz(end)
        return []

    _pe_fetch = pe_mod.fetch_fina_period(
        "600519", ["2024-12-31", "2023-12-31", "2022-12-31"], poster=_pe_fake,
        now_fn=lambda: "2026-12-22 10:00:00",
    )
    _pe_by_api = {}
    for _api, _params, _flds in _pe_calls:
        _pe_by_api.setdefault(_api, []).append((_params, _flds))
    _pe_inc_params, _pe_inc_fields = _pe_by_api["income"][0]
    _pe_ind_params, _pe_ind_fields = _pe_by_api["fina_indicator"][0]
    _pe_div_params, _pe_div_fields = _pe_by_api["dividend"][0]
    _pe_bz_params, _pe_bz_fields = _pe_by_api["fina_mainbz"][0]
    check("策略评估·阶段二·fetch 请求参数与显式字段（三表 period+report_type=1 / 指标 period / 分红 end_date / 分部仅最近 2 期）",
          (_pe_fetch.requests, len(_pe_by_api["income"]), len(_pe_by_api["fina_mainbz"]),
           _pe_inc_params, "total_revenue" in _pe_inc_fields and "n_income_attr_p" in _pe_inc_fields,
           _pe_ind_params, "debt_to_assets" in _pe_ind_fields,
           _pe_div_params, "base_share" in _pe_div_fields,
           _pe_bz_params, "bz_cost" in _pe_bz_fields,
           _pe_fetch.errors, len(_pe_fetch.fetched_groups), len(_pe_fetch.facts) > 100),
          (17, 3, 2,
           {"ts_code": "600519.SH", "period": "20241231", "report_type": "1"}, True,
           {"ts_code": "600519.SH", "period": "20241231"}, True,
           {"ts_code": "600519.SH", "end_date": "20241231"}, True,
           {"ts_code": "600519.SH", "period": "20241231", "type": "D"}, True,
           {}, 17, True))

    # ---- 取数降级 + 两参 poster 兼容 ----
    import core.period_import as _pe_pi_mod

    def _pe_fake_2arg(api, params):
        if api == "cashflow":
            raise _pe_pi_mod.TushareDenied("无权限")
        if api == "dividend":
            return []
        return _pe_fake(api, params)

    _pe_fetch_deg = pe_mod.fetch_fina_period(
        "600519", ["2024-12-31"], poster=_pe_fake_2arg,
        now_fn=lambda: "2026-12-22 10:00:00",
    )
    _pe_2arg_rows = pe_mod._call_poster(_pe_fake_2arg, "income", {"ts_code": "600519.SH", "period": "20241231"}, fields="x")
    check("策略评估·阶段二·取数降级（无权限/空行记 errors 不中断）+ 两参 poster 兼容",
          (pe_mod._poster_accepts_fields(_pe_fake), pe_mod._poster_accepts_fields(_pe_fake_2arg),
           sorted(_pe_fetch_deg.errors), "income@2024-12-31" in _pe_fetch_deg.errors,
           len(_pe_fetch_deg.facts) > 0, len(_pe_2arg_rows)),
          (True, False,
           ["cashflow@2024-12-31", "dividend@2024-12-31"], False, True, 3))

    _pe_div_rows = _pe_div("2024-12-31")
    _pe_pick = pe_mod._pick_dividend_row(_pe_div_rows, "20241231")
    check("策略评估·阶段二·分红行选取（实施优先 / 有 base_share 优先 / 其它期末行忽略）",
          (_pe_pick.get("cash_div_tax"), _pe_pick.get("base_share"), _pe_pick.get("div_proc")),
          (2.0, 100000.0, "实施"))

    # ---- save_facts / load_facts 往返 ----
    _pe_saved_facts = pe_mod.save_facts(_a2_store, _pe_fetch)
    _pe_book = pe_mod.load_facts(_a2_store, "600519", ["2024-12-31", "2023-12-31", "2022-12-31"])
    _pe_bz_rows = _pe_book["2024-12-31"].get("fina_mainbz") or []
    check("策略评估·阶段二·事实落库与读取往返（三表/指标/分红/分部 bz_item/div_proc 文本）",
          (_pe_saved_facts == len(_pe_fetch.facts),
           _pe_book["2024-12-31"]["income"].get("total_revenue"),
           _pe_book["2024-12-31"]["income"].get("n_income_attr_p"),
           _pe_book["2024-12-31"]["fina_indicator"].get("debt_to_assets"),
           _pe_book["2024-12-31"]["dividend"].get("base_share"),
           _pe_book["2024-12-31"]["dividend"].get("div_proc"),
           len(_pe_bz_rows), sorted(r["bz_item"] for r in _pe_bz_rows),
           _pe_book["2024-12-31"].get("fina_mainbz") is not None
           and len(_pe_book["2022-12-31"].get("fina_mainbz") or [])),
          (True, 200e8, 48e8, 30.0, 100000.0, "实施", 3, ["合计", "境内", "境外"], 0))

    # ---- 行业中位数：按需物化 / 缓存 / 退级 ----
    from core.swmap import SwEntry as _PeEntry

    class _PeSw:
        def __init__(self, entries):
            self._idx = dict(entries)

        def get(self, code):
            return self._idx.get(str(code).strip())

        def members_of(self, l2_code="", l1_code=""):
            l2 = str(l2_code or "").strip()
            l1 = str(l1_code or "").strip()
            if not l2 and not l1:
                return []
            out = []
            for c, e in self._idx.items():
                if l2:
                    if e.l2_code == l2:
                        out.append(c)
                elif e.l1_code == l1:
                    out.append(c)
            return sorted(out)

    _pe_sw_entries = {
        "600519": _PeEntry("340000", "食品饮料", "340500", "白酒Ⅱ", "", "", name="贵州茅台"),
        "600013": _PeEntry("340000", "食品饮料", "340500", "白酒Ⅱ", "", "", name="ST测试"),
        "600014": _PeEntry("480000", "银行", "340500", "白酒Ⅱ", "", "", name="示例银行"),
        "600015": _PeEntry("340000", "食品饮料", "340500", "白酒Ⅱ", "", "", name="超界"),
        "600016": _PeEntry("340000", "食品饮料", "340500", "白酒Ⅱ", "", "", name="空行"),
    }
    _pe_peer_vals = {}
    for _i, _v in enumerate([38, 29, 35, 31, 39, 33, 28, 36, 32, 37, 30, 34], start=1):
        _c = f"6000{_i:02d}"
        _pe_sw_entries[_c] = _PeEntry("340000", "食品饮料", "340500", "白酒Ⅱ", "", "", name=f"同业{_i}")
        _pe_peer_vals[_c] = float(_v)
    _pe_peer_vals["600015"] = 100.0
    _pe_sw = _PeSw(_pe_sw_entries)
    _pe_peer_calls = []

    def _pe_peer_poster(api, params, fields="", _calls=_pe_peer_calls):
        _code = str(params.get("ts_code") or "").split(".")[0]
        _calls.append((api, dict(params), fields))
        if api != "fina_indicator":
            return []
        if _code not in _pe_peer_vals:
            return []
        _p = str(params.get("period") or "")
        _end = f"{_p[:4]}-{_p[4:6]}-{_p[6:8]}"
        return [{"ts_code": params["ts_code"], "ann_date": "20250430", "end_date": _end,
                 "debt_to_assets": _pe_peer_vals[_code]}]

    _pe_med1 = pe_mod.ensure_ind_median(
        _a2_store, "600519", "2024-12-31", ps_mod.DEFAULT_PARAMS,
        poster=_pe_peer_poster, swmap=_pe_sw, now_fn=lambda: "2026-12-22 10:05:00",
    )
    _pe_med2 = pe_mod.ensure_ind_median(
        _a2_store, "600519", "2024-12-31", ps_mod.DEFAULT_PARAMS,
        poster=_pe_peer_poster, swmap=_pe_sw, now_fn=lambda: "2026-12-22 10:06:00",
    )
    check("策略评估·阶段二·median 按需物化（剔 ST/金融/超界/空行；n=12 median=33.5；二次命中缓存零请求）",
          (_pe_med1["ok"], _pe_med1["ind_level"], _pe_med1["ind_code"], _pe_med1["n"],
           _pe_med1["median"], round(_pe_med1["p25"], 4), round(_pe_med1["p75"], 4),
           _pe_med1["requests"], _pe_med1["cached"],
           _pe_med2["ok"], _pe_med2["median"], _pe_med2["requests"], _pe_med2["cached"],
           len(_pe_peer_calls)),
          (True, "sw_l2", "340500", 12, 33.5, 30.75, 36.25, 15, False,
           True, 33.5, 0, True, 15))

    # 二级样本 <10 → 退一级；一级仍 <10 → ok=False
    class _PeSwSmall:
        def __init__(self, l2_codes, l1_codes):
            self._idx = {
                "000002": _PeEntry("340000", "食品饮料", "340600", "小行业", "", "", name="主股"),
            }
            self._vals = {}
            for i, c in enumerate(sorted(l2_codes)):
                self._idx[c] = _PeEntry("340000", "食品饮料", "340600", "小行业", "", "", name="L2")
                self._vals[c] = float(10 + i)
            for i, c in enumerate(sorted(l1_codes)):
                if c not in self._idx:
                    self._idx[c] = _PeEntry("340000", "食品饮料", "340700", "另一行业", "", "", name="L1")
                    self._vals[c] = float(20 + i)

        def get(self, code):
            return self._idx.get(str(code).strip())

        def members_of(self, l2_code="", l1_code=""):
            l2 = str(l2_code or "").strip()
            l1 = str(l1_code or "").strip()
            if not l2 and not l1:
                return []
            out = []
            for c, e in self._idx.items():
                if l2:
                    if e.l2_code == l2:
                        out.append(c)
                elif e.l1_code == l1:
                    out.append(c)
            return sorted(out)

    _pe_small2 = _PeSwSmall(["000003", "000004", "000005"],
                            [f"0001{i:02d}" for i in range(10)])

    def _pe_small_poster(api, params, fields=""):
        _code = str(params.get("ts_code") or "").split(".")[0]
        _v = _pe_small2._vals.get(_code)
        if _v is None or api != "fina_indicator":
            return []
        _p = str(params.get("period") or "")
        return [{"ts_code": params["ts_code"], "ann_date": "20250430",
                 "end_date": f"{_p[:4]}-{_p[4:6]}-{_p[6:8]}", "debt_to_assets": _v}]

    _pe_med_small = pe_mod.ensure_ind_median(
        _a2_store, "000002", "2024-12-31", ps_mod.DEFAULT_PARAMS,
        poster=_pe_small_poster, swmap=_pe_small2, now_fn=lambda: "2026-12-22 10:07:00",
    )
    _pe_small_tiny = _PeSwSmall(["000003", "000004"], ["000101"])
    _pe_med_tiny = pe_mod.ensure_ind_median(
        _a2_store, "000002", "2023-12-31", ps_mod.DEFAULT_PARAMS,
        poster=_pe_small_poster, swmap=_pe_small_tiny, now_fn=lambda: "2026-12-22 10:08:00",
    )
    check("策略评估·阶段二·median 二级 n<10 退一级（fallback_from=sw_l2）；一级仍不足 ok=False",
          (_pe_med_small["ok"], _pe_med_small["ind_level"], _pe_med_small["fallback_from"],
           _pe_med_small["n"], _pe_med_small["median"],
           _pe_med_tiny["ok"], _pe_med_tiny["n"], "样本不足" in _pe_med_tiny["error"]),
          (True, "sw_l1", "sw_l2", 13, 23.0, False, 3, True))

    # ---- SwMap.members_of（真实本地映射表，只读） ----
    _pe_sm = _pe_swmap_mod.SwMap().load()
    _pe_m_l2 = _pe_sm.members_of(l2_code="480300")
    _pe_m_l1 = _pe_sm.members_of(l1_code="480000")
    check("策略评估·阶段二·SwMap.members_of（二级 / 一级 / 空参 / 同时传时二级优先）",
          (_pe_sm.rows > 5000, len(_pe_m_l2) > 0, _pe_m_l2 == sorted(_pe_m_l2),
           _pe_m_l2 == _pe_sm.members_of(l2_code="480300", l1_code="480000"),
           len(_pe_m_l1) >= len(_pe_m_l2),
           all(_pe_sm.get(c).l2_code == "480300" for c in _pe_m_l2),
           all(_pe_sm.get(c).l1_code == "480000" for c in _pe_m_l1),
           _pe_sm.members_of()),
          (True, True, True, True, True, True, True, []))

    # ---- evaluate_stock 端到端（清掉上文 median 测试缓存，走完整"取数+补 median"链路）----
    def _pe_poster_all(api, params, fields=""):
        """主股走 _pe_fake；同行业 peer 走 _pe_peer_poster（含主股自身 30.0 → n=13）。"""
        _c = str(params.get("ts_code") or "").split(".")[0]
        if api == "fina_indicator" and _c != "600519":
            return _pe_peer_poster(api, params, fields)
        return _pe_fake(api, params, fields)

    _pe_con = sqlite3.connect(_a2_db)
    _pe_con.execute("DELETE FROM stat_ind_median")
    _pe_con.commit()
    _pe_con.close()
    _pe_stamp = "2026-12-22 10:10:00"
    _pe_res = pe_mod.evaluate_stock(
        _a2_store, "600519", "2024-12-31", poster=_pe_poster_all, swmap=_pe_sw,
        now_fn=lambda: _pe_stamp,
    )
    _pe_items = pe_mod.load_eval_items(_a2_store, "600519", "2024-12-31")
    _pe_tally = {k: sum(1 for r in _pe_items if r["result"] == k) for k in pe_mod.RESULTS}
    _pe_con = sqlite3.connect(_a2_db)
    _pe_logs1 = _pe_con.execute(
        "SELECT action, summary FROM period_item_log WHERE ts_code='600519' "
        "AND end_date='2024-12-31' AND entity='eval' ORDER BY seq").fetchall()
    _pe_con.close()
    check("策略评估·阶段二·evaluate_stock 端到端（22 项落库 / 池=待核池 / 14 通过 8 待核 / 请求 31 / 留痕 create）",
          (_pe_res["ok"], _pe_res["pool"], _pe_res["pool_label"], _pe_res["saved"],
           len(_pe_items), _pe_tally,
           _pe_res["requests"], _pe_res["median"]["n"], _pe_res["median"]["cached"],
           _pe_res["errors"], _pe_res["gate"]["gate_pending_at"],
           _pe_res["gate"]["closed"],
           [tuple(r) for r in _pe_logs1]),
          (True, "insufficient", "待核池", 22, 22,
           {"pass": 14, "fail": 0, "pending": 8, "na": 0, "veto": 0},
           32, 13, False, {}, "Gate1 真实性", False,
           [("create", "写入策略评估 22 项（池=待核池；通过 14 / 未过 0 / 待核 8 / 不适用 0）")]))

    _pe_byc = {r["item_code"]: r for r in _pe_items}
    check("策略评估·阶段二·P0 五项结果（T01/T02/T04 待核、T03 通过、T05 通过；永不 veto）",
          (_pe_byc["T01_TRUTH"]["result"], _pe_byc["T01_TRUTH"]["value_json"].count('"evidence_count": 0'),
           _pe_byc["T02_SELFLOOP"]["result"], '"SL": 0' in _pe_byc["T02_SELFLOOP"]["value_json"],
           _pe_byc["T03_ATTR"]["result"], _pe_byc["T04_FLOW"]["result"],
           _pe_byc["T05_FINRISK"]["result"],
           '"CASH_ST": 8.0' in _pe_byc["T05_FINRISK"]["value_json"],
           all(r["result"] != "veto" for r in _pe_items)),
          ("pending", 1, "pending", True, "pass", "pending", "pass", True, True))

    check("策略评估·阶段二·P1 十项结果（F01/F02/Q01-Q06 通过、F03/Q07 待核；Q02 含租赁差>5% 由不含租赁互校通过）",
          (_pe_byc["F01_OS40"]["result"], '"os_ratio_FY": 0.6' in _pe_byc["F01_OS40"]["value_json"],
           _pe_byc["F02_OSPROFIT"]["result"], _pe_byc["F03_ASSETEVID"]["result"],
           _pe_byc["Q01_LEV_IND"]["result"],
           '"median": 0.33' in _pe_byc["Q01_LEV_IND"]["value_json"],
           '"n": 13' in _pe_byc["Q01_LEV_IND"]["value_json"],
           _pe_byc["Q02_IB_STRUCT"]["result"],
           '"diff_to_interestdebt": 0.0526' in _pe_byc["Q02_IB_STRUCT"]["value_json"],
           '"diff_ex_lease": 0.0132' in _pe_byc["Q02_IB_STRUCT"]["value_json"],
           _pe_byc["Q03_INT_COVER"]["result"], _pe_byc["Q04_OCF_POS3"]["result"],
           _pe_byc["Q05_OCF_COVER"]["result"], _pe_byc["Q06_FCF3"]["result"],
           _pe_byc["Q07_GATE"]["result"],
           '"F03": null' in _pe_byc["Q07_GATE"]["value_json"]),
          ("pass", True, "pass", "pending", "pass", True, True, "pass", True, True,
           "pass", "pass", "pass", "pass", "pending", True))

    check("策略评估·阶段二·P2 七项结果（O01 通过 payout 41.7% / O02 待核旗标 / O03/O04/O06 通过 / O05/O07 待核）",
          (_pe_byc["O01_DIV"]["result"],
           '"payout": 0.4167' in _pe_byc["O01_DIV"]["value_json"],
           '"streak": 3' in _pe_byc["O01_DIV"]["value_json"],
           _pe_byc["O02_CONC"]["result"],
           '"top_share": 0.6' in _pe_byc["O02_CONC"]["value_json"],
           '"flag": true' in _pe_byc["O02_CONC"]["value_json"],
           _pe_byc["O03_PQ"]["result"], _pe_byc["O04_ORGANIC"]["result"],
           _pe_byc["O05_MODE"]["result"],
           "EXPORT_cand" in _pe_byc["O05_MODE"]["value_json"],
           _pe_byc["O06_STRESS"]["result"], _pe_byc["O07_DEGRADE"]["result"]),
          ("pass", True, True, "pending", True, True, "pass", "pass", "pending", True,
           "pass", "pending"))

    # ---- 二次评估：median 缓存命中（0 请求）+ 留痕 update ----
    _pe_res2 = pe_mod.evaluate_stock(
        _a2_store, "600519", "2024-12-31", poster=_pe_poster_all, swmap=_pe_sw,
        now_fn=lambda: "2026-12-22 10:20:00",
    )
    _pe_con = sqlite3.connect(_a2_db)
    _pe_logs2 = _pe_con.execute(
        "SELECT action, new_value FROM period_item_log WHERE ts_code='600519' "
        "AND end_date='2024-12-31' AND entity='eval' ORDER BY seq").fetchall()
    _pe_con.close()
    check("策略评估·阶段二·二次评估命中 median 缓存（请求 17、cached=True）+ 留痕 create→update",
          (_pe_res2["requests"], _pe_res2["median"]["cached"],
           _pe_res2["saved"], [tuple(r) for r in _pe_logs2],
           _pe_res2["pool"], _pe_items[0]["item_code"]),
          (17, True, 22,
           [("create", "22 项；池=待核池"), ("update", "22 项；池=待核池")],
           "insufficient", "T01_TRUTH"))

    # ---- 非年报期：22 项全 na，不产生池 ----
    _pe_res_nfy = pe_mod.evaluate_from_facts(
        "600519", "2025-09-30", _pe_book, params=ps_mod.DEFAULT_PARAMS,
        median=_pe_med1, evaluated_at=_pe_stamp,
    )
    check("策略评估·阶段二·非年报期 22 项全不适用且不产生池（A10）",
          (len(_pe_res_nfy.items), sorted({r["result"] for r in _pe_res_nfy.items}),
           _pe_res_nfy.pool, "非年报期" in _pe_res_nfy.items[0]["result_reason"],
           all(r["item_code"] == s.code for r, s in zip(_pe_res_nfy.items, pe_mod.ITEM_SPECS)),
           pe_mod.format_eval_summary(_pe_res_nfy.items).splitlines()[0]),
          (22, ["na"], "", True, True,
           "数值评估 · 22 项：通过 0 / 未过 0 / 待核 0 / 不适用 22"))

    # ---- 异常路径：亏损年 / P1 fail → watch / veto 被拒 / 口径切换 / Q05 累计 ----
    _pe_book_loss = _pe_copy.deepcopy(_pe_book)
    _pe_book_loss["2024-12-31"]["income"]["n_income"] = -5e8
    _pe_book_loss["2024-12-31"]["income"]["n_income_attr_p"] = -6e8
    for _p in ("2024-12-31", "2023-12-31", "2022-12-31"):
        _pe_book_loss[_p]["cashflow"]["c_pay_acq_const_fiolta"] = 100e8
    _pe_out_loss = pe_mod.evaluate_from_facts(
        "600519", "2024-12-31", _pe_book_loss, params=ps_mod.DEFAULT_PARAMS,
        median=_pe_med1, evaluated_at=_pe_stamp,
    )
    _pe_loss_byc = _pe_out_loss.by_code()
    check("策略评估·阶段二·亏损年 T03 不适用（A18）/ Q06 未过 → 观察池且闸门 Gate5；全程无 veto",
          (_pe_loss_byc["T03_ATTR"]["result"], "亏损年" in _pe_loss_byc["T03_ATTR"]["result_reason"],
           _pe_loss_byc["Q06_FCF3"]["result"], _pe_out_loss.pool,
           _pe_out_loss.gate["gate_fail_at"],
           any(r["result"] == "veto" for r in _pe_out_loss.items)),
          ("na", True, "fail", "watch", "Gate5 抗风险", False))

    _pe_veto_err = _pe_err(lambda: pe_mod._make_item(
        pe_mod.ITEM_BY_CODE["T03_ATTR"], "veto", "人工确证",
        ts_code="600519", end_date="2024-12-31", params_key="k", evaluated_at=_pe_stamp))
    _pe_bad_val = pe_mod.validate_item_row
    _pe_val_errs = []
    for _row in (
        {"item_code": "T03_ATTR", "result": "veto", "can_veto": 0, "result_reason": "x", "note": ""},
        {"item_code": "T03_ATTR", "result": "bogus", "can_veto": 0, "result_reason": "x", "note": ""},
        {"item_code": "T03_ATTR", "result": "pass", "can_veto": 0, "result_reason": "长" * 201, "note": ""},
        {"item_code": "T03_ATTR", "result": "pass", "can_veto": 0, "result_reason": "x", "note": "长" * 501},
    ):
        _pe_val_errs.append(_pe_err(lambda r=_row: _pe_bad_val(r)))
    check("策略评估·阶段二·veto 禁止自动产出 + validate_item_row 四类拒绝",
          (_pe_veto_err, "不合" in _pe_val_errs[0] or "不允许自动 veto" in _pe_val_errs[0],
           "非法 result" in _pe_val_errs[1], "200" in _pe_val_errs[2], "500" in _pe_val_errs[3]),
          ("T03_ATTR 不允许自动 veto（can_veto=0）", True, True, True, True))

    _pe_out_half = pe_mod.evaluate_from_facts(
        "600519", "2024-12-31", _pe_book,
        params={**ps_mod.DEFAULT_PARAMS, "lev_mode": "half_median"},
        median=_pe_med1, evaluated_at=_pe_stamp,
    )
    check("策略评估·阶段二·Q01 口径切换（lev_mode=half_median：30.0% vs 中位 33.5% → 未过）+ 参数键变化",
          (_pe_out_half.by_code()["Q01_LEV_IND"]["result"], _pe_out_half.pool,
           _pe_out_half.gate["gate_fail_at"],
           _pe_out_half.params_key != _pe_out_loss.params_key,
           "≤0.5×中位数" in _pe_out_half.by_code()["Q01_LEV_IND"]["result_reason"]),
          ("fail", "watch", "Gate5 抗风险", True, True))

    _pe_book_cum = _pe_copy.deepcopy(_pe_book)
    for _p, _ocf in (("2024-12-31", 40e8), ("2023-12-31", 60e8), ("2022-12-31", 55e8)):
        _pe_book_cum[_p]["cashflow"]["n_cashflow_act"] = _ocf
    _pe_q05_y = pe_mod.evaluate_from_facts(
        "600519", "2024-12-31", _pe_book_cum, params=ps_mod.DEFAULT_PARAMS,
        median=_pe_med1, evaluated_at=_pe_stamp,
    ).by_code()["Q05_OCF_COVER"]
    _pe_q05_c = pe_mod.evaluate_from_facts(
        "600519", "2024-12-31", _pe_book_cum,
        params={**ps_mod.DEFAULT_PARAMS, "ocf_cover": "cumulative"},
        median=_pe_med1, evaluated_at=_pe_stamp,
    ).by_code()["Q05_OCF_COVER"]
    check("策略评估·阶段二·Q05 逐年未过 / 累计口径通过（155/135=1.148）",
          (_pe_q05_y["result"], "未过" in _pe_q05_y["result_reason"],
           _pe_q05_c["result"], "累计 COVER 1.03" in _pe_q05_c["result_reason"]),
          ("fail", True, "pass", True))

    _pe_summary = pe_mod.format_eval_summary(
        _pe_items, title="数值评估 · 600519 · 2024-12-31 · 池=待核池")
    _pe_sum_lines = _pe_summary.splitlines()
    check("策略评估·阶段二·format_eval_summary（分组/计数/22 行逐项 + 无否决字样）",
          (_pe_sum_lines[0], "—— P0 否决候选 ——" in _pe_sum_lines,
           "—— P1 硬门槛 ——" in _pe_sum_lines, "—— P2 观察 ——" in _pe_sum_lines,
           "[F01_OS40] 通过 | 海外占比 FY 60.0% / FY-1 60.0%" in _pe_summary,
           any(ln.startswith("[") and "否决" in ln for ln in _pe_sum_lines),
           len([ln for ln in _pe_sum_lines if ln.startswith("[")])),
          ("数值评估 · 600519 · 2024-12-31 · 池=待核池 · 22 项：通过 14 / 未过 0 / 待核 8 / 不适用 0",
           True, True, True, True, False, 22))

    # ---- 回写档案（无档案 → applied False；有档案 → 块/标签/口径；保留正文与要点）----
    _pe_out = _pe_res["outcome"]
    _pe_wb0 = pe_mod.apply_outcome_to_archive(_a2_store, _pe_out, params=_pe_out.params)
    check("策略评估·阶段二·回写无档案返回 applied=False（先建档再回写）",
          (_pe_wb0.get("applied"), "档案不存在" in str(_pe_wb0.get("reason"))),
          (False, True))

    _a2_wipe()
    _a2_store.set_memo("2024-12-31", "")
    _a2_store.save_archive(
        "600519", "2024-12-31", conclusion="ok", tags=["白酒"], memo="正文A", thesis="要点B")
    _pe_wb = pe_mod.apply_outcome_to_archive(_a2_store, _pe_out, params=_pe_out.params)
    _pe_det = _a2_store.archive("600519", "2024-12-31")
    _pe_pm = _a2_store.memo_of("2024-12-31")
    _pe_memo_w = _pe_det.memo if _pe_det else ""
    check("策略评估·阶段二·回写档案（备注块头部 / 策略标签 / 期级口径；保留结论、正文、要点）",
          (_pe_wb.get("applied"), _pe_wb.get("lost"),
           _pe_memo_w.startswith("#策略评估 v1｜期=2024-12-31｜池=待核池"),
           _pe_memo_w.endswith("正文A"), "[T03] 通过 | " in _pe_memo_w,
           "[T05] 通过 | " in _pe_memo_w, "V-真实性" in _pe_wb.get("tags", []),
           "策略:待核池" in _pe_wb.get("tags", []),
           _pe_det.conclusion if _pe_det else "", _pe_det.thesis if _pe_det else "",
           _pe_pm.startswith("【策略评估口径 v1】"), _pe_wb.get("period_params", {}).get("written")),
          (True, 0, True, True, True, True, True, True, "ok", "要点B", True, True))

    # ---- worker 同步执行 / 取消 / 异常 ----
    _pe_wres, _pe_werr, _pe_wprog = [], [], []
    _pe_worker = pew_mod.PeriodEvalWorker(
        _a2_store, "600519", "2024-12-31", poster=_pe_poster_all, swmap=_pe_sw,
    )
    _pe_worker.done.connect(lambda r: _pe_wres.append(r))
    _pe_worker.failed.connect(lambda e: _pe_werr.append(e))
    _pe_worker.progress.connect(lambda p: _pe_wprog.append(p))
    _pe_worker.run()
    _pe_worker_c = pew_mod.PeriodEvalWorker(
        _a2_store, "600519", "2024-12-31", poster=_pe_fake, swmap=_pe_sw)
    _pe_wres_c, _pe_werr_c = [], []
    _pe_worker_c.done.connect(lambda r: _pe_wres_c.append(r))
    _pe_worker_c.failed.connect(lambda e: _pe_werr_c.append(e))
    _pe_worker_c.cancel()
    _pe_worker_c.run()
    _pe_worker_e = pew_mod.PeriodEvalWorker(
        _a2_store, "600519", "2024/13/40", poster=_pe_fake, swmap=_pe_sw)
    _pe_werr_e = []
    _pe_worker_e.failed.connect(lambda e: _pe_werr_e.append(e))
    _pe_worker_e.run()
    check("策略评估·阶段二·worker（同步 done + progress / 取消 E04 / 异常 E03）",
          (len(_pe_wres), _pe_werr, _pe_wres[0]["pool"] if _pe_wres else "",
           len(_pe_wprog) > 0,
           _pe_wres_c, _pe_werr_c[0]["code"] if _pe_werr_c else "",
           "已取消" in (_pe_werr_c[0]["message"] if _pe_werr_c else ""),
           _pe_werr_e[0]["code"] if _pe_werr_e else "",
           "数值评估异常" in (_pe_werr_e[0]["message"] if _pe_werr_e else "")),
          (1, [], "insufficient", True, [], "E04", True, "E03", True))

    # ---- 弹窗：按钮态 / 非年报禁用 / 无股票拦截 / 评估完成填入 / 未写入拦截 / 互斥与取消关闭 ----
    _a2_wipe()
    _pe_dlg = pa_dlg_mod.ArchiveDialog(_a2_store, "2024-12-31", import_poster=_pe_fake)
    _pe_dlg.cb_stock.setCurrentIndex(_pe_dlg.cb_stock.findData("600519"))
    _pe_dlg_nonfy = pa_dlg_mod.ArchiveDialog(_a2_store, "2025-09-30", import_poster=_pe_fake)
    _pe_dlg_nostock = pa_dlg_mod.ArchiveDialog(_a2_store, "2024-12-31", import_poster=_pe_fake)
    _pe_dlg_nostock.cb_stock.setCurrentIndex(-1)
    _pe_dlg_nostock.cb_stock.setEditText("")
    _pe_nostock_click = _pe_dlg_nostock._on_eval_clicked()
    check("策略评估·阶段二·弹窗按钮态（年报期可用 / 非年报禁用并提示 / 未选股票拦截 / 非年报点击拦截）",
          (_pe_dlg.btn_eval.text(), _pe_dlg.btn_eval.isEnabled(),
           _pe_dlg_nonfy.btn_eval.isEnabled(), "年报期" in _pe_dlg_nonfy.btn_eval.toolTip(),
           _pe_dlg_nostock.btn_eval.isEnabled(), _pe_nostock_click,
           "请先选择股票" in _pe_dlg_nostock.lb_hint.text(),
           _pe_dlg_nonfy._on_eval_clicked(),
           "年报期" in _pe_dlg_nonfy.lb_hint.text(),
           _pe_dlg_nonfy.start_eval("600519")),
          ("运行数值评估", True, False, True, True, False, True, False, True, False))

    _pe_dlg._eval_running = True
    _pe_dlg._apply_eval_ui()
    _pe_dlg._apply_import_ui()
    _pe_busy = (_pe_dlg.btn_eval.text(), _pe_dlg.btn_eval.isEnabled(),
                _pe_dlg.btn_import.isEnabled(),
                _pe_dlg.save(), "数值评估" in _pe_dlg.lb_hint.text(),
                _pe_dlg._on_strategy_apply(),
                _pe_dlg._on_import_clicked())
    _pe_dlg.click_cancel = _pe_dlg._on_eval_clicked()
    check("策略评估·阶段二·弹窗运行中三态与互斥（取消评估 / 保存·写入·导入均拦截）",
          _pe_busy, ("取消评估", True, False, False, True, False, False))
    check("策略评估·阶段二·弹窗点击取消置位（取消中… 禁用）",
          (_pe_dlg._eval_cancel_requested, _pe_dlg.click_cancel,
           _pe_dlg.btn_eval.text(), _pe_dlg.btn_eval.isEnabled()),
          (True, False, "取消中…", False))
    _pe_dlg._on_eval_failed({"code": "E04", "message": "已取消数值评估"})
    check("策略评估·阶段二·弹窗取消回执（状态回到运行数值评估 / 提示已取消）",
          (_pe_dlg._eval_running, _pe_dlg._eval_cancel_requested,
           _pe_dlg.btn_eval.text(), _pe_dlg.btn_eval.isEnabled(),
           _pe_dlg.lb_eval_status.text(), "已取消" in _pe_dlg.lb_hint.text()),
          (False, False, "运行数值评估", True, "已取消数值评估", True))

    # 评估完成 → 填入策略控件（未写入 → 保存被拦截）→ 写入 → 保存落库
    _pe_dlg._eval_running = True
    _pe_dlg._on_eval_done(_pe_res)
    _pe_fill_state = (
        _pe_dlg.cb_strategy_pool.currentData(),
        [_pe_dlg._strategy_status[c].currentData() for c, _l in ps_mod.P0_ITEMS],
        all(_pe_dlg._strategy_note[c].text() for c, _l in ps_mod.P0_ITEMS),
        not _pe_dlg.ed_eval_preview.isHidden(),
        _pe_dlg.ed_eval_preview.toPlainText().splitlines()[0],
        _pe_dlg.ed_strategy_preview.toPlainText().splitlines()[0],
        _pe_dlg.lb_eval_status.text(),
    )
    _pe_save_blocked = _pe_dlg.save()
    check("策略评估·阶段二·弹窗评估完成（池别 + P0 五项填入 / 预览显示 / 未写入保存被拦截）",
          _pe_fill_state + (_pe_save_blocked, "尚未写入" in _pe_dlg.lb_hint.text(),
                            _pe_dlg._strategy_snapshot != _pe_dlg._strategy_widget_key()),
          ("insufficient", ["pending", "pending", "pass", "pending", "pass"], True, True,
           "数值评估 · 600519 · 2024-12-31 · 池=待核池 · 22 项：通过 14 / 未过 0 / 待核 8 / 不适用 0",
           "#策略评估 v1｜期=2024-12-31｜池=待核池",
           "数值评估 · 600519 · 2024-12-31 · 池=待核池 · 22 项：通过 14 / 未过 0 / 待核 8 / 不适用 0",
           False, True, True))

    _pe_dlg_apply = _pe_dlg._on_strategy_apply()
    _pe_dlg_saved = _pe_dlg.save()
    _pe_det2 = _a2_store.archive("600519", "2024-12-31")
    _pe_memo2 = _pe_det2.memo if _pe_det2 else ""
    check("策略评估·阶段二·弹窗写入策略块并保存（备注头部池=待核池 / 标签 / 期级口径）",
          (_pe_dlg_apply, _pe_dlg_saved, _pe_memo2.startswith("#策略评估 v1｜期=2024-12-31｜池=待核池"),
           "[T03] 通过 | " in _pe_memo2, _pe_det2 is not None and "策略:待核池" in _pe_det2.tags,
           "V-真实性" in (_pe_det2.tags if _pe_det2 else []),
           _a2_store.memo_of("2024-12-31").startswith("【策略评估口径 v1】")),
          (True, True, True, True, True, True, True))

    # 不勾选填入 → 只显示预览不改控件
    _pe_dlg_no = pa_dlg_mod.ArchiveDialog(_a2_store, "2024-12-31", import_poster=_pe_fake)
    _pe_dlg_no.cb_eval_fill.setChecked(False)
    _pe_dlg_no._eval_running = True
    _pe_dlg_no._on_eval_done(_pe_res)
    check("策略评估·阶段二·弹窗取消勾选填入（只显示结果预览，不改策略控件）",
          (_pe_dlg_no.cb_strategy_pool.currentData(),
           [_pe_dlg_no._strategy_status[c].currentData() for c, _l in ps_mod.P0_ITEMS],
           not _pe_dlg_no.ed_eval_preview.isHidden(),
           _pe_dlg_no.ed_eval_preview.toPlainText().startswith("数值评估"),
           _pe_dlg_no._strategy_snapshot == _pe_dlg_no._strategy_widget_key(),
           _pe_dlg_no.is_dirty()),
          ("", ["", "", "", "", ""], True, True, True, False))

    # 编辑态仍可评估；评估中关闭先取消再关闭
    _pe_dlg_edit = pa_dlg_mod.ArchiveDialog(_a2_store, "2024-12-31", ts_code="600519")
    _pe_edit_ok = (_pe_dlg_edit._edit_mode, _pe_dlg_edit.btn_eval.isEnabled(),
                   _pe_dlg_edit.btn_import.isEnabled())
    _pe_dlg_edit._eval_running = True
    _pe_dlg_edit._eval_worker = None
    _pe_dlg_edit.reject()
    _pe_close_flag = _pe_dlg_edit._close_after_eval
    _pe_dlg_edit._on_eval_failed({"code": "E04", "message": "已取消数值评估"})
    check("策略评估·阶段二·弹窗编辑态可评估（导入仍禁用）+ 评估中关闭先取消、取消完成后关闭",
          _pe_edit_ok + (_pe_close_flag, _pe_dlg_edit._close_after_eval,
                         _pe_dlg_edit._force_close, _pe_dlg_edit.result() == 0),
          (True, True, False, True, False, True, True))

    for _d in (_pe_dlg, _pe_dlg_nonfy, _pe_dlg_nostock, _pe_dlg_no, _pe_dlg_edit):
        _d.deleteLater()

    # 清理阶段二夹具（评估表 + 2024 档案），避免影响后续段
    _pe_con = sqlite3.connect(_a2_db)
    for _t in ("period_eval_item", "fact_fina_period", "stat_ind_median"):
        _pe_con.execute(f"DELETE FROM {_t}")
    _pe_con.execute("DELETE FROM period_item_log WHERE entity='eval'")
    _pe_con.execute("DELETE FROM period_memo WHERE end_date IN ('2024-12-31','2025-09-30')")
    _pe_con.execute("DELETE FROM dim_report_period WHERE end_date='2024-12-31'")
    _pe_con.commit()
    _pe_con.close()
    _a2_wipe()

    # ==== 11.14) 右键「查看行情（百度股市通）」：共享模块 + 五页接入（docs/49）====
    _sq = stock_quote_mod
    check("行情·菜单文案", _sq.MENU_TEXT, "查看行情（百度股市通）")
    check("行情·代码规范化（6 位 / .SH / 小写后缀 / 前缀 / 首尾空白 / .BJ）",
          tuple(_sq.normalize_stock_code(x) for x in (
              "600276", "600276.SH", "600276.sh", "sh600519", "SH600519",
              "  000001.sz ", "920097.BJ")),
          ("600276", "600276", "600276", "600519", "600519", "000001", "920097"))
    check("行情·非法代码规范为空串（空 / 字母 / 位数不对 / 混字母 / None / 未知后缀）",
          tuple(_sq.normalize_stock_code(x) for x in (
              "", "   ", "abc", "12345", "6002760", "60027a", None, "600276.XX")),
          ("", "", "", "", "", "", "", ""))
    check("行情·URL 带 name 双重编码（与用户样例逐字一致）",
          _sq.stock_quote_url("600276", "恒瑞医药"),
          "https://finance.baidu.com/stock/ab-600276"
          "?name=%25E6%2581%2592%25E7%2591%259E%25E5%258C%25BB%25E8%258D%25AF")
    check("行情·URL 不带 name / 带后缀代码 / 北交所 / name 空白",
          (_sq.stock_quote_url("600276"), _sq.stock_quote_url("600276.SH"),
           _sq.stock_quote_url("920097"), _sq.stock_quote_url("600276", "   ")),
          ("https://finance.baidu.com/stock/ab-600276",
           "https://finance.baidu.com/stock/ab-600276",
           "https://finance.baidu.com/stock/ab-920097",
           "https://finance.baidu.com/stock/ab-600276"))
    check("行情·非法代码 URL 为空串", _sq.stock_quote_url("abc", "恒瑞医药"), "")

    # open_stock_quote：替换模块级 QDesktopServices（绝不真的拉浏览器 / 发请求）
    _sq_calls: list[str] = []
    _sq_ret = [True]

    class _SqFakeDesktop:
        @staticmethod
        def openUrl(url):  # noqa: N802 —— 仿 QDesktopServices 签名
            _sq_calls.append(url.toString())
            return _sq_ret[0]

    _sq_desktop_orig = _sq.QDesktopServices
    _sq.QDesktopServices = _SqFakeDesktop
    try:
        _sq_ret[0] = True
        _sq_open_name = _sq.open_stock_quote("600276", "恒瑞医药")
        _sq_open_plain = _sq.open_stock_quote("000001.SZ")
        _sq_calls_before_bad = len(_sq_calls)
        _sq_open_bad = _sq.open_stock_quote("abc", "恒瑞医药")
        _sq_bad_added = len(_sq_calls) - _sq_calls_before_bad
        _sq_calls_ok = list(_sq_calls)
        _sq_ret[0] = False
        _sq_open_fail = _sq.open_stock_quote("920097.BJ", "泓毅股份")
        _sq_calls_all = list(_sq_calls)
    finally:
        _sq.QDesktopServices = _sq_desktop_orig
    check("行情·打开成功文案（带 name / 不带 name）",
          (_sq_open_name, _sq_open_plain),
          ((True, "已打开行情页：600276 恒瑞医药"),
           (True, "已打开行情页：000001")))
    check("行情·实际打开 URL 一律不带 name（.SZ 后缀规范化）",
          _sq_calls_ok,
          ["https://finance.baidu.com/stock/ab-600276",
           "https://finance.baidu.com/stock/ab-000001"])
    check("行情·非法代码不碰浏览器且返回失败",
          (_sq_open_bad[0], _sq_open_bad[1].startswith("无效的股票代码："), _sq_bad_added),
          (False, True, 0))
    check("行情·openUrl 返回 False → 失败文案",
          (_sq_open_fail, _sq_calls_all[-1]),
          ((False, "无法调用默认浏览器打开行情页"),
           "https://finance.baidu.com/stock/ab-920097"))

    _sq_menu = QMenu()
    _sq_act = _sq.add_quote_action(_sq_menu, "600276.SH", "恒瑞医药")
    check("行情·菜单项文案 / 仅 1 项 / statusTip 带目标 URL",
          (_sq_act is not None, [a.text() for a in _sq_menu.actions()],
           "ab-600276" in _sq_act.statusTip() if _sq_act is not None else False),
          (True, [_sq.MENU_TEXT], True))
    _sq_menu_bad = QMenu()
    check("行情·非法代码不加菜单项并返回 None",
          (_sq.add_quote_action(_sq_menu_bad, "abc"), len(_sq_menu_bad.actions())),
          (None, 0))

    # 行访问器：TsModel / RatingModel 补 row_at（与 HolderModel / Top10Model 同款）
    from ui.rating_page import RatingModel as _SqRatingModel  # noqa: E402
    _sq_tsm = ts_page_mod.TsModel()
    _sq_tsm.set_rows([TsRow(code="600519", name="贵州茅台")])
    _sq_rmm = _SqRatingModel()
    _sq_rmm.set_rows([RankRow("600519", "贵州茅台", "SH", 8.0, 7, 5, 7, 6, 9, "559",
                              "食品饮料", "340000")])
    check("行情·每日指标 / 评分模型补 row_at（越界返回 None）",
          ((_sq_tsm.row_at(0).code, _sq_tsm.row_at(0).name, _sq_tsm.row_at(1)),
           (_sq_rmm.row_at(0).code, _sq_rmm.row_at(0).name, _sq_rmm.row_at(-1))),
          (("600519", "贵州茅台", None), ("600519", "贵州茅台", None)))

    # 十大股东页：_quote_target 三视角（不调 QMenu.exec 模态阻塞）
    _sq_t10 = top10_page_mod.Top10Page(store=top10_mod.Top10Store(_tmp("selfcheck_sq_t10.db")))
    _sq_t10.model.set_rows([object()])
    _sq_t10._view = "stock"
    _sq_t10._ts_code = "600519.SH"
    _sq_t10_stock = _sq_t10._quote_target(_sq_t10.model.index(0, 0))
    _sq_t10.model.set_rows([top10_page_mod.PeriodBoardRow(
        ts_code="600276.SH", stock_code="600276", stock_name="恒瑞医药")])
    _sq_t10._view = "multi"
    _sq_t10_multi = _sq_t10._quote_target(_sq_t10.model.index(0, 0))
    _sq_t10._view = "cross"
    _sq_t10_cross = _sq_t10._quote_target(_sq_t10.model.index(0, 0))
    _sq_t10_bad = _sq_t10._quote_target(_sq_t10.model.index(99, 0))
    check("行情·十大股东页右键目标（单股 / 多股 / 跨股不弹 / 越界行）",
          (_sq_t10_stock, _sq_t10_multi, _sq_t10_cross, _sq_t10_bad),
          (("600519", "贵州茅台"), ("600276", "恒瑞医药"), ("", ""), ("", "")))
    check("行情·十大股东页右键策略（不改双击/激活链路）",
          (_sq_t10.table.contextMenuPolicy(),
           hasattr(_sq_t10, "_on_table_activated"),
           hasattr(_sq_t10, "_on_table_double_clicked")),
          (Qt.CustomContextMenu, True, True))
    _sq_t10.deleteLater()

    # 股票筛选页：右键策略 / tooltip / 空表右键安全返回（不弹模态菜单）
    import ui.screen_page as _sq_sp  # noqa: E402
    _sq_probe_orig = _sq_sp.ScreenPage._probe_data_end
    _sq_sp.ScreenPage._probe_data_end = lambda self: None
    try:
        _sq_spage = _sq_sp.ScreenPage()
    finally:
        _sq_sp.ScreenPage._probe_data_end = _sq_probe_orig
    _sq_spage._on_context_menu(QPoint(-5, -5))
    check("行情·筛选页右键策略 + tooltip 含「右键查看行情」+ 空表右键安全返回",
          (_sq_spage.table.contextMenuPolicy(),
           "右键查看行情" in _sq_spage.table.toolTip(), True),
          (Qt.CustomContextMenu, True, True))
    _sq_spage.deleteLater()
    app.processEvents()


    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_old + ext):
            os.remove(tmp_old + ext)

    for base in (tmp_qs, tmp_ui):
        for ext in ("", "-wal", "-shm"):
            if os.path.exists(base + ext):
                os.remove(base + ext)
    if os.path.exists(out_csv):
        os.remove(out_csv)

    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmpdb + ext):
            os.remove(tmpdb + ext)
    shutil.rmtree(logtmp, ignore_errors=True)

    print("\n结果：", "全部通过 ✅" if not failures else f"失败 {failures} ❌")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

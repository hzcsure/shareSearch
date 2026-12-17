"""离线自检：不依赖外网，验证后置筛选（覆盖式）/排序/分页/导出逻辑。

运行： python scripts/selfcheck.py

覆盖式的核心不变量：结果 == 快照 × 面板上当前全部条件，
因此「改回条件必须放宽」是本文件最关键的一组断言。
"""
from __future__ import annotations

import atexit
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
    QFileDialog,
    QLabel,
    QMessageBox,
    QSizePolicy,
)

import core.store as store_mod  # noqa: E402
import core.basic as basic_mod  # noqa: E402
import core.daily as daily_mod  # noqa: E402
import core.quote_store as quote_store_mod  # noqa: E402
import ui.daily_page as daily_page_mod  # noqa: E402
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

    tmp_inc = _tmp("selfcheck_incr.db")
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(tmp_inc + ext):
            os.remove(tmp_inc + ext)
    sinc = store_mod.RatingStore(tmp_inc)
    sinc.ensure_schema()
    _prev_inc_inst = store_mod._INSTANCE
    store_mod._INSTANCE = sinc          # worker 里 get_store() 必须拿到这个临时库
    daily_page_mod.DailyClient = _EmptyIncrClient
    try:
        iworker = daily_page_mod.BatchIngestWorker(days=["2026-12-11"],
                                                   mode="incremental")
        ibox: list[dict] = []
        iworker.done.connect(ibox.append)
        iworker.run()
    finally:
        daily_page_mod.DailyClient = real_dclient
        store_mod._INSTANCE = _prev_inc_inst
    iinfo = ibox[0]
    check("增量入库·0 行记「未就绪」且不算失败",
          (iinfo["mode"], iinfo["not_ready"], iinfo["failed"], iinfo["filled"]),
          ("incremental", ["2026-12-11"], [], []))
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

    # 多页路由：侧栏六项各自惰性构造，状态栏「当前操作」跟着走
    check("操作项数量", win.op_list.count(), 6)
    check("操作项顺序", [win.op_list.item(i).data(Qt.UserRole)
                        for i in range(win.op_list.count())],
          ["rating", "swlive", "swquote", "screen", "tsdaily", "daily"])
    check("第二项名称", win.op_list.item(1).text(), "申万行业实时行情")
    check("第三项名称", win.op_list.item(2).text(), "全市场实时行情")
    check("第三项副标题", win.op_list.item(2).toolTip(), "5581 只 A 股 · 关键词 + 六维筛选 · 快照落库")
    check("第四项名称", win.op_list.item(3).text(), "股票筛选")
    check("第五项名称", win.op_list.item(4).text(), "每日指标")
    check("第六项名称", win.op_list.item(5).text(), "历史日线")
    check("第六项副标题", win.op_list.item(5).toolTip(), "单股时间序列 · 前复权 · 逐日全市场入库")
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
    win.op_list.setCurrentRow(3)
    app.processEvents()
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
    win.op_list.setCurrentRow(4)
    app.processEvents()
    check("切到每日指标页", win.stack.currentWidget() is win._pages.get("tsdaily"), True)
    check("切页后状态栏动作名", win.status.op.text(), "当前操作：每日指标")
    check("切页后状态栏为主页空态", win.status.snap.text(), "无交易日")
    win.op_list.setCurrentRow(5)
    app.processEvents()
    check("切到历史日线页", win.stack.currentWidget() is win._pages.get("daily"), True)
    check("日线页动作名", win.status.op.text(), "当前操作：历史日线")
    check("日线页空态状态栏", win.status.snap.text(), "无日线")
    win.op_list.setCurrentRow(0)
    app.processEvents()
    check("切回诊股评分页", win.stack.currentWidget() is win._pages.get("rating"), True)
    tpage.deleteLater()
    win._pages["daily"].deleteLater()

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

    _srating.deleteLater()
    _spanel.deleteLater()
    _spanel2.deleteLater()
    _spanel3.deleteLater()
    _p3.deleteLater()
    _p4.deleteLater()
    _p5.deleteLater()
    shutil.rmtree(_sdir, ignore_errors=True)
    shutil.rmtree(_sdir2, ignore_errors=True)
    shutil.rmtree(_sbad, ignore_errors=True)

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

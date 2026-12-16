"""操作项注册表：左侧列表由此渲染，新增操作项只需在此登记。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from PySide6.QtWidgets import QWidget


@dataclass(frozen=True)
class Operation:
    op_id: str
    title: str
    subtitle: str
    factory: Callable[[], QWidget]


def get_operations() -> list[Operation]:
    # 延迟导入，避免启动时加载全部页面
    from ui.daily_page import DailyPage
    from ui.rating_page import RatingPage
    from ui.screen_page import ScreenPage
    from ui.swlive_page import SwLivePage
    from ui.swquote_page import SwQuotePage
    from ui.tsdaily_page import TsDailyPage

    return [
        Operation(
            op_id="rating",
            title="诊股评分",
            subtitle="A 股综合评分榜单",
            factory=RatingPage,
        ),
        # 排在「诊股评分」之后而不是首位：首位是启动默认页，而本页按需求
        # **不做自动刷新**（手动刷新是唯一入口），放首位会让每次启动都停在
        # 一个空表上。放在第二位既显眼，又不改变既有用户的落地页。
        Operation(
            op_id="swlive",
            title="申万行业实时行情",
            subtitle="31 一级 · 131 二级 · 336 三级 · 逐级下钻到个股",
            factory=SwLivePage,
        ),
        # 与 swlive 并列但排在它之后：swlive 看「板块强弱」（31/131/336 个聚合行，
        # 逐级下钻），本页看「个股筛选」（5581 只明细行 + 六维条件组合）。两者回答
        # 不同问题，副标题必须把分工写明，否则用户会以为是同一个页面的两个名字（docs/18 R3）。
        Operation(
            op_id="swquote",
            title="全市场实时行情",
            subtitle="5581 只 A 股 · 关键词 + 六维筛选 · 快照落库",
            factory=SwQuotePage,
        ),
        # 与 swquote 相邻但回答不同问题：swquote 筛「此刻的横截面」，本页筛
        # 「一段时间里的形态」（证据是历史日线，不是快照）。副标题必须把
        # 「历史证据 / 可选实时」写出来，否则会被当成行情页的另一个入口。
        Operation(
            op_id="screen",
            title="股票筛选",
            subtitle="历史日线形态 · 最近 M 天突破 N 日新高/新低 · 可选叠加实时",
            factory=ScreenPage,
        ),
        Operation(
            op_id="tsdaily",
            title="每日指标",
            subtitle="Tushare 每日基础指标 · 申万归属 · 市值分档",
            factory=TsDailyPage,
        ),
        Operation(
            op_id="daily",
            title="历史日线",
            subtitle="单股时间序列 · 前复权 · 逐日全市场入库",
            factory=DailyPage,
        ),
    ]

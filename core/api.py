"""百度财经数据接口封装（仅 A 股）。

实测要点（2026-11-03）：
- Accept 头必需：application/vnd.finance-web.v1+json
- ResultCode==0 但 Result 可能为 null（限流特征），需重试
- 分页 offset = pn * rn，rn 上限 3000
- A 股榜单总量 5224，两次请求（pn=0/1, rn=3000）即可全量且无重叠
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import requests

from core.applog import get_logger

log = get_logger("api")

BASE = "https://finance.pae.baidu.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
HEADERS = {
    "Accept": "application/vnd.finance-web.v1+json",
    "Referer": "https://finance.baidu.com/",
    "User-Agent": UA,
}

# 榜单列定义（顺序与接口 body 索引一致）
COLUMNS: list[tuple[str, str]] = [
    ("stockCode", "代码"),
    ("stockName", "名称"),
    ("stockExchange", "交易所"),
    ("avgScore", "综合评分"),
    ("techScore", "价格动量"),
    ("analystScore", "收益预测"),
    ("fundScore", "财务分析"),
    ("rvScore", "相对估值"),
    ("riskScore", "风险分析"),
    ("goUp", "上升"),
    ("firstIndustryName", "一级行业"),
    ("secondIndustryName", "二级行业"),
]
# 说明：产品形态固定为 A 股，市场不是数据维度而是接口常量（请求参数 market=ab），
# 因此不进入列定义、数据模型与导出表。
COL_KEYS = [c[0] for c in COLUMNS]


class ApiError(RuntimeError):
    pass


@dataclass
class RankRow:
    code: str
    name: str
    exchange: str
    avg_score: float | None
    tech: float | None
    analyst: float | None
    fund: float | None
    rv: float | None
    risk: float | None
    go_up: str
    industry: str
    industry_code: str
    # 申万二级：由 core.swmap 在取数后回填，接口本身不返回；未命中映射时为空串
    l2_name: str = ""
    # 二级分类码（申万 6 位码）。落库按码存，不按名（二级存在重名，名不足以唯一定位）
    l2_code: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "stockCode": self.code,
            "stockName": self.name,
            "stockExchange": self.exchange,
            "avgScore": self.avg_score,
            "techScore": self.tech,
            "analystScore": self.analyst,
            "fundScore": self.fund,
            "rvScore": self.rv,
            "riskScore": self.risk,
            "goUp": self.go_up,
            "firstIndustryName": self.industry,
            "secondIndustryName": self.l2_name,
        }


def _num(raw: Any) -> float | None:
    """'--' / 空 → None；数字 → float。缺失值不参与排序与均值。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s == "--":
        return None
    try:
        return float(s)
    except ValueError:
        return None


class BaiduRatingClient:
    def __init__(self, timeout: float = 20.0, retries: int = 3) -> None:
        self.timeout = timeout
        self.retries = retries
        self.session = requests.Session()
        self.session.headers.update(HEADERS)

    # ---------- 底层 ----------
    def _get(self, path: str, params: dict[str, Any]) -> Any:
        last_err = "未知错误"
        for attempt in range(self.retries):
            t0 = time.perf_counter()
            try:
                resp = self.session.get(BASE + path, params=params, timeout=self.timeout)
                resp.raise_for_status()
                payload = resp.json()
            except Exception as exc:  # 网络/解析
                last_err = f"请求失败：{exc}"
                log.warning(
                    "请求异常 %s 第 %s/%s 次 · %.2fs · %s",
                    path, attempt + 1, self.retries, time.perf_counter() - t0, exc,
                )
                time.sleep(1.0 * (attempt + 1))
                continue

            cost = time.perf_counter() - t0
            # DEBUG 才记每次请求明细：平时不产生噪音，排查网络时临时开
            log.debug("请求 %s · %s · %.2fs", path, params, cost)

            if payload.get("ResultCode") != 0:
                last_err = f"接口返回码 {payload.get('ResultCode')}"
                log.warning(
                    "返回码异常 %s · ResultCode=%s · 第 %s/%s 次",
                    path, payload.get("ResultCode"), attempt + 1, self.retries,
                )
                time.sleep(0.8)
                continue

            result = payload.get("Result")
            if result is None:  # 限流特征：ResultCode=0 但 Result=null
                last_err = "数据源返回空（疑似限流）"
                log.warning(
                    "返回空结果 %s · 疑似限流 · 第 %s/%s 次 · %.2fs",
                    path, attempt + 1, self.retries, cost,
                )
                time.sleep(1.2 * (attempt + 1))
                continue
            return result

        log.error("请求最终失败 %s · %s（已重试 %s 次）", path, last_err, self.retries)
        raise ApiError(f"{last_err}（已重试 {self.retries} 次）")

    # ---------- 行业 ----------
    def industry_tree(self) -> list[dict[str, Any]]:
        """返回 [{code,name,list:[{code,name}]}]，首项为"全部"。"""
        result = self._get("/vapi/v1/getindustrylist", {"market": "ab"})
        if not isinstance(result, list):
            log.error("行业树结构异常 · 类型=%s", type(result).__name__)
            raise ApiError("行业树结构异常")
        l2 = sum(len(n.get("list") or []) for n in result if isinstance(n, dict))
        log.info("行业树加载完成 · 一级 %s 个 · 二级 %s 个", len(result), l2)
        return result

    # ---------- 榜单 ----------
    def _rank_page(
        self,
        pn: int,
        rn: int,
        sort_key: str,
        sort_type: str,
        first_industry: str = "",
        second_industry: str = "",
    ) -> list[list[Any]]:
        params: dict[str, Any] = {
            "product": "analysis",
            "isNew": 1,
            "market": "ab",
            "pn": pn,
            "rn": rn,
            "sortKey": sort_key,
            "sortType": sort_type,
        }
        # 注意：不要传 style=tablelist，该参数会改变 Result 结构（body 不在预期位置）
        if first_industry:
            params["firstIndustry"] = first_industry
        if second_industry:
            params["secondIndustry"] = second_industry
        result = self._get("/vapi/v1/analysisrank", params)
        body = (result or {}).get("body") or []
        return body

    def fetch_all(
        self,
        page_size: int = 2000,
        first_industry: str = "",
        second_industry: str = "",
        on_progress=None,
    ) -> list[RankRow]:
        """拉取 A 股榜单；无行业过滤时全量 5224 条（3 次请求，实测约 8.4s）。

        服务端排序对 '--' 处理异常，故统一按 stockCode 升序取数，排序交由调用方本地完成。
        page_size 实测：2000 稳定；3000 易触发空响应（Result:null），不必冒险。
        """
        rows: list[RankRow] = []
        seen: set[str] = set()
        pn = 0
        pages = 0
        skipped = 0
        t_start = time.perf_counter()
        while True:
            if on_progress:
                on_progress(f"正在获取第 {pn + 1} 批（每批 {page_size} 条）…")
            body = self._rank_page(pn, page_size, "stockCode", "asc", first_industry, second_industry)
            pages += 1
            if not body:
                log.debug("第 %s 页为空，取数结束", pn + 1)
                break
            for item in body:
                if len(item) < 13:
                    skipped += 1
                    continue
                code = str(item[0])
                if code in seen:
                    skipped += 1
                    continue
                seen.add(code)
                rows.append(
                    RankRow(
                        code=code,
                        name=str(item[1]),
                        exchange=str(item[2]),
                        avg_score=_num(item[4]),
                        tech=_num(item[5]),
                        analyst=_num(item[6]),
                        fund=_num(item[7]),
                        rv=_num(item[8]),
                        risk=_num(item[9]),
                        go_up=str(item[3]),
                        industry=str(item[10]),
                        industry_code=str(item[11]),
                    )
                )
            if len(body) < page_size:  # 最后一页
                break
            pn += 1
            if pn > 9:  # 安全阀
                log.warning("翻页超过安全阀 pn>9，提前停止")
                break
        if not rows:
            log.error(
                "未获取到任何数据 · 行业=%s/%s · %s 页",
                first_industry or "全部", second_industry or "全部", pages,
            )
            raise ApiError("未获取到任何数据")
        log.info(
            "拉取完成 · %s 只 · %s 页 · 跳过 %s 条 · %.1fs · 行业=%s/%s",
            len(rows), pages, skipped, time.perf_counter() - t_start,
            first_industry or "全部", second_industry or "全部",
        )
        return rows

    # ---------- 个股详情（预留） ----------
    def stock_detail(self, code: str) -> dict[str, Any]:
        result = self._get("/vapi/v1/analysis", {"code": code, "market": "ab"})
        return result or {}

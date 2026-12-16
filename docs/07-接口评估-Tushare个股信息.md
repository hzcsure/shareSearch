# 接口评估：Tushare 个股信息类接口

评估对象：Tushare Pro 中与"个股信息"相关的 30 余个接口
评估目的：判断哪些能接入"诊股工作台"，为榜单增加筛选维度 / 校验字段
评估方式：**全部结论来自实际调用**（2026-11-16 15:20–16:00，`trade_date=20261116`，`prev=20261113`）。
文档门槛（需多少积分）**未逐条核对**，本 token 的实际权限以 `40203` 报错为准。

---

## 1. 结论

**能接，但只接"一次拿全市场"的那一类。逐股接口在 5225 只的量级上不可用。**

| 分层 | 接口 | 判断 |
|---|---|---|
| P0 日更（3 个请求 ≈ 6s） | `daily_basic` + `moneyflow` + `suspend_d` | **建议接**：市值 / PE / PB / 换手率 / 量比 / 主力净流入 / 停牌标记，全是可排序可筛选的数值 |
| P1 事件（按日/按区间） | `stk_holdertrade` / `dividend` / `disclosure_date` / `stk_limit` | 建议接：增减持、分红、财报披露日、涨跌停价 |
| P2 季度 | `stk_holdernumber` / `top10_floatholders` / `report_rc` | 可接，但季度刷新 + 翻页成本要先算清 |
| 静态维表 | `stock_basic` / `stock_company` | 可接，一周刷一次；**行业字段不用**（D17 已定申万为准） |
| 逐股才给 | `fina_indicator` / `income` / `fina_mainbz` / `stk_managers` / `pledge_stat` | **不接**（5225 次调用 ≈ 26 分钟起），仅可做"选中个股按需下钻" |
| 无权限 | vip 系列、`anns_d`、`stk_surv`、`irm_qa_*`、`ths_hot`、`dc_hot`、`cyq_perf`、`limit_list_d`、`stk_factor*`、`rt_k`、`bak_basic`、`stock_st` | **接不了**，本 token 返回 40203 |
| 有权限但不可用 | `stk_mins` | 频率 **1 次/分钟**（实测报错原文），无法进界面 |

一句话：**日更三个接口就能把榜单从"6 个评分"扩到"评分 + 估值 + 资金 + 停牌"，增量 6 秒、零新增映射。**

> 2026-11-16 已落地 `daily_basic`（独立「每日指标」页），字段级评估与实施复评见 `docs/08`；`moneyflow` / `suspend_d` 仍未接。

---

## 2. 为什么"全市场一次"是硬门槛

| 方式 | 调用次数 | 耗时下界 | 结论 |
|---|---|---|---|
| 逐股（`fina_indicator` / `stk_managers` / `pledge_stat`） | 5225 | 单次实测 1.6–1.9s；受 200 次/分钟限流 → **≥26 分钟** | 不可日更 |
| 全市场按日（`daily_basic` / `moneyflow`） | 1 | 实测 2.0–2.1s | 可行 |
| 全市场按报告期（`stk_holdernumber`） | 1 | 实测 2.0s / 5500 行 | 可行 |
| 全市场按报告期但超行上限（`top10_holders`） | ≥9 | 单次 6000 行封顶，`offset` 可翻页（实测第 1/2/3 页 ts_code 不重叠） | 季度可行、日更不行 |

复现：`_call(token, "fina_indicator", {"period": "20260930"})` → `必填参数, ts_code`。
即**财报三表在本档位只能按股票取**，全市场版是 `*_vip`，本 token 无权限。

---

## 3. 权限与实测矩阵

### 3.1 可用（本 token 实测通过）

| 接口 | 粒度 | 实测行数 | 耗时 | 关键字段 | 用途 |
|---|---|---|---|---|---|
| `stock_basic` | 全市场 | 5579 | 1.8s | ts_code/symbol/name/area/market/list_date/act_name | 维表；`industry` 是通用行业，**不用** |
| `stock_company` | 全市场 | 6362 | 3.3s | chairman/manager/secretary/employees/reg_capital/main_business/website | 公司概况（含已退市） |
| `daily_basic` | 按日 | 5572 | 1.9s | total_mv/circ_mv/pe/pe_ttm/pb/ps/turnover_rate/volume_ratio/dv_ttm/total_share/float_share | **主力字段来源**（专项见 `docs/08`） |
| `daily` | 按日 | 5572 | 2.0s | open/high/low/close/pre_close/pct_chg/vol/amount | 与百度「上升」列互证 |
| `moneyflow` | 按日 | 5579 | 2.1s | 20 字段：buy_elg/lg/md/sm_amount、net_mf_amount/vol | 主力资金筛选 |
| `stk_limit` | 按日 | 5656 | 1.7s | up_limit/down_limit | 判是否触及涨跌停 |
| `suspend_d` | 按日 | 9（当日） | 1.7s | suspend_type（S=停牌，R=复牌） | 停牌标记 |
| `adj_factor` | 按日 | 5584 | 1.9s | adj_factor | 多日回看才需要 |
| `disclosure_date` | 按报告期 | 5587 | 1.8s | pre_date/actual_date | 财报披露日历 |
| `stk_holdernumber` | 按报告期 | 5500 | 2.0s | holder_num | 股东户数（筹码集中度） |
| `stk_holdertrade` | 按区间 | 625 | 1.8s | in_de/change_vol/change_ratio/avg_price | 增减持事件 |
| `dividend` | 按公告日 / 逐股 | 21 / 89 | 2.1s | div_proc/cash_div_tax/ex_date | 分红事件 |
| `top10_holders` / `top10_floatholders` | 按报告期 | 6000/页 | 2.2s | hold_ratio/hold_change/holder_type | 股东结构（需翻页） |
| `report_rc` | 按日 | 5000（恒定，疑封顶） | 2.0s | eps/pe/np/op_rt/org_name/author_name | 卖方一致预期，可校验百度「收益预测」 |
| `share_float` | 按日 | 6000（疑封顶） | 3.8s | float_date/float_ratio/float_share | 解禁 |
| `repurchase` | 按区间 | 576 | 1.7s | proc/vol/amount/high_limit | 回购 |
| `namechange` | 全量 | 10000 + 4266（offset 翻页） | 1.9s | name/change_reason/start_date | ST/改名历史 |
| `pledge_stat` | 逐股 | 616（单只） | 1.7s | pledge_ratio | 质押率（只能按需） |
| `stk_managers` | 逐股 | 147（单只） | 1.9s | name/title/begin_date | 管理层（只能按需） |
| `fina_indicator` | 逐股 | 13 行（2024 起）+ **108 字段** | 1.8s | roe/grossprofit_margin/debt_to_assets/ocf… | 财报体检（只能按需） |
| `express` | 按报告期 | 12 | 1.8s | revenue/n_income/total_assets | 业绩快报 |
| `forecast` | 按公告日 / 逐股 | 当日 0 | 1.8s | type/p_change_min | 业绩预告（须给 ann_date 或 ts_code） |
| `trade_cal` | 区间 | 16 | 4.3s（首次） | is_open/pretrade_date | 交易日历 |

### 3.2 无权限（40203）

`fina_indicator_vip`、`income_vip`、`forecast_vip`、`express_vip`、`fina_mainbz_vip`、
`anns_d`（公告）、`stk_surv`（调研）、`irm_qa_sh` / `irm_qa_sz`（互动问答）、
`ths_hot` / `dc_hot`（热榜）、`cyq_perf`（筹码分布）、`limit_list_d`（涨跌停榜）、`hm_detail`（游资）、
`stk_factor` / `stk_factor_pro`（技术因子）、`stk_auction`（集合竞价）、`stk_nineturn`（九转）、
`bak_basic`、`stock_st`、`moneyflow_dc`、`rt_k`（实时行情）。

> 这批是"高价值但够不着"的一档：热榜、公告、调研、筹码、技术因子全部在内。
> 想要它们只能升积分档，不是代码问题。

### 3.3 当日空、次日有（重要陷阱）

同一接口，`trade_date=20261116` 返回 0 行，改用 `20261113` 立刻有数据：

| 接口 | 20261116（当日） | 20261113（上一交易日） |
|---|---|---|
| `hk_hold` 沪深股通持股 | 0 | 1025 |
| `margin_detail` 两融明细 | 0 | 4490 |
| `block_trade` 大宗交易 | 0 | 72 |
| `top_list` 龙虎榜 | 0 | 69 |

**含义**：接入时不能用"当日为空就报错"的写法，也不能把空当成"该股无此数据"。
规则应是：按 `trade_cal` 取最近**已收盘且数据已更新**的交易日，接口返回空则整批降级（保留上一份快照），不逐股判断。

---

## 4. 覆盖与口径实测（决定 JOIN 怎么写）

用 2026-11-16 的百度榜单（5225 只）与 `daily_basic`（5572 行）按 `code = ts_code 去后缀` 对齐：

| 项 | 数量 | 说明 |
|---|---|---|
| 交集 | **5217 / 5225（99.85%）** | 直接可用 |
| 榜单有、Tushare 无 | 8 | 7 只是**当日停牌**（`suspend_d` 有 S 记录：000635/002717/600185/605255/688121/688496/688798），1 只是 B 股 `201872 招港B`（`stock_basic` 本身不含） |
| Tushare 有、榜单无 | 355 | 主要是**北交所 920 段**（`stock_basic` 中 920 开头 357 只） |

结论三条：

1. **只做左连接**（以榜单为主键），不扩池——北交所那 355 只不进榜，避免口径漂移。
   > **2026-11-20 修正**：它们**进了维表**（`dim_stock`，由 `stock_basic` 同步，见 §8），
   > 但**仍不进 `fact_rating`**——维表是"市面上有哪些票"，榜单是"哪些票有评分"，
   > 两件事不该混。`v_latest` 走 `fact_rating JOIN dim_stock`，所以评分口径不受影响。
2. **停牌股没有 `daily_basic` 行**，不是数据错误。JOIN 后市值/PE 为空时必须能解释，不能当脏数据清洗掉。
3. B 股（`201872`）Tushare 缺基础表，与 D17 的行业归属结论一致：这只票只能走兜底。

---

## 5. 接入设计（若批准）

### 5.1 落库：只建新表

```sql
CREATE TABLE IF NOT EXISTS fact_ts_daily (         -- 新表，不动 snap/fact/dim
  trade_date TEXT NOT NULL,
  code       TEXT NOT NULL,      -- 6 位，与百度 stockCode 同键
  close      REAL, pct_chg REAL,
  total_mv   REAL, circ_mv REAL, -- 万元
  pe_ttm     REAL, pb REAL,
  turnover_rate REAL, volume_ratio REAL,
  net_mf_amount REAL,            -- 万元，来自 moneyflow
  suspended  INTEGER DEFAULT 0,
  PRIMARY KEY (trade_date, code)
);
```

只存 11 个筛选要用的列，不整表照搬 18 字段：全年 250 个交易日 × 5572 行 ≈ 139 万行，
按上述列宽估算 ~110MB/年（**估算值，未实测**）。建议滚动保留 90 个交易日，更早的按季度归档。

### 5.2 取数时机

在现有 `FetchWorker` 落库之后串一次（同线程，失败不影响主链）：

```
百度榜单 3 请求 → snap 落库 → Tushare 3 请求（daily_basic / moneyflow / suspend_d）→ fact_ts_daily upsert
```

增量耗时实测 ≈ 5.7s（1.9 + 2.1 + 1.7，串行）。当前全量取数 6.7–15.2s（空响应重试决定），
加上后最坏 19s、干净 11s。可接受，但需要把"Tushare 失败"降级成提示行一句话，不弹窗。

### 5.3 界面：不加列，加筛选

- **不加列**：现有 12 列口径是冻结过的（D3），再加 5 列会挤压表格。
- **加筛选**：市值区间、PE(TTM) 上限、换手率下限、主力净流入 > 0、排除停牌 → 与六项评分并列，
  走同一套"覆盖式 + 点按钮生效"逻辑，零请求。
- **加提示**：停牌股行首标灰 + 提示行为空的原因；财报披露日临近（≤3 天）在生效条件行给一个 chip。

### 5.4 数据挂载方式

沿用 `core/swmap.py` 的 `annotate()` 模式：取数完成后一次性把字段写回 `RankRow`，
界面判断只看行上字段，不在筛选时查库、不发请求（与 D17 同一套理由：3.1ms/5225 行）。

---

## 6. 风险与待核

| 项 | 状态 |
|---|---|
| `report_rc` / `share_float` 的 5000/6000 行是否封顶 | **待核**（两次调用都恰好 5000，疑似上限；需查 offset 是否支持） |
| `express` 按报告期只回 12 行 | **待核**（Q3 快报本就稀少，也可能是披露日历切片） |
| `daily_basic` 单位 | 市值单位万元、`turnover_rate` 为 %；接入前用一只股票与东财对一次 |
| 积分档位 | 未查账户积分，仅以 40203 实测划边界 |
| 停牌股字段为空 | 已知行为，需在界面文案里写清，避免被当成"取数失败" |
| 北交所 355 只 | 不接；若将来要接，需先确认百度是否新增 920 段 |

---

## 7. 建议落地顺序

**P0（一次改动，收益最大）**：`daily_basic` + `suspend_d` → 市值 / PE / 换手率 / 停牌 四个筛选维度。
**P1**：`moneyflow` → 主力净流入筛选；`disclosure_date` → 披露日提示。
**P2**：`stk_holdernumber` / `stk_holdertrade` / `dividend` → 季度与事件类筹码筛选。
**不做**：任何逐股接口的批量接入；任何无权限接口的"先写代码等升级"。

---

## 8. 2026-11-20 落地：`stock_basic` 接入（上市日 / 退市日 / 上市状态）

§1 把它归在"静态维表，一周刷一次"，一直没接。做回测评估时它从"可接"变成"必须接"：
`fact_daily` 里只有当天有成交的票，退市股退市之后就再也没有行。只用日线做回测 =
只用"活到今天的票"做回测 —— 退市/被并/面值退的票全是坏结果，被系统性剔除，
任何策略的收益率都会凭空好看。**这就是幸存者偏差，`stock_basic` 是唯一的解药。**

### 8.1 接口实测（2026-11-20 复核）

| 项 | 结果 |
|---|---|
| 单次上限 | 10000 行；A 股全量约 5700，远未触顶（并入 B 股/基金时会，故仍做触顶检查） |
| 状态参数 | `L` 上市 / `D` 退市 / `P` 暂停上市 / `G` 过会未交易；**不传只回 `L`** |
| `D` 实测 | `920680.BJ → {"list_date":"20211115","delist_date":"20260105","list_status":"D"}` |
| `P` 实测 | 返回 `[]`（当前无暂停上市股票），仍照常请求以覆盖将来 |
| `exchange` 取值 | `SSE` / `SZSE` / `BSE`；另有 `market` 中文字段（主板/创业板/科创板/北交所） |

### 8.2 三个必须写进代码的坑

1. **`delist_date` / `list_status` / `exchange` 不在默认字段里**，必须显式传
   `fields`。漏了会拿到一份"看着正常、但没有退市日期"的数据，**不报错、不警告** ——
   这是整件事里最难发现的一处。`core/basic.py: FIELDS` 就是为此存在的。
2. **不传 `list_status` 只回 `L`**。只发一个请求的话，幸存者偏差一行都没修，
   但界面上一切正常。必须 `L`/`D`/`P` 各发一次 = **3 请求**。
3. **交易所口径要映射**：`SSE/SZSE/BSE` → 库内既有的 `SH/SZ/BJ`。不映射的话
   北交所会被写成第三种值，任何按交易所分组的地方都裂成两套。

### 8.3 落库

```sql
-- dim_stock 补 3 列（老库走 ALTER TABLE ADD COLUMN 迁移，只改元数据，毫秒级）
list_date   TEXT,                      -- 上市日（ISO）；未知 NULL
delist_date TEXT,                      -- 退市日（ISO）；未退市 NULL
list_status TEXT NOT NULL DEFAULT ''   -- L/D/P/G；空 = 未知（仅快照来源，从未同步主数据）
```

`active` 的语义随之明确：`list_status` 已知时以它为准（`D`/`G` → 0），未知时退回
"最近一次快照里还出现吗"的启发式。**`P` 算在市** —— 暂停上市仍在名单里，把它当退市
会让"停牌后复牌"的票从历史池子里消失，那是另一种幸存者偏差。

### 8.4 读法：回测该用 `stock_universe(day)`，不是 `active=1`

```sql
WHERE (list_date   IS NULL OR list_date=''   OR list_date<=:day)
  AND (delist_date IS NULL OR delist_date='' OR delist_date>=:day)
```

- 退市日用 `>=`：退市日当天通常还有行情，`fact_daily` 里也有那一行；用 `>` 会造出
  "池子里没有、日线里却有"的矛盾。
- 不看 `active`：它表示"今天还在不在市"，与历史某日无关。
- 没日期的行不排除：老库全空时宁可多算不可漏算。体检看
  `stock_basic_stats()['with_list_date']`。

### 8.5 与榜单的相互影响（已修的一处）

`save_snapshot()` 原本会把"今天榜单里没出现的票"标成 `active=0`。百度榜单不覆盖
北交所 358 只，接入主数据后它们每天都会被误标一次。现在该 UPDATE 加了
`AND list_status=''`：已由 `stock_basic` 定过状态的行，不再用"榜单缺席"推断活跃。

### 8.6 刷新频率与成本

**3 请求、一天最多一次**（`meta.stock_basic_at` 记时间）。挂在自己写【批量入库】之前：
主数据一天变不了几只票，没必要为它重复付费（Tushare 有调用频次限制，额度留给日线）。
失败只告警不阻断日线入库 —— 两者严重程度差一个量级：主数据缺失只是口径不完整，
日线缺失会让整页空白。但**必须报出来**，悄悄跳过会让人以为退市日期已经有了。

实现：`core/basic.py`（`StockBasicClient` / `build_rows` / `exchange_of`）、
`core/store.py: sync_stock_basic / stock_universe / stock_basic_stats / stock_basic_at`、
`ui/daily_page.py: BatchIngestWorker._sync_basic`。详细验收见 `docs/13` §15。

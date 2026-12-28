# 诊股工作台

对标 [百度财经 · 诊股评分](https://finance.baidu.com/hotlist?mainTab=rating&market=ab) 的桌面端工具。
左侧操作维护列表，现有操作项：

- **诊股评分**：拉取数据（会发请求并入库）→ 六项评分条件并列筛选（覆盖式，零请求）→ 列表输出
  - 数据管理：**拉取数据**（联网取数 + 自动入库当日快照）、**读取数据**（从本地库离线恢复最新快照）、**清空缓存**（只清界面内存，库不动）、**清除数据**（只清诊股评分两张表，保留表结构与其他数据）
  - 视图：筛选面板与榜单之间可拖动分隔，**双击分隔条 / 点标题行【收起筛选】**可把面板收起，表格多拿 162px
- **申万行业实时行情**：一级 31 / 二级 131 / 三级 336 三档 → 逐级下钻（一级→二级→三级→个股）→ 双击看单股快照；行业涨跌幅取成分股中位数，有效成分 ≤5 的行标 `*`（唯一一条**不经过本地库**的取数链路）
  - 数据源：新浪 `hq.sinajs.cn` 实时快照，5581 只 A 股 / 12 批 / 串行约 4s / 零 token；**本页只进内存、不落库**（不碰 `fact_daily`、不建表；落库的是「全市场实时行情」页）
  - **涨跌幅只用源端昨收现算**，绝不读本地库 —— 本地最新只到上个交易日，且含退市/停牌股，拿它算会系统性出错
  - **个股三态**：无效（空串/字段不全/昨收≤0）→ 停牌（状态码 02·03 ｜ 现价 0 ｜ 现价==昨收且量 0）→ 正常。停牌与无效**都不计入**涨/跌/平/涨跌停家数与行业涨跌幅，停牌行涨跌幅显示「—」（**绝不显示 −100%**）
  - **行业涨跌幅 = 有效个股涨跌幅的中位数**（加权会被单只大票绑架，等权被小盘噪声放大）；领涨/领跌股取行业内 `argmax/argmin`；成分数显示「有效/映射」双数
  - 涨跌停按**精确价比较** `round(昨收×(1±r), 2)`，r 只看板块（主板 10% / 双创 20% / 北交所 30%）；**不按 ST 特判 5%**（2026-12-07 全市场实测推翻，证据见 `core/quote.py::limit_ratio()` 与 `docs/17` §3.4）；另加**价格挂钩**自洽兜底，防 r 取错或源端异常把 −8% 标成跌停
  - 手动刷新是**唯一入口**（不做定时器、不做自动轮询）；刷新在 QThread 里跑，旧数据保留但降透明度 0.6，进度显示「第 8/12 批 · 已用 3.1s」
  - 单批失败只标该批无效、不中断整体；失败自动切腾讯备用源；全批失败保留旧数据并把时间戳转橙
  - 表头排序 / 搜索（300ms 防抖，匹配代码·名称·行业）/ 状态下拉筛选 / 导出 CSV；数据时间戳非当日会标黄警示
- **全市场实时行情**：5581 只 A 股明细一张表 → 关键词 + 六维条件筛选 → 双击看单股快照
  - 与上一页的分工：行业页回答「今天哪个板块强」（31 行聚合），本页回答「今天哪些票符合我的条件」（5581 行明细 + 跨行业组合筛选）
  - **快照落库到独立库 `data/quote.db`**（三表：最新快照 / 上一份 / 刷新日志，实测约 2.3MB），**不写 `rating.db`** —— 主库 1.6GB 是分析库，混进来会拖慢备份与 VACUUM，还会让人拿库里的昨收去算涨跌幅
  - 启动即恢复上次快照（显示「上次快照 HH:MM:SS」，非当日转橙）；涨跌幅仍由 `pct` property 用库内 `price/pre_close` 现算，**库里不存 pct**
  - 筛选：板块 / 状态 / 涨跌幅 / 价格区间 / 成交额下限 / 行业（一级→二级联动）+ 关键词（代码·名称·一~三级行业），条件 AND，全部作用于同一份内存快照、不重新取数
  - 概览条固定**全市场口径**、不随筛选变化；筛选只改表标题「命中 N / 5581 只」；命中 0 显示「无匹配个股」而非空态
  - 刷新保持筛选/排序/页码；全批失败**不写库、不清表**；落库失败只提示、不阻断展示
- **股票筛选**：以**历史日线**为证据，筛「最近 **M** 个交易日内，某天收盘价突破/跌破前 **N** 个交易日收盘极值」的票
  - 与另外两页的分工：`swquote` 看「此刻谁涨谁跌」（横截面快照），`daily` 看「一只票怎么走」，本页看「一段时间里全市场的形态」
  - **没有日期输入框**：判定日由 `M` 从数据截止日反推（最近 M 个市场交易日），`start/end` 那套校验整批消失；约束 `1 ≤ M ≤ N ≤ 250`（`M > N` 时几乎每只票都会命中，直接拒绝）
  - **判据**：`close(d) > max(close over 前 N 日)` / `< min(close over 前 N 日)`，**严格不等**（平前高不算）；窗口**不含判定日**，按**市场交易日**而非该股前 N 根 K 线 —— 停牌日整行缺失，`cnt < N` 才是「样本不足」的成因
  - **必须前复权**，展示统一到同一基准（最后一个判定日）；判定时两侧因子同除基准会约掉，所以基准只影响显示数字
  - **实时开关**：勾选后【开始筛选】**先刷新一次全市场快照**（12 批 / 约 4s，落 `data/quote.db`，`trigger=screen`），再把快照现价拼成一根内存临时 bar（不写历史库），判定价改用**现价**、参照位仍是历史收盘极值 —— 属混合口径，界面标「实」角标。快照日 ≤ 库内截止日时忽略；停牌/无效/缺快照一律不生成 bar，绝不出 −100%。**刷新失败只降级不中断**（退回上一份快照并提示），刷新耗时单独显示为「用时 7.7s + 刷新 3.9s」
  - **耗时取决于 `M+N`**：实测 4s（M=1,N=60）→ 8s（M=10,N=60）→ 23s（M=60,N=250）→ 54s（M=250,N=250 最坏，2.71M 行）；勾选实时再 +4–5s。因此**改条件不重算**，必须点【开始筛选】；进度按**已扫交易日数**推进、可取消（≤1.5s）、同条件第二次复用内存结果不发 SQL（勾选实时时不复用）
  - 结果 12 默认列（列宽合计 916 ≤ 视口 989，无横向滚动）+ 7 可选列；**一级行业后紧跟二级行业**；样本不足标 `*`；区间内多次突破取「最近一次」（可切首次/最强，只改展示不改入选）；双击跳【历史日线】带代码
  - **行业抽屉**（右侧 300px 可收起）：一级 32 行 + 二级手风琴展开，给「命中只数 / 行业池 / 命中率 / 命中次数 / 结构占比」；命中率 = 命中 ÷ 该行业池（池 <10 只显示 `—`，「未分类」不参与排名）；展开时自动让出 3 列（670 ≤ 681），收起还原
- **每日指标**：Tushare `daily_basic` 全市场快照，补上评分页没有的价格 / 市值 / 估值 / 流动性
  - 单次 1 请求 ≈ 1.9s 取回 5572 只；非交易日自动回退到最近交易日
  - **申万一级/二级**由本地映射表回填（零请求，实测 5572/5572 命中），**市值规模**按总市值切五档（微/小/中/大/超大盘）
  - 覆盖式筛选：申万一级 / **申万二级（随一级联动）** / 规模 / 关键词 / 总市值区间 / PE_TTM 上限 / 换手率下限，全部零请求
  - 行业条件按**申万分类码**匹配（名称只用于文案），映射表改字也不会筛空
  - **交易日**可手打也可下拉选（选项 = 库内已入库的交易日）；认 `2026-11-16` / `2026/11/16` / `20261116`，写错只在提示行说人话，不会抛异常
  - **拉取数据**（联网 + 入 `fact_ts_daily`）、**读取本地**（离线恢复，派生列重算）、**补数**（按交易日历补最近 1/3/5/10/20 个交易日，**只补库里缺的**，逐日入库）、**导出 CSV**
  - 输出 14 列，首列为「交易日」
- **股东变化**：Tushare `stk_holdernumber` 两期股东户数对比（筹码集中 / 分散视角），补上其他页没有的「股东结构变化」
  - **报告期规整三层模型**（`docs/32`，只建新表不动原表）：`raw_holder_num` 原始公告只增不删（PK `ts_code+end_date+ann_date`）→ `cur_holder_num` 每 `(ts_code,end_date)` 取 `ann_date` 最新**非空**值（空值不填 0）→ `holder_num_revision` 只在值变化时记 `fill_null` / `revise` / `conflict`（同值重复公告只计版本数，不记修订）；另含 `dim_report_period` 期次主数据、`holder_period_stat` 期次质量与状态、`holder_ingest_run` 批次日志
  - **分页防截断**：`stk_holdernumber` 单次上限 5500 行，接口按 `offset` 自动续翻（满 5500 继续，最多 12 页）；一期全市场 2 请求，两期约 4 请求
  - **期次状态机**：`not_fetched → collecting → stable → frozen`；法定截止后缓冲 30 天、连续 2 次刷新无变化转 `stable`、稳定满 60 天刷新自动封存；封存后手动刷新发现新增/修订仍保留数据并记日志，标「已封存·有修订」；非季末期（`2026-11-30` 等）标 `PARTIAL` 永不进默认对比对
  - **默认对比对**：季末 + `stable/frozen` + 沪深有效覆盖 ≥ 80%（相对映射池 5582 只）；本期实测默认选中 `2026-09-30` vs `2026-06-30`（沪深 5222 / 5209 只）
  - **页面**：行 1 报告期 / 对比期下拉（文案含类型/状态/覆盖）+【拉取数据】【读取本地】【报告期管理】；行 2 关键词 / 申万一级+二级联动 / 户数变化（全部/减少/增加/持平）/ 变化率区间（%，闭区间）/ 排除异常值（默认勾选）/ 重置；条件即时内存过滤、零请求
  - **异常值口径**：本期缺失 / 上期缺失 / 上期 <100 户 / |变化率| >100% 标「异常」；默认排除异常值，取消勾选可保留；北交所默认剔除（与全站一致，`build_change_rows(include_bj=False)`）
  - **输出 11 列**：代码 | 名称 | 股东户数 | 上期户数 | 增减户数 | 变化率% | 截止日 | 公告日 | 一级行业 | 二级行业 | 备注；默认按变化率升序（**户数减少幅度最大在前**）；**户数减少=红（筹码集中）、户数增加=绿（分散）**（docs/31 §3.2 推荐口径，tooltip 有说明）；行头序号、排序、分页、导出 CSV（UTF-8 BOM，首行表头，数值列不带千分位）
  - **报告期管理对话框**（唯一改期次状态/封存/看修订日志的入口）：期次列表（类型/法定截止/状态/有效覆盖/多公告/修订/最新公告/最近拉取，未拉取灰显）、拉取/刷新该期（后台线程）、封存/重开、修订日志（旧公告日+旧值 → 新公告日+新值+类型）、刷新列表；主页面只读展示状态，不用两处维护
  - **警示**：`collecting` →「披露中，对比结果暂不稳定」；`PARTIAL` →「部分披露，不建议横向对比」；`frozen` 且有新修订 →「已封存 · 发现新修订，请查看修订日志」；无本地数据时提示点【拉取数据】获取（不自动联网）
  - **时点查询**：`as_of(end_date, as_of_date)` 只用 `ann_date ≤ as_of` 的公告解析，防前视偏差（核心层已提供，界面一期不暴露）
- **十大股东**：一页三视角（单股十大名单 / 跨股大股东归集 / 多股按期全市场明细），`docs/33` 的 **P0 + S4 回填包均已实施**（S1 数据层 + S2 单股视图 + S3 跨股视图与明细弹窗 + **S4 按期全市场回填**：数据层 `ingest_period` / 跨股两枚回填按钮 / 报告期管理对话框）；真实单期回填 dry-run 已完成（2026-12-18，见 docs/33 §13.6：holders × 2026-09-30 10 页 / 58,457 行 / 40.38 s；floatholders 2026-09-30 / 2026-06-30 已有真实回填数据）；**多股**原按 `docs/35` 方案 B 实施的并排矩阵已于 2026-12-19 按 `docs/36` 方案 A 替换为**按期全市场明细长表**（行=股票×股东、含股票代码/名称/股东信息、期次池含未回填、四态档期状态标签、与跨股共享按期回填/刷新入口；同日按 `docs/37` 方案 A2：列表新增合并「行业」列（申万一级 / 二级，本地 SwMap 零请求）成 **11 列 990px**、**多股双击不再弹窗**（原弹窗内容与列表重复）、导出全量 12 列含 `ts_code` 首列、跨股双击延迟开窗修「弹两次」；自检 2200，`docs/37` §8.5 已修复全部 P2 遗留：慢重载补发信号误弹明细、股东名称 / 持股数列表头 tooltip、名称缓存随 SwMap 快照失效并同源填充、行业断言字面锚点；同日按 `docs/38` 完成单股面板信息扩展：单股 10 → **12 列 1004px**（新增「名次变化」「变动比例%」）、单股档案条（股名/申万行业/口径/两期+公告日/本地期数/覆盖）+ KPI 摘要条（合计/较上期/集中度/状态计数）、12 列表头 tooltip 与全列行 tooltip、单股导出补 8 列自包含元信息、`StockCompareRow.prev_rank` 与 `rank_change` / `change_pct` 派生；同轮追加：股票选择框支持输入代码 / 名称片段实时过滤下拉（弹窗补全 `PopupCompletion` + 子串匹配 `MatchContains`、忽略大小写、最多 12 行），外观改为淡蓝底 + 常亮蓝边 + 右侧常亮「▾」箭头（鼠标穿透），输入名称唯一命中回车自动选股、多只候选提示从下拉选；自检 2236）
  - **两个口径各自成榜**：`top10_floatholders` 十大流通股东（默认）/ `top10_holders` 十大股东；切换口径独立入库、独立对比，互不覆盖
  - **只读本地 + 按需拉取**：打开页面 0 请求；联网入口三处且都要手动点 —— 单股【拉取数据】（1 请求/股，区间 `近 4 期`（默认）/ `全部历史`（1990 起））、跨股【回填本期】/【回填对比期】、报告期管理对话框【回填所选】；其余按钮【读取本地】只重建内存
  - **六张表**（前缀 `top10_`，`dataset` 区分口径）：`raw_top10_holder` 原始公告只增不删（PK 含 `ann_date+seq`，非季末行丢弃并计「忽略非季末 N 期」）→ `top10_board` 榜头（`ann_date` 最新整榜、`versions` 公告份数、`dup_names`/`tie_groups`、`signature` sha1）→ `cur_top10_holder` 当前口径（名次 `rank_no` 由本层派生，接口无 rank 列）→ `top10_period_stat` 期次覆盖（S4 回填写）→ `top10_ingest_run` 批次日志 → `top10_manual_merge` 手工合并规则
  - **规范排序全序确定**：持股额降序（缺失垫底）→ 股东名升序 → 比例/流通比例/变动降序；赋 `seq=1..N`，相邻同额标「名次并列」，同公告同名多行标「同名重复」；同一期多份公告取 `ann_date` 最新整榜（旧公告仍留 raw）
  - **两期对比六状态**：`新进前十 / 增持 / 减持 / 不变 / 退出前十 / 未对比`；**同名合计口径**：同股同名一律按同名合计比较（未合并时多行各自保留、显示同一份合计判定并备注「同名重复」），任一持股数缺失判「未对比」（缺失不填 0）
  - **手工合并**（仅当 `当前公告` 同名行数 ≥ 2 才可登记）：读取层折叠为 1 行（金额/比例=非空之和、类型取首个非空、重排名次 1..N'、备注「手工合并（k 行）」），不删 raw/cur；同一行可再次点击【取消合并】；新公告到来后旧规则自动失效（仍留档）
  - **单股视角**：10 列（排名 | 股东名称 | 股东类型 | 本期持股 | 上期持股 | 持股比例% | 流通持股% | 较上期变动 | 变动状态 | 备注，合计 994px），默认按本期持股降序；筛选：关键词 / 股东类型（现取）/ 变动状态；本期、对比期各自一个下拉（对比期首项「不对比」且自动让开）；两枚回填按钮在单股视角隐藏；【报告期管理】**三视角恒显**（单股也显示，tooltip 注明按「报告期 × 口径」操作、不是只针对当前这只股票，docs/45 P1-8）
  - **跨股视角**：把本地缓存按股东名跨股归集为 10 列（股东名称 | 股东类型 | 持股只数 | 合计持股 | 合计变动 | 新进/增持/减持/退出只数 | 备注，合计 960px），默认按合计持股降序；默认「持股 ≥ 2 只」、可勾「含本期已退出」（0 只行、备注「已退出」）；可比/缺上期只数写进提示行；样本未回填时警示条写「样本视图 · 本期 N 只 / 对比期 M 只（沪深全市场 5582 只，未回填）」；row1 两枚回填按钮【回填本期】/【回填对比期】（**各点各的期次、分开点两次**；对比期=「不对比」时隐藏）
  - **按期全市场回填（S4）**：一次只跑「一个口径 × 一个报告期」（9–10 页 / 实测约 33–40 秒，`period` + `offset` 续翻，不传 `limit`）；按钮三态 **回填本期（对比期）→ 取消 → 取消中…**（请求取消后禁用）；运行中另一枚回填按钮与期次 / 口径 / 视角 / 读取本地 / 报告期管理同时禁用（单期互斥）；**取消只在页间生效，当前页返回后停止、本期不写入**（整期回滚，旧 raw/board/stat 原样不动）；完成后自动零请求重载聚合与覆盖提示，提示行 `{期} 回填完成 · N 页 · M 行 · 沪深 K 只 · T s`（+ 新增 / 刷新 / 变更）；回填过程写应用日志 `logs/app.log`（按天轮转，历史 `logs/app.log.YYYY-MM-DD`）（开始、逐页返回行数/耗时/`has_more`/`count`、规范化、写库每 500 只进度、完成各阶段耗时、取消、失败）
  - **覆盖「样本 → 全市场」**：回填写 `top10_period_stat`（`complete=1` 且沪深覆盖 ≥ 80% 才显示「全市场」）；两期都全市场才去掉样本警示，只回填一期时提示「对比期 … 为样本视图」；未回填的期次仍是样本视图
  - **报告期管理入口**（C 组 `docs/46` 后）：十大股东页 / 股东变化页的【报告期管理】按钮改为跳到【报告期管理】页并预选当前报告期（十大股东另带当前口径；`MainWindow.goto_operation("periods", end_date=…, dataset=…)` → `PeriodsPage.apply_preset`）；旧对话框 `Top10PeriodDialog`（十大股东）与 `ui/holder_period_dialog.py`（股东户数）已退场，`ui/top10_period_dialog.py` 只留 `PERIOD_COLUMNS` / `PERIOD_KEYS` / `STATE_*` / `STATE_COLORS` / `period_state` / `period_cell` / `period_tooltip`（多股档期状态标签复用）；**只读写 `top10_*` 表，不触碰股东户数表**
  - **双击动作**：单股双击股东行 → 切跨股并预填关键词（放开 ≥2、保留期次/口径）；跨股双击 → 【股东持仓明细】弹窗（10 列 908px：代码/名称/变动状态/本期/上期/比例/流通比例/变动/一级行业/二级行业；合计与变动汇总；行业与名称由 `SwMap` 现取；延迟到事件循环下一拍开窗，双击只弹一次）；多股双击无动作（列表已含持股比例% / 流通比例% / 行业，见 `docs/37`）
  - 着色：新进/增持红、减持/退出绿、不变灰、未对比浅灰、备注琥珀；缺失统一 `—`；CSV 导出（UTF-8 BOM，单股首列 `ts_code`，数值无千分位）
- **报告期管理**：以 `dim_report_period` 为唯一期次轴，一页看「期次总览 + 三数据集覆盖 + 股票×报告期 文件/链接/备注/研报要点 档案」（`docs/42` P0 + `docs/44` A 组均已实施；B 组 `docs/45` **B1 / B2 / B3 均已实施**；C 组 `docs/46` **已按推荐全 A 实施（P1-7 写操作收敛 + A2 期级备注；C1 加 → C2 切 → C3 删 + A2）**；只新建 5 张表，旧表只读）
  - **左侧期次总览**（6 列）：报告期 | 类型 | 股东户数（未拉取/采集/稳定/封存）| 十大流通 | 十大股东（全市场/样本/未填/窗口外/未到期）| 附件（`n+m` / `注` / `—`）；默认选中最近有数据的期次；筛选：年份 / 类型 / 状态（齐备 · 有缺口 · 有档案）/ 标签（档案标签，含全量计数与涉及期数/最近使用提示）/ 股票（代码或名称全码，唯一片段）/ 仅有档案
  - **缺口口径**：到期未拉户数，或最近 8 个已完成季末（`TOP10_WINDOW`）内十大流通/十大股东未回填；「窗口外」「未到期」不算缺口；全市场 = `top10_period_stat.complete` 且沪深 ≥ 80% 股票池（`dim_stock` 在册 SH/SZ）
  - **右侧摘要条 + 五 Tab**：摘要条 `期 · 类型 · 法定截止 · 户数 · 十流 · 十股 [· 待补：…] [· 标签 …]`；Tab1 **股票档案**（本期档案表 + 条目明细：文件/链接合并，`PageSplitter` 可折；搜索 代码/名称/标题（`keyword` 同时命中备注与研报要点）；表头排序；【+ 新建档案】/ 双击或 `Enter` 编辑 / `Delete` 删除 / 右键菜单）；Tab2 **数据集覆盖**（顶部「期级备注：—」/「期级备注：{memo}」一行 +【编辑期级备注】（C3 A2：`QInputDialog.getMultiLineText` 多行 ≤500 字 → `period_memo` 表，写留痕 `update/memo/期级备注`）；三行：状态 + 覆盖 + 原始行数 + 多公告 + 修订/同名重复 + 空值 + 最晚公告 + 最近操作 + 页数）；Tab3 **修订日志**（只读 `holder_num_revision`）；Tab4 **待办**（零 DDL 派生：逐期次列出待回填 / 待补附件 / 待核对只数 + 距法定截止，双击跳该期并回 Tab1）；Tab5 **操作留痕**（只读 `period_item_log` 5 列：时间（`MM-DD HH:MM`）/ 代码 / 对象 / 动作 / 摘要，取本期最近 200 条、最新在前，无筛选/分页/导出/清空；动作着色 create·add·host·fetch·backfill 绿 `#188038` / delete·remove·unhost 琥珀 `#b06000` / update·freeze·reopen 深灰 `#202124`；Tab 间分工见 tooltip——修订日志=股东户数披露值被修订（外部数据）、操作留痕=本应用对本期档案与期次的写操作记录（保存 / 删除 / 移除 / 托管 / 封存 / 重开 / 拉取 / 回填））；摘要条下 **「本期写操作」行**（C1 P1-7：封存/重开 · 拉取/刷新户数 · 口径▾ 十大流通/十大股东 · 回填/刷新/取消，固定宽 72/96/104/88 合计 384 ≤ 右栏最小 436）
  - **标签筛选**（`cb_tag`，行 2 状态之后、股票之前）：选项 `全部` + 每个档案标签 `{tag}（{n}）`（`n` = 全量档案数，tooltip 给全量只数 · 涉及期数 · 最近使用时间）；选中后**同时**筛左表期次与右栏档案表（与搜索 / 股票 / 状态等条件取交集），摘要条 `criteria` 追加 `标签 {tag}`；无命中空态 `本期无「{tag}」标签的档案 · 清空标签筛选或换期`；档案表「备注」列显示 `summary_flat`（备注非空→备注单行；否则研报要点单行 `要点：…`，>60 字截断补 `…`；都空→`—`），行 tooltip 追加 `研报要点：{thesis}`（空则 `（无研报要点）`）
  - **档案弹窗**（`ui/period_archive_dialog.py`，880×700）：股票可过滤下拉（代码/名称片段，已有档案询问转编辑）+ 只读报告期；核对结论（未核/一致/有修订/存疑）+ 标签 chip（已读/待读/有更正/关键期 + 自定义 ≤12 字）+ 备注 ≤2000 字 + **研报要点 ≤1000 字**（`ed_thesis` 78px，计数 `n/1000`，超出截断并 `#warnHint` 提示；单列 `period_note.thesis`，计入「空档案不保存」判定，搜索命中）；**文件默认只登记本地绝对路径**（不复制、不搬运、不删磁盘文件；类别按文件名猜并可改；缺失只标「缺失」不删记录；表 6 列：标题/类别/大小/状态/存储/路径）；**链接只存不访问**（仅 http/https、≤2048 字符、去重；类别 公告原文/交易所/巨潮/券商研报/公司官网/内部笔记/其他）；**粘贴分享文案自动识别首个链接**（不读剪贴板，只看链接框文本变化：整段「【贵州茅台】2026 三季报公告：https://…，请查收」自动归一成首个 http/https URL 并提示；逐字键入/普通文本不动；多链接只填第 1 个并告警，docs/45 P1-10）；空档案不保存；`Ctrl+Enter` 保存、`Esc` 取消（有改动先确认）
  - **数值评估（阶段二·仅年报期）**：策略评估区新增【运行数值评估】（`PeriodEvalWorker` 后台线程，可取消；非年报期禁用并提示）；后台取 5 接口 × 3 个年报期（显式字段，`fina_mainbz` 仅近 2 年）→ 落 `fact_fina_period` → 按需补齐所属申万二级行业负债率分位（`stat_ind_median`，n<10 退一级）→ 22 项评估落 `period_eval_item`；只读结果面板显示 22 项（通过 / 未过 / 待核 / 不适用）；勾选「评估后填入策略控件」把池别 + P0 五项填回表单（不改备注 / 标签，仍需【写入策略块】+【保存】）；与导入 / 保存 / 写入互斥，评估中关闭先取消后关闭；自动路径永不产出 veto（阈值红旗只到待核）
  - **结构化导入 / 批量建档（v2，手动触发才联网）**：新建档案弹窗新增【自动导入结构化信息】（`core/period_import.py::fetch_period_info` + `ui/period_import_worker.py::PeriodImportWorker`，后台线程可取消）：按股票 × 报告期请求 Tushare 13 个来源（`disclosure_date` / `fina_indicator` / `income` / `balancesheet` / `cashflow` / `dividend` / `report_rc` / `anns_d` / `research_report` / `stk_surv` / `stk_holdernumber` / `top10_holders` / `top10_floatholders`），逐源降级（无权限 40203 / 网络失败只标状态不中断）；预览框按来源分节排版（状态 + 行数 + 数据行）；写入表单备注（财务/披露/股东摘要 ≤2000 字）/ 研报要点（预测与研报摘要 ≤1000 字）/ 链接（公告、研报按 URL 去重；同内容覆盖、手工改过后追加）。编辑已有档案时禁用。工具行新增【批量建档…】（`ui/period_batch_dialog.py::BatchArchiveDialog` + `PeriodBatchWorker`）：CSV 首列股票代码、逗号分隔（兼容全角逗号 / UTF-8·GBK / 表头 / 空行 / 重复 / 带或不带 `.SH/.SZ/.BJ` 后缀），预览表显示代码 / 名称 / 状态 / 说明；**默认勾选自动导入**（取消则只建档案、标签「待读」、零请求）；后台逐只抓取保存（已有档案跳过、导入为空不建空档案、可取消、完成后弹窗给逐只明细）；与期次写操作 / 体检互斥
  - **删除档案语义（v2）**：删除档案 = 删 3 表登记 + `delete` 留痕 + **提交后删除磁盘文件**：登记的**原文件**（`period_file.path`，含托管条目的原始路径）与托管副本（按引用计数仅在无引用时删）；**被其它档案登记引用的原文件保留**（跨档共享）；已缺失 / 删除失败只统计记日志、不回滚登记删除；确认框与回执写明「原文件 N 个 + 托管副本 N 份 / 磁盘文件未删 / 无文件登记 / 共用保留 N 份」。【移除】单条仍只删登记（托管副本按引用计数回收、原文件不动）
  - **打开与导出**：文件用系统默认程序（`QDesktopServices`，**托管副本优先 → 回退原文件 → 缺失**）、链接用默认浏览器（打开前再做 scheme 白名单校验），一次只开一条；导出 CSV（UTF-8 BOM，明细级 **16 列**：每文件/链接一行，仅备注/要点档案占一行；前 15 列不变，末列「研报要点」随所属档案带出）
  - **数据**：只新建 8 张表 —— `period_note`（PK `ts_code+end_date`，B2 新增 `thesis TEXT NOT NULL DEFAULT ''`，旧库由 `ensure_schema()` 幂等 `ALTER TABLE` 补列）/ `period_file` / `period_link`（各有 `(ts_code, end_date)` 索引 + path/url 唯一索引 + `period_file(sha256)` 普通索引 `idx_period_file_sha`）/ `period_item_log`（B3 操作留痕：11 列 `seq/at/ts_code/end_date/entity/action/target/field/old_value/new_value/summary`，`seq` 为自增主键，索引 `idx_period_log_end(end_date, seq)` + `idx_period_log_code(ts_code, end_date)`；**无外键、无 actor、不自动清理**；旧库由 `executescript` 的 `CREATE IF NOT EXISTS` 自动补建）/ `period_memo`（C3 A2 期级备注：`end_date` 主键 / `memo` / `updated_at`，0 显式索引；旧库 `CREATE IF NOT EXISTS` 自动补建）；阶段二 3 张评估表 —— `period_eval_item`（PK `ts_code,end_date,item_code`，29 列 + 索引 `idx_eval_item_pool` / `idx_eval_item_stock` / `idx_eval_item_veto`）、`fact_fina_period`（PK `ts_code,end_date,api,field,bz_type,bz_item,report_type` + `idx_fina_field`）、`stat_ind_median`（PK `ind_level,ind_code,end_date,field,params_key`，0 显式索引）；`LOG_ENTITIES` 追加 `eval`；`storage ∈ linked/hosted`（托管条目记 `hosted_rel` / `sha256`，副本存于 `data/report_files/<期次>/`）；**不碰**旧表、`dim_report_period.note`、`holder_*` / `top10_*`
  - **A 组（`docs/44`，P1-1 ~ P1-4 已实施）**：**纳入托管**（复制到 `data/report_files/<期次>/<代码>_<类别>_<安全标题>_<sha8>.<ext>`，流式复制同时算 SHA-256，>100MB 先确认；保存后生效）；**取消托管 / 移除 / 保存重写剔除**时按引用计数回收无引用副本（事务提交后删；用户原文件不删不改）；**删除档案**（v2）另删登记的磁盘原文件（跨档共用的路径保留）；**一键体检**（`ui/period_check_worker.py`：自建 `mode=ro` 只读连接、只 stat、不写库不删记录；本期按钮 + 期次右键「体检全部期（较慢）」，进度进状态栏；结果仅存页面内存、`reload()` 清空，分 正常 / 缺失 / 已变更 / 副本缺失，异常只提示不自动删）；**批量导入…** 多选 → 确认表（5 列 文件名/标题/类别/日期/状态，可改标题/类别/日期，跳过行灰显）→ `source=import`；**内容去重**按 `sha256` 查同股同期（同档）与跨期/跨股同内容，只提示不拦截
  - **B 组（`docs/45`，Q1–Q10 全选 A；B1 / B2 / B3 均已实施）**：**P1-8 单股入口**——十大股东页三视角恒显【报告期管理】（B1 时行为不变仍开 `Top10PeriodDialog`、按当前口径；row1 间距 8→6 + `cb_scope` 96→84 防单股行溢出，9 项合计 1044 ≤ 面板内宽 1054；tooltip 补「三视角都可用：按「报告期 × 口径」操作，不是只针对当前这只股票」；**C2/C3 起改为跳到【报告期管理】页并预选当前期次 + 当前口径、对话框退场，tooltip 追加第 3 行「点击后在新页选中该期次与当前口径」**）；**P1-10 粘贴识别**——`core.period_archive.extract_urls(text)` 纯函数（正则扫 http/https、剥尾部 `.,;:!?)]}>'"…`、过 `validate_url`、去重保序；不联网），档案弹窗链接框 `ed_url.textChanged` + 「长度变化 > 1」守卫把粘贴的分享文案归一为首个 URL 并提示，多链接只填第 1 个并告警（`#warnHint`）、普通文本原样不动（点添加链接照旧报错）。B1 **零 DDL**（不加表、不加列）。**B2**：**P1-9 研报要点 + 标签统计/筛选**——`period_note` 加 `thesis` 一列（`MAX_THESIS = 1000`、`clean_thesis` 超长抛 `PeriodArchiveError("研报要点过长（≤1000 字）")`，旧库启动自动补列幂等；计入空档案判定，`save_archive(thesis=None)` 保留旧值）；`archives()` keyword 同时命中 thesis、新增 `tag` 精确标签匹配（`,` 包裹转义 LIKE），`tag_stats()` 出全量标签计数/涉及期次/最近使用；档案表备注列走 `summary_flat`；**P1-5 待办 Tab**——`todo_scan()` 单条聚合 SQL 派生「待回填（户数缺口 / 十流·十股未回填）/ 待补附件 / 待核对」，`deadline_text()` 给法定截止倒计时，页面第 4 个 Tab「待办」+ 双击跳期（不写库、不建表、不加按钮）。B2 只加 1 列、无新表。**B3**：**P1-6 操作留痕**——`period_item_log` 表 + `LogEntry` / `diff_archive(old, new, ts_code, end_date)`（**纯函数**，以 `path`（`normcase(normpath)`）与 `url` 为条目身份而非 id；新建档案合并 1 条 `create`、增量逐字段/逐条 `update`、`host`/`unhost`、`remove`、`delete`）；**四个写入点全部与业务写同一事务**（`save_archive` 写前读旧档 → 写 → 读回新档 → diff → 落日志；`delete_archive` 删到 ≥1 行写 1 条 `delete`；`remove_file` / `remove_link` 删前取 `title/ts_code/end_date` 写 `remove`；非法 entry 抛 `PeriodArchiveError` → 整笔回滚）；`SaveResult.logged` / `DeleteResult.logged` 回本次留痕行数；`logs(end_date, ts_code="", limit=200)` 按 `seq` 降序（孤儿日志保留、档案删了仍可查）；文本列一律 `_log_clip` 折叠空白并截断（`MAX_LOG_VALUE = MAX_LOG_SUMMARY = 200`），**不记本地路径 / `hosted_rel` / URL / 正文全文 / actor**，不记体检·打开·导出；页面第 5 个 Tab「操作留痕」只读 5 列（`LogModel`），`lb_log_info` 汇总「本期留痕 N 条（最多显示 200 条）· 保存 / 删除 / 移除 档案、封存 / 重开 / 拉取 / 回填 时自动记录」（C 组后）/ 空态「本期暂无操作留痕 · 保存 / 删除档案、封存 / 重开 / 拉取 / 回填后在此留痕」/ 错误态「操作留痕读取失败 · 点【刷新】重试」；保存 / 删除 / 移除后经 `reload()` 自动刷新
  - **C 组（`docs/46`，Q1–Q10 全选 A；C1 加 / C2 切 / C3 删 + A2 均已实施）**：**P1-7 写操作收敛（C1）**——报告期管理页摘要条下新增「本期写操作」行（封存/重开 · 拉取/刷新户数 · 口径▾ 十大流通/十大股东 · 回填/刷新/取消，固定宽 72/96/104/88 合计 384 ≤ 右栏最小 436；空格/无期次/写中/体检中三态禁用与 tooltip 逐字）；拉取复用 `ui.holders_page.HolderFetchWorker`、回填复用 `ui.top10_page.Top10PeriodBackfillWorker`（懒 import，后台线程 + 取消 + 互斥：写中禁体检与其它写、体检中禁写、窗口外禁用回填、`_start_backfill` 窗口外拦截）；期次写操作留痕 `entity='period'`（`freeze/reopen/fetch/backfill/update`，`PeriodArchiveStore.log_period_event` 独立事务写 1 条，失败不回退业务只缀「（留痕未记）」；先落留痕再 `reload()`，留痕 Tab 一次刷新即含本次）；跨页刷新 `MainWindow._broadcast_data_changed` + 三页 `data_changed(str)` / `refresh_from_peer(source)`（只读重读、绝不反发、`_broadcasting` 防环）；`goto_operation(op_id, code, *, end_date, dataset)` 扩参（有 `apply_preset` 走预设，否则沿用 `preset_code(code)`）+ `PeriodsPage.apply_preset`；FOOTER 改「本页管 期次 / 档案 / 写操作（封存·重开·拉取·回填）；托管副本存于 data/report_files/，请与 data/rating.db 一起备份」。**入口切换（C2/C3）**——股东变化 / 十大股东【报告期管理】改跳本页并预选当前期（十大股东另带当前口径，`apply_preset` 清筛选后选期/设口径）；`ui/holder_period_dialog.py` 整文件删除、`ui/top10_period_dialog.py` 只留纯函数/列常量（`Top10PeriodDialog` / `Top10PeriodModel`、`HolderPeriodDialog` / `RevisionDialog` / `RevisionModel` 全部退场）。**A2 期级备注（C3）**——新表 `period_memo` + `MAX_PERIOD_MEMO = 500` + `clean_period_memo` / `memo_of` / `set_memo`（空串删行）；数据集覆盖 Tab 顶部「期级备注：— / {memo}」一行 +【编辑期级备注】→ `QInputDialog.getMultiLineText(self, "期级备注", f"{end} 整期说明（≤500 字）：", memo)` → 留痕 `update` / `target=期级备注` / `field=memo`（改=修改期级备注、清空=清除期级备注，深灰）→ hint「{end} 期级备注已保存」/「{end} 期级备注已清除」/ 未变「{end} 期级备注未变化」/ 超长 `errorHint`「期级备注过长（≤500 字）」
- **历史日线**：Tushare `daily` 的两种视图（补上两页都没有的「这只股票这一年怎么走的」与「这天谁涨得最多」）
  - **标的留空 = 该交易日全市场横截面**（默认即是最近交易日，打开页面自动读一次库）；填 6 位代码 = 该股时间序列（起 ~ 止）
  - **不复权原值全保留**（开高低收/昨收/涨跌额/涨跌幅/量额），**另加前复权列**（前复权收盘 / 前复权涨跌%）；不做后复权、无复权方式下拉
  - 前复权基准 = **区间内最后一个有因子的交易日**，基准日写进提示行：`600519 贵州茅台 · 本地 243 行 · 2025-11-19 ~ 2026-11-19 · 前复权（基准 2026-11-19） · 停牌缺口 0 日`
  - **横截面也做前复权**，但基准不同：以**库里最新交易日**为全市场统一基准，每行除以自己的基准因子（`apply_qfq_cross()`）；查询日就是基准日时前复权价 = 原收盘（正常）。不能套单股那套算法 —— 会拿最后一只票的因子去除全市场。退市股无基准因子则留空，提示行报「N 只无基准因子」
  - 横截面不显示停牌缺口（改为「台账该日 N 行 / 一致」），缺口是时间序列概念
  - **名称两级来源**：先按申万映射表（在市快照）反查；仍为空的行再查 `dim_stock`（`stock_basic` 每日同步）补名 —— 快照后上市的新股（如 2026-12-08 的 `301661 C猎奇`）与已退市股（如 `600837 海通证券(退)`）都靠这一层，实测补 2 只 **2.07ms**；只补名称，不猜行业
  - 提示行右端常驻**映射状态**（`映射 5581 只 · 2026-12-06`，过期转橙并写「已 N 天未更新」）：本页行业列与该表同源，点一下跳到【诊股评分】页刷新 —— 本页不复制刷新实现
  - 两个动作语义分清：**批量入库**（逐日 **5 请求/日**：`daily` + `adj_factor` + `daily_basic` + `stk_limit` + `suspend_d`；**只补库里缺的交易日**，幂等可反复点）、**查询本地**（读 `fact_daily`，**0 请求**）—— 数据来源只有本地库一条（单只联网取数已移除，理由见 `docs/13` §11：1 个 `daily` 请求拿不到复权因子与总市值，前复权/市值 5 列恒空）
  - 开跑前先同步**股票主数据**（`stock_basic` 的 L/D/P 三个状态 = 3 请求，**一天最多一次**）：补 `list_date` / `delist_date` / `list_status`，回测才不必只用"活到今天"的票（幸存者偏差，见 `docs/07` §8）；失败只告警不阻断入库
  - **清除数据**只清本页两张表（`fact_daily` + `daily_ingest`），**不动**每日指标与诊股评分，二次确认 + 后台线程
  - 批量档位：**近 5 年 / 近 3 年 / 近 1 年全量**（自然年窗口，1 年 ≈243 天）+ 最近 250 / 60 / 20 / 5 / 1 个交易日；默认**近 1 年**（5 年档约 6000 请求 / 5.5 小时，刻意不做默认）
  - 末尾裁剪退化为**安全阀**：保留窗口 = `max(250, 本次目标, 库里已有天数)` —— 绝不删掉刚取的数据或已有历史（写死 250 会让"取 3 年"入库两小时、末尾一秒删掉 2 年）。要缩减库走【清除数据】
  - `daily_basic` 作为批量入库的副产品顺手写进 `fact_ts_daily` —— 「每日指标」页同时受益，零额外请求
  - 派生列现算不入库：振幅%、均价、成交额(亿)、总市值(亿)、规模档位、前复权；**停牌股当日无行**，缺口用 `daily_ingest` 台账离线核
  - 输出 **21 列**（首两列股票代码 / 股票名称），条件支持涨跌幅、成交额、振幅**各自上下限**，涨跌幅红涨绿跌

**仅 A 股。**

## 运行

```bash
python app.py
```

需 Python 3.12 + PySide6 + requests（本机已具备）。

**Tushare token（仅刷新申万映射、每日指标/股东变化/十大股东/历史日线取数需要）**：复制 `config/local.example.json` 为 `config/local.json`，填入 `tushare_token`；该文件已被 `.gitignore` 忽略，不会随仓库提交。也可用环境变量 `TUSHARE_TOKEN`（优先级更高）。诊股评分、实时行情与所有本地查看/筛选功能不需要 token。

自检：

```bash
python app.py --selftest          # 联网自检：跑一次全量查询后退出
python scripts/selfcheck.py       # 离线自检：2943 项（筛选/AND-OR/列口径/分页/导出/快照库/读库清库/分隔收起/日期解析/每日指标/补数/历史日线复权与入库/实时行情三态与涨跌停口径/快照落库/全市场行情页/股票筛选页/策略筛选/列快照/全列字符串匹配/四页策略/股东户数报告期与对比页/十大股东数据层与三视角/十大股东 S4 回填/十大股东多股按期全市场明细/单股档案条与 KPI/名次变化与变动比例%/股票选择框过滤与箭头/报告期档案文件链接备注/报告期档案 A 组（托管副本/体检/批量导入/去重）/报告期档案 B 组 B1（十大股东单股也显示【报告期管理】/档案弹窗链接框粘贴分享文案识别 URL）/报告期档案 B 组 B2（研报要点 thesis / 标签统计与标签筛选 / 待办 Tab）/报告期档案 B 组 B3（留痕表 period_item_log 与 diff_archive / 四个写入点同事务 / 操作留痕 Tab）/报告期档案 C 组（P1-7 写操作行·留痕 period·跨页广播·goto/apply_preset / 两处【报告期管理】入口跳转 / A2 期级备注 period_memo / 旧对话框退场）/策略评估·阶段一·阶段二（取数与 median / 22 项与池别 / 回写 / worker / 弹窗）/右键查看行情（百度股市通）/日志）
python scripts/screen_crosscheck.py  # 筛选页口径交叉校验：48 条恒等式（引擎集合 == 独立暴力实现 + 行业统计四条求和恒等式，约 56s）
python scripts/quote_crosscheck.py           # 实时快照口径交叉校验（联网，约 4s）
python scripts/quote_crosscheck.py --offline # 同上，21 条构造用例，不联网
```

## 结构

```
app.py                 入口（日志最先初始化）
core/api.py            百度接口封装（重试、分页、字段归一化）
core/applog.py         日志：分级 + 控制台 + 按天轮转文件（保留 14 天）
core/swmap.py          申万映射表：本地快照加载 + 内存索引 + 联网刷新 + 在市股票池 + `members_of`（按二级 / 一级行业代码反查成分股，零请求）
core/store.py          SQLite 库：评分快照 + 每日指标 + 历史日线 + 停复牌 + 股票主数据 + 除权事件（落库 / 读取 / 裁剪 / 清空）
core/strategy_filter.py 策略筛选引擎（纯逻辑，不依赖 Qt）：CSV 解析/编码/分隔符/标题行 + 代码归一化 + 文本 NFKC + 列快照提取（extract_column_payload）+ 交集/排除链求值（字段值可经适配器 getter 按导出字符串取值）+ 失效跳过
core/strategy_store.py 策略筛选存储：公共 CSV 文件库（data/strategy/library.json + csv/<id>.csv，跨页共享）+ 按页策略链（data/strategy/<target>/chains.json）+ 步骤专属列快照（<target>/steps/<step_id>.json，求值与公共库解耦）+ 导入即复制托管副本 + 解析/快照缓存；页面适配器定义在各自页面模块（字段=列表全部列，标签=导出表头）
core/tsdaily.py        daily_basic 取数 + 申万回填 + 市值分档（五档常量与配色）
core/daily.py          daily 取数（全市场逐日 5 请求：行情/因子/市值/涨跌停/停复牌）+ 前复权 + 缺口核算
core/basic.py          stock_basic 取数（L/D/P 三状态 = 3 请求）：上市日/退市日/上市状态，解决幸存者偏差
core/report_period.py  报告期纯函数：季末分类 Q1/H1/Q3/FY/PARTIAL + 法定截止 + 状态机（缓冲 30 天/连续 2 次无变化/稳定 60 天自动封存）+ 默认对比对选取；不依赖 Qt/网络/sqlite
core/holder_num.py     股东户数：stk_holdernumber 分页取数（5500/页 offset 续翻）+ 解析（最新非空、同值不算修订、冲突标记）+ 三层入库（raw 只增 / cur 物化 / revision 审计）+ period_stat/run 台账 + as_of 时点查询 + build_change_rows 两期对比行
core/top10_holder.py   十大股东：top10_floatholders / top10_holders 单股区间取数（非季末丢弃）+ 规范排序全序（同额并列/同名标记/sha1 签名）+ 六张表（raw 只增 / board 榜头 / cur 当前口径 / period_stat 覆盖 / ingest_run 日志 / manual_merge 合并规则）+ 两期对比六状态（同名合计、缺失不填 0；`StockCompareRow` 含 `prev_rank` 与派生 `rank_delta` / `rank_change` / `change_pct`）+ 跨股聚合（累计持股/四类变动只数/退出与不可比）+ 股东持仓明细 + 读取层手工合并折叠 + 聚合 LRU 缓存 + 按期全市场回填（`fetch_period_raw` / `ingest_period` 单事务落库与回滚 / `_write_period_stat` 库内聚合 / `period_catalog` + 回填过程日志（开始/逐页/规范化/写库进度/完成耗时/取消/失败）+ 按期全市场明细 `period_holders`（`WHERE dataset,end_date` 走 `idx_cur_top10_end`、默认排除北交所、套手工合并 `merge_board_rows`、`top10_board.versions`、LRU 2 缓存 + `invalidate()` 清空）（2692 行）
core/period_archive.py 报告期档案（docs/42 P0）：period_note / period_file / period_link / period_item_log / period_memo / period_eval_item / fact_fina_period / stat_ind_median 八张新表（只建新表、旧表只读；旧库 `ensure_schema()` 自动补列/补表）+ 期次总览派生（三数据集覆盖 / 缺口 / 全市场 80% 阈值 / 窗口外与未到期区分）+ 档案保存（单事务 upsert note + 删改重写条目、保留同 path/url 的 added_at）+ 校验与纯函数（URL 仅 http/https 白名单、标签/标题/备注上限、扩展名白名单、类别猜测）+ A 组（docs/44：托管副本 safe_stem / hosted_rel_for / hosted_abs / sha256_file / copy_with_sha256 原子替换与 host_file；内容去重 find_same_content 走 idx_period_file_sha / format_duplicate_note；引用计数回收 hosted_ref_count / unlink_hosted / SaveResult.hosted_removed / DeleteResult.hosted；只读体检数据层 fetch_check_targets / classify_check_target / CheckReport；打开优先级 resolve_open_target / entry_status；批量导入推断 guess_doc_type / guess_period_from_name / suggest_import_entry）+ B 组 B1（docs/45：`extract_urls` 从任意文本提取全部合法 http/https 链接——整串先试、正则扫描到空白或中文标点、剥尾部 `.,;:!?)]}>'"…`、过 `validate_url`、去重保序，不联网；弹窗粘贴分享文案靠它归一）+ B 组 B2（docs/45：`MAX_THESIS = 1000` / `clean_thesis` 校验超长、`period_note.thesis` 列 + `_migrate_columns` 旧库幂等 `ALTER TABLE` 补列、`ArchiveRow.thesis` / `ArchiveDetail.thesis` / `summary_flat`（备注优先，否则 `要点：…` >60 字截断）、`archives(keyword, tag)` keyword 命中 thesis + 标签精确匹配（`,` 包裹转义 LIKE）、`save_archive(thesis=None)` 保留旧值并计入空档案判定、`TagStat` + `tag_stats()`、`TodoRow` / `todo_of` / `deadline_text` + `todo_scan()` 单条聚合 SQL）+ B 组 B3（docs/45：`period_item_log` 建表（11 列 + `idx_period_log_end` / `idx_period_log_code`，无外键无 actor）+ `MAX_LOG_VALUE = MAX_LOG_SUMMARY = 200` / `LOG_LIMIT = 200` / `LOG_ENTITIES`（阶段二追加 `eval`） / `LOG_ACTIONS` / `LOG_ACTION_LABELS` / `LOG_FIELD_LABELS` / `LogEntry`（`at` 追加在末尾）+ `_log_clip`（折叠空白、超长取 199 字 + `…`）+ `_log_file_key` / `_log_link_key` + `diff_archive(old, new, ts_code, end_date)` 纯函数 diff（首建合并 1 条 create；note 四字段 → 文件（path 身份）→ 链接（url 身份）；`title/doc_type/pub_date/note` 逐字段 update、`storage` 走 host/unhost，结论·类别·链接类型存中文）+ `PeriodArchiveStore._read_detail`（`archive()` 与 `save_archive()` 共用）+ `_write_log(conn, entries, now)`（白名单校验、非法抛 `PeriodArchiveError`、文本列截断）+ `logs(end_date, ts_code="", limit=LOG_LIMIT)`（`seq` 降序）+ 四写入点同事务留痕（`save_archive` / `delete_archive` / `remove_file` / `remove_link`）+ `SaveResult.logged` / `DeleteResult.logged`）；C 组（docs/46：`LOG_ENTITIES` 追加 period、`LOG_ACTIONS` / `LOG_ACTION_LABELS` 追加 freeze/reopen/fetch/backfill、`PERIOD_LOG_ACTIONS`、`log_period_event(end, action, …, target/summary/old_value/new_value/field)` 独立事务写 1 条期次留痕 + A2 `MAX_PERIOD_MEMO = 500` / `clean_period_memo` / `period_memo` 表 / `memo_of` / `set_memo` 空串删行）+ 删除语义 v2（`delete_archive` 提交后按引用计数回收托管副本，并同删 `period_file.path` 登记的原文件：跨档共用保留 / 不存在记 missing / 删除失败只记日志不回滚；`DeleteResult` 增 `originals_removed` / `originals_missing` / `originals_shared` / `originals_failed` 与 `disk_removed`；`remove_file` / `remove_link` 口径不变）+ 阶段二评估表（`period_eval_item` / `fact_fina_period` / `stat_ind_median` 与 4 个显式索引）（3419 行）
core/quote.py          实时快照取数（新浪/腾讯，全市场 12 批约 4s）：解析 / 三态判定 / 三层申万聚合（一次遍历，涨跌停只判一次），不依赖 PySide6、不碰数据库
core/quote_store.py    快照落库：独立库 data/quote.db 三表（最新/上一份/刷新日志）+ 一二三级行业码，不碰 rating.db、不存派生值；老库自动补列并回填
core/screen_query.py   筛选条件/参数域校验 + 市场日历（daily_ingest 台账 6ms）+ 股票池 + 分块取数
core/screen_engine.py  突破判定引擎：分块流式 + array 紧凑装填 + 每股单遍单调队列 + 前复权 + 归并三模式
core/screen_agg.py     行业命中统计：一级/二级的只数·池·命中率·次数·占比（分子分母同源、池<10 不给命中率、未分类置底）
core/screen_live.py    实时快照 → 内存临时 bar：refresh_context() 筛选前刷新（取数→落库→内存快照）/ load_live() 读已落库快照，两者共用同一套六态判定（同日/过期/无快照/盘中/可用/未勾选），停牌不生成 bar
core/screen_cache.py   会话内结果缓存（条件指纹 + 数据签名，LRU 4；失效键用 max(trade_date)，不用 mtime）
ui/main_window.py      主窗口：左操作列表 + 右 QStackedWidget；`goto_operation(op_id, code, *, end_date, dataset)` 扩参 + 跨页刷新广播 `_broadcast_data_changed`（`data_changed` → 其它页 `refresh_from_peer`，`_broadcasting` 防环；docs/46 C1）（259 行）
ui/table_page.py      多页共用骨架：状态外发 / worker 保活 / 折叠 / 排序分页 / 列宽策略（评分/实时/每日指标/股票筛选/股东变化/十大股东/历史日线）
ui/stock_quote.py      右键「查看行情（百度股市通）」共享模块：normalize_stock_code / stock_quote_url / open_stock_quote / add_quote_action（五个列表页共用，零依赖、不碰 UI 状态）（117 行）
ui/rating_page.py      诊股评分页（单一面板：数据动作 + 六项并列条件 + 策略筛选入口 + 表格；接入 StrategyPageMixin）
ui/strategy_mixin.py   策略筛选页面粘合：按钮状态/状态标签/打开面板/保存重算/重置停链（评分页、每日指标页、全市场行情页、股票筛选页共用）
ui/strategy_panel.py   策略筛选面板：策略链维护（步骤/排序/启停/刷新快照）+ 合并操作面板（导入文件 + 解析设置 + 选作用列/字段/规则）+ 公共 CSV 文件库（搜索/预览/删除）
ui/swlive_page.py      申万行业实时行情页（一级/二级/三级行业 + 行业内个股 + 单股详情；四视图 QStackedWidget；面包屑逐级可点、Esc 逐级返回；手动刷新，快照仅内存不落库）
ui/swquote_page.py     全市场实时行情页（5581 只个股明细 / 关键词 + 六维筛选 / 排序分页 / 列显隐 / 启动恢复上次快照 / 策略筛选入口）
ui/tsdaily_page.py     每日指标页（市值/估值/流动性 + 申万归属 + 规模分档 + 补数 + 策略筛选入口）
ui/holders_page.py     股东变化页（股东户数两期对比：期次下拉默认对 / 关键词+申万行业+方向+变化率区间+排除异常值 / 11 列 / 默认变化率升序 / 减少红-增加绿 / 导出 / 拉取+读取本地 / 【报告期管理】跳报告期管理页并预选当前期（docs/46 C2/C3；`data_changed` + `refresh_from_peer`））（1032 行）
ui/top10_page.py       十大股东页（一类三视角：单股 12 列 1004px（新增「名次变化」「变动比例%」；档案条=股名/申万行业/口径/两期+公告日/本地期数/覆盖，KPI 摘要条=合计/较上期/集中度/状态计数，12 列表头 + 全列行 tooltip，导出 8 列自包含元信息 + 12 列）/ 跨股 10 列 960px / 多股按期全市场明细 11 列 990px：股票代码/名称/股东名称/类型/行业（申万一级 / 二级，本地 SwMap 零请求）/持股数/比例/流通比例/变动/名次/公告日、默认股票代码升序、每页 50–1000（无「全部」）、关键词三合一（股东名/代码/名称，空格多词 AND）+ 股东类型 + 重置、期次池 `period_catalog ∪ list_periods` 含「（未回填）」占位、四态档期状态标签（复用 `top10_period_dialog` 纯函数与配色）、未回填空态 + 样本/多公告/同名重复警示、双击不弹窗（行业 / 完整代码 / 比例 / 公告 / 合并标注见单元格悬停提示）、导出全量 12 列含 `ts_code` 首列；单股拉取近 4 期或全部历史、两期下拉各自让开、同名重复手工合并；跨股 ≥2 只 / 含已退出 / 样本警示 / 双击跳转与明细（延迟开窗只弹一次）；跨股与多股共享【回填本期/刷新本期】（三态 回填/刷新 → 取消 → 取消中…、单期互斥、后台 worker 进度与取消、完成后零请求重载与覆盖提示）+【报告期管理】三视角恒显（**单股视角也显示【报告期管理】**，C2/C3 起跳报告期管理页并预选当前期次 + 当前口径、旧对话框退场；row1 间距 6 + `cb_scope` 84 防单股行溢出，docs/45 P1-8；`data_changed` + `refresh_from_peer`，docs/46 C1），多股隐藏对比期控件；类型筛选失效时自动回退「全部」并重滤；股票选择框 `stockPicker`：可编辑下拉 + 输入代码 / 名称片段实时过滤（`PopupCompletion` + `MatchContains`、忽略大小写、最多 12 行）、淡蓝底 / 常亮蓝边 / 右侧常亮「▾」箭头（鼠标穿透、随高度重排）、唯一名称命中回车自动选股 / 多只提示从下拉选）（3255 行）
ui/top10_period_dialog.py 十大股东报告期状态纯函数与列常量（C3 起旧对话框 `Top10PeriodDialog` / `Top10PeriodModel` 已退场：只留 `PERIOD_COLUMNS` / `PERIOD_KEYS` / `STATE_FULL·STATE_SAMPLE·STATE_NONE·STATE_RUNNING` / `STATE_COLORS` / `period_state` / `period_cell` / `period_tooltip`，被 top10_page 多股档期标签与自检复用；不读写库、不 import 任何页面或对话框）（98 行）
ui/top10_detail_dialog.py 股东持仓明细弹窗（只读 10 列 908px：两期持股与变动 + 申万一二三级行业现取；汇总条给出合计/变动/四类只数；由跨股视角双击打开）
ui/periods_page.py     报告期管理页（期次总览表 + 右栏摘要条/「本期写操作」行（封存/重开 · 拉取/刷新户数 · 口径▾ · 回填/刷新/取消；`_write_*` 状态机 + `apply_preset` + `refresh_from_peer` + `data_changed`；docs/46 C1）/搜索/五 Tab：股票档案（选期档案表，备注列走 `summary_flat`（备注 → 要点回退）与行 tooltip 追加「研报要点：…」+ 文件/链接条目明细、表头排序、新建/编辑/删除、打开/移除、复制；明细状态「托管」/「副本缺失」/「缺失」/「已变更」）+ 数据集覆盖（三行十列）+ 修订日志 + **待办**（`TodoModel`：报告期/类型/待回填/待补附件/待核对/期限六列，琥珀标有待办与已过期、`—` 灰显、逐列 tooltip 口径、汇总条 `待办 N 期 · …`、双击跳该期并回 Tab1；空态/错误态文案）+ **操作留痕**（`LOG_COLUMNS` 5 列 112+60+140+56+190=558：时间（`fmt_time_short` → `MM-DD HH:MM`）/代码/对象/动作/摘要；`LogModel` 只读、按动作着色（create·add·host 绿 / delete·remove·unhost 琥珀 / update 深灰，未知动作原样显示）、整行 tooltip 含动作全称+摘要+`old → new`+时间；`lb_log_info` 汇总「本期留痕 N 条（最多显示 200 条）· 保存 / 删除 / 移除 档案、封存 / 重开 / 拉取 / 回填 时自动记录」/ 空态「本期暂无操作留痕 · 保存 / 删除档案、封存 / 重开 / 拉取 / 回填后在此留痕」/ 错误态「操作留痕读取失败 · 点【刷新】重试」；`_refresh_right_panel` 末尾 `_refresh_logs()`，保存/删除/移除/封存/重开/拉取/回填/改期级备注后经 `reload()` 自动刷新）；筛选 年份/类型/状态/标签（`cb_tag`：`全部` + `{tag}（{n}）`，选中后同时筛左表期次与右栏档案，criteria 追加 `标签 {tag}`，无命中空态 `本期无「{tag}」标签的档案 · 清空标签筛选或换期`）/股票/仅有档案；一键体检（只读 worker + 报告缓存 / 明细「报告优先、无项回退实时」/ 三态按钮 / 期次右键体检全部期）；导出 16 列（前 15 列不变 + 末列「研报要点」）；右键菜单；`Ctrl+F` 搜索；C 组：覆盖 Tab 顶部期级备注行 +【编辑期级备注】、FOOTER「本页管 期次 / 档案 / 写操作（封存·重开·拉取·回填）…」）+ v2 批量建档（工具行【批量建档…】→ `BatchArchiveDialog` 选 CSV 预览（代码/名称/状态/说明）与默认勾选自动导入 → `start_batch(codes, auto_import)` + `PeriodBatchWorker`（`_batch_running` 互斥锁定、进度、取消当前后停止、`_emit_busy`、`shutdown` 终止、完成 `reload` + 回执 `summary_text` 并弹 `detail_text`）；删除档案确认/回执改为三态（托管副本 / 原文件 / 无文件）并汇报磁盘删除与保留明细）（3653 行）
ui/period_archive_dialog.py 报告期档案弹窗（新建/编辑 880×700：股票可过滤下拉 + 只读报告期 + 结论 + 标签 chip + 备注 ≤2000 + 研报要点 ≤1000（`ed_thesis` 78px + 计数 `n/1000`，超长截断并 `#warnHint`「研报要点最多 1000 字（超出部分已截断）」，计入 dirty 与空档案判定；只填要点也可保存）+ 文件 6 列（含「存储」列）/链接表 + 纳入托管 / 取消托管（会话副本即时删、已落库保存后回收）+ 批量导入确认表 + 去重提示 + 链接行内添加 + 空档案拦截 + dirty 标题与关闭确认 + `Ctrl+Enter`/`Esc`；`open_local_path` / `open_external_url` 打开前再校验）+ B 组 B1 粘贴识别（`ed_url.textChanged` + 「长度变化 > 1」守卫 → `extract_urls` 归一为首个链接并给 hint；多链接只填第 1 个并 `#warnHint`；不读剪贴板、不 import `QApplication`；`_clear_url_input` 清空时同步 `_url_prev`）+ B 组 B2 研报要点（`load_archive` 回填 `thesis`、`save()` 传 `thesis=ed_thesis.toPlainText()`）+ v2 新建档案【自动导入结构化信息】（`PeriodImportWorker` + 后台线程、只读预览框、进度/取消、关闭先取消、导入中禁保存；`apply_import(bundle)` 写入备注/研报要点/链接：同内容覆盖、手工改过后追加、链接按 URL 去重；编辑态禁用）+ 策略评估·阶段一（结论行下「策略评估」区：池别 4 选 1（核心/观察/剔除/待核池）+ P0 五项状态（未评/待核/通过/否决/不适用）与一句话依据 ≤40 字 + 6 项期级口径（负债率/行业层级/海外占比分母/OCF 覆盖/OCF 净利/FCF 定义）+ 只读策略块预览 + 【写入策略块】显式写入备注头部（≤400 字，块恒在头部；超长只裁正文尾部）并同步 `策略:`/`V-` 标签（超 20 个或单标签超 12 字报错不静默丢）；控件有改动未写入时 `save()` 拦截；期级口径行在档案保存成功后写 `period_memo` 头部（超 500 字则保存前拦截）；编辑态从备注块 + 标签 + 期级备注恢复；`apply_import` 保块在头部不被覆盖；`_state_key` 含策略控件；不改库结构）+ 数值评估·阶段二（策略区下【运行数值评估】/【取消评估】按钮 + 勾选「评估后填入策略控件」+ 状态行 + 只读结果面板；`PeriodEvalWorker` 后台线程 + QThread、当前口径传入、完成 / 失败 / 取消回执；评估中与导入 / 保存 / 写入互斥、关闭先取消后关闭；非年报期禁用并提示；点击评估只把池别 + P0 五项填回表单（仍需【写入策略块】+【保存】），不直接写档案、不产 veto）（2950 行）
ui/period_check_worker.py 报告期档案体检只读 worker（QObject：自建 `mode=ro` 连接、只 stat、不写库；进度信号；取消走 E04；错误码 E01–E04；不碰 `store._connect`）（166 行）
core/period_import.py   报告期结构化导入纯逻辑（不依赖 Qt）：13 个 Tushare 来源（披露日程 / 财务指标 / 三张表 / 分红 / 盈利预测 / 公告 / 研报 / 机构调研 / 股东户数 / 十大股东与流通股东）逐源解析与降级（ok / empty / denied / error）；时间窗口与报告期参数；备注与研报要点分节排版（`render_bundle` 预览）；`normalize_ts_code` / `to_tushare_code`；CSV 清单解析（`decode_csv_bytes` 编码容错、`parse_code_csv` 表头/后缀/重复/无效行）；`batch_create_archives` 批量建档（默认自动导入，无数据不建空档案、已有跳过、取消标剩余 cancelled）；`_build_params` 修复（三表 `period` + `report_type='1'` / 指标 `period` / 分红 `end_date`；`_latest` 前先按 `end_date==compact` 过滤 `_period_rows`）；`default_poster(api, params, fields="")` 支持显式字段；`ImportBundle` / `CsvParseResult` / `BatchResult`（1216 行）
ui/period_import_worker.py 报告期结构化导入后台线程（`PeriodImportWorker` / `PeriodBatchWorker`：QThread 内调用 `fetch_period_info` / `batch_create_archives`，progress / done / failed 信号，取消走 E04，不直接碰 UI）（122 行）
ui/period_batch_dialog.py 批量建档弹窗（`BatchArchiveDialog`：选 CSV → 解码解析 → 代码/名称/状态/说明预览表 → 默认勾选「自动导入结构化信息」→ 确认返回 `codes` 与 `auto_import`；已有档案标跳过、不在册标失败）（270 行）
core/period_strategy.py 策略评估·阶段一纯函数（不依赖 Qt / 不读写库；docs/48 §3/§6）：池别与 P0（T01–T05）选项、`build_strategy_block`（`#策略评估 v1｜期=…｜池=…` 头部块 ≤400 字，超长逐级压缩依据 40→24→12→0）、`strip_strategy_block` / `merge_memo_strategy_block`（块恒在头部，超 `MAX_MEMO` 只裁正文尾部）/ `parse_strategy_block`、`sync_strategy_tags`（保留用户标签 + 池别标签 + 待核/否决 `V-*` 旗标，走 `normalize_tags` 超限抛 `PeriodArchiveError`）、期级口径行 `build_params_line`（130 字）/ `parse_params_text` / `strip_params_line` / `merge_period_params`（`period_memo` 头部，超 500 只裁尾部）、`PARAM_SPECS` 6 项与 `DEFAULT_PARAMS`、`pool_from_tags` / `strategy_enabled`（471 行）
core/period_eval.py     数值评估·阶段二核心纯逻辑（不依赖 Qt；docs/48 §8）：22 项 `ITEM_SPECS`（P0 5 / P1 10 / P2 7，`can_veto` 全 0）与 `ITEM_BY_CODE`；`FETCH_FIELDS` 6 接口显式字段；`fetch_fina_period`（5 接口 × 3 年报期，`fina_mainbz` 近 2 年；三表 `report_type='1'`；逐源降级；可取消）；`convert_fetch_rows` / `_pick_dividend_row`（`实施` + 有 `base_share` 优先）；`save_facts` / `load_facts`（`fact_fina_period`）；`compute_median_stats` / `ensure_ind_median`（按需物化逐成分取 `fina_indicator.debt_to_assets`，剔金融 / ST / 值域外；二级 `n<10` 退一级；`params_key` 缓存命中零请求）；`overseas_breakdown`（境外 / 境内关键词 + 排除表 + 对账差 + GeoHHI）；`evaluate_from_facts`（22 项逐项口径、`derive_pool` 四池 + `GATE_ORDER`、非年报全 `na`、自动路径永不 veto）；`validate_item_row` / `save_eval_items` / `load_eval_items`（整组覆盖 + 留痕 `entity='eval'`）；`format_eval_summary`；`apply_outcome_to_archive`（备注块 + 策略标签 + 期级口径）；`evaluate_stock` 编排（取数 → 事实 → median → 22 项 → 落库 → 可选回写）（2141 行）
ui/period_eval_worker.py 数值评估后台线程（`PeriodEvalWorker`：QThread 内调 `evaluate_stock`，`progress` / `done` / `failed`（取消 E04 / 异常 E03）；不直接碰 UI）（79 行）
ui/daily_page.py       历史日线页（单股时间序列 / 单日全市场横截面 + 前复权 + 逐日全市场入库 + 名称回退 dim_stock + 映射状态跳转）
ui/screen_page.py      股票筛选页（历史日线形态筛选：M 天窗口 × N 日参照 / 12 默认列（含一级+二级行业）+ 7 可选列 / 五态 / 确定式进度与取消 / 右侧行业抽屉 300px + 二级级联 / 导出 / 策略筛选：19 列适配器、顶部入口、扫后自动套链、清空停链）
ui/screen_worker.py    筛选页后台线程（自建只读连接 / 进度 / 取消；sqlite 连接只在创建它的线程里用）
ui/registry.py         操作项注册表（新增操作项在此登记）
ui/status_bar.py       状态栏：四段文案 + 进度条
scripts/selfcheck.py   离线自检（16589 行 / 2943 项断言；十大股东：P0 段「11.5)」+ S4 回填段「11.6)」+ 多股按期全市场明细段「11.7)」+ 股票选择框过滤 / 箭头 8 条 + 户均持股 / 前十机构占比 7 条（is_institution / per_holder_shares / stock_kpi 机构字段与文案 / stock_context 跨表上下文）；报告期档案段「11.8)」132 条 + A 组段「11.9)」153 条 + B 组段「11.10)」173 条（B1 28 条：P1-8 三视角常显【报告期管理】+ P1-10 `extract_urls` 与弹窗粘贴识别；B2 67 条：`period_note.thesis` 建表 / 旧库迁移 / 校验 / 搜索 / `summary_flat` / `tag_stats` 与标签筛选 / `todo_scan` 与待办 Tab / 弹窗研报要点区 / 导出 16 列表头同步；B3 78 条：`period_item_log` 表与 2 索引 / 旧库自动补建 / 常量与 `_log_clip` / `diff_archive` 纯函数 / 新建合并 1 条 / 结论·标签·备注·研报要点增量 update / 文件 add（manual·import）·remove·四字段 update·host·unhost / 链接 add·update·remove / 原样再存 0 行 / `delete_archive`·`remove_file`·`remove_link` 留痕 / 同事务原子性（写日志失败整笔回滚 + 非法 entry 抛错）/ 截断与隐私（不写路径·hosted_rel·URL·正文）/ `logs()` limit·ts_code·降序 / 操作留痕 Tab 结构·5 列值·着色·空态·错误态·reload 刷新 / 旧表未变守门）+ C 组段「11.11)」60 条（P1-7 写操作行 384≤436 / 联动 / 封存·重开 / 拉取·回填·取消·失败 / 互斥 / 跨页广播 / apply_preset / goto_operation / log_period_event / 文案 / 守门）+「11.12)」11 条（两处【报告期管理】跳转 + 兜底退场 + MainWindow 集成）+「11.13)」27 条（A2 period_memo / memo_of / set_memo / 覆盖 Tab 期级备注 / 编辑对话框 + 留痕 update·memo / 异常与留痕失败 / 旧对话框退场守门）；11.6-C 与尾段删旧对话框断言后保留纯函数与列常量 8 条；+ 策略评估·阶段一 16 条：纯函数 9（池别与开关 / 块格式 / 超长压缩 / 合并·替换·剥离 / 备注超长只裁正文 / 解析往返 / 标签同步 / 标签超 20 抛错 / 口径行生成·合并·替换·截断）+ 弹窗 7（新建态默认 / 未写入保存拦截与预览 / 写入块·标签·挂起口径 / 口径改动需重写入并保存落库 / 编辑态恢复 / 自动导入保块 / 期级备注超 500 拒写）+ 策略评估·阶段二 31 条（清单与常量 / derive_pool 四池 / fetch 参数与显式字段 / 降级与两参 poster / 分红行选取 / 事实往返 / median 物化·缓存·退级 / SwMap.members_of / evaluate_stock 端到端 / P0·P1·P2 逐项 / 二次缓存与留痕 create→update / 非年报全 na / 亏损年与 watch / veto 拒产 + 四类校验 / Q01 口径切换 / Q05 累计 / 摘要格式 / 回写无档案与有档案 / worker 三态 / 弹窗按钮·互斥·取消·填入·保存·不填·关闭）；11.14 右键查看行情（百度股市通）16 条（共享模块 / 代码规范化 / URL 双重编码与用户样例逐字一致 / 实际打开不带 name / 打开失败与非法代码 / 菜单项 / TsModel·RatingModel row_at / 十大股东三视角目标 / 页面右键策略与 tooltip））
scripts/quote_crosscheck.py  实时快照口径交叉校验（联网约 4s；--offline 跑 21 条构造用例；刻意独立实现、不复用 core.quote 常量）
scripts/screen_crosscheck.py  筛选页恒等式校验（48 条：集合相等/窗口不含判定日/复权翻转/样本不足/三模式自洽/表现列起点固定为首次突破日/行业统计 Sum==只数·命中≤池·未分类置底）
scripts/build_sw_map.py  刷新申万行业映射表（薄壳，逻辑在 core/swmap.py）
data/sw_l2_map.csv     股票 → 申万一级/二级/三级映射（5579 行，仅在市）
data/sw_l2_catalog.csv 二级行业目录（131 个，含成分数）
config/local.example.json  本地配置模板（复制为 config/local.json 填 Tushare token；local.json 不入库）
data/rating.db         评分快照库（SQLite，首次查询后自动生成；1.6GB 分析库，实时快照**不写这里**；不入库）
data/quote.db          实时快照库（SQLite，独立文件，latest / prev / refresh_log 三表，约 2.3MB；不入库）
data/backup/           历史备份与已删死代码（qa/旧库/历史看板页源码；不入库）
data/strategy/         策略筛选：公共 CSV 文件库（library.json + csv/<id>.csv，跨页共享）+ 各页策略链（<target>/chains.json）+ 步骤列快照（<target>/steps/<step_id>.json，求值只读快照）；首次使用策略筛选后生成；不入库
data/report_files/      报告期档案托管副本（data/report_files/<期次>/<代码>_<类别>_<安全标题>_<sha8>.<ext>；仅本应用复制的副本，用户原文件不动；请与 data/rating.db 一起备份；不入库）
logs/app.log           运行日志（按天轮转，历史文件 app.log.YYYY-MM-DD；不入库）
docs/01-需求分析-诊股评分.md   接口/交互/需求分析 + 口径疑点
docs/02-接口评估-申万行业.md   Tushare 申万接口评估 + 与百度对齐验证
docs/03-数据设计-取数入库逻辑.md  数据分层/逻辑表/取数时序/写入点/降级矩阵
docs/04-评估-数据入库与表设计.md  入库收益成本评估 + SQLite 表设计（含实测）
docs/05-设计总览-需求软件数据.md  需求设计 / 软件设计 / 数据库设计 汇总
docs/07-接口评估-Tushare个股信息.md  个股信息类接口权限/粒度实测 + 接入分层建议
docs/08-接口评估-daily_basic.md  单个接口深度评估：18 字段可用性 / 6000 行截断 / 筛选维度设计
docs/09-评估-列宽与取数扩展.md    列宽不可调根因 / 两页复用度量化 / 多日取数三级方案
docs/10-排查-取数卡死与控制台阻塞.md  取数卡死根因（日志同步写控制台被内核挂起）+ py-spy 排查手法
docs/11-实施-行业筛选修复与二级筛选.md  一级行业筛空根因（解包反了）+ 二级筛选可行性评估与实现
docs/12-接口评估-daily历史日线.md  daily 接口实测（6000 截断/未复权/停牌无行）+「历史日线」页需求设计 + 8 条决策结论
docs/13-实施-历史日线页.md  实施记录：表结构 / 两种取数轴 / 复权口径 / 保留策略 / 已知限制
docs/14-评估-批量入库组批与并发化.md  批量入库能否「多天组批 + 并发请求」的评估与实测
docs/15-实施-四项缺陷修复.md  四项缺陷修复实施记录（含一次自我否决）
docs/16-评估-日线数据连续性与完整性检查.md  按交易日粒度的连续性与完整性体检设计
docs/17-需求-申万实时行情页.md  实时行情页需求评估 + PRD + 交互设计 + §6 ST 涨跌停口径修订（实测依据）
docs/18-需求-全市场个股实时行情页.md  全市场个股页需求评估 + 交互设计 + 表设计（§4.3.1 快照落库的最终方案与实测容量）
docs/19-需求-二级行业信息与统计.md  二级行业需求分析（**二级视图已并入 docs/20 作废**；仍有效：§1.4 申万标准来源与三级数据现状、§7.4 l2_code 迁移设计）
docs/20-需求-申万行业行情二三级.md  swlive 扩二三级行情：评估 + 实施记录（§2.3 三层聚合 283ms、§2.5 列宽实测、§10 定案、§13 改动清单与五个坑）
docs/21-需求-股票筛选页.md  股票筛选页需求与交互设计（M/N 参数模型、10 条口径、实时开关影响矩阵、五态、验收清单）
docs/22-设计-股票筛选页取数与判定.md  取数与判定设计（路线选型实测、算法伪代码、16 条恒等式、任务分解、§20 实施记录）
docs/23-评估-行业命中统计.md  行业命中统计评估与实施（三种口径对比、命中率 150% 的成因、抽屉 300px 与紧凑列集、§10 实施结果）
docs/24-评估-二级统计与突破后表现列.md  二级统计噪声实测 + 表现列（起点固定为首次突破日）的评估与实施
docs/25-评估-历史日线增量拉取.md  增量拉取评估：缺口核算 / 补数顺序 / 半完成日窗口（§5-R2）
docs/26-实施-历史日线增量入库.md  增量入库实施记录（`run_incremental` / `gap_days` 实测 / 裁剪保留策略未改 / §11 2026-12-24 增量也同步股票主数据）
docs/27-实施-评分清除范围收缩.md  【清除数据】收缩为只清诊股评分两表（§26 范围边界）
docs/28-修复-每日指标当日未生成回退失效.md  daily_basic 当日未生成时回退失效的根因与修复（`TsDailyNotReady`）
docs/29-评估-策略筛选.md  策略筛选：需求讨论与评估 + 实施记录（§14 按页隔离 → §15 公共文件库 → §16 步骤列快照解耦 → §18 每日指标页接入 → §20 全列字符串匹配 + 全市场行情页接入 → §21 入口移到顶部 → §23 导出/解析注释行互操作 → §24 股票筛选页接入）
docs/30-整理-仓库清理与提交准备.md  目录清理、文件清单、文档索引核对、`.gitignore` 与提交说明
docs/31-评估-股东变化页.md  股东变化观察页评估：Tushare 股东接口实测、数据口径、页面方案与待确认项
docs/32-设计-股东报告期管理.md  股东报告期规整与版本管理：三层模型、期次状态机、as_of 时点查询、新表设计与管理对话框（§10 已实施：S1/S2/S3 + 自检 1655）
docs/33-评估-十大股东页.md  十大股东页评估与设计：接口实测（无 rank / 6000 封顶 / 非季末行）、六张表、规范排序与同名合计口径、双视角交互、S1–S5 任务拆分（§12 已实施 P0 S1/S2/S3/S5，自检 1947；§13 已实施 S4 回填包，自检 2074；`docs/35` §10 已实施多股第三视角，自检 2126；`docs/36` §10 已实施方案 A 将多股改为按期全市场明细，自检 2181；`docs/37` §8 已实施方案 A2 加行业列并取消多股双击弹窗，§8.5 已修复全部 P2 遗留，自检 2200；`docs/38` 已实施单股面板信息扩展（12 列 / 档案条 / KPI / 名次变化 / 变动比例% / 导出元信息），自检 2228；同日 §8 追加股票选择框输入过滤 + 箭头明显化，自检 2236）
docs/34-评估-十大股东数据面板.md  十大股东数据面板评估：数据口径 / 字段 / 筛选 / 跨股横向对比 / 分析结论与优先级（只评估未改代码；实测补记见 docs/33 §13.6）
docs/35-评估-单股面板多股化.md  单股面板多股化评估与实施：能否把「单股」原地改成多股跨股股东查询（可行性逐项 / 方案 A–D 对比 / 推荐新增第三视角「多股」；评估后已按方案 B 实施，§10 实施记录，自检 2126；§5/§10 并排矩阵已于 2026-12-19 被 `docs/36` 方案 A 取代，多股=按期全市场明细长表）
docs/36-评估-多股页重新定位-按期全市场十大股东明细.md  「多股」页重新定位评估与实施（方案 A）：按期看全市场股票×股东的十大股东明细（代码+名称+股东信息）、按期回填复用 + 档期状态管理 + 多次回填幂等；2026-12-19 已实施方案 A——替换 `docs/35` 并排矩阵，新增 `period_holders()` + 长表页面（§10 实施记录，含偏差与 QA 验证，自检 2181）；后续 `docs/37` 方案 A2 加行业列、取消多股双击弹窗（自检 2200）
docs/37-评估-多股页取消双击弹窗.md  「多股」页取消双击弹窗评估与实施（方案 A2）：多股列表 10 → 11 列（新增合并「行业」列 `一级 / 二级`，990px ≤ 面板内宽 1006）、多股双击不再弹窗、导出 12 列含行业、跨股双击延迟开窗修「弹两次」；2026-12-19 已实施（§8 实施记录，含偏差与 QA 验证；§8.5 已修复全部 P2，自检 2200）
docs/38-评估-单股面板信息扩展.md  单股面板信息扩展评估与实施（保留单股视角并补足单股独有信息）：P0 档案条 + KPI 摘要条 + 12 列表头 / 全列行 tooltip + 导出 8 列自包含元信息；P1 单股 10 → 12 列 1004px（新增「名次变化」「变动比例%」）、`StockCompareRow.prev_rank` 与 `rank_delta` / `rank_change` / `change_pct`；2026-12-19 已实施（§4 实施记录，§5 自检 2200 → 2228）；§8 追加股票选择框输入过滤（`PopupCompletion` + `MatchContains`）与右侧常亮「▾」箭头，自检 2228 → 2236
docs/39-评估-五档盘口页面与特征扫描.md  全市场五档盘口页（腾讯 `qt.gtimg.cn` 五档实测 / 独立 `data/orderbook.db` 入库 / 手动刷新 / 特征扫描）：五档=Level-1 3 秒快照，20+ 可监控特征与不可得边界；**评估稿；暂缓实施（非交易日无盘中数据验证，留交易日复核 V1–V8 后再开工，见 docs/39 §8）**
docs/40-评估-市场阶段页.md  市场阶段页评估：按 05 市场阶段数学特征分析评估页面输入（判定日/M/N/20 次扫描方案/主特征与 3% 阈值/静态流通市值五档/命中判定参数）与输出（阶段结论卡/日级特征表/量级命中率扫描级与日级分档/特征分档全表/N·阈值敏感性/导出），逐项对应 05 产物；**评估稿；已实施（2026-12-20，实现记录见 docs/40 §11；§11.7 P1 增量：N 敏感性 + 扫描次 k 下钻 + k=20 复用，自检 2321）**
docs/41-评估-市场阶段页P1.md  市场阶段页 P1 增量评估与实施：真缺口 = N 敏感性（固定 M=22、N=22/41/59/83 日级事件率，Tab1 底部按需计算、阈值联动首边界）与按扫描次 k 下钻命中明细（Tab2 双击行 → `ScanHitsDialog`：命中股票 + 逐判定日事件数），k=20 复用阶段结果；池过滤/自由 M/N/high/滚动 as-of 市值推 P2；**评估稿；已实施（2026-12-20，实现记录见 docs/41 §9；自检 2321）**
docs/42-评估-报告期管理页.md  报告期管理页评估与实施（docs/42 P0）：以 `dim_report_period` 为唯一期次轴的第 9 个操作项 `periods`——期次总览（三数据集覆盖 / 缺口 / 窗口外与未到期）+ 股票×报告期 文件（仅登记路径）/ 链接（仅存不访问，http/https 白名单）/ 备注档案 + 档案弹窗 + 明细级导出；P0 只建 3 张新表（A 组加索引 1 个、B 组加 `period_note.thesis` 列与 `period_item_log` 表后共 4 张新表 + 7 索引），旧表只读；**已按推荐实施（Q1–Q8 全选 A；2026-12-20，自检 2321 → 2452）；A 组（docs/44）、B 组（docs/45，自检 2606 → 2779）与 C 组（docs/46，自检 2779 → 2830）均已实施**
docs/43-评估-报告期档案A组.md  报告期档案 A 组评估（P1-1 托管 / P1-2 体检 / P1-3 批量导入 / P1-4 内容去重）：托管目录与命名、原子复制与哈希、打开优先级、回收与引用计数、去重提示、体检 worker、批量导入确认表、索引 4→5；**评估稿（用户已确认按推荐 A 实施；实施见 docs/44）**
docs/44-设计-报告期档案A组.md  报告期档案 A 组设计：常量/纯函数/数据结构/Store 扩展/弹窗/worker 契约、关键流程时序、状态文案与错误码、跨文件约定、14 个任务（含 T12–T14 自检与 README）、D1–D8 设计决定、自检清单（11.9 段 153 条）；**已实施（2026-12-20，自检 2452 → 2606、0 FAIL）**
docs/45-评估-报告期档案B组.md  报告期档案 B 组评估（P1-5 待办 / P1-6 留痕 / P1-8 单股入口 / P1-9 thesis+标签 / P1-10 粘贴识别）：零 DDL 的 P1-8 三视角恒显【报告期管理】+ P1-10 `extract_urls` 与链接框粘贴识别（B1）、`period_note.thesis` 列 + 标签统计/筛选 + 待办 Tab（B2）、`period_item_log` 表 + 操作留痕 Tab（B3）；**已按推荐全 A 实施（Q1–Q10 全选 A；B1/B2/B3；2026-12-21，自检 2606 → 2779、0 FAIL）；其 P1-8 入口行为已被 C 组 docs/46 改为跳报告期管理页**
docs/46-评估-报告期档案C组.md  报告期档案 C 组评估与实施（P1-7 写操作收敛 + P2 十项）：写操作（封存/重开·拉取/刷新·回填/刷新/取消）搬进报告期管理页 + 期次留痕 `period` + 跨页刷新广播 + `goto_operation` 扩参 + 两处【报告期管理】入口跳转 + 旧对话框退场 + A2 期级备注 `period_memo`；D3/A3/D4/C9/F2/G2 新增/G3/B7 不做、E5 暂缓；**已按推荐全 A 实施（Q1–Q10 全选 A；C1 加 → C2 切 → C3 删 + A2；2026-12-21，自检 2779 → 2830、0 FAIL）**
docs/47-手册-报告期管理页.md  报告期管理页操作手册 + 功能定位分析 + 操作改善建议：入口与界面地图 / 左表期次总览与颜色口径 / 顶栏筛选作用域 / 本期写操作行（封存·重开·拉取·刷新户数·口径·回填·刷新·取消）/ 工具行（搜索·一键体检·新建档案）/ 五个 Tab（股票档案·数据集覆盖·修订日志·待办·操作留痕）/ 16 列导出 / 典型 SOP / 快捷键 / 边界口径；定位=期次治理与档案中枢（read-write hub）；改善 A–L（写后筛选吞期·进度单行覆盖·期级备注入口与编辑·旧指路文案残留·拉取不可取消等，P1 5 项 + P2 4 项 + P3 3 项）
docs/48-评估-海外供应链策略映射与建档评估项.md  海外供应链抗收缩策略分析：21 项策略逐项拆解（核心假设/关键变量/公式/接口字段/验证/可落地程度/风险）+ 能算术映射项判定（今天 0 项可算，补取数后 9~10 项可自动算；7 类只能证据化）+ 建档评估项结构（元数据 24 字段 + 22 项 P0/P1/P2 清单 + 3 张新表演进 + 阶段一/二路线 + 待实测 14 条 + 口径待拍板 23 条）；**阶段一已实施**（§6：`core/period_strategy.py` 纯函数 + 弹窗策略区 + 自检 16 条）+ **只读 Tushare 探测结果**（§7：12 项实测结论 + §4 关闭状态 + 阶段二两点待确认）；**阶段二已实施**（§8：第 0 步修复 `_build_params`；新增 `core/period_eval.py` / `ui/period_eval_worker.py` / 3 张表（8 表 10 索引）/ 弹窗【运行数值评估】；自检 2883 → 2915；真实库只读副本 600519 2024-12-31 端到端通过）
docs/img/              截图归档（`shot_cover.png` / `shot_sidebar.png`）
```

## 日志

标准 `logging` 五级（DEBUG/INFO/WARNING/ERROR/CRITICAL），**同时输出到控制台与文件**，不加界面面板。

```bash
python app.py                      # 默认 INFO
python app.py --log-level DEBUG    # 本次开调试：记录每次 HTTP 的页码与参数
set ZB_LOG_LEVEL=DEBUG && python app.py   # 环境变量方式，等价
```

| 项 | 说明 |
|---|---|
| 位置 | `logs/app.log` |
| 轮转 | 每天 0 点切一份，历史文件 `app.log.YYYY-MM-DD` |
| 保留 | 最近 **14 份**（约两周），更早自动删除 |
| 编码 | UTF-8（Windows 控制台已强制 UTF-8，避免中文乱码） |
| 记录内容 | 启动/退出、拉取（页数/行数/耗时）、入库（行数/耗时/跳过原因）、映射刷新、读库、清库、导出、筛选结果；异常一律带完整堆栈 |
| 不记录 | 密码/token（Tushare token 只用于请求，不落日志） |

排查顺序：先看 `logs/app.log` 尾部的 ERROR/WARNING，再按 `--log-level DEBUG` 复现一次看请求明细。

未捕获异常会自动落 `CRITICAL`（含 `sys.excepthook` 与 `threading.excepthook`）；
但 Qt 信号槽内的异常不走 `sys.excepthook`，所以后台 Worker 内部都显式 `log.exception` 兜底。

**控制台输出是异步的**：日志先入内存队列，由 `zb-log-console` 线程写终端，文件日志始终同步写。
这是为了防 Windows 控制台的「快速编辑」——在 cmd 窗口里点一下（选中文本）就会进入标记模式，
此后进程向控制台写任何字符都会被内核挂起，且**不是异常、`try/except` 拦不住**。
旧实现同步写控制台，曾导致取数成功 1.72s 后卡在 `StreamHandler.emit` 三分半、界面一直转圈（详见 `docs/10`）。
现在即使控制台被挂起，也只会拖住那个泵线程（队列满 2000 条后丢弃控制台日志），取数与界面照常。
**若发现终端不再打印新日志、但界面正常，就是控制台被挂起了：按 Esc 或点一下窗口即可恢复，日志文件里内容完整。**

## 数据存放

**筛选与展示仍走内存快照**（5225 条，覆盖式重算 16–24ms），SQLite 只作为「历史留底」，不参与筛选链路。

| 形式 | 载体 | 生命周期 |
|---|---|---|
| 接口快照 | 内存 `list[RankRow]`（5224 条） | 进程内；再查询即整体替换 |
| 评分历史 | `data/rating.db` → `fact_rating` / `snap` | 持久；每日一快照，同日覆盖 |
| 每日指标 | 同上库 → `fact_ts_daily` | 持久；按交易日覆盖 |
| 股东户数 | 同上库 → `dim_report_period` / `raw_holder_num` / `cur_holder_num` / `holder_num_revision` / `holder_period_stat` / `holder_ingest_run` | 持久；原始公告只增不删，当前值物化可重建，修订留审计；季末按需拉取（不自动联网） |
| 十大股东 | 同上库 → `top10_*` 六张表（`raw_top10_holder` / `top10_board` / `cur_top10_holder` / `top10_period_stat` / `top10_ingest_run` / `top10_manual_merge`）+ `dim_report_period` | 持久；单股按需拉取（近 4 期或全部历史）+ 按期全市场回填（一次一期 × 一口径，可取消、整期事务、重复回填幂等），原始公告只增不删，手工合并只改读取层不改 raw/cur；`top10_period_stat` 由回填写入（`complete=1` 才算全市场） |
| 历史日线 | 同上库 → `fact_daily` + `daily_ingest`（台账） + `fact_suspend`（停复牌） | 持久；按入库档位保留（下限 250 个交易日），自动裁剪不删本次目标或已有历史 |
| 股票主数据 | 同上库 → `dim_stock.list_date/delist_date/list_status` | 持久；入库前同步，**一天最多一次**（3 请求） |
| 除权事件 | 同上库 → `dim_adj_event`（`code/ex_date/ratio`） | 持久；**零请求**，从因子序列反推（实测 4895 条 / 243 天） |
| 报告期档案 | 同上库 → `period_note` / `period_file` / `period_link` + 操作留痕 `period_item_log`（11 列：`seq/at/ts_code/end_date/entity/action/target/field/old_value/new_value/summary`；索引 `idx_period_log_end(end_date, seq)` + `idx_period_log_code(ts_code, end_date)`；无外键、无 actor）；托管副本存 `data/report_files/<期次>/`（`storage=hosted`，仅本应用复制副本） | 持久；档案只删登记不删用户原文件；托管副本按引用计数随登记回收（取消托管 / 移除 / 删除档案 / 重写剔除），请与 `data/rating.db` **一起备份**；不入库。操作留痕**只追加**：保存 / 删除档案 / 移除文件 / 移除链接时与业务同事务写入（`SaveResult.logged` / `DeleteResult.logged`），不随档案删除（孤儿日志保留，不自动清理）；页面只读最近 200 条 |
| 实时快照 | `data/quote.db` → `fact_quote_latest` / `fact_quote_prev` / `quote_refresh_log` | 持久；每次手动刷新整体替换最新一份（恒 ~5581 行），日志只增不改；**独立库，与 `rating.db` 零耦合** |
| 申万映射 | `data/sw_l2_map.csv`（5579 行） | 持久，仅手动刷新 |
| 二级目录 | `data/sw_l2_catalog.csv`（131 行） | 持久，随映射表重写 |
| 导出结果 | 用户选定的 `.csv`（评分 12 列 / 指标 14 列 / 股东户数 11 列 / 十大股东（单股 11 列 / 跨股 10 列 / 多股 12 列，单股与多股首列 `ts_code`） / 日线 21 列） | 用户文件 |
| 策略筛选 | `data/strategy/`（`library.json` + `csv/<id>.csv` + `<target>/chains.json` + `<target>/steps/<step_id>.json`） | 持久；公共 CSV 文件库跨页共享，步骤保存时抽取列快照，求值只读快照；不入库 |

落盘动作：导出 CSV、刷新映射表（`.tmp` + `os.replace` 原子替换）、**每次全市场取数后异步写一份当日快照**、
**【批量入库】逐日写 `fact_daily`**（末尾按保留策略裁剪）。
历史日线页**不再有"取数只驻内存"的路径**：查到的行一定来自 `fact_daily`（写盘只发生在【批量入库】）。
报告期档案【纳入托管】会把文件复制到 `data/report_files/`（同目录 `.tmp` + `os.replace` 原子写）；一键体检只 `stat`，不写盘、不删文件。
筛选、排序、翻页不写文件。

快照库的三条口径（字段与 DDL 见 `docs/04`）：

- **只落全市场快照**：按行业取数的批次会被拒收，避免与全市场快照重复计数
- **日频、同日覆盖**：一天内多次查询只保留最后一份，一年约 190 万行 / 186 MB
- **永久保留 + 手动清理**：不自动删；「诊股评分」页可【清除数据】只清评分两张表（`fact_rating` + `snap`），保留表结构，**不碰**日线/指标/主数据

## 申万行业映射（本地快照 + 手动刷新）

`data/sw_l2_map.csv` 由 Tushare 申万分类生成，用于给股票补二级行业。

**取数不会更新映射表。** 两条链路完全独立：

| 数据 | 来源 | 触发时机 | 请求量 |
|---|---|---|---|
| 申万一/二级映射 | Tushare | 只在点【刷新申万数据】/ 跑脚本时 | 5 次 |
| A 股榜单 5224 只 | 百度 `analysisrank` | 每次点【拉取数据】 | 3 次 |
| 行业选项 | **不联网**：读本地 `sw_l2_catalog.csv` | 页面初始化 | 0 次 |

每次取数只在内存里做一次 `dict` 查找（5224 次约 1ms），不写盘、不联网。

**刷新方式二选一**：

- GUI：【刷新申万数据】按钮与【拉取数据】并排（取数条件右侧）—— 后台线程执行，约 11–15 秒，进度写进提示行，完成后自动重标二级并重算当前筛选
- 命令行：`python scripts/build_sw_map.py`

两者共用 `core/swmap.py` 同一份实现，避免口径漂移。写盘先落 `.tmp` 再 `os.replace`，
中途失败不会毁掉旧表；Tushare 返回空成分表时直接放弃写入。

token 读取顺序：`TUSHARE_TOKEN` 环境变量 → `config/local.json`（模板 `config/local.example.json`，本地文件不入库）。

**映射表过期不阻断使用**：超过 30 天标签转橙色提示，但不会自动联网。未命中的股票二级列显示 `—`
（例如 201872 招港B 属 B 股，申万分类不覆盖；新股同理），提示行会给出「二级命中 5224/5225」。

映射表关键口径：`l1_code/l2_code` 用 6 位分类代码（`340500`），与百度 `firstIndustryCode` 同源；
成分表原始返回的 `801125.SI` 是指数代码，脚本已做一次 join。详见 `docs/02`。


## 数据源

| 接口 | 用途 |
|---|---|
| `GET /vapi/v1/analysisrank` | 评分榜单（主数据源，全量 5224 条 / 3 次请求） |
| `GET /vapi/v1/getindustrylist` | 行业树（32 个一级 + 二级）；**已不调用**：行业下拉改读本地映射，启动零请求 |
| `GET /vapi/v1/analysis` | 个股详情（百分制四维，v1 未接入） |

必需 Header：`Accept: application/vnd.finance-web.v1+json`。

## 后置筛选

查询拿到快照后，再筛选**不发任何请求**，直接在内存里筛。

- **覆盖式**：结果 = 查询快照 × 面板上当前可见的全部条件，恒从快照重算
- **评分项可选**：综合评分 / 价格动量 / 收益预测 / 财务分析 / 相对估值 / 风险分析，区间作用于所选列
- **行业两级**：一级用百度分类码，二级用申万分类码；二级下拉随一级收敛，避免选到跨一级的组合
- 应用后条件框**保留原值**，改回条件即放宽（不存在"改回无效"）
- 框内值与生效值不一致时，显示橙字「条件已修改，点【条件筛选】生效」
- 全部条件为默认值时点应用 = 清除筛选（合法放宽，不再拒绝）
- 重新查询后保留当前条件，只换基准数据

二级行业筛选同样零请求：取数后用映射表给 5224 只回填 `l2_name`，筛选时按分类码字典查找，
不需要为二级行业多发一次接口请求。

## 数据入库与离线读取

每次「诊股评分」全市场取数成功后，快照会**异步**写入 `data/rating.db`（不阻塞界面，失败只提示不影响结果）。
数据管理四个按钮集中在取数条件面板，与【拉取数据】并排：

- **拉取数据**：联网取全市场评分，并自动入库为当日快照（同日覆盖，一天一份）
- **读取数据**：从本地库离线读出最近一次入库的快照，恢复到列表，供离线查看（二级行业随库还原）
- **清空缓存**：只清界面内存里的快照与筛选条件，表格回到未取数的初态；**不动本地库**，清空后再点
  【读取数据】即可原样加载回来。因为可逆，不弹二次确认，提示行会告诉你库内是否还有快照
- **清除数据**：只清诊股评分的数据（`fact_rating` + `snap`），**不动**历史日线、每日指标、股票主数据；带二次确认，范围写进确认框；清空后可用拉取重新累积

历史看板操作项已移除，读库/清库能力由「诊股评分」页直接承载。该页代码（`ui/history_page.py`，506 行）
2026-11-16 已删除（备份 `data/backup/dead_code/`）。库内 `movers` / `code_history` /
`industry_avg` 等只读接口仍保留在 `core/store.py`，供后续需要时复用。

## 输出列

12 列（序号在行头，不计入列数）：`代码 | 名称 | 交易所 | 综合评分 | 价格动量 | 收益预测 | 财务分析 | 相对估值 | 风险分析 | 上升 | 一级行业 | 二级行业`。

**没有市场列**：产品固定 A 股，`market=ab` 只是接口请求参数（常量），不是数据维度。
数据模型 `RankRow`、导出 CSV、界面表头三处同口径，均不含市场。

## 已知口径问题（详见 docs 第 5 章）

- `goUp`「上升」语义未破译，原样透传。
- 榜单 `avgScore`（10 分制）与详情 `rating`（百分制）**不可比**，禁止混算。
- 榜单不含北交所；`analystScore` 缺失 63.5%。
- 榜单 5224 只里含 1 只 B 股（201872 招港B），申万分类不覆盖，二级列显示 `—`。

## 新增操作项

在 `ui/registry.py` 的 `get_operations()` 追加一条 `Operation`，`factory` 返回一个 `QWidget` 即可，左侧列表与右侧页面自动生成。

## 版本控制

仓库只收**源码、文档与两张申万基础映射表**；数据库、日志、策略筛选数据、报告期托管副本（`data/report_files/`）与内部工作区记录由 `.gitignore` 忽略（清单见 `docs/30-整理-仓库清理与提交准备.md`）。

```bash
git init
git add .
git status                 # 确认未把 data/*.db、logs/、data/strategy/、data/report_files/ 加进来
git commit -m "chore: 诊股工作台源码、文档与自检"
```

- **会入库**：`app.py`、`core/`、`ui/`、`scripts/`、`docs/`、`config/local.example.json`、`README.md`、`.gitignore`、`data/sw_l2_map.csv`（519 KB）、`data/sw_l2_catalog.csv`
- **不会入库**：`data/rating.db`（~1.5 GB）、`data/quote.db`、`data/backup/`、`data/strategy/`、`data/report_files/`（托管副本，随库一起备份）、`config/local.json`（token）、`logs/`、`__pycache__/`、`.workbuddy/`
- 首次运行 `python app.py` 后，上述本地数据会自动生成；申万映射表已随仓库提供，无需先联网刷新

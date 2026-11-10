# Changelog

当前版本：**v1.2.4**（`VERSION` 是唯一事实来源；`pyproject.toml` 与 `ta.__version__` 由 `scripts/version_sync.py --check` 强制一致）。

版本规则见 [`docs/RELEASING.md`](docs/RELEASING.md)：**1.0.0 = 第一阶段封板**（四腿系统接入并运行 + 风控/对账/数据管道/发布管理就位）；1.0 之后按语义化版本 —— MAJOR 表示架构或配置模式不兼容，MINOR 表示新增能力（**1.1 = 期权策略与期权腿**），PATCH 表示修复。每个版本冻结在 `archive/versions/<v>/`（config + changelog + progress + manifest + NOTES）。

## Unreleased（自 2026-10-31T22:53 起，54 条留痕）

- `2026-10-31T23:07` **ops** v1.2.4 发布部署 PASS：双策略工作区、自定义权益曲线与订单中心已上线
- `2026-10-31T23:17` **decision** 远程推送改为日批 / 周批 / 代码量触发，避免小改动反复占用开发和 CI
- `2026-10-31T23:30` **ops** HS 品牌区放大并增加市场范围标签
- `2026-10-31T23:40` **ops** 新增分资产损益：总览摘要与独立损益明细页
- `2026-10-31T23:54` **ops** 资产损益纳入资金费并按合约方向归属
- `2026-11-01T00:24` **ops** 链上研究从多资产策略迁入新币量化策略
- `2026-11-01T00:31` **ops** 订单中心新增合约持仓与六类固定资产占位
- `2026-11-01T01:08` **bug** 看板首屏提速并把合约并入当前持仓
- `2026-11-01T10:30` **bug** 手动候选发现刷新卡在 DexScreener 补全连接
- `2026-11-01T10:32` **ops** 安全闭环转为等待用户外部操作：当前代码门禁已完成
- `2026-11-01T11:25` **research** 2026-10-31 复盘：零成交，账面正收益不能归因策略
- `2026-11-01T12:48` **ops** 新币主观量化策略全生命周期纳入主项目治理视图
- `2026-11-01T13:29` **ops** 新币功能同步到看板：生命周期、研究记录/准入持仓与 LIVE-V1
- `2026-11-01T19:56` **bug** 看板再次变慢：订单中心为排队信号同步拉行情，单次快照构建 71.5 秒
- `2026-11-02T09:17` **bug** 后台刷新快照时仍阻塞页面：缓存锁覆盖了整个网络重建
- `2026-11-02T09:30` **ops** 代理出口 IP 漂移继续阻断 OKX Demo 私有读取
- `2026-11-02T09:52` **ops** OKX Demo 白名单更新后 runner 自动恢复
- `2026-11-02T10:09` **research** 2026-11-01 复盘：4 笔 carry 调仓，日样本因晚间白名单故障截断
- `2026-11-02T12:50` **bug** L3 覆盖数据改用每币最新快照；纸面执行账恢复识别 16 条真实了结
- `2026-11-02T21:01` **bug** OKX TLS 握手持续 EOF 导致 runner 停摆；发现层硬截止未覆盖 SSL handshake
- `2026-11-02T21:16` **bug** 候选发现只有单请求超时、没有整轮预算：网络故障时会逐币重试数分钟
- `2026-11-02T21:43` **ops** 新出口白名单生效，两个资金费步骤已通过正式 --rerun-failed 补跑
- `2026-11-02T22:48` **ops** 看板“三步补跑”不是缓存：21:50 定时轮覆盖了 21:42 的恢复状态，随后已再次清空
- `2026-11-04T18:12` **research** 2026-11-02 复盘：0 成交，公开费率资金费 +$11.81，日样本左侧截断
- `2026-11-04T18:24` **ops** 代理出口再次漂移到 42.200.230.95，OKX 私有接口重新触发 50110
- `2026-11-04T22:37` **ops** 42.200.230.95 白名单生效：runner 与资金费任务恢复
- `2026-11-04T23:16` **research** 2026-11-03 复盘：4 笔 carry 换腿，公开费率资金费 +$32.43，可复制下界 +$107.86
- `2026-11-04T23:55` **ops** 看板按全球多资产量化平台模式完成整体重设计
- `2026-11-04T23:58` **ops** README 补齐 v1.2.4 之后的全部代码变更总览
- `2026-11-05T11:52` **research** 2026-11-04 复盘：0 成交，公开费率资金费 +$43.45，可复制下界 +$61.53
- `2026-11-06T09:25` **ops** OKX 链路再次中断：TLS EOF 夹着两个新出口 IP，runner 停摆超过 8 小时
- `2026-11-06T09:31` **ops** 代理节点更新后 OKX 恢复，runner 与每日任务自动续跑
- `2026-11-06T10:03` **research** 2026-11-05 复盘：0 成交，公开费率资金费 +$30.01，日样本右侧截断
- `2026-11-06T11:44` **ops** OKX 私有接口转为 50001 维护态，runner 停摆且资金费收益任务仍待补跑
- `2026-11-06T14:31` **ops** 50001 已恢复且 runner 自愈，但 TLS 抖动继续阻断资金费任务补跑
- `2026-11-06T21:13` **ops** OKX TLS 中断持续，runner 最后成功 tick 已过期近 6 小时且候选刷新超时
- `2026-11-06T23:37` **ops** OKX 链路恢复，runner 重新稳定出 tick，五项每日任务已正式补跑成功
- `2026-11-07T03:15` **ops** 代理出口再次漂移到 42.200.231.187，OKX 私有接口触发 50110
- `2026-11-07T09:59` **research** 2026-11-06 复盘：0 成交，公开费率资金费 +$45.20，可复制下界 +$233.63，左侧截断
- `2026-11-07T15:55` **ops** 42.200.231.187 白名单生效：OKX 私有接口恢复，runner 自动续跑
- `2026-11-08T00:58` **ops** 代理出口再次漂移到 209.9.200.6，OKX 私有接口重新触发 50110
- `2026-11-08T04:53` **ops** 出口继续漂移到 42.200.231.203，runner 与链上 watcher 同时超时
- `2026-11-08T10:51` **research** 2026-11-07 复盘：0 成交，公开费率资金费 +$11.69，可复制下界 +$127.31，右侧截断
- `2026-11-08T16:59` **ops** 代理出口又漂移到 42.200.231.10，OKX 私有接口继续触发 50110
- `2026-11-09T08:06` **ops** 代理出口变为 209.9.200.170，白名单拒绝与链上慢轮持续
- `2026-11-09T13:23` **ops** 代理出口再次漂移到 209.9.203.131，OKX 明确返回 50110
- `2026-11-09T20:32` **ops** 209.9.203.131 白名单生效：OKX 私有接口、runner 与资金费任务恢复
- `2026-11-09T21:49` **bug** 无 equity 日不再被日报误写成空仓与配对 PASS
- `2026-11-09T21:50` **research** 2026-11-08 复盘：全天无 equity，权益与策略收益不可计算
- `2026-11-09T21:51` **research** 2026-11-07 资金费口径校正：补齐序列后公开费率 +$14.7599
- `2026-11-10T01:58` **ops** 白名单恢复后 OKX 行情链路再次超时，runner 停摆 81 分钟
- `2026-11-10T03:53` **ops** 代理出口漂移到 209.9.201.80，OKX 私有接口触发 50110
- `2026-11-10T09:27` **ops** 209.9.201.80 白名单生效：OKX 私有接口恢复，runner 重新出 tick
- `2026-11-10T10:04` **research** 2026-11-09 复盘：0 成交，公开费率资金费 +$4.06，可复制下界 -$105.78，左侧截断

## v1.2.4 — 2026-10-31T22:53

- 测试 **531** 绿 · 权益 $106,621.34 · 记录时的包版本 1.2.4

Dual strategy workspaces preserved; streamlined secondary navigation; unified order center; selectable intraday/day/week/month/year equity curves with custom date range; 531 tests passed.

## v1.2.3 — 2026-10-31T21:21

- 测试 **530** 绿 · 权益 $106,666.91 · 记录时的包版本 1.2.3

HS dashboard branding, navigation and responsive layout fixes; 530 tests passed; accepted old Demo key history exception remains.

## v1.2.2 — 2026-10-31T20:38

- 测试 **529** 绿 · 权益 $106,762.08 · 记录时的包版本 1.2.2

Second-round follow-up: carry slot-capacity audit and dashboard visual refresh with selectable 1D/7D/30D/90D/ALL equity ranges, per-range PnL and drawdown, and persistent selection. No trading parameters changed.

## v1.2.1 — 2026-10-31T12:48

- 测试 **525** 绿 · 权益 $106,418.67 · 记录时的包版本 1.2.1

Patch release: persist protective stops in equity snapshots and calculate per-leg heat while preserving the v1.2.0 strategy admission policy. Reporting-only change; no trading parameters or risk thresholds changed. Historical Demo key ID remains a known accepted pre-live exception.

## v1.2.0 — 2026-10-31T11:59

- 测试 **523** 绿 · 权益 $106,393.86 · 记录时的包版本 1.2.0

Second-round capital governance: evidence-based strategy quarantine, strategy-level trade attribution, four-leg risk-budget reporting, and exact signed funding rendering. Production remains demo-only; the known historical Demo key ID exception is recorded and does not authorize live trading.

## v1.1.29 — 2026-10-30T11:19

- 测试 **514** 绿 · 权益 $105,894.92 · 记录时的包版本 1.1.29

Fix daily review funding attribution to use bill_ts with backfill-aware regression tests; classify OKX 50110/IP whitelist and Host is down as external job failures. Correct 2026-10-29 review: bill funding 643.7929 / 70 backfilled, public-rate 47.7407, replicable lower bound -216.3834. Full suite 514 passed.

## v1.1.28 — 2026-10-27T23:01

- 测试 **513** 绿 · 权益 $104,190.47 · 记录时的包版本 1.1.28

Security hardening: fail-closed live trading consent, OKX withdraw-scope rejection, dashboard CORS/frame/referrer hardening, credential leak audit in preflight/CI, provenance mode fields. User accepted deferred Demo key rotation before simulated production deployment. Python 3.11: 513 passed.

## v1.1.27 — 2026-10-27T21:51

- 测试 **504** 绿 · 权益 $104,124.04 · 记录时的包版本 1.1.27

CI reliability patch: Python 3.11 live dependencies, repository-root imports, branch CI, actionable failure annotations, and public-repo-safe tests.

## v1.1.26 — 2026-10-27T14:49

- 测试 **503** 绿 · 权益 $103,841.17 · 记录时的包版本 1.1.26

Patch release using deterministic source/config fingerprints for production verification while allowing runtime documentation to advance.

## v1.1.25 — 2026-10-27T14:39

- 测试 **502** 绿 · 权益 $103,841.92 · 记录时的包版本 1.1.25

Patch release distinguishing executable/config drift from continuously updated runtime documentation, while keeping runtime provenance and full-service verification.

## v1.1.24 — 2026-10-27T11:22

- 测试 **501** 绿 · 权益 $103,709.79 · 记录时的包版本 1.1.24

Patch release completing production lifecycle verification across runner, watcher, dashboard and dashboard health/provenance.

## v1.1.23 — 2026-10-27T11:18

- 测试 **501** 绿 · 权益 $103,709.79 · 记录时的包版本 1.1.23

Production lifecycle: trunk-based release policy, runtime provenance, deployment verification, rollback plan and macOS CI. Includes carry attribution/accounting fixes and reviews through 2026-10-26.

## v1.1.22 — 2026-10-13T19:11

- 测试 **453** 绿 · 权益 $102,430.25 · 记录时的包版本 1.1.22

换腿规则的单位错了：daily_bps_series 一律按 3 次/天（8h）算，而场馆对 4h 合约是 6 次/天 —— 持仓腿 ACT 被低估一半（1.500 → 真实 3.000），而它原本是离 1.0 floor 最近的那条腿（差 0.5），即这个 bug 会推动一次不必要的换腿（44.9 bps）。新增 detect_settlements_per_day（中位间隔，最近 100 个，钳 [0.5,24]），两侧逐标的用自己那份；加「与 carry_live 同解」测试防分叉。候选池 139→136 未被打瘸。453 测试绿。

## v1.1.21 — 2026-10-13T19:07

- 测试 **450** 绿 · 权益 $102,422.99 · 记录时的包版本 1.1.21

三条待决项一次性执行：① 1.3 判定收窄（低侧参照改全场 pool，+1h 首次达样本判据 73/119 代币，读数 −0.82pp ⇒ 不可交易）；② 换腿规则候选改由本地费率历史同窗口重算 + 与现任对称的持续性检验（回本按最差日）+ 深度/资格过滤仅在快照新鲜时生效；③ 留痕本体 docs/changelog.jsonl（692KB）纳入 git。450 测试绿。

## v1.1.20 — 2026-10-13T18:44

- 测试 **446** 绿 · 权益 $102,428.52 · 记录时的包版本 1.1.20

ta doctor 把「在跑的策略」（6 条，enabled in config）与「已实现但故意关掉的」（perp_trend_funding：swap 适配未做 + 无真实资金费历史 ⇒ 闸门会敞开；random_control：仅存于 config-exp 的随机对照）分开印，并打印实际使用的 config-dir。查证结论：8 vs 6 不是配置漂移，但歧义有真实成本（我自己查了几分钟）。新增 2 个测试（含「关闭理由必须留在配置里」）。446 测试绿。

## v1.1.19 — 2026-10-13T18:40

- 测试 **444** 绿 · 权益 $102,428.46 · 记录时的包版本 1.1.19

深度闸门按建议处置：保留为有意的刹车（两条腿样本外 −0.82%/−1.92%，放行等于烧手续费买已知为负的结论，还会用不打算实盘跑的腿灌胖门槛 2/3），只把「判的是缩量前尺寸」写进拒绝日志：新增 ta.runner.depth_size_fields（kind / judged_notional_usd / size_basis），两处调用点传 mark，行为零变化。444 测试绿。

## v1.1.18 — 2026-10-13T18:23

- 测试 **443** 绿 · 权益 $102,430.59 · 记录时的包版本 1.1.18

把 15m 历史从 23 天补深到 179 天（16 个 15m 消费方标的，各 17,280 根，2 分 59 秒；走合并不覆盖）。门槛 1 从「0/2 条可判策略为正」变成「0/4」：原来判不了的两条（trend_pullback 0→88 笔、mean_reversion 14→216 笔）现在带着 54~58 天的样本外窗口，全部为负。这不是结论变了，而是原来那一半没被测过。代价：回测 25→109 秒、磁盘 +32MB。443 测试绿。

## v1.1.17 — 2026-10-13T17:43

- 测试 **443** 绿 · 权益 $102,430.64 · 记录时的包版本 1.1.17

先手动跑一遍新的四帧刷新（按帧 52/52/52/0、0 失败、约 95 秒），行情地平线从 15m 10-08 变成 15m/1h/4h 都到 10-13；但门槛 1 的数字全变了（trend_breakout −1.70%→−1.12%、trend_pullback 0 笔→14 笔、perp_trend_funding −1.61%→−2.02%），因为切点=序列长度×70%，序列变长则样本外窗口整段平移。结论不变（仍 0/2）。edge.json 与报告新增「样本外起」列，并写明不同策略的样本外长度差一个数量级（1h≈2 个月 / 15m≈7 天）。443 测试绿。

## v1.1.16 — 2026-10-13T17:37

- 测试 **442** 绿 · 权益 $102,426.62 · 记录时的包版本 1.1.16

scan evaluate 的自诊断「11% 是重复写入，说明有多个扫描器」是历史遗留：被折叠的 7,269 行里 91% 来自 09-29/09-30（多扫描器时期），近 24 小时为 0 —— 这台机器上 ps/pgrep 本来就是假阴性，一句过期自诊断正好凑成每轮一次的自制误报。改成三个可测函数：collapse() 是唯一折叠实现（dedupe_rows 与统计共用）、collapse_stats() 按天归属并单独算近 24h、collapse_note() 只在本轮真有重复时才说多扫描器并给出可执行下一步。442 测试绿。

## v1.1.15 — 2026-10-13T17:16

- 测试 **438** 绿 · 权益 $102,434.43 · 记录时的包版本 1.1.15

追查 15 个「有合约、无资金费记录」的标的：带 demo 头问场馆它们是 live，但本脚本刻意取主网公共费率，主网对它们返回空 → 口径上无解、不是 bug（代价是这些名字进不了 carry 排序）。同时更正：APT/TIA 冻在 09-30 的真因是模拟盘下架了这两个永续，不是我两天前说的抓取静默失败。顺手把日更摘要的 updated/unchanged/failed 拆出 no-data（'unchanged' 原来把『取不到』也算进去了），并列出 no-data 名单。438 测试绿。

## v1.1.14 — 2026-10-13T17:10

- 测试 **436** 绿 · 权益 $102,424.38 · 记录时的包版本 1.1.14

回测读的 15m/1h 停在 10-08：refresh_daily_bars.py 的 --timeframe 默认 1d 且每日任务没传参，所以 v1.1.5 只解冻了日线 —— 门槛 1 的「样本外」表其实在看 5 天前的世界（52 个配置标的：15m 全部 10-08、1h 20 个 09-29、1d 全部 10-12）。修法：每日任务改为 --timeframe 15m,1h,4h,1d --bars 400（脚本接受逗号列表并分帧报数，不再把短板藏进总数）；edge.json 记录 input_coverage，门槛 1 打印行情地平线并在 >1 天时告警。另更正 §70.10 里「独立复现」的说法（同一份冻结输入）。436 测试绿。

## v1.1.13 — 2026-10-13T16:55

- 测试 **434** 绿 · 权益 $102,435.27 · 记录时的包版本 1.1.13

门槛 1 自己的测量不再被降级运行顶掉：--backtest 原来无条件覆盖 edge.json，五条回放全挂时好数据会变成五个 None 而门槛照旧输出 0/2。现在一条数字都没跑出来时保留上一份、打印原因、rc=1（每日任务记 needs_rerun）。实测 --strategies no_such_strategy_xyz 得 rc=1 且 edge.json sha1 前后一致；门槛 1 另加「测量超过 3 天没更新」的自检警告。按每日任务方式复跑 --write --backtest 得 rc=0。434 测试绿。

## v1.1.12 — 2026-10-13T16:51

- 测试 **432** 绿 · 权益 $102,436.77 · 记录时的包版本 1.1.12

换腿规则的两个输入都可能悄悄过期：候选快照 screen_live.json 3.2 天前且没有任何定时任务在生产它，资金费历史 142 条里 APT/TIA 冻在 09-30；而 daily_bps_series 取「最后 N 个有印的日子」、is_persistently_below 不看日期，所以冻住的序列照样给出正常形状的桶。加时效护栏（两侧默认 2 天）：过期拒绝出提议、保留每对腿读数、原因写进 refusals 并在门槛报告里显示。测试期间抓到 row['stale'] 与局部 low 不一致导致提议未被拦住的 bug。432 测试绿。

## v1.1.11 — 2026-10-13T16:42

- 测试 **428** 绿 · 权益 $102,434.70 · 记录时的包版本 1.1.11

门槛 1 补上按腿清点：原文是「至少一条腿/策略」，实现只量了策略那一半，carry/TradFi/期权三条腿原本不在答案里。补全后可见 carry 是唯一扣成本后为正的腿（30 天净 +22.4 bps，已扣 44.9 往返）但只有 6/30 天样本 —— 即第 1 条与第 5 条共用同一个 30 天钟；期权腿的「成交不了」改为引用 data/options/round_trip.jsonl 的 4 次真实失败记录。428 测试绿。

## v1.1.10 — 2026-10-13T16:38

- 测试 **427** 绿 · 权益 $102,438.57 · 记录时的包版本 1.1.10

换腿规则「0 次触发」查清：规则没坏（最接近的是 LTC 3 天里 2/3 低于 floor，被 10-11 的 1.508 bps/天挡住），离线 --days 2 能出提议（LTC→TRIA, breakeven 4d）。但查出两把尺子不同长：现任是 --days 3 中位、候选是 screen_live.json 的 ≈17 天中位（samples=100×4h），TRIA 最近 5 天实测仅 5.2 bps/天（快照 11.933），折算回本 ≈9 天；且 TRIA depth_ok=false，规则在提议一个进不去的名字。只报数不动规则，已登记 carry-rotation-bench 待决定。427 测试绿。

## v1.1.9 — 2026-10-13T16:13

- 测试 **425** 绿 · 权益 $102,420.97 · 记录时的包版本 1.1.9

第 3 条门槛的第三处不可满足：带 position 就算非结构性，会把 BTC 库存实验（tag 余额，实测 19:10 买 0.00120705 / 20:00 卖 0.0001 / 21:36 场馆 0.00110705 完全吻合）与两侧皆零的灰尘一起算成事故。改为三桶（库存窗口 4 / 灰尘 3 / 未解释 14），只有未解释打断连击；口径写死为「豁免只给已知外部条件与自己的记账口径，缺陷只随时间退出」。读数 1/30 → 3/30 天，最早 11-11 → 11-09。425 测试绿。

## v1.1.8 — 2026-10-13T16:08

- 测试 **422** 绿 · 权益 $102,421.31 · 记录时的包版本 1.1.8

门槛数字化的第二轮：查出「网络降级按 critical 记账 → 第 3 条永远不可能满足」（25 次/8 天），改为单独计数；第 4 条的服务日志有 5 个红轮且无时间戳 → 报告明说「补不出历史」；21 条拒单按 sCode 分类并逐类核实是否还会复发（51000/51008/dust/54092 之后均 0 条）；核过没有幽灵腿（unmanaged 4.17e-05）。422 测试绿。

## v1.1.7 — 2026-10-13T16:02

- 测试 **419** 绿 · 权益 $102,423.64 · 记录时的包版本 1.1.7

README 70.6 的六条切实盘门槛数字化：scripts/live_readiness.py → reports/live-readiness.md + data/readiness/readiness.json（看板新增「切实盘门槛」面板）；daily_research.py 新增 data/daily_job_history.jsonl 逐轮留痕（门槛 4 原来在磁盘上无历史）；419 测试绿。当前 0/5 条可自动判的门槛满足。

## v1.1.6 — 2026-10-13T15:50

- 测试 **409** 绿 · 权益 $102,434.72 · 记录时的包版本 1.1.6

看板新增「待你决定」面板：DashboardData.decisions() 读 docs/progress.json 的 waiting_decision 行并进 /api/snapshot，面板连同兄弟项目发布的待决项一起显示（缺文件给原因不给 0）。同时把两条只在回复里存在的流程决定登记成行：dashboard-restart-pending（两处 Python 改动要重启才生效）、data-files-in-git（三选一）。当前收件箱 3 + 4 = 7 条。

## v1.1.5 — 2026-10-13T13:08

- 测试 **407** 绿 · 权益 $102,445.02 · 记录时的包版本 1.1.5

研究侧日线不再冻结：refresh_daily_bars 新增 universe 模式（配置里全部标的 + 期权标的），并接进每日任务 —— 实测 52 个配置标的里 49 个停在 5.5 天前，而 refit / daily_study 读的正是这些文件。手工跑一次refreshed 49/52 各 +7 根日线，正好补上缺口。

## v1.1.4 — 2026-10-13T13:02

- 测试 **406** 绿 · 权益 $102,433.68 · 记录时的包版本 1.1.4

TradFi 可交易性采样扩到新上市的股票代币（最近 20 个，--listings-cap）：池子 10-10 收窄到 XMU 后，「场馆哪天开始供数据」只对旧名单成立；新上市才是池子长回来的来源。采样器每天两次都在美股时段内，下一轮盘内运行就会回答。写测试时抓到两个自己的坑：先截后筛吃掉配额、tier 报告缺失时提前 return 静默跳过新上市段。

## v1.1.3 — 2026-10-13T11:03

- 测试 **404** 绿 · 权益 $102,348.02 · 记录时的包版本 1.1.3

新上币采集器不再静默跳过一整类：筛选抽成纯函数 + --categories/--store，并在 added 0 时报出被口径挡掉的分类计数（实测近 8 天 32 个 USDT 上市、8 个成熟的股票代币一个都没记）。顺带给 TradFi 腿另立一本账 data/new_listings/tradfi_records.jsonl（cat=3、60 天窗）并接进每日任务：首入库 48 条，48h 冲高 0/43、中位 +1.98% —— 与加密新币（25%、+8.89%）完全是两种曲线。

## v1.1.2 — 2026-10-13T08:20

- 测试 **402** 绿 · 权益 $102,280.29 · 记录时的包版本 1.1.2

两次复盘之间积累的 40 笔提交，全部是修复/观测/工具（无新腿、无策略参数变更）：① 资金费口径分清「账单（模拟盘费率，实测是公开费率 200~450 倍）」与「公开费率 × 持仓名义（唯一可引用）」，复盘新增补记行 / 实盘费率口径行 / **可复制部分（下界）**一行；② 现金流与对账：期望线跟着资金费走（残余稳定 ~$1,05x）、换口径不算漂移、历史旗标按 24h 新鲜度分级；③ 前置的执行闸门 config/preconditions.json + scripts/preconditions.py --check（文档里划掉的已结案不算判据，代价是一次 $0.27 的重跑）；④ 看板：期权腿面板、新币面板「对照池点名」、网络降级改按最近 24h 计数（>5 次/24h 才 warn）；⑤ 工具：changelog_md 按解析后的时间比较、version_snapshot 拒绝冻结红着的树。测试 402 绿。

## v1.1.1 — 2026-10-11T16:30

- 测试 **368** 绿 · 权益 $101,899.26 · 记录时的包版本 1.1.1

carry 真实收入的两个口径对照（README 70.8/71）；修 income.jsonl 的滚动窗口口径错误（重复计费/少除天数/无窗口字段）；新增 scripts/carry_income_report.py 并接进每日任务

## v1.1.0 — 2026-10-11T13:27

- 测试 **356** 绿 · 权益 $101,815.14 · 记录时的包版本 1.1.0

1.1 = 期权腿 venue 适配 + 数据层 + 实测约束（说明书 §4 第 7 条）。策略未接入：这套模拟环境买不到期权——市价被拒(50016)、按卖一价被价格带拒(51006 max buy 0.0245/min sell 0.0001)、挂买价 25 分钟无人成交(README §69)。顺带修掉新进程 clOrdId 撤单失败与 unknown≠cancelled。356 tests。

## v1.0.6 — 2026-10-10T22:19

- 测试 **342** 绿 · 权益 $101,609.90 · 记录时的包版本 1.0.6

1.0.6 补丁：TradFi tier 从 13 个收窄到 1 个（XMU/USDT）—— 盘中观测证明其余 12 个在两个时段都不供数据，属于配置与场馆实际脱节。342 tests。

## v1.0.5 — 2026-10-10T21:37

- 测试 **336** 绿 · 权益 $101,378.14 · 记录时的包版本 1.0.5

1.0.5 补丁（执行路径/韧性）：行情刷新加 120 秒墙钟预算 —— 慢场馆（每次重试才成功）不再能把一个 tick 拖成 86 分钟；超预算即按既有 VenueDegraded 路径降级。336 tests。

## v1.0.4 — 2026-10-10T20:12

- 测试 **333** 绿 · 权益 $101,628.14 · 记录时的包版本 1.0.4

1.0.4 补丁（执行路径）：修掉现货下单偶发 51000 —— tdMode 探针失败不再静默退到 cash，被拒时重解析并重试一次；runner 启动期对未解析状态直接告警。333 tests。

## v1.0.3 — 2026-10-10T16:17

- 测试 **316** 绿 · 权益 $101,577.79 · 记录时的包版本 1.0.3

1.0.3 补丁（观测/工具）：把每日任务的补跑清单接进看板（services.daily_job + warn 红旗），补上 v1.0.2 只写不读的那半句；同轮新增 1.2 换腿规则的检测侧（scripts/carry_rotation.py，只读）并接进每日任务。带 launchd 同款环境实测 14/14 步首跑全绿。316 tests。

## v1.0.2 — 2026-10-10T15:17

- 测试 **302** 绿 · 权益 $101,580.74 · 记录时的包版本 1.0.2

1.0.2 补丁：每日任务加有界重试（3 次/60 秒）与补跑清单 data/daily_job_status.json；.env 加载器统一到 ta.config.load_env_file，修掉 venue_availability 与 refresh_daily_bars 在 launchd 下必然抛 API key is not set。302 tests。

## v1.0.1 — 2026-10-10T12:10

- 测试 **292** 绿 · 权益 $101,600.65 · 记录时的包版本 1.0.1

PATCH：对账脚本单位修一致（场馆侧与账本都用张）—— 此前 _venue_swap_positions 换算成 base 单位，ACT/NEAR（ctVal 10）虚报 10 倍差额，且喂给修正逻辑的数量会被当张数写进账本（错 10 倍）。修后五条永续腿全部 ok、nothing to correct；+2 测试（292 全绿）。

## v1.0.0 — 2026-10-10T11:58

- 测试 **290** 绿 · 权益 $101,603.55 · 记录时的包版本 1.0.0

第一阶段封板。范围：四腿系统（现货/永续/carry/TradFi）接入实盘配置并运行 + 四道选标闸门（funding/深度/基差/成本）落在下单路径 + 对账（永续逐腿 + cashBal 口径）+ funding 入账 + 数据管道（每日任务含历史刷新、期权数据层、可交易性记录、版本/进度校验）+ 发布管理（VERSION/CHANGELOG/RELEASING/归档/git）。运行态：五对 carry 全部对冲（CRV/ACT/LTC/SUI/NEAR）、权益约 $101.6k、290 tests 全绿。期权策略与期权腿按用户决定移入 1.1（门槛：IV−RV 满 5–7 天新鲜样本且符号稳定）。

## v0.4.7 — 2026-10-10T11:50

- 测试 **290** 绿 · 权益 $101,591.24 · 记录时的包版本 0.4.7

版本与代码管理专业化：VERSION 单一来源（version_sync --check 强制 pyproject/ta.__version__ 一致，此前三者漂移到 0.2.0）；生成式 CHANGELOG.md（changelog_md.py）；docs/RELEASING.md（1.0.0 = 第一阶段完成；之后 MAJOR/MINOR/PATCH；7 步发布清单）；git init + 首个提交 e4f4864 + tag v0.4.6；每日任务新增 3 个校验步骤。1.0.0 保留给 path-5 期权样本闸门（约 10-13/14）。

## v0.4.6 — 2026-10-10T11:46

- 测试 **290** 绿 · 权益 $101,598.81 · 记录时的包版本 0.2.0

按用户决定扩名额 + 修掉引擎的 tier 持仓计数缺陷：spot/derivatives 上限 3→5、2→5（每日笔数 3→5）、account 12→17（每日笔数 14→16）；carry tier max_positions 5→10（引擎数持仓，一对=两条腿）；RiskEngine 的 tier 上限改为只计本 tier 持仓（此前拿全账户持仓数去比，锁死了 TradFi 腿与所有方向性入场）。效果：重启后 SUI 与 NEAR 两对在同一 tick 开成，账面 5 对逐腿对冲相等。+2 测试（290 全绿）。

## v0.4.5 — 2026-10-10T10:42

- 测试 **286** 绿 · 权益 $101,578.97 · 记录时的包版本 0.2.0

永续盈亏补上合约面值：Position.ct_val（默认 1.0）+ unrealized 乘面值；CcxtVenue.contract_size() 并用于 get_account；runner 重建资金簿后为永续持仓补齐 ct_val。ACT（ctVal 10）盈亏不再被低估 10 倍；现货默认 1.0 零影响。+3 测试（286 全绿）。config 与 v0.4.4 相同。

## v0.4.4 — 2026-10-10T09:53

- 测试 **283** 绿 · 权益 $101,625.29 · 记录时的包版本 0.2.0

断网三级韧性修复：connect() 不再因 load_markets 失败而退出（此前启动即崩 → KeepAlive 每 10 秒重启 → 142 次启动横幅）；_markets_loaded 派生自 ccxt（自愈）；prime() 连续 5 个标的全失败提前返回且不抛；refresh() 连续 5 个失败整 pass 判 degraded（此前一个 pass 磨 42 分钟）。+5 测试（283 全绿）。config 与 v0.4.3 完全相同。

## v0.4.3 — 2026-10-10T09:25

- 测试 **278** 绿 · 权益 $101,625.29 · 记录时的包版本 0.2.0

看门狗新增『交易循环停摆』判据：runner_stale_minutes=15.0，按账本最新 equity 事件时间戳判活，超时 critical；阈值取 15 覆盖最慢 12 分钟的预热。+3 测试（278 全绿）。已在 2026-10-10 代理上游中断事故中实时验证（看板报 25.50 分钟 critical）。config 与 v0.4.2 完全相同；本轮只重启只读看板。

## v0.4.2 — 2026-10-09T23:23

- 测试 **275** 绿 · 权益 $101,556.19 · 记录时的包版本 0.2.0

权益口径统一：新增 portfolio.marked_value（现货名义 + 永续未实现盈亏），PositionBook.equity 与 runner._prepare_risk_account 共用同一实现，修掉『开一对新 carry 被风控当成日亏 -2% 并暂停入场、名义再大会触发 flatten_all』的定时炸弹，并把 sizing 基数从低估 4.7% 纠正回真实值。新增 2 条测试（275 全绿），含『开对冲腿不改变 risk_equity』回归。config 与 v0.4.1 完全相同。遗留：Position.unrealized 未乘 ctVal（ACT 盈亏被低估 10 倍，已单列）。

## v0.4.1 — 2026-10-09T23:10

- 测试 **273** 绿 · 权益 $101,574.77 · 记录时的包版本 0.2.0

v0.4.0 + 被动入场致命修复：新增 CcxtVenue.order_state/OMS.order_state（读订单自身记录 state+accFillSz 作为唯一权威），删除『不在挂单列表=已撤销』的启发式，查不到→拒绝市价回退。起因：LTC 第一对真仓把现货买成两倍（约 ,977 裸露 33 分钟，净成本 ~.3）。另含 order_state 两条回归测试（273 tests）与 BAND 裸多处置（已平掉并去掉 seeded 配对记录）。config 与 v0.4.0 完全相同。

## v0.4.0 — 2026-10-09T22:37

- 测试 **268** 绿 · 权益 $101,605.15 · 记录时的包版本 0.2.0

carry 被动入场（第一条改变**执行方式**的策略改动）：现货腿先挂 post-only 于买一 → 等 6s → 撤单并确认终态 → 未成交才回退市价。撤单无法确认时拒绝回退（现货腿翻倍风险）。新增 OMS.cancel / OMS+venue.open_order_ids（None=查不到）/ paired._passive_spot / runner._passive_entry_price；config 新增 passive_entry=true、passive_wait_seconds=6.0。对照 v0.3.x：这是 carry 第一次不再无条件市价入场，目标是把单腿 12.6-72.6 bps 的入场价差降到 0。真实交易所验证：cancelSource=31（被交易所杀掉，零成交）与 cancelSource=1（我们撤的）。

## v0.3.1 — 2026-10-09T21:52

- 测试 **263** 绿 · 权益 $101,565.86 · 记录时的包版本 0.2.0

v0.3.0 + 深度闸门修复（sizing.depth_refusal + runner._entry_depth_refused，覆盖所有入场而非仅 carry）+ ccxt_venue 的 post-only 语义注释更正 + 新增 scripts/cancel_path_check.py。**无策略改动**：配置与 v0.3.0 完全相同，变的只是风险代码与测试（257→263）。post-only 与撤单两条前置已在真交易所验证（cancelSource=31 / 1）。

## v0.3.0 — 2026-10-09T21:21

- 测试 **257** 绿 · 权益 $101,572.80 · 记录时的包版本 0.2.0

TradFi 腿通电（第一条策略优化）：新增 tradfi tier 13 标的 + [strategies.trend_breakout_daily] 短 warmup(10/20) + [tiers.tradfi] 全库最紧档位 + universe 加 1d timeframe。实测订单往返 21bps（XMU 最小额往返）。对照基线 v0.2.0：这是第一条真正改变交易行为的策略改动。注意：该策略回测 28 笔/-0.14%/PF 0.34，启用目的是按用户要求承风险收执行数据，不是已证实的边缘。

## v0.2.0 — 2026-10-09T20:41

- 测试 **253** 绿 · 权益 $101,575.88 · 记录时的包版本 0.1.0

四腿分仓（现货30/永续20/TradFi30/期权20）+ carry 四道选标闸门（资金费/深度/基差/实测成本）+ 下单路径复核 + 对账口径(cashBal) + funding 入账。这是策略优化开始前的基线：期权策略与 TradFi 腿尚未产出成交。

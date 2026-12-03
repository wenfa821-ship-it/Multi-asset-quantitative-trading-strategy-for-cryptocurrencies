# 风险预算占用

数据时点 **2026-12-03 22:02:07 CST** · 权益 $107,667.17 · 账户 heat **0.000%**

> heat 口径：per-leg from persisted protective stops。

| 腿 | 仓位 | 名义/上限 | heat/上限 | 24h 阻塞 | 当前约束 | 释放条件 |
|---|---:|---:|---:|---:|---|---|
| spot | 5/5 | $10,251 / $32,300 | $0 / $1,615（0.0%） | 36 | positions | 平掉/移出一条仓位后才能再进（5/5） |
| derivatives | 5/5 | 未知 / $21,533 | $0 / $1,077（0.0%） | 0 | positions | 平掉/移出一条仓位后才能再进（5/5） |
| tradfi | 0/4 | $0 / $32,300 | $0 / $1,077（0.0%） | 0 | none | 尚有 4 个仓位名额 |
| options | 0/3 | $0 / $21,533 | $0 / $538（0.0%） | 0 | none | 尚有 3 个仓位名额 |

## 最近 24h 阻塞原因

- **spot**：leg_positions: spot 5 >= 5 ×35；spread: 46.3bps > 25.0bps ×1

## 名义未知项

- derivatives: HBAR/USDT:USDT, LTC/USDT:USDT

# v1.4.0排队演练

已按当前15条/天目标重新生成10组七天离线结果，见SIMULATION_RESULTS.json。只使用预先合格的虚构outbox验证队列、排期、去重、故障暂停；不模拟真实AI成本/新闻质量，不等于实际发布。下文是目标20的历史比较。

# 七天排队演练实测

使用预先合格的虚构outbox。仅测试排队和恢复；没有真实新闻、模型调用或公开发帖。每个情境含一日预热，计数只算随后七天。

| 调度档位 | 情境 | 七天模拟发布 | 队列峰值 | 重复 | 暂停轮次 |
|---|---|---:|---:|---:|---:|
| four_runs | normal | 140 | 5 | 0 | 0 |
| four_runs | missed_run | 105 | 5 | 0 | 0 |
| four_runs | source_shortage | 58 | 5 | 0 | 0 |
| four_runs | read_outage | 105 | 5 | 0 | 0 |
| four_runs | ambiguous_delivery | 8 | 5 | 0 | 27 |
| six_runs | normal | 140 | 10 | 0 | 0 |
| six_runs | missed_run | 140 | 8 | 0 | 0 |
| six_runs | source_shortage | 88 | 7 | 0 | 0 |
| six_runs | read_outage | 140 | 8 | 0 | 0 |
| six_runs | ambiguous_delivery | 9 | 8 | 0 | 41 |

missed_run/read_outage：每天第二次任务漏跑/只读失败；source_shortage：每轮最多两条；ambiguous_delivery：第二次任务开始模拟已接受后的响应超时，核对后仍保留暂停，需要操作员检查。

结果不代表真实模型合格率和云服务可用性。更多漏跑、发布时间延迟、审核失败、限流和预算不足可能进一步减少数量。完整逐轮数据见 SIMULATION_RESULTS.json。

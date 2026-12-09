# 0 产出：选题漏斗与素材保留修复（2026-10-14）

## 复现依据

北京时间 10 月 14 日 08:55 的正式生产运行从 35 条采集素材得到 25 条新鲜候选，AI 排出 1 个话题，但没有合格选题，因而没有草稿或 Buffer 提交。这是 `no_eligible_topics`，不是接口宕机。原逻辑把所有 25 条候选，包括 AI 根本没有返回聚类的素材，均写入 `news.evaluated_at`；下一轮即使出现更充分的证据，也可能不能重新组成候选。此次检查核实当轮确实有 25 条被标记已评估。

**不能从旧任务计数倒推出其唯一淘汰原因。** 单一二手媒体、价值不足、模型标记不合格、安全排除、旧话题重复都可能导致聚类失败。改进后的生产运行会输出固定原因代码及对应数量。

## 修复行为

1. 排序后在原有 `eligible_clusters` 审批门槛内使用**固定代码**记录淘汰原因：`rank_flags_failed`、`value_below_threshold`、`secondary_evidence_unconfirmed`、`excluded_or_sensitive_content`、`duplicate_source_title`、`previously_covered_topic`、`invalid_or_reused_news_ids`。
2. `ranked_news_items` 表示模型实际提到的候选素材数；`unranked_news_retained` 表示模型未选出聚类、但仍可在 18 小时有效期内进入后续排序的数量。不再将这些**未实际入选聚类的新闻**当作已明确评估淘汰。
3. 单一二手来源且缺乏独立佐证的素材记录 `secondary_evidence_unconfirmed`，**不立即永久标记为已评估**。如果在新一轮自然调度中出现另一个独立可靠报道，可以重新评估该事件；两家转载同一消息仍需模型和事实审核核实，不能伪装成独立证据。
4. 首轮完全无合格选题时，如果存在模型**尚未选择**、信任度满足既有 `min_trust` 且确属原始来源的素材，并能组成**比第一次输入更小的聚焦子集**，仅在同轮额外发起**一次**最多 **6 条**原始素材的 AI 排序。若补选与首次排序输入完全相同（例如只有一条 X 原帖），禁止浪费费用进行重复请求。返回结果仍经过相同 `relevant/timely/reliable`、价值 >=85、原始证据/独立来源、政治/敏感内容排除、主题去重、草稿事实检查、质量 >=85 的独立审核，最后才可正常排期。不强制产生帖子、不生成内容填充。
5. 已明确排序并被硬性质量/安全门槛淘汰的新闻仍按旧规则标记已评估，避免反复消费不合格输入。初轮完全无聚类可能让部分候选在自然 18 小时时效内被再次排序，费用可能有所增加；不自行重试失败的 API 结果，不主动增加 Autopost 定时频率。

## 运行摘要

`ranked_topics`、`selected_topics` 继续保留。新增 `ranking_rejection_reasons`（固定代码/计数）、`ranked_news_items`、`rejected_news_evaluated`、`corroboration_pending`、`unranked_news_retained`。仅当首轮无合格话题、且有尚未评估的高信任原始材料时才添加 `fallback_rank_attempted`、`fallback_candidates`、`fallback_ranked_topics`。不把正文、来源原文或 AI 自由文本放入日志。

## 安全与验收界限

- **不变更** `config/settings.json`、生产 X 开关、最低价值85、最低质量85、最低信任0.8、独立来源要求、随机排期、每日15条上限、Buffer/数据库连接与密钥、费用账本、人工暂停或发布结果未知保护。
- 一次额外排序意味着额外 AI 费用，真实消耗按生产请求账本记录；原有 `budget_limits_enabled=false` 不因本 PR 修改。
- 不自动翻出已在历史生产中标记为已评估的旧新闻：上线后改动只适用于此后的候选处理。**不做生产数据库回填、清账或手动补发**。
- GitHub CI 离线测试覆盖单一来源拒绝与保留、后续独立佐证、原始来源兜底、低分硬拒、未入选新闻保留及无排名结果；不等同线上通过审核并成功发帖。上线后需监测正常定时运行与新日志，再核实真实 X 页面可见性。

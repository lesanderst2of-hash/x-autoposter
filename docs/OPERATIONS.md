# 操作与异常处理

本系统正常情况下无人值守；第三方授权失效、发布结果未知等故障可能需要一次人工处置。不要恢复未查清的未知提交。

## 每日随机排程

当前配置为 `schedule.mode=random_daily`、`daily_target=15`、`minimum_gap_minutes=45`、`lookahead_hours=12`，发布时区为 `Asia/Shanghai`。保存的 `random_seed` 与本地日期共同生成每天15个随机计划时间：同一天同一配置重跑使用相同计划，日期改变后重新生成。计划分钟不为 `00`，相邻计划至少间隔45分钟，包括跨午夜；不要为恢复任务更换种子。随机模式不使用保留的旧 `schedule.slots`。

UTC cron `17 0,6,12,18 * * *` 每天四次触发采集、审核和补充未来12小时队列，不是帖子发布时间。合格帖子按明确 `dueAt` 交给Buffer，已提交排期不会被重抽或改写。每日15条是目标与上限；素材不足、审核拒绝、去重、远端队列容量及频道额度都可能导致少发，程序跳过过期或错过的时间，不集中补发。既有AI金额限制关闭，实际请求与费用继续记账。

单条已接受库存或已在 Buffer 排队的帖子，可以由控制台「立即发布」或 `publish-now` 跳过随机时段和静默窗口。它仍计入当日目标和最小间隔，细则见 [GitHub 发帖箱](GITHUB_POSTBOX.md#立即发布一条)。

## 最小日常维护

每周查看 GitHub 是否仍定时运行、Buffer 队列是否正常消耗、Supabase 空间、OpenAI api_usage 与账户消费是否相符；这不是逐条审核。确保 GitHub Actions 失败通知开启。有需要可配置自己管理的 JSON webhook；payload 为 event/message/time，不含 key 或正文。

每月重新核对官方价格/API 限额，导出数据库备份。Free 数据库不提供官方自动备份。本系统永久保存 URL/标题/主题/全文唯一记录，30 天后清空 bulky summary，90 天后清理旧运行日志、100 天后清理费用调用记录；evidence_json 与 posts 保留，数据库可能随年限增大，应监控 500 MB。

若公开仓库 60 天无活动，GitHub 可能自动关闭 scheduled workflow；建议用私有仓库。无需为了避免暂停定期制造空提交。GitHub 任务消耗同账户共享免费额度；将超额 Actions spending budget 设为 0 并选择阻断用量，避免其他任务耗尽额度后的自动收费。

## 立即停止

1. Buffer 对应 X 频道 → Pause queue：停止已经计划发布的内容。
2. GitHub Variable `AUTOPOST_ENABLED=false`：禁止新任务开始发布。
3. 如工作任务已开始，在 Operator control 运行 `pause`：数据库 pause 会在每次 mutation 前检查。一次已经发出的请求无法撤回；需要在 Buffer 核对。

暂停不会删除帖子、撤销授权或改变别人的数据。恢复时先修复原因、完成CI与 `preflight`、核对未知提交，再在Operator control执行 `resume`，确认 `control.paused=0`，恢复Buffer队列并将 `AUTOPOST_ENABLED=true`。同日恢复沿用原随机计划，不通过换种子或清账本补发；未知结果未解决仍可能再次暂停。这是操作说明，开关是否已恢复以实际核验为准。

## 状态解释

| 状态 | 含义 | 程序后续行为 |
|---|---|---|
| ready | 已审核但未提交 | 在有容量和有效时段时提交 |
| sending | 已持久化请求意图 | 核对 Buffer，绝不直接再创建 |
| uncertain | 请求结果或远程记录不确定 | 暂停；核对/人工处置 |
| queued | Buffer 已接收排队 | 查询直到 sent；不重复创建 |
| published | Buffer 返回 sent 与 sentAt | 计入实际发布日 |
| failed | Buffer 拒绝/失败/状态异常 | 暂停；同主题仍不自动重发 |
| expired | 素材过期或不能在过期前发布 | 丢弃，不补写假素材 |
| cancelled | 人工检查后退役本地记录 | 永不重发；仍保留去重 |

`daily_counts` 是 UTC SQL 汇总视图；`status` 命令按配置时区统计。计划排队数与实际发布数分开记录。Buffer 自身 dailyPostingLimits 也会查询；频道时区必须一致。

## 发布超时或工作任务中断

在 Buffer 看 scheduled、sent、error、draft 全部相关视图。下一次 worker 会安全查询，不会再次发相同请求；若唯一匹配成功，本地会更新，暂停仍保留。

如果你找到对应 Buffer ID，而自动匹配由于外部修改/时间差失败：

```bash
python -m xautoposter resolve-post --post-id LOCAL_POST_ID --buffer-id BUFFER_POST_ID
```

该命令只查询 Buffer，验证频道、全文和计划时间后绑定 ID，不创建新帖子。验证不符会拒绝。使用 `status` 或 SQL 读本地 ID。

如果完整检查 Buffer 之后决定不再处理此条：

```bash
python -m xautoposter discard-post --post-id LOCAL_POST_ID --inspected-buffer
```

它只是将本地未知记录标为 cancelled，并保留主题/正文去重；不会向 Buffer 发删除或创建请求。若这条其实在 Buffer 仍排队，必须由你在 Buffer 暂停或处理它。不要将 uncertain 直接改为 ready；不要删除唯一记录来“再试一次”。

## 入选话题但生成 0 条：按阶段定位

GitHub Actions 的 `Autopost` 日志会打印本轮安全的阶段计数，持久化在生产数据库
`xautoposter.runs.stats_json`。新增 `editorial_outcome` 区分 `no_generation_capacity`、
`no_fresh_candidates`、`no_eligible_topics`、`no_drafts_returned`、
`draft_checks_rejected`、`audit_rejected`、`post_not_saved` 与 `generated`。
`not_attempted` 意味着这轮尚未进入内容生成（例如暂停、重复任务或早期退出）。
`ranked_topics`、`selected_topics`、`drafts_returned`、`drafts_accepted`、
`reviews_returned`、`audit_approved` 是逐阶段计数；跳过的阶段不一定有该字段。
`draft_rejection_reasons`、`audit_rejection_reasons` 仅记录固定原因代码和计数，
不会把审稿原文、正文、来源内容或密钥复制到日志。

若 `selected_topics>0`、`audit_rejection_reasons.quality_below_threshold>0`，
说明独立审核给出的质量评分不足，不是 RSS、Buffer 或排期故障。详细理由仍留在
**有访问控制的**数据库 `events` 表，查看后不要分享到公开日志、issue 或截图中。
可在私有 SQL 控制台只读查询最近拒稿（不要运行修改性 SQL）：

```sql
SELECT created_at, event_type, message
FROM xautoposter.events
WHERE event_type IN ('draft_rejected', 'audit_rejected')
ORDER BY created_at DESC LIMIT 10;
```

先比较拒稿与此前帖子是否存在重复论证、通用金句或没有新增看点，再决定是否调整写作提示；
当前选题和成稿审核门槛均为75分；两项分别由 `editorial.min_value_score`、
`editorial.min_quality_score` 控制。评分提示使用这两个配置值，不再写死85分。
75–84分且其他检查全部通过的内容可以进入正常排期；不要把审核拒稿视作必须补发的失败。

DigitalOcean 定时服务读取 `/var/lib/xautoposter/config/settings.json`，不会自动读取仓库默认配置。
上线时须在现有运行锁空闲后备份该文件，仅同步这两个分数字段并校验完整配置；
不要用仓库默认文件覆盖线上来源、采集、预算或其他设置。代码更新和线上配置更新须分别核验。
阈值回退只还原这两个分数字段，不撤回已经提交的帖子，也不重置拒稿或去重历史。
评论专用草稿流程已经移除；历史数据保留，见 [移除说明](COMMENT_SYSTEM_REMOVAL.md)。

## 源不足、队列满、限流

素材不足可正常返回 complete 且生成 0 条，不是故障。失效源独立记录，不影响其他源；若源摘要太短、日期缺失或未启用，补充强来源。

队列满不生成新内容；在请求中收到明确 LimitReachedError，保留 ready 等下轮。检查是否还有手动安排的帖子。

429 会保存到 cooldowns，包括 Retry-After；下一轮未到期不会请求。程序每滚动 30 日自行限制 2,500 Buffer 请求，官方免费限制是 3,000；额度还可能被你其他应用共享消耗。使用返回的 RateLimit 头防止刷到窗口上限。不创建额外 key 绕过限制。

## 预算

OpenAI每个请求先按UTF-8字节上界与 `max_output_tokens` 预留成本，成功返回usage后结算；结果未知保留保守成本。当前 `ai.budget_limits_enabled=false`，金额上限不阻止生成，费用和旧账仍记录；重新启用金额限制时日/月采用UTC自然日/月，与上海本地每日随机排程分开。不要为了“恢复”清空账本；可查provider dashboard对账后修正有证据的费用记录。

免费 demo 不产生账单。真实 `--dry-run` 共享生产 api_usage 和 session lock；预览内容在临时 DB。其他程序共用 API key 的费用不在这里账本内，因此建议独立 key/project。

## 验证失败

- 连接失败：核对 Session pooler 5432、角色名、密码 URL 编码、SSL 和项目是否暂停。
- Buffer 401/403、频道断开/锁定：重新授权或修正 key/ID；不要立刻循环提交。
- Buffer 时区不一致：在 Buffer 修改到 `schedule.timezone`，再 preflight。
- schema 不存在：先用 SQL Editor 运行建表 SQL，或 Operator control 的 init-db（需要具数据库 owner 或具有迁移所需权限（创建表、重建视图）的连接）。运行正常后降低运行角色权限。
- PostgreSQL CI 未通过：保持发布开关关闭，检查 schema、驱动与锁；本地 SQLite 通过不能替代 PostgreSQL CI。
- 模型未完成/输出结构异常：本轮延后生成，检查点最多容忍两次结构失败；已有合格草稿仍可排队。严重异常才暂停新提交。查看OpenAI请求日志，不降低证据门槛来凑数。

程序默认不会输出 HTTP 原文、Authorization、数据库连接串或 exception 中可能夹带的密钥。诊断时在对应服务的管理界面核对详细错误。

## v1.1内容恢复与升级

内容阶段的collected/selected/drafted检查点可以跨运行续跑。临时网络/预算错误保留检查点；模型两次结构错误、拒绝或截断后退役该任务。来源/编辑规则改变或素材过期也使缓存失效。发布结果不明仍保留暂停，不能用内容检查点恢复来直接重发。

升级先暂停新提交及Buffer队列，然后在数据库 owner 或具有迁移所需权限（创建表、重建视图）的连接下运行 `python -m xautoposter migrate-db`。保留历史与原暂停标志。检查旧版ready的审批（旧记录没有规则指纹）；执行CI和preflight后再恢复。规则修改只退役本地带指纹的ready，不改写已经进入Buffer的帖子。

无需账号的 `plan` 和 `simulate` 不读取.env；报告不联网、不计费。simulate使用预先合格的虚构outbox，只检验排队逻辑。

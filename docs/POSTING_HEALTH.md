# 24 小时自动发帖巡检与 GitHub 告警

## 启用与执行边界

[Posting health monitor](../.github/workflows/posting-health.yml) 是独立的只读 GitHub Actions 工作流：在 main 分支配置每小时 UTC 第 11 分运行一次（每天 24 次机会），也可手动执行。它不需要 Mac 开机，不是持续运行的服务器。GitHub 的定时触发可能延迟、跳过；如果 GitHub Actions 本身被禁用、欠费或无法调度，这套位于同一仓库中的巡检不能检测自身从未被启动，需开启 GitHub Actions 失败通知。

每小时只读查询生产 Supabase 的运行、控制、素材诊断、费用预留与本地发帖状态。UTC 的 03、09、15、21 点四次计划检查还会对 Buffer 做一次有界、只读的 X 频道请求（每自然日计划最多 4 次，手动检查另计）。它不会调用 OpenAI、X 登录、创建/删除 Buffer 内容或重发未知帖子。**为避免监控绕过发布共享额度，Buffer 只读核查会写入已有的 api_usage 请求账本，并在提供方限流时更新 cooldowns；除此之外不写生产数据库，不修改帖子、人工暂停开关或队列。**查询 Buffer 用原有配置与 Secret，只有巡检阶段拿到密钥；不能复制到问题单或日志。

可在 GitHub Actions → Posting health monitor → Run workflow 选择 normal 或 probe_buffer。手动 probe_buffer 只做一次有界只读核查，不创建帖子。云端发布仍由原 Autopost 独立工作流负责；不因监控新增生成次数，不修改每日 15 条上限、85 分门槛、发布时间或模型预算策略。

## 哪些地方会检查

| 系统位置 | 检查内容 |
| --- | --- |
| GitHub 发帖任务 | 正式运行记录缺失、非人工暂停时超过 9 小时未触发、运行卡住、最近任务 failed/deferred，以及队列容量受限；正在运行的新任务不会掩盖前一次已结束任务的错误 |
| 生产控制与数据库 | schema 异常、连接失败、操作者暂停、自动任务门控关闭 |
| RSS 与 X 采集 | 所有源不可用、部分来源出错、X 采集开关、独立采集失败或超过 5 小时没成功刷新；区分采集心跳成功和真正可用于新稿的 X 快照 |
| AI 生成与审核 | 生成中断/失败阶段、预算冷却、超过 15 分钟未结算的历史 AI 请求预留 |
| Buffer 投递与排期 | 超过十五分钟仍为 sending 或进入 uncertain、失败帖、排期逾期八小时未对账；每天四次计划只读核验账号身份、频道连接、暂停、时区、鉴权和限流，使用相同请求额度 |
| 供稿能力 | 无已审核备选或已排期且连续超过 18 小时未新增提交 |

巡检每次给出固定代码、严重程度、定位环节、建议人工排查动作和安全计数。没有收到 X 原帖公开可见确认时，报告明确写 x_visibility=not_verified；数据库的 published 或 Buffer 的 sent 不替代 X 页面可见验证。因选题质量不佳导致的 audit_rejected、合法少发、正常零候选，不会单次就当作故障。

## 24 小时错误告警

每次有 warning/critical，使用 GitHub Actions 自动提供的 GITHUB_TOKEN 及最小的 issues:write 权限，维护一个固定标题的 GitHub Issue：[X 自动巡检] 发帖链路异常。同一组错误代码保持现有 Issue 不变，不会每小时新建或重复评论；新问题出现时更新同一 Issue 并发表评论通知订阅者。**只有报告具有合法时间、对应本轮运行 ID，且完整检查无异常时，才能自动关闭 Issue；无法读取或报告不完整时不能误报恢复。** 特别是 Buffer 连接、队列暂停、账号或时区异常：某个小时未执行 Buffer 只读核查、请求被限流或凭据不可用，不能作为故障恢复证据。机器人会沿用上次仍待核验的 Buffer 异常代码，直到一次新的可信 Buffer 核查确认恢复；其他新问题仍可加入相同 Issue。严重告警使工作流变红；一般警告也会记录到 Issue 和 Job Summary。

报告不能包括帖子正文、X 采集原文、账号 Cookie、密钥、第三方错误自由文本或数据库连接串。对无效和缺失的巡检报告会发 monitor_report_missing 自检告警。无法访问 GitHub Issues 时会让 Actions 本身报错，但不能保证 Issue 写入或推送到手机；是否收到推送仍取决于你在 GitHub 的 Watch / Notifications 设置。

错误只提示，不自动“修复”：发布结果未知必须在 Buffer 所有视图人工对账，不能自动重复创建；旧 AI reserved 费用必须与服务商账单核对，不能擅自改写金额。真正被确认的网络异常才考虑修复配置，不通过降低内容安全审核分数催生帖子。

## 如何查看

[打开巡检任务](https://github.com/lesanderst2of-hash/x-/actions/workflows/posting-health.yml)；
[打开 GitHub 错误 Issue](https://github.com/lesanderst2of-hash/x-/issues?q=is%3Aopen+health)。
任务详情的 Summary 显示异常环节与固定诊断代码，Artifacts 中可下载最近三天的只读诊断报告。新版手机控制台的“设置”加入上述两个快捷入口，手机和电脑仍需经过原 Cloudflare Access 登录；控制台并不会直接请求 GitHub API 或保存 GitHub 密钥。

注意：代码通过 CI、定时任务配置已合并，都不能证明定时检查已在 GitHub 实际运行。上线后至少验证一次真实 Scheduled 触发、一次正常路径和一次模拟故障告警及关闭，才算完整验收。

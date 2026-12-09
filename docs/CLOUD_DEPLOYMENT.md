# 云端运行与部署状态

状态核验边界：2026-10-13，北京时间。**正式云端自动任务与[远程中文控制台](https://your-subdomain.workers.dev)已上线**：GitHub Actions 负责采集、选题、审核及补充队列，Supabase 保存控制状态、内容和费用记录，Buffer 执行已安排的发布时间。电脑关机不影响这些云端任务。本机控制台与远程入口独立运行。

最近核验的定时正式任务是北京时间 **2026-10-13 02:36** 触发的 [Autopost run 38292027261](https://github.com/lesanderst2of-hash/x-/actions/runs/38292027261)，已成功完成。其记录为 `dry_run=false`：采集 33 条、候选 25 条、选题 1 条、生成 1 条、提交 1 条。这证明正式云端作业完成了一次生成与提交，不能据此声称已经新增 1 条 X 可见帖子，更不能等同于发满每日 15 条。

最近的 [免费预检 run 38318760559](https://github.com/lesanderst2of-hash/x-/actions/runs/38318760559) 成功：数据库连接正常、`control.paused=0`，Buffer 频道未暂停、未断开，当时查询到的队列为 0，频道额度未达上限。正式发布步骤跳过，没有调用 AI 或创建帖子。仓库 `AUTOPOST_ENABLED=true` 已另在 GitHub 页面读回确认。这些结果是有时间标记的快照，后续状态应重新核对。

远程入口在 **06:53:49** 实际读到生产数据库：`ready=0`、`queued=1`、`published=2`、`sending=0`、`uncertain=0`。UTC 当日（2026-10-12）与当月的生产 AI 费用记录均为 **$0.121918、5 次请求**。数据库的帖子状态、较早预检中的 Buffer 队列、以及 X 实际可见状态是不同观察结果，不应互相替代。

精确源码提交、[CI](https://github.com/lesanderst2of-hash/x-/actions/workflows/ci.yml)、[控制台部署](https://github.com/lesanderst2of-hash/x-/actions/workflows/console.yml)和全部验收的版本对应关系，记录在本机“部署准备”目录的独立核验 JSON 收据中。CI 的 Python/PostgreSQL、Windows、Node 安全与契约测试、DOM 测试和构建检查，与下方的真实登录、数据库读取及控制操作分别记录；模拟夹具不作为真实接入证明。

## 已投入运行的架构

| 组件 | 职责与已验证状态 |
|---|---|
| 私有 GitHub 仓库 `lesanderst2of-hash/x-` | 保存正式源码与工作流；Actions 定时执行正式任务，发布凭据保存在 Secrets |
| Supabase 项目 `x-autoposter` | 项目 ID 为 `ytsnrwdmalcnsazczefk`；私有 `xautoposter` schema、专用运行角色、SSL、Session pooler 连接及会话锁已验证 |
| Buffer 的已授权 X 频道 | 接收已审核内容及明确的 `dueAt`；按已入队时间执行发布 |
| Mac 本机控制台 | 管理本机配置、真实备选预览与免费演练；它不负责云端定时运行，也不直接发布 |
| 远程中文控制台 | 已在 Cloudflare Workers / Hyperdrive / Access Free 上部署；匿名拦截、所有者登录、生产读取和暂停/恢复已实际验证 |

仓库 `AUTOPOST_ENABLED` 已完成启用，数据库也已执行恢复。两者都是运行条件：仓库变量控制是否运行正式作业，数据库 `control.paused` 控制新提交；Buffer 自己的队列暂停状态又是另一项条件。后续排查时应读回实际值，不能沿用最初部署时的 `false`、`paused=1`。

这套架构是全天可执行的定时任务与发布队列，并非一台永不间断的后台进程。GitHub 定时任务可能延迟或漏跑，外部来源、AI 和 Buffer 也可能暂时不可用；程序保留费用、去重和提交结果，任务失败不能通过清账或盲目重发来解决。[GitHub 定时触发说明](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

## 当前内容与排程

| 项目 | 正式配置 |
|---|---|
| 内容方向 | 币圈、X 华人博主公开观点与互联网趣事；中文热点评论及个人表达，具体规则见 [内容策略](CONTENT_STRATEGY.md) |
| 自动素材来源 | Odaily 快讯、PANews 中文文章与快讯，2 个公开 RSS；均为二手来源，`primary=false`、`trust=0.8`；原科技 RSS 与首发 JSON 来源停用并保留 |
| 新闻窗口 | 最近 18 小时；未来时间容差 5 分钟 |
| 选题与审核 | 价值分至少 85，独立审核质量分至少 85；素材或角度不足时少发或不发 |
| AI 金额限额 | `budget_limits_enabled=false`；日、月及本机测试金额上限不再阻止生成，实际费用和旧账继续保留 |
| 正文长度 | `max_weighted_length=null`；不设编辑字数目标，提交前仍校验频道的平台限制 |
| 每日计划 | 上海时间每天生成 15 个随机计划时刻，避开整点；相邻至少 45 分钟，包括跨午夜间隔 |
| 补充队列 | 每 6 小时一次；UTC cron 为 `17 0,6,12,18 * * *`，对应北京时间 02:17、08:17、14:17、20:17 |
| 预排范围 | 每轮查看未来 12 小时；每轮最多 5 条，Buffer 队列同时最多 10 条 |
| X 热点读取 | 尚无开发者读取凭据，`x_tracking.enabled=false`；未进行真实 X 采样 |

固定 cron 是补队列的时间，具体帖子由 Buffer 按每日随机计划发送。同一天的种子与日期使重跑使用相同计划；第二天重新生成时间。随机模式不使用保留的旧固定 `slots`，也不改写 Buffer 中已安排的帖子。错过的时间不会集中补发。

**15 条是每日目标与上限。** 质量、时效、去重、可用时段或队列容量不足时，实际数量可以少于 15，甚至为零。两家媒体重复引用同一原始消息不算独立核实；RSS 候选也不能冒充 X 热榜。公开博主观点必须保留来源和发言归属，不能把观点或互动量当作事实核验。

## 查看状态、暂停与恢复

打开[远程中文控制台](https://your-subdomain.workers.dev)，在 Access 页点击 **Cloudflare**，用 `you@example.com` 的现有 Cloudflare 账号登录。当前登录方式是 Cloudflare 身份提供商，不是邮箱验证码。Actions 与生产数据库状态仍可独立核对。

- **Operator control → `status`**：只读生产状态，核对暂停标志、内容状态与费用记录。
- **Autopost → `preflight`**：检查数据库、会话锁、Buffer 频道、时区、队列及额度。它会查询 Buffer 并记录查询次数，不生成内容、不调用 AI、不创建帖子。`openai_key_present` 只表示已配置密钥，不能证明余额或推理成功。
- **Public RSS diagnostic**：免费检查当前启用的公开 RSS，不调用 AI、Buffer 或数据库；诊断不能改变 18 小时的新闻窗口。
- **暂停新提交**：点击远程控制台的暂停，或执行 Operator control 的 `pause`；需要停止后续定时正式作业时，将 `AUTOPOST_ENABLED` 设为 `false`。已在 Buffer 排队的帖子仍可能发送，需在 Buffer 单独暂停队列。
- **恢复**：先核对 `sending`、`uncertain` 等提交结果未确认记录，完成预检，再通过远程控制台或 Operator control 执行 `resume`，确认所需开关允许运行。恢复同日继续原随机计划，不补发已经错过的时间。

本次真实按钮测试于 **07:22:44** 暂停、**07:23:18** 恢复，数据库事件各记录 1 次，最终为 `paused=0`，自动任务继续允许运行。控制接口保留身份、同源 Origin、CSRF 和锁检查；有活跃发帖任务时暂缓控制请求，有未确认提交时拒绝恢复。写请求始终不自动重发：结果未知时先核验；已确认 POST 成功但随后读取失败，会明确区分写入成功与刷新失败。

手动 Autopost 的 `live` 是正式作业，仍受仓库开关门控，不是预览。`demo` 与 `simulate` 使用虚构内容；它们适合检查环境与恢复机制，不能证明真实内容质量或实际发帖数量。

部署时完成过来源诊断、预检、数据库初始化与专用角色验证；如今已有上述成功的定时正式运行。早期“始终暂停”“自动任务未启用”的记录只描述当时状态，不适用于现在。后续新帖是否真正发布，以生产内容状态、Buffer 对账及 X 原帖可见记录为准。

## 数据与凭据的维护

正式运行数据位于 Supabase 私有 `xautoposter` schema，不通过公开 Data API 暴露。运行程序使用专用角色；初始化和结构迁移使用具有相应权限的数据库 owner 会话。已有数据库升级须保留内容、费用和暂停标志，不通过重建清空记录。

发布工作流使用 Session pooler 的 5432 端口，因为会话级 advisory lock 需要保留会话状态。数据库连接配置使用 SSL；进一步的证书校验配置应遵循提供方文档。[Supabase 连接说明](https://supabase.com/docs/guides/database/connecting-to-postgres)

| 类型 | 名称 | 用途 |
|---|---|---|
| Secret | `DATABASE_URL` | 正式 PostgreSQL Session pooler 连接 |
| Secret | `OPENAI_API_KEY` | AI 选题、撰写与审核 |
| Secret | `BUFFER_API_KEY` | 已授权频道的查询与内容提交 |
| Variable | `BUFFER_ORGANIZATION_ID`、`BUFFER_CHANNEL_ID` | 已核对的组织与 X 频道 |
| Variable | `AUTOPOST_ENABLED` | 正式作业开关；已完成启用，后续值应以页面和运行记录读回为准 |
| Secret，可选 | `ALERT_WEBHOOK_URL` | 已明确配置的告警接收地址 |
| Secret，按来源需要 | `SOURCE_NEWS_TOKEN` | 兼容认证来源；当前两个 RSS 不需要 |
| Secret，X 追踪可选 | `SOURCE_X_BEARER_TOKEN` | 独立的 X 数据读取凭据，目前未配置 |
| Variable，X 追踪可选 | `X_TRACKER_ENABLED` | X 采样工作流门控，目前未启用 |
| Secret，控制台维护 | `CLOUDFLARE_CONSOLE_TOKEN` | 限定账号与权限的部署令牌，不参与正式发帖作业 |

三项正式运行必需 Secrets 与 Buffer 目标 Variables 已配置。凭据不写入代码、文档、聊天或前端文件；源码包也不包含 `.env`、本机私有 `reports/`、数据库、升级备份或虚拟环境。[GitHub Secrets 说明](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets)

生产 `api_usage` 保存云端运行的费用与 API 次数；本机新闻预览、AI 连接诊断及 Buffer 连接测试使用原私有测试账本，两类账本不清零、不混为同一实际账单。首条已发布内容及其来源已导入生产去重历史，测试 AI 费用未导入生产账本。`test-news.py` 若迁到云端执行，必须持久化原测试账本，不能每次使用临时空账本。

## X 华语热点追踪

`.github/workflows/x-tracker.yml` 与发帖作业分开触发，每 2 小时提供一次采样机会，不改变 15 条随机发帖计划。当前读取凭据缺失且追踪关闭，系统不会自动调用 X API，也没有真实采样热榜。Buffer 的发布凭据不能替代 X 读取凭据。

开始真实采样需要项目 `x_tracking.enabled=true`、仓库 Variable `X_TRACKER_ENABLED=true` 和 Secret `SOURCE_X_BEARER_TOKEN` 同时就绪，并先确认 X 账户的访问资格与读取费用。手动 `status` 是无凭据、无联网状态检查；选择 `sample` 才进入真实读取流程。

采样保存公开原帖与互动依据；生产运行通过数据库的持久快照消费这些数据，本机控制台也能读取已保存的合格报告。原文与互动观察分开提供，缺失指标保留未知；同帖两次有效快照才计算增长。过期、范围不符或不完整的报告不冒充当前热点。该结果是配置关键词与观察账号的有限样本，不是全 X 或华语圈官方排名。[读取方案与工具](X_TRENDS.md)

## 已上线的远程中文控制台

访问地址：**[your-subdomain.workers.dev](https://your-subdomain.workers.dev)**。Cloudflare Access 应用覆盖完整主机，只允许 `you@example.com`。Workers 子域、限定权限部署令牌和数据库连接传输已完成配置与授权；Hyperdrive 禁用缓存已通过 API 读回核验。服务不依赖 Mac 开机。

| 实际验收项 | 已观察到的结果 |
|---|---|
| 匿名访问 | `/api/overview`、`/index.html`、`/app.js` 均严格返回 302，跳转到 `muddy-base-8981.cloudflareaccess.com` 的对应 Access 登录路径 |
| 所有者登录 | 使用 Cloudflare 身份提供商及上述现有账号登录；服务端身份校验通过 |
| 生产读取 | 概览、三个帖子状态、完整正文、3 条运行记录均可读取；数字是生产数据库快照 |
| 计划 | 实际显示 2026-10-13 与 2026-10-14 各 15 个时刻；两天不同，分钟不为 `00`，模式为 `random_daily` |
| 热点页 | 实际显示追踪未启用；没有虚构 X 采样记录 |
| 暂停与恢复 | 已完成真实暂停和恢复测试并核对事件；最终 `paused=0` |

当前一次性部署令牌到期时间为 **2026-10-14 02:00（北京时间）**，到期仅影响后续部署维护。已部署控制台、GitHub 正式发帖任务和 Buffer 已排期执行不依赖它持续有效；后续维护需要重新配置符合相同账号与权限范围的令牌。详见 [控制台使用与维护](../cloud-console/README.md)。

远程控制台不迁移或调用 OpenAI、Buffer 的发布密钥。私有数据与应用页面须服务端鉴权，公开登录壳不含业务数据；配置缺失先拒绝。数据库读取使用固定 SQL 与私有 schema，仅纯读的新连接或事务开始阶段遇到 `CONNECTION_CLOSED` 时安全重连 1 次，不重试已执行的查询或写入。一次暂时读取失败不应一律认定为数据库断联，可刷新核对。控制台暂停始终是停止新提交，不是暂停 Buffer 的已有队列。

## 首条真实新闻的历史验证

北京时间 **2026-10-12 04:51:57**，Mac 上完成了 llama.cpp 新闻的选题、撰写、独立审核及实际发布，审核分为 86；[该 X 帖子](https://x.com/kjsjyour199851/status/2109386542468764141) 已核对可见，Buffer 的实际 `sentAt` 为 `2026-10-11T20:51:57+00:00`。来源是官方预发布构建 [b11559](https://github.com/ggml-org/llama.cpp/releases/tag/b11559) 与已合并的 [PR #30266](https://github.com/ggml-org/llama.cpp/pull/30266)。Buffer 创建了同一条帖子，随后执行 Publish Now，没有以新建帖子代替对账。

该次 4 个付费请求花费 $0.030218；当时共享测试账本当天合计 $0.104484。临时授权为日上限 $0.15、最多新增 $0.05、最多 4 次请求，首发后恢复当时的默认额度。**当时**生产数据库仍暂停，自动作业尚未启用；后来已按用户要求取消金额限额并启用正式云端任务，不能将这段历史状态写成当前结论。

首条内容、来源及发布记录随后导入生产去重历史并读回确认；原测试费用仍留在测试账本。该历史记录证明本机完整发布链路，最近的成功定时任务则证明正式云端作业已执行；实际新帖数量与云端费用继续以有时间标记的运行和对账记录更新。

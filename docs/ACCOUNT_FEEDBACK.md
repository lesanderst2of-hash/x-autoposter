# X 账号数据反馈：开发版本与运行边界

本模块提供已发布内容登记、真实数据/CSV、同龄快照比较与复盘。PR #41 已将免费的动态内容比例接入正常 worker，复用原数据库会话、分析登记和报告；下文 AI 周报及人工隔离试验是独立的历史能力，不是当前自动比例的执行入口。当前五类、项目介绍和发布形式口径见 [动态策略](ADAPTIVE_CONTENT_STRATEGY.md) 与 [本次改动说明](PROJECT_EDITORIAL.md)。不因启用比例调整而发起额外指标采集、AI 调用或发布。

## 本次核查基线

2026-10-18 12:15 左右（北京时间）的生产库只读快照：`control.paused=0`，`queued=2`、`published=31`、`expired=1`；最近运行时间为 `2026-10-18T03:17:14Z`。这些是核查时点的计数，不是交付时的实时状态。本次没有更改原帖子、队列、配置、权限、迁移或定时器。

生产库已存在 `xanalytics` 的 10 张表；登记帖子、指标快照和保存报告均为 0，因此没有可用于比例学习的真实样本。不能再依据较早文档断言“生产没有 xanalytics”，也不能据建表成功断言指标接口或动态策略已经在线运行。

本次代码在提交前对齐到已合入 PR #41 的 GitHub main：`51ef677e4af0897ba4c3ba32b690db5a5f1f97b9`。本轮没有读到能证明实际 VPS 当前 SHA、设置 hash 或 timer 状态的部署回执；先前版本号不作为当前部署证据。上线前须读回实际服务器，并保留现有有效配置中的每日 10 条、五小时随机停发、45 分钟间隔、预算及队列。

## 已实现与官方能力限制

| 数据源 | 本版能力 | 实际接入条件 / 限制 |
|---|---|---|
| Buffer Insights | 单帖官方 GraphQL 读取；复用原共享请求账本、限流冷却；原子预留时为发帖保留至少 10 次余量 | 需要个人 API key 的 `insightsRead`，不能从发帖成功推断。当前官方文档不支持 App OAuth 请求此权限；本账号实际权限未验证。指标约每日刷新，首次可能等 24 小时 |
| Buffer X 指标 | 保守映射 reactions→赞、comments→回复、reposts→转发、impressions→曝光 | 不把 views 当曝光；不把其他平台的 saves/follows/quotes 枚举当作 X 已支持。缺失项保持 null |
| X 官方 API | `GET /2/tweets/:id`，本人帖 ID/作者/时间/全文核验，公开曝光/赞/回复/转发/引用/收藏 | 现有 Agent Reach 登录 cookies 不适用；官方授权、账号实际套餐与费用额度尚未接通。单帖公开读按当前公开价至少预留 $0.005，不假设本人帖优惠。没有重试 |
| X 非公开指标 | 可选本人 OAuth user context 的单帖主页点击，30 天内 | 必须单独批准权限；主页点击不等于账号主页访问。本版不读账号关注时间线或声称能归因新增关注 |
| CSV | 本人规范导出的单帖累计指标、完整 UTC 日账号指标，网页/CLI 预检及幂等导入 | 保留 owner supplied 标记，不冒充 API 核实；原始平台导出的列名需人工映射到模板，不自动猜列含义 |

官方资料（核查于 2026-10-18）：[Buffer 指标](https://developers.buffer.com/guides/post-metrics.html)、[X 指标与私有数据窗口](https://docs.x.com/x-api/fundamentals/metrics)、[X 费用](https://docs.x.com/x-api/getting-started/pricing)。API 定价、权限和字段以后仍需复核。

X 返回的 t.co 链接和长帖正文会严格按同一官方响应的 entities.urls.url→expanded_url 与 note_tweet.text 核验，最终仍须与发布正文 SHA 完全一致；不做重定向、模糊归一化，也不删除额外媒体链接来凑成功。含歧义/无法对应的媒体文本安全停止。这些真实序列化情况仍待获准后的接口验收。官方[数据字典](https://docs.x.com/x-api/fundamentals/data-dictionary)与[字段说明](https://docs.x.com/x-api/fundamentals/fields)使用 tweet.fields/note_tweet；新生成的部分参考页出现 post.fields/note_post 别名差异，本版保留基础文档的协议，不为探测别名重复付费请求。Buffer 回执须同时吻合频道、ID、sentAt、正文及实际 X externalLink；引用来源 ID 永远不是自己帖子的 ID。

## 数据模型与分析口径

独立私有 `xanalytics` 共 10 表：原帖、追加分类版本、快照、观察窗口、操作/预留、账号日数据、周报、候选策略、策略事件及 schema 版本。正文、发布时间和指标快照不可覆盖；同来源同更新时间不同值拒绝。账号 ID 固定，CSV 不接受跨账号数据或公式。

登记已发布帖子后建立 24 / 72 / 168 小时三个窗口，各有 24 小时容差。选择**指标更新时间**刚进入窗口的第一条快照，不把读取时间冒充数据时间。每个窗口 UTC 日内最多一次尝试；缺失不补零，不为过期窗口补抓。接口异常、鉴权失败、限流、身份不符、未知结果都留下记录并停止该数据源；人工核对结果后可解停，但不重开失败窗口。并发用独立 advisory lock，不占用生产发布锁。

每千曝光点赞/回复/转发/引用分别计算。分母为零或缺失时未知；缺失引用不妨碍计算已知点赞率，但不能计算完整总互动率。只比较相同来源、相同年龄窗口，并显示实际采样年龄、覆盖数、有效样本数。类型、上海发布时间、话题、篇幅、是否提问、文案版本和试验策略均可分组；小于 10 个可比较样本明确标为不足，超过也只是描述关系，不是因果或保证涨粉。

每日趋势只使用完整 UTC 日的账号导出；不把所有帖子累计曝光相加当成当天曝光，不用当天快照差值虚构精确日数据。净增关注可以为负；未知日留空。回复增长可能包含争吵，账号增长不能归因到某条评论/帖子。

历史已发布内容从原 ledger 读取 pinned publication。当前五类为 `ai_news / hot_take / tool_review / life_discussion / project_intro`；`tool_review` 在界面显示“工具实践”。`native_quote` 属于发布形式，不能作为第六类或叠加内容条数。旧四种可信语义标签继续使用；旧 quote/question/tool_share 和格式启发式归为未知，保留原标签，可追加人工分类版本。历史提示词版本无法还原时仅记录正文 SHA256；新版登记优先使用 evidence 中真实的 writing_version，不修改旧记录。

## 先离线使用（零外部调用）

以下均在仓库根目录；`ACCOUNT_ID` 是本人 X 数字账号 ID，`POST_ID` 是已有本地帖 ID。密钥不作为命令行参数。

```sh
python -m xautoposter.analytics_cli --db reports/analytics.db --account ACCOUNT_ID init-local
python -m xautoposter.analytics_cli --db reports/analytics.db --account ACCOUNT_ID register reports/one-published-post.json
# 核对预览后，原命令加 --apply 登记
python -m xautoposter.analytics_cli --db reports/analytics.db --account ACCOUNT_ID bind --post-id POST_ID --x-url https://x.com/i/web/status/X_POST_ID --apply
python -m xautoposter.analytics_cli --db reports/analytics.db --account ACCOUNT_ID label --post-id POST_ID --type tool_review --topic 工具 --basis owner-reviewed-v1 --apply
python -m xautoposter.analytics_cli --db reports/analytics.db --account ACCOUNT_ID csv posts docs/analytics-posts-template.csv
python -m xautoposter.analytics_cli --db reports/analytics.db --account ACCOUNT_ID analyse --provider csv --hours 24
python -m xautoposter.analytics_cli --db reports/analytics.db --account ACCOUNT_ID weekly --provider csv --hours 24
```

模板只有列头，需填入真实数据后导入，空文件不会产生样本。register JSON 必填 `local_id,text,published_at`；可带 `x_id,buffer_id,content_type,topic,sources,copy_version,strategy_id,identity_basis`。有手动 X ID 时 identity_basis 为 `owner_csv`；没有则 `unresolved`。示例帐号/ID 占位符不能直接运行。

在云端，`--cloud` 使用原已授权 DATABASE_URL（既有严格 TLS 校验），**不会建表**。`inventory --apply` 只读生产 published posts，写新登记表，不改变原帖状态。先不加 --apply 做数量预览。分类追加不会改正文或旧周报。单帖 CSV 的 source_updated_at/observed_at 必须带时区；观察时间不早于数据时间。账号 CSV 的 day 必须是已结束的 UTC 日。

## 历史 AI 周报与人工隔离试验（本次未启用）

`weekly` 是零 AI 的可复现统计周报，按周及证据 hash 去重。`ai-weekly --report-id ... --approval-ref ... --ceiling-usd ... --execute` 才有一次付费解读；必须另行获得具体授权，复用原模型、总预算和账本，单次上限不超过 $1，实际最坏预留超过批准金额会在 HTTP 前停止。不会提高原预算。一个账号每周最多一次 AI 尝试，失败/不明结果保留预留不重试。展示精确关联的原全局费用；结算不明时显示未知，不能把本模块与全局账本重复相加。

AI 接收统计、公开帖短开头与证据 ID，不发送凭据或私有 CSV 文字。周报保存较好/较弱观察、局限和下一轮候选策略；AI 文字属于推测/建议，原始计数始终单独展示。样本不足必须明确说明。建议比例至少两类、单类不超过 80%、探索 20–50%；不接收任意提示词、审核阈值、账号或频率字段。

策略默认 proposed，控制台需逐项确认才给予 7 天隔离试验资格（CLI 最长 14 天）。这**不是生产生效**。`trial_config` 只返回原配置的内存副本，为正常选题/成稿/独立审核流程添加一个白名单写作方向；预算、来源、随机五小时停发、发布数、引用、媒体及审核均不变；类型比例和时段始终只是建议。当前发布 worker 未自动读取该副本，后续实际隔离生成须另行批准并记录所用策略，不能把 approved 状态当成已开始实验。撤销/过期后无法再获取试验配置，一键恢复只撤销此资格，原生产配置从未被改写。

## 部署前置条件与最小发布

1. 独立 PR 审查后再次确认实际 VPS commit、控制台版本、原配置 hash、两个原定时器和暂停状态。不得将整个 main 覆盖当前最小生产包；用经审查的 analytics 文件和必要导航/包装层做最小包，排除无关 PR。新发布仍须走既有 prepare / release lock / backup / health / rollback，不能绕过保护。
2. 首次安装空白环境才评估 `supabase/migrations/20261017182046_account_feedback_private.sql`；当前生产已有 xanalytics，本次不运行此迁移。已有对象或同名角色时会停止，不能覆盖或复用未知权限/成员关系。该时间戳由官方 Supabase CLI 生成。10 表全部 FORCE RLS，anon/authenticated/PUBLIC 无访问，独立 NOLOGIN read/write 角色，不自动授予现有角色成员资格、不新增认证信息。
3. 单独批准最小数据库权限：服务角色需 xanalytics_write，控制台若只看图表用 read；CSV/策略操作需要 write。没有 DELETE/CREATE，不改原 schema。多账号隔离不在本版范围内，此 schema 只允许现有所有者服务。
4. 控制台保留原 Access 白名单与 Hyperdrive 关闭缓存，新增非敏感 ANALYTICS_ACCOUNT_ID。静态文件和接口全部走原所有者认证，API 不含任何 AI / Buffer / X client。匿名核验扩展到分析页、脚本、样式、读和写路径；9 路径都应回到原 Access 登录域。不能只凭 CI 认定线上生效。
5. Buffer 实际 insightsRead 和额度余量核对成功后才批准采集；`config/analytics.examples.json` 默认 enabled=false / daily_calls=0 / $0，单轮上限 1 帖，不改现有 settings.json。X 官方授权、新持续访问凭据和付费额度须集中另行确认。Buffer 路径不新增权限也不能假设现有 key 已包含 Insights。
6. `deploy/analytics/*.example` 是**不安装、不激活**的单机定时器方案。后续可每小时登记、限额采集，每周免费复盘；不添加 GitHub cron，不重复运行 VPS 与 Actions 两个计划。AI 周报不随这些定时器启动，仍需具体付费批准。生产部署脚本本版没有自动安装这些文件。
7. 逐步验收：只读登记预览 → 新表最小写读回 → 一个本人回执 → 一次获准指标读/CSV → 24h/72h/7d样本 → 所有者手机/桌面 → 匿名拒绝。确认前不执行真实调用或发布；iPhone 实机、本账号接口、Supabase 实际迁移、VPS 发布/恢复和真实跨天窗口仍未验收。

## 停止与回滚

先停**新增** analytics 定时器，enabled=false；不停止原发帖和候选 timer。恢复前一控制台资源及服务器最小包，核对原配置 hash/暂停/quiet window。`sql/analytics-rollback.sql` 仅撤销新 schema 使用权限，保留所有表、快照、分类、报告、账本和失败记录；不会 DROP / DELETE。不要释放未知请求的费用预留，也不要重置观察窗口以重试。需要恢复权限时另行审查，不用重跑首次安装迁移。

## 离线验证

`python -m unittest discover -s tests`、`python scripts/validate_project.py`、`cloud-console` 的 `npm test`、离线 Wrangler 构建。`scripts/test-analytics-postgres.mjs /path/to/verified/pglite/dist/index.js` 在临时 PostgreSQL 引擎验证迁移、RLS、最小权限和保留数据的回滚，不接受生产 URL。`scripts/preview-analytics.mjs` 仅在 loopback 8793 展示醒目标记的合成数据，拒绝所有写入，不能部署。

覆盖缺失与零、身份不符、重复/并发预留、UTC 日限制、未知结果、鉴权/权限/限流、保留原发帖余量、费用上限、CSV 冲突/公式/大小/跨账号、样本不足、策略批准/过期/恢复、原路由不变和手机布局。测试通过仅代表离线合同验证，不代表 API 已接通或生产上线。

### 最初 analytics 提交的历史结果（2026-10-18，不代表本次复测）

以下保留先前开发记录；本次项目介绍增量的结果以 [本次验收](PROJECT_EDITORIAL.md) 为准。

- Python 全量 1,331 项：1,322 通过，9 项可选检查跳过（包括未配置的 PostgreSQL、SQL 解析器及可选读取器）；其中新增分析模块 66 项通过。
- Node 全量 318 项通过；原云端界面 DOM 31 项、本机控制台 DOM 76 项通过。分析页的 26 项 API/DOM/跨语言口径检查包含在 Node 全量中，不重复相加。
- 独立 PGlite PostgreSQL 27 项迁移、强制 RLS、权限、角色冲突拒绝与保留历史的回滚检查通过；未连接生产库。
- Ruff、项目结构、323 项安装清单字节/SHA 校验及阻断网络的 Wrangler dry-run 构建通过。
- 390×844 与 1280×900 浏览器视窗检查通过，手机宽度无横向溢出、七项导航可见；不是 iPhone 实机验收。视觉检查全部是带醒目标记的合成数据。
- Buffer / X / OpenAI 本次真实调用各 0，新增费用 $0；生产迁移、发布、权限和定时器变更各 0。
# 生产连接补齐（2026-10-19）

普通 Buffer 发布状态查询同时保留 `externalLink` 与频道 `serviceId`；只有频道、账号、原文、原生引用 ID、实际发送时间全部匹配，且自己的 X ID 不等于任何引用来源时，才写入 `posts.evidence_json.delivery_receipt`。原始正文与来源不变，旧回执不覆盖。分析清单复用该回执关联自己的 X ID，不为已在状态快照中的帖子另发查询。长数字账号路径是 Buffer 实际返回的一种 URL 格式。

`config/analytics-runtime.json` 使用既有 `Options`、`BufferInsights` 和 checkpoint 账本，在原发帖任务完成后最多读一条到期记录，每日最多十次；所有请求仍扣原 Buffer 总预算，并保留十次发帖请求余量。没有新增定时器、凭据、AI 预算或模型调用。鉴权、权限、限流、未知结果保留原停止记录，不能自动重试。Buffer 实际 `insightsRead` 权限与数据返回必须由生产结果证明；启用配置不等于权限已验证。预算不足时先保留发帖，不抢占余量。

固定内容基线为 AI 30%、观点20%、工具10%、项目20%、生活10%，另有10%灵活份额，初始分给工具和生活各5%。这仍是原有五类动态策略，不添加“引用”类别；按滚动一周软性平衡，不为比例降低审核要求。现有数据充分性、72小时同龄样本与渐进调比保护继续使用。Buffer 的 X 指标不提供可归因新增关注，主页点击也不能当作新增关注；缺失数据保留未知，完整转化样本仍需要获准的官方接口或真实 CSV。

发布验收须分别记录：源码、VPS、有效配置、真实运行证据。引用卡片可保留原作者媒体；直接附件仍逐个核对已有授权登记，空登记不允许重传。随机计划只约束本系统安排的新帖；旧队列及直接在 X 手发的帖子需要另列，不能用程序计划冒充账号全部实际发送时序。

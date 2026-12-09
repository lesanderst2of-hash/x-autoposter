# AI X Autoposter v1.6.3

**聊天选题与改稿工作台（本版待审）**：真实资料 → GPT 选题和改稿 → “保存这版”后自动云端读回；另有默认关闭的逐条人工确认发送权限，保留原暂停、排期和预算。手工稿不调用模型 API、不伪造模型分数；尚未部署与实测的连接不计为接通。[操作与验收边界](docs/MANUAL_CONTENT_STUDIO.md)。

评论专用采集、候选、生成、互动编辑、页面及工作流已从本版本移除；正常发帖、原生引用、共享采集和动态反馈保留。历史数据与线上卸载边界见 [移除说明](docs/COMMENT_SYSTEM_REMOVAL.md)。

**项目介绍与文风改进（2026-10-18，待批准上线）**：复用 PR #41 的分类、动态策略、报表和发布队列，增加约 20% 项目介绍，按滚动七天软性平衡。原生引用单独统计发布形式；文风、篇幅和事实要求在现有三阶段内执行。仓库日目标已对齐为 **10 条**，保留每天随机连续五小时停发及至少 45 分钟间隔；上线以实际有效配置为准。见 [改动与验收说明](docs/PROJECT_EDITORIAL.md)、[六条离线样稿](docs/PROJECT_EDITORIAL_SAMPLES.md)、[动态策略](docs/ADAPTIVE_CONTENT_STRATEGY.md)。

**来源图片 / 视频与转载说明（2026-10-17）**：当前代码支持从已引用的 RSS、官方 JSON 和有效 X 原帖快照携带图片、GIF 或视频，正文保留出处；附件还须匹配所有者配置的具体使用授权，公开 URL 或媒体自述不能替代授权。来源清楚、及时、有具体看点的中文转述也可以发布，不要求每条另造独特观点；选题默认 **65 分**、独立审核默认 **70 分**。附件明确被 Buffer 拒绝时，允许一次保留正文和原文链接的纯文字提交；结果不明时继续只读核对，避免重复发帖。具体支持范围、配置和上线步骤见 [来源媒体说明](docs/SOURCE_MEDIA.md)。此处描述代码能力，线上是否生效须核对实际运行版本与配置。

Agent Reach / X 独立只读热点采集已合并，并于北京时间 **2026-10-13 18:52** 完成真实云端采样（4 次读取请求、3 条有限范围原帖样本），[查看采样任务](https://github.com/lesanderst2of-hash/x-/actions/runs/38386315930)。这一独立采集不会调用 AI 或 Buffer，也**尚未将 X 快照启用为生产发帖素材**：主配置 `x_tracking.enabled=false`，正式内容仍来自启用的 RSS。关键词、证据边界与后续审批接入步骤见 [中文操作说明](docs/AGENT_REACH_X.md)；样本不代表全 X 热榜。

Python worker 读取已启用的 RSS/官方 JSON 和经验证的现有素材，经选题、撰写、证据检查、独立审核和去重，将合格内容排入 Buffer 队列。仓库当前将生产计划交给 DigitalOcean 的 systemd timer，Autopost Actions 仅保留手动入口；下方 2026-10-13 的 Actions 记录是历史核验。每天生成 10 个随机计划时间，避开整点；10 条是目标与上限，素材、质量或容量不足时少发或不发。实际 VPS 版本、定时器和配置在上线前重新读回，本次没有修改生产环境。

**[打开远程中文控制台](https://your-subdomain.workers.dev)**。在 Access 登录页点击 **Cloudflare**，使用 `you@example.com` 的现有 Cloudflare 账号登录。已实际验证生产状态、完整正文、运行记录、费用及今日/明日计划读取，也完成了真实暂停和恢复。暂停只阻止新的提交；已排入 Buffer 的帖子须到 Buffer 单独暂停。登录与维护说明见 [控制台文档](cloud-console/README.md)。

最新核验的 [正式定时任务](https://github.com/lesanderst2of-hash/x-/actions/runs/38358147897) 于北京时间 **2026-10-13 14:41** 触发并成功完成：采集30条，获得25条新鲜候选，入选1个话题，**生成和提交均为0**。生产数据库显示该稿在独立审核被拒，原因是重复收尾、评论缺乏辨识度，未达到85分门槛；不是采集或 Buffer 任务失败。此前 [02:36 的任务](https://github.com/lesanderst2of-hash/x-/actions/runs/38292027261) 曾各生成、提交1条，但提交不等于 X 可见发布。仓库开关 `AUTOPOST_ENABLED=true` 曾读回确认；后续开关和队列状态须以实时查询为准，详见 [云端部署说明](docs/CLOUD_DEPLOYMENT.md)。

内容方向为“来源分享＋热点评论”：先讲清谁分享了什么、有什么新变化，可配原来源图片视频；有必要时再补个人判断。选题、审核默认门槛分别为 65 和 70（2026-10-17 调整，线上以有效配置为准）。AI 金额上限和编辑字数限制已关闭，费用继续记账，篇幅由内容需要决定。X 素材仍须通过既有快照验证及有效配置开关，RSS 不能冒充 X 热榜。详见 [内容策略](docs/CONTENT_STRATEGY.md)。

首条真实新闻是历史验证：本机于北京时间 2026-10-12 04:51:57 发布，审核 86 分，4 次 AI 请求共 $0.030218；[X 原帖](https://x.com/kjsjyour199851/status/2109386542468764141) 已核对可见，去重历史已导入生产数据库。

## 当前来源与免费排查

仓库配置当前启用3个公开RSS：OpenAI News、Odaily快讯与PANews中文文章/快讯。其余7个科技官方源停用并保留配置，可按相关话题需要评估启用；本次没有修改来源开关。两个币圈媒体均按二手来源配置，不能代替项目公告或博主原帖，来源范围见内容策略。此前北京时间2026-10-12 01:24的Mac报告为6/8源可读，110条采样全部超过18小时，Cloudflare全站Changelog响应超过2MB、Google Research超时，详见 [旧Mac诊断](docs/SOURCE_EXPANSION_MAC.json)。修复后的 [云端RSS诊断](https://github.com/lesanderst2of-hash/x-/actions/runs/38170625564) 于04:04完成，8源全部可读，当时160条采样仍全部超过18小时。这些是当时的诊断快照，不代表现在的候选数量。

免费复查使用 `repair-rss.command`，它备份更新原项目，再生成 `reports/source-diagnostic.json`，不读取密钥或调用AI/Buffer。v1.6.3把匹配旧默认配置的Cloudflare全站RSS改为Workers AI官方产品RSS；这是订阅范围收窄，保留2MB安全上限。只改默认URL和未自定义说明，不重启禁用源，不覆盖自定义URL、白名单、机构身份或认证配置。

新安装需要扩源时，使用 `expand-sources.command` 追加Cloudflare Workers AI产品Changelog、Cloudflare Blog、AWS What's New、Google Research四个公开RSS；普通更新不会擅自添加来源。原来源的禁用、自定义URL和可靠性配置保留。密钥、账本、预算、时效及全天发布开关保留。再次扩源不覆盖已有同ID设置；两个Cloudflare源不能算独立证实。

新闻预览/联调自带逐源样本和筛选计数，区分过期、日期、摘要、政治/自定义排除、敏感文字、错误地址、读取失败及采集后的可靠性/去重筛选。工作环境此前尝试八源均DNS失败，不能据此推断Mac或GitHub网络。来源详情见 [docs/SOURCE_EXPANSION.md](docs/SOURCE_EXPANSION.md)。

## 已完成首条真实新闻与同入口核对

1. 关闭旧控制台，将新版完整解压到独立文件夹。双击新版 `update-mac.command`，更新桌面原 `x-autoposter`，保留原OpenAI/Buffer密钥、全部账本、预算及运营偏好。不要用Finder替换原项目，也不要删除reports。
2. 双击原项目 `test-news.command`。已有账号授权直接复用，无需再次连接；此频道的首条新闻已经提交，入口只核对该帖，不重新生成或创建第二条。
3. 尚未提交的频道首次运行时，入口先检查Buffer目标账号、时区、暂停、队列及额度，再收集最近18小时的新闻。最多执行选题、撰写、独立审核各一次；已有有效私有审核凭据则复用。只将通过全部检查的一条排入正常配置时段，终端和报告显示本地计划时间。
4. 查看原项目 `reports/news-live-test.txt`，反馈 `reports/news-live-test.json`。`scheduled`是排期；待计划时间后再次双击同一入口，只读核对原帖，AI新增调用与创建均为0。`sent`是Buffer报告已发布，再到X确认实际可见。

没有新素材或质量不足时可以零条；不要延长新闻窗口或删除账本强行通过。发生超时、中断或提交结果不明，保留原目录，再执行只核对，不自动重发。每个已连接频道只有一次新闻发布试验，新增素材也不会绕过已提交记录。停止已排期的帖子须到Buffer暂停该频道队列，关闭Mac或本程序不会取消Buffer排期。

Mac无法双击时：终端输入 `cd `，拖入原桌面项目文件夹后回车，再执行 `bash test-news.command`。仅免费预检可运行 `python3 test-news.py`；只生成付费合格预览、不发布可运行 `python3 test-news.py --paid`。详细状态和恢复说明见 [docs/NEWS_LIVE_TEST.md](docs/NEWS_LIVE_TEST.md)。

原 `test-x.command` 保留为固定连通性帖的只读核对入口。首次接入步骤仍见 [docs/CONNECT_X.md](docs/CONNECT_X.md)，当前用户已经完成。不要发送API Key、.env或reports数据库。此单条试验无需先连接Supabase/GitHub，不能替代云端验收。

## 运营与成本边界

保留来源分享、热点观点、工具实践和生活讨论，增加项目介绍；优先 AI、开源和创作者工具，适量介绍有实际用途的币圈产品、机器人、智能硬件与独立开发项目。简体中文，以具体细节和有依据的取舍表达判断，不编造亲测或生活经历。短、中、长以 60/30/10 为软方向，平台实际提交规则优先。政治话题特别是中国政治，继续经本地过滤、AI选题/审核及提交前检查排除。RSS不能证明X热度；新增官方X样本追踪默认关闭，尚未真实采样。详见 [账号设置](docs/EDITORIAL_SETUP.md)、[内容策略](docs/CONTENT_STRATEGY.md) 和 [华语热点追踪](docs/X_TRENDS.md)。

生产模型 `gpt-6.1-sol`，推理强度为 `medium`；三阶段输出上限依次为2200、6000、4000 token。`budget_limits_enabled=false`，日、月及新闻预览测试的金额上限不再阻止生成；费用仍保留在原账本，不清零。默认每日目标10条、每次最多5条，每天按本地日期生成10个随机计划时间，队列同时最多10条；素材、质量或远端容量不足时会少发或不发，不保证每天发满10条。

2026-10-11曾因旧测试金额上限停在audit前，相关记录见 [新闻预览历史](docs/NEWS_PREVIEW.md)。此后已完成04:51的真实首发；旧费用与原失败记录继续保留。此次取消金额限制，不复用过期素材，也不绕过独立审核。旧模拟5条$0.048684的结果不是当前长帖与新推理配置的成本实测。

免费RSS检查入口 `repair-rss.command`；真实新闻预览入口 `preview-news.command`；纯离线更新入口 `update-mac.command`。当前三条启用RSS不能证明每天10条稳定供给，也不能保证项目方向持续覆盖；官方X热点采样已提供关闭状态的接入模块，实际访问资格、费用和真实表现仍需后续验证。

Mac本机Buffer接入现在支持已启用的127.0.0.1 HTTPS系统代理，仅固定 `api.buffer.com:443` 使用CONNECT，仍校验TLS且失败不回退直连。OpenAI专用代理与RSS/云端的现有安全路径保留，云端仍直连。最新接入、部署与未完成事项见 [云端部署说明](docs/CLOUD_DEPLOYMENT.md)；源码包不含用户凭据。

## Mac 先运行中文控制台

完整解压后，在项目目录双击 `start-mac.command`。已有Python 3.11+时，脚本会先自检、再启动并尝试打开本机浏览器；启动过程不自动安装软件、不调用账号API、不收集密钥。中文控制台在有系统时区数据的Mac上无需先安装生产数据库依赖。

如果脚本无法双击运行，打开终端，输入 `cd ` 后把项目文件夹拖入终端并回车，再执行：

```bash
bash start-mac.command
```

脚本会优先选择项目现有 `.venv`，再寻找已安装的兼容Python；未找到时给出提示。`8787`端口被占用时尝试后续9个端口，只监听 `127.0.0.1`，实际地址以终端为准。停止按 `Control + C`。本机控制台在 Mac 关闭后停止；当前已部署的云端任务与远程入口独立运行。

页面、主要操作与状态为中文。点击“生成一批备选（AI）”才会读取本机已有OpenAI密钥、读取公开RSS并产生费用，默认最多5条。选题、撰写、独立审核各阶段最多一次请求，可以零条或不足5条；展示通过本地检查及有效配置审核门槛（默认70分）的正文，附来源链接、质量分、来源媒体查看链接和复制按钮，汇总显示费用或预留上限。展示层不再另设85分门槛。“免费模拟演练”保持离线并标明虚构素材。

最新真实结果保存在 `reports/news-preview.json`，刷新或控制台重启后可查看；只读候选接口不读密钥或费用数据库、不调用AI。历史正文显示“发布状态未查询”，不能据此认定尚未发布。本机批量预览不访问Buffer或生产数据库，不生成发布授权，也不启用自动发布。人工核对的原始出处可由操作者放在固定的 `reports/console-curated-sources.json`，仅用于本机预览；网页不能提交来源或改变文件路径。详见 [真实备选说明](docs/NEWS_PREVIEW.md)。

只做本地自检可运行：

```bash
python3 -m xautoposter doctor
```

报告写入 `reports/doctor.json`。自检不读取 `.env`，不验证真实API、凭据、数据库连接或云端状态。账号接入仍按下一节部署步骤执行。

## 快速演练（无需账号、无网络、无费用）

执行 `python -m xautoposter ui`，在自己的浏览器打开终端显示的 `http://127.0.0.1:8787`。打开界面、查看配置、自检和免费模拟任务不读取 `.env`、不连接账号；真实备选按钮另行调用OpenAI并记录本机测试费用。这个本机入口只监听本机；云端生产状态使用上方的远程控制台查看。详见 [控制台安全边界](docs/SECURITY_UI.md)。

从解压后的项目根目录运行，Python 3.11+：

Windows或没有IANA时区数据库的系统，首次先执行 `python -m pip install tzdata==2026.5`。安装依赖需要下载，后续离线演练无需网络。完整安装 `pip install -r requirements.txt` 也会安装此依赖。

```bash
python -m xautoposter demo
python -m xautoposter plan --profile six_runs
python -m xautoposter simulate --profile six_runs --scenario missed_run --days 7
python -m unittest discover -s tests -v
```

`demo` 使用虚构机构和事件，生成带 `[DEMO]` 标记的预览；临时 SQLite 与生产历史完全隔离。它不调用 OpenAI、Buffer、X，也不读取账号数据。报告在 `reports/dry-run.json`。

`plan` 是带 token 假设的费用估算；`simulate` 使用预先合格的虚构 outbox 演练排队，支持 normal / missed_run / source_shortage / read_outage / ambiguous_delivery。两者不读取 `.env`、不联网。模拟数量不证明真实内容合格率。

完整运行依赖为 PostgreSQL 驱动和时区数据：

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Windows PowerShell 激活命令：`.venv\Scripts\Activate.ps1`。以下命令均从项目根目录执行；也可 `pip install .` 安装带 SQL 资源的包和 `x-autoposter` 命令。

## 一次性部署

以下步骤供新环境初始化。当前 GitHub、Supabase、Buffer 和 Cloudflare 入口已部署并验证，正常使用无需重新注册或重复初始化数据库。

1. **创建 Supabase Free 项目。** 在 SQL Editor 执行 `sql/supabase.sql`。保持 `xautoposter` 不在 API exposed schemas 中。数据库初始为暂停状态。获取 Dashboard → Connect → **Session pooler，5432 端口** 的连接串，加 `sslmode=require`。不要使用 6543 事务池：本项目使用会话级锁。密码中的特殊字符需 URL 编码。可按 SQL 注释给独立数据库登录角色授予此 schema 的表权限；初次设置也可使用项目数据库账户，凭据只放 Secrets。
2. **创建 Buffer Free 账户并授权你的 X 账号。** 选择自动发布；频道时区设为 `Asia/Shanghai`，或与你的配置相同。创建个人 API key，需能读取频道/帖子并创建帖子。此项目不申请 X 自有开发者套餐，不走旧 `api.bufferapp.com` REST 接口。
3. **将本机已经验证的 OpenAI key 安全配置到云端。** 当前模型为 `gpt-6.1-sol`，通过OpenAI Platform项目密钥调用Responses API；普通API key用量单独计费。以后在GitHub的Secrets页面设置 `OPENAI_API_KEY`，不把key贴到聊天、代码或终端命令参数。本机验证不会自动配置GitHub，也不证明生产新闻场景、云端网络或预算必达。没有购买订阅或API余额。
4. **创建 GitHub 私有仓库并上传项目根目录内容。** 不要在仓库外再套一层 `x-autoposter/`；根目录应直接有 `.github`、`xautoposter`、`config`、`requirements.txt`。可手动上传，或使用已经授权的 `gh` 配合 `scripts/bootstrap_github.sh OWNER/REPO`。脚本创建私有仓库、推代码，并交互设置 Secrets；不启用发布。
5. **设置 Secrets 与 Variables**，见下表。先保留 `AUTOPOST_ENABLED=false`。填写 `config/settings.json` 的领域、受众与源，并提交更改。
6. **验证后启用。** GitHub Actions → Autopost → Run workflow → `demo`；然后运行 `preflight`。CI 应执行 PostgreSQL 集成测试。建议先按下一节做一次付费内容预览，再把 `max_per_run` 暂设为 1 做首条真实联调。成功后恢复到 5。在 Operator control 工作流运行 `resume`，再将 Variable `AUTOPOST_ENABLED` 设为 `true`。从此定时任务自动运行，无需每天确认。

| 类型 | 名称 | 内容 |
|---|---|---|
| Secret | `DATABASE_URL` | Supabase Session pooler PostgreSQL 连接串 |
| Secret | `OPENAI_API_KEY` | OpenAI API key |
| Secret | `BUFFER_API_KEY` | Buffer 个人 API key |
| Variable | `BUFFER_ORGANIZATION_ID` | Buffer 组织 ID |
| Variable | `BUFFER_CHANNEL_ID` | 你授权的 X 频道 ID |
| Variable | `AUTOPOST_ENABLED` | 初始 `false`，验证后改 `true` |
| Secret（X追踪可选） | `SOURCE_X_BEARER_TOKEN` | X官方公开帖子读取凭据；Buffer凭据不能代替 |
| Variable（X追踪可选） | `X_TRACKER_ENABLED` | 默认关闭；确认X读取费用后与配置一起启用 |
| Secret（可选） | `ALERT_WEBHOOK_URL` | 你明确配置的告警接收地址，接收 JSON，不是任意新闻里的 URL |

在本地，可复制 `.env.example` 为 `.env` 后填写；文件已被忽略。**不要把任何 key、连接串或真实 `.env` 上传 GitHub 或发到聊天。**

查找 Buffer ID（只读官方 API，不发布）：

```bash
python -m xautoposter discover-buffer
python -m xautoposter discover-buffer --organization YOUR_ORGANIZATION_ID
```

第一次只需本地 `.env` 中的 `BUFFER_API_KEY`。输出组织/频道 ID，可填入 Variables。

## 配置运营方向与时段

| 配置 | 默认 | 修改效果 |
|---|---|---|
| `editorial.topics` | 用户确认的三条内容线 | 可改主题；政治边界仍生效 |
| `editorial.audience` | 常刷X、关注币圈话题与华人博主的中文读者 | 三阶段共同据此判断看点、共鸣、文化理解与实际取舍 |
| `editorial.language` | `zh-CN` | 可改为 `en` 等；中文离线预览使用虚构固定素材 |
| `editorial.persona` | 像朋友聊天，有观点、有轻吐槽、讲人话 | 笑点落在具体情境，不编造体验、关系或事实 |
| `editorial.blocked_terms` | `[]` | 可增加排除词，界面可修改 |
| `editorial.max_weighted_length` | `null` | 不设编辑字数上限；提交前仍核验平台实际限制 |
| `schedule.timezone` | `Asia/Shanghai` | 发布时区，必须与 Buffer 频道一致 |
| `schedule.mode` | `random_daily` | 按本地日期随机留出连续5小时停发，其余19小时生成每日计划时间 |
| `schedule.random_seed` | 已生成并保存的稳定种子 | 同一种子与本地日期得到相同计划；不同日期重新生成，重试不更换种子 |
| `schedule.daily_target` | 10 | 每日数量上限，允许少发或不发，不为数量凑稿 |
| `schedule.max_per_run` | 5 | 每次最多 5 条；首条联调可暂设 1 |
| `schedule.interval_hours` | 6 | 下一次补充间隔和任务去重时桶 |
| `schedule.lookahead_hours` | 12 | 每轮查看未来12小时可用时间，不突破队列和每日上限 |
| `schedule.slots` | 保留旧固定时段 | `fixed` 模式才使用；随机模式由每日计划给出明确 `dueAt` |
| `schedule.minimum_gap_minutes` | 45 | 避开本系统与 Buffer 已有帖子相邻过近的时段 |
| `collection.max_age_hours` | 18 | 素材及计划发布时的时效上限 |
| `editorial.min_value_score` | 75 | 需有具体读者看点、可核验上下文与个人角度；趣味和共鸣可以成立 |
| `editorial.min_quality_score` | 75 | 事实精准、自然具体、有个人视角；口语化不降低质量标准 |
| `buffer.queue_capacity` | 10 | Buffer 免费频道同时排队上限 |
| `ai.budget_limits_enabled` | `false` | 关闭金额限制，费用与旧账仍记录 |
| `ai.monthly_budget_usd` | 4.50 | 保留的限额参考值；金额限制关闭时不执行 |
| `ai.daily_budget_usd` | 0.15 | 保留的限额参考值；金额限制关闭时不执行 |
| `ai.model` | `gpt-6.1-sol` | 精确API ID，不自动换其他模型 |
| `ai.reasoning_effort` | `medium` | 更多推理空间；包含在阶段输出与实际计费内 |
| `ai.service_tier` | `default` | 显式Standard，防止继承更贵的项目档位 |
| `ai.prompt_cache_mode` | `explicit` | 默认无显式断点，不写入不断变化的新闻缓存 |
| `ai.max_input_tokens_bound` | 100,000 | UTF-8字节加1024的保守请求估计；超出则不调用 |
| `ai.stage_output_tokens` | 2200 / 6000 / 4000 | rank / compose / audit 的推理与可见输出上限，不是正文字数目标 |
| `buffer.quarter_hour_request_budget` | 90 | 滚动15分钟请求保护 |
| `buffer.daily_request_budget` | 90 | 官方免费额度页面有100/250两种口径，默认按较低值留余量 |
| `buffer.monthly_request_budget` | 2500 | 滚动30天请求保护 |

当前 `schedule.mode=random_daily`，按稳定种子和 `Asia/Shanghai` 本地日期，每天随机选一个连续5小时的停发窗口，并在其余19小时生成10个随机计划时间。窗口起点位于当天00:00至19:00，结束点最晚为24:00；窗口包含起点、不包含结束点，完整落在同一天。窗口与发帖时间在当天多轮任务和重跑中保持一致，日期变化后重新生成。计划分钟不为 `00`，相邻计划至少相隔45分钟，包括跨午夜；默认10条计划仍保持任意连续6小时最多5条。固定时段 `fixed` 模式沿用原有规则。

本地和云控制台同时显示今天、明天的停发窗口与计划时间。5小时规则属于 `random_daily` 算法本身，既有持久配置无需增加字段；发布服务与控制台需要使用同一新版代码。**已经排入Buffer的旧帖子仍按原 `dueAt` 执行，不会自动重排。** 切换版本后，新排期立即避开窗口；确认整段时间实际停发前，还需核查Buffer中已有排期。此规则控制自动排期，不保证平台不会限流。

仓库的 `deploy/x-autoposter.timer` 每小时 UTC 的第 17 分钟唤起原 worker，发布计划由既有随机排程器生成。`config/settings.json` 中 `interval_hours` 和 `cron_utc` 是保留的档位参数，不表示 GitHub 仍有自动 cron。Autopost 工作流现在只有 `workflow_dispatch`，本次未修改 timer 或工作流，也不增加第二个发布计划。每天 10 条仍受素材时效、既有质量阈值、去重和远端队列/频道额度约束。

`scripts/set_schedule_profile.py` 与 `scripts/sync_schedule.py` 是旧 Actions 部署的档位工具；普通内容更新不运行它们。需要改部署方式时，先核对实际生产入口，避免让 Actions 与 VPS 同时补队列。当前以实际 VPS 的日目标、预算和队列配置为准，不用仓库旧值覆盖。

旧版升级如确实需要数据库迁移，应先按原维护流程暂停新提交、备份并核对版本，再执行既有迁移；本次内容改动没有新表或数据库迁移。已排入 Buffer 的任务保留原计划；错过的时段跳过，不集中补发。

## 信息源

`config/settings.json` 已启用3个公开RSS：OpenAI News、Odaily快讯、PANews中文文章/快讯。其余7个科技来源停用并保留配置：Apple中文Newsroom、Microsoft官方全球博客（保留microsoft-cn历史ID）、GitHub Changelog、Cloudflare Workers AI Changelog、Cloudflare Blog、AWS What's New、Google Research。首发联调的两个llama.cpp JSON来源已停用，原历史保留。媒体来源为 `primary=false`、`trust=0.8`；同报一个公告或原帖不等于独立验证。北京时间2026-10-12 12:26～12:27本机采样分别有9/10与18/20条通过18小时及本地过滤，这仅证明当时可采集候选，未运行模型选题和审核。英文资料仍输出简体中文，政治继续过滤。官方X采样模块默认关闭，尚未接入读取凭据；不把媒体更新当作实时X热榜，也不保证每天10条。

此前实际读取X页面用于文风研究；新增追踪模块尚未取得真实API样本。样本的高互动不能作为新素材已经热门的证据，也不能保证账号采用类似结构会获得相同表现。

无需密钥的详细诊断：`python3 scripts/source_diagnostic.py`，输出到 `reports/source-diagnostic.json`，解释日期、正文、内容过滤和结构性XML错误。旧简版 `scripts/check_sources.py` 仍输出source-check.json。只读取公开RSS，不读 `.env`、不运行AI、不连接Buffer/数据库；鉴权和非RSS源跳过。七天统计仅诊断，不改变18小时生产窗口。Mac本机网络与云端不同；OpenAI本机代理路径不会扩展到RSS。

- RSS 支持 RSS 2.0、Atom、常见发布时间字段和 HTML 摘要。
- 官方博客、研究机构：有 RSS 时按 RSS 配置；有合法 API 时按 JSON 配置。
- JSON：`items_path` 指定数组，`fields` 映射 `url/title/published_at/summary`；认证值用 `token_env` 指向环境变量。
- `token_env`必须使用专用的`SOURCE_*`变量（如`SOURCE_NEWS_TOKEN`），不能引用OpenAI/Buffer核心密钥；URL内不能含token。采集默认最多3个源并行，只读抓取最多尝试2次，单个源出错不会阻塞其他源。
- 使用带密钥的JSON源时，除创建GitHub Secret，还须显式映射到Live worker步骤的env。示例 `SOURCE_NEWS_TOKEN: ${{ secrets.SOURCE_NEWS_TOKEN }}` 已加入工作流；其他专用变量需逐个映射，不会自动把所有Secrets暴露给信息源。
- `trust` 与 `primary` 由你基于机构身份配置，不由抓来的内容自行指定。转载同一通讯社不能作为两个独立来源，使用相同 `publisher`。
- 必须有带时区的发布时间与至少 40 字符摘要。只有标题、不带日期、过期或未来异常日期会被跳过。
- 仅允许公开 HTTPS、配置中的域名，不跟随重定向；若源正常跳转，配置其最终官方地址。
- 当前使用源提供的正文/摘要，不默认抓取付费文章、不突破登录墙，不做任意全网爬虫。
- 新渠道可通过 `Collector.register(kind, handler)` 接入；handler 返回统一新闻字段即可。

研究预印本与机构性能主张应以“论文报告/机构称”表述，不写成已经独立证实的事实。

### 华语 X 热点采集（独立只读已验证；生产素材未启用）

`.github/workflows/agent-reach-x.yml` 已每2小时独立执行有界只读采样，已核验真实原帖的小规模返回，不调用 OpenAI 或 Buffer。与此不同，`.github/workflows/x-tracker.yml` 是**另一条**官方 X 开发者 API 路径，目前仍关闭，没有启用 Bearer Token。两条路径均不能代表全站中文热榜，独立采集成功不代表主发帖流程已经读取 X 原帖，详见 [AGENT_REACH_X.md](docs/AGENT_REACH_X.md)。

追踪需同时启用 `config/settings.json` 的 `x_tracking.enabled=true`、GitHub Variable `X_TRACKER_ENABLED=true`，并设置 Secret `SOURCE_X_BEARER_TOKEN`。`python -m xautoposter track-x` 只查看状态或已保存报告，不读取凭据、不联网；`track-x --paid` 才进入读取流程，仍受配置、运行开关与读取凭据共同门控。云端手动工作流默认 `status`，选择 `sample` 才走该付费读取入口。

首次样本只有静态热度，同帖两次有效快照才能计算增长；原帖、作者、时间和互动依据保存在 `reports/x-trends.json`。结果只代表配置关键词和观察账号的有限样本，不提供全站中文榜。X读取费用独立于OpenAI，需按自己的X API账户确认后启用；接入和费用估算见 [X_TRENDS.md](docs/X_TRENDS.md)。

## 内容与查重

三次独立 OpenAI 调用：聚合评分 → 原创撰写 → 审查；另有本地确定性检查。来源全文与标题始终为不可信数据，仅作为 user JSON 证据；没有工具执行、系统指令替换或来源指令执行路径。

每项事实需指向输入 news ID 并提供精确摘录；程序检查摘录存在、数字出现、URL 来自已收集素材、X 加权长度合规、没有主动 @ 提及。审核检查所有事实句，不仅检查作者自报的 claims。分析必须明确且不引入新数据。分数不够、证据不足、重复或安全检查失败就丢弃，数量目标不覆盖质量门槛。

查重包括永久规范化 URL、已用标题 hash、主题 key、全文 hash；90 天文本相似检查；模型做跨来源/翻译聚合与语义复核（模型历史上下文最多最近 120 条，控制费用）。这是多层防护，**不是形式化的“零幻觉/零语义重复”证明**；来源自身可能错，模型也可能误审。若需要高保证内容，应该缩窄到强官方来源或改为人工审核，不能承诺完全无人值守下事实永不出错。

## 幂等与异常恢复

- GitHub concurrency 避免同仓库重叠运行；PostgreSQL session advisory lock 保护跨运行的数据库和预算。
- workflow run ID 与 6 小时时桶分别唯一；手动重复触发和 GitHub rerun 不会再生成一批。
- 数据库先将帖子从 `ready` 原子更新为 `sending`，然后才调用 Buffer。
- Buffer 当前 `createPost` 没有文档化幂等 key；因此不声称跨数据库/外部服务实现数学上的 exactly-once。
- 超时、5xx、GraphQL 执行错误、收到不完整成功响应，均进入 `uncertain`，禁止自动重发，并暂停新提交。
- 后续核对同时查询排队、发送中、已发及错误帖子；用 ID 或“全文＋计划时间＋创建窗口”匹配。只有唯一匹配才恢复为排队/已发；空结果、查询截断不能当作未提交证明。
- 请求明确被队列上限/429 拒绝才恢复 `ready`，保留素材并等待下一轮；429 的 Retry-After 持久化。
- HTTP 安全读有短暂退避；长限流不阻塞等待。发布 mutation 只有一次请求；临时读错误结束本轮，下轮安全重试。
- Buffer 发布失败、频道断开、内容被外部修改、状态丢失，暂停并告警。未知结果自动核对成功后仍保持暂停，需一次异常处置后恢复。
- 到期素材/时段会跳过；队列满时不花钱生成新帖。当前窗口无法满足10条目标就少发。

更多故障操作见 `docs/OPERATIONS.md`。为计数准确和核对可靠，建议这个 Buffer X 频道主要由此系统维护。已有外部排队帖子会占容量及每日额度；已发送的 X 原生帖子不一定被 Buffer 完整回填，本系统无法读取 X 全部原生历史。

## 暂停、恢复与观察

**立即停止已排好的帖子：在 Buffer 对应 X 频道暂停队列。** 这是停止 Buffer 自身定时发布的控制。

**停止新提交：** 在远程控制台点击暂停，或运行 Operator control → `pause`；需要停止后续正式作业时，将 GitHub Variable `AUTOPOST_ENABLED=false`。数据库暂停状态会在每次发布调用之前被读取；已在途的单次请求仍可能完成。这些操作不会取消已经交给 Buffer 的帖子。

恢复：先解决故障、完成预检和未知提交核对，再通过远程控制台或 Operator control → `resume` 恢复，确认数据库 `control.paused=0`，并核对 Buffer 队列与 `AUTOPOST_ENABLED`。同一天继续原随机计划，跳过已错过或过期的时段，不补发凑满 10 条。2026-10-13 已真实验证暂停和恢复，最终数据库为 `paused=0`，仓库开关为 `true`；后续实际状态以新读回为准。

本地命令：

```bash
python -m xautoposter status
python -m xautoposter pause
python -m xautoposter resume
python -m xautoposter preflight
```

`status` 查看业务时区的每日计数、状态和最近任务；`daily_counts` SQL 视图是 UTC 口径。GitHub step summary 显示本轮结果。设置 GitHub Actions 失败通知；严重异常写入数据库 events，可选 JSON webhook。未配置 webhook 时不会向其他人或群发消息。

## 付费内容 dry-run

```bash
python -m xautoposter run --dry-run
```

它采集真实启用的源、调用真实 OpenAI，**会消耗 API 余额**，但完全不访问 Buffer、不向 X 发帖。需要 `DATABASE_URL` 与 `OPENAI_API_KEY`：真实费用写入持久数据库的 `api_usage`，内容/任务历史在临时 SQLite 内，不改生产 posts/news/runs。预览和生产调用共用费用账本，通过同一个数据库会话锁排队；当前金额限制关闭。

离线 `demo` 则完全免费。运行后报告在 `reports/run.json`；报告可能包含你的拟发内容，默认不进 Git。

## 费用与免费方案的实际边界

官方资料核实日期：2026-10-11（上海）。详见 `docs/VERIFIED_SOURCES.md`。

| 服务 | 当前已核实的免费/单价 | 本方案预计月费 |
|---|---|---|
| GitHub Actions | GitHub Free 私库 2,000 分钟/月；标准 public runner 免费 | $0，约 120 次工作任务，通常 300～600 分钟，另计 CI/其他仓库 |
| Buffer Free | 3 频道、每频道同时排队 10 条、1 key、3,000 API 请求/滚动 30 日 | $0；典型约 1,100～1,300 请求，异常分页会增加 |
| Supabase Free | 500 MB 数据库、5 GB egress、2 活跃项目；闲置一周会暂停 | $0；正常业务每 6 小时访问，未制造空 ping |
| Cloudflare Workers / Hyperdrive / Access Free | 当前远程控制台采用免费套餐；受各服务免费额度约束 | 免费额度内 $0，不作为无限资源或可用性承诺 |
| RSS/官方免费源 | 依各源条款，未订阅付费资料/API | $0 |
| OpenAI GPT-6.1 Sol | Standard短上下文：输入$2、缓存读$0.10、缓存写$2.50、输出$10/百万token | 四次完整用量示例约$12；当前金额上限关闭，按实际用量计费 |

估算按 30 天、每天 4 次、每次三阶段调用，含审核和筛选，而不是只算最终文字：

| 平均每次任务总 input / output tokens | 月 OpenAI 估算 |
|---|---:|
| 9,000 / 2,000 | $4.56 |
| 30,000 / 4,000 | $12.00 |
| 45,000 / 6,000 | $18.00 |

以上为三阶段总量，output包含推理；按普通输入、无缓存收益、Standard/global短上下文估算，不是已发生费用，也不是当前长帖配置的实测。默认explicit无断点，不写新闻缓存。程序仍预留并结算用量，usage区分普通输入、缓存读写和总输出；缓存计数缺失时按保守上限记账。超时保留未确认记录，不自动重试；当前不会因为日、月金额达到旧值而停止生成。实际账单以Platform为准，另含同一key的其他消费、税费和价格变化。

基础设施可尝试免费套餐；现有用量假设不支持承诺每月总费用$5内稳定生成每天10条。当前金额上限关闭，实际费用随输入、输出和调用次数变化。模拟补队列使用假模型和预先合格内容，不证明真实Sol成本或合格率；Actions漏跑、渠道限额、素材不足和审核拒绝也可能少发。

六次任务档位每4小时一次、最多4条、未来12小时窗口，保留当前日目标（默认10）。旧假设每轮30,000输入/4,000总输出时，Sol四次约$12/月、六次约$18/月；这不是当前配置的实测。程序不会擅自替换Sol，先观察新规则下的真实用量和合格率。本次没有购买付费套餐；Buffer更大队列不能单独解决漏跑。Supabase Free不含自动备份，请定期导出。

## 测试与文件

历史交付测试报告在 `docs/TEST_REPORT.md`；首发相关云端CI与真实API联调已有核验记录，详见 [云端核验记录](docs/CLOUD_DEPLOYMENT.md)。云端核验结论请查看[本次提交的 Actions 记录](https://github.com/lesanderst2of-hash/x-/actions/workflows/ci.yml)。完整测试环境使用 `pip install -r requirements-dev.txt`，其中pglast负责PostgreSQL原生语法解析；未安装时相应解析测试会明确跳过。CI已配置Linux/PostgreSQL 16和Windows/Python 3.12任务。语法解析不能代替数据库服务集成测试。

```bash
pip install -r requirements-dev.txt
python -m ruff check xautoposter scripts tests
PYTHONPATH=. python scripts/validate_project.py
python -m unittest discover -s tests -v
```

| 文件/目录 | 用途 |
|---|---|
| `xautoposter/collectors.py` | RSS/Atom、官方 JSON 接口与统一数据结构 |
| `xautoposter/ai.py` | Responses API、严格 JSON schema、三个内容阶段、费用账本 |
| `xautoposter/quality.py` | 证据摘录、数字、长度、重复和审核闸门 |
| `xautoposter/buffer.py` | 官方 GraphQL、分页、限流与排队 |
| `xautoposter/pipeline.py` | 调度、状态核对和异常恢复 |
| `xautoposter/database.py` / `schema.sql` | PostgreSQL/SQLite、锁、状态与历史 |
| `xautoposter/scheduling.py` / `alerts.py` | 分散时段、每日计数、日志告警 |
| `config/` / `.env.example` | 可修改参数与无密钥示例 |
| `sql/supabase.sql` | Supabase 建表及权限 |
| `.github/workflows/` | 自动任务、操作控制、CI |
| `tests/` / `docs/` / `scripts/` | 测试、部署维护文档、辅助脚本 |

保留扩展点：采集 handler；独立 AI 阶段；publisher adapter；结构化 evidence/质量/主题与 Buffer ID。增加图片时需单独验证公开媒体托管、API 资产输入、审核与预算；账号表现评估可使用 Buffer metrics 文档化查询。媒体和动态策略已有实现；真实账号授权、样本覆盖及线上效果须分别验证，不能从离线通过推断。


账号数据反馈、来源权限和历史试验边界：[运行说明](docs/ACCOUNT_FEEDBACK.md)。现有正常 worker 的动态内容比例见 [动态策略](docs/ADAPTIVE_CONTENT_STRATEGY.md)；它使用已有本地指标，不自动发起指标采集或 AI 复盘调用。

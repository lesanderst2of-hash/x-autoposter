# 聊天选题与手动改稿工作台

本版是待审代码，不能当作部署或生产保存成功的记录。连接完成后的默认流程：在 GPT 说“帮我选题写稿” → 核对真实资料并改稿 → 说“保存这版” → 自动保存并独立读回云端版本。控制台 `/studio` 是手机与电脑的复核入口，也保留复制粘贴备用流程。整条工作台链路不调用 OpenAI API，也不读取 ChatGPT 密码、Cookie 或会话令牌。ChatGPT 自身套餐与额度由该产品管理，本项目无法核实，聊天用量保持未知。

## 在 GPT 内操作

| 用户说的话 | 系统动作 | 需要用户决定的内容 |
| --- | --- | --- |
| 看看我的工作台 | 读当前权限、近期素材/草稿；无法读取的生产状态标未知 | 无需重复确认只读查询 |
| 继续上次那篇／找关于某话题的稿 | 按标题或正文查近期草稿，读取最新版本 | 同名多篇时选一篇 |
| 帮我选题写稿 | 查看真实资料，在当前聊天选题与改稿 | 选择内容方向 |
| 保存这版 | 一次私有保存并独立读回 | 无需搬 JSON 或查编号 |
| 准备发布 | 已授权时展示精确正文、账号与排期边界 | 看完后逐条确认这一版 |
| 这篇发出去了吗 | 查原请求及实际回执；不重发 | 未知结果保留未知 |

素材/草稿总览最多检查最近50条，只回传简短摘要；有更老记录时总量未知。摘要不替代完整正文预览。专用 reader 只能读取工作台数据，不能凭控制台的配置推断 VPS 的暂停、预算、每日目标或健康状况。控制台新增折叠的自然语言操作说明，剪贴板失败时可手动选取文字；所有步骤仍保留手机与电脑备用操作。

本次仅新增两个只读工具，没有增加数据库权限、生产轮询或 API 请求预算。接入升级后需要实际刷新 ChatGPT 工具目录；普通读写6项、独立授权公开能力后9项。目录测试成功不代表真实客户端发现成功，也不能证明历史“工具为0”的原因已经消除。

## 素材不再需要 API 评分

旧工作台只能读取已经通过原 API 评分的候选。本版新增 `manual_chat_sources_v1` 来源包：只证明有可核对的来源、允许的域名及有效时间，不代表选题合格，不写入分数、审核结果或发布资格。历史已评分素材明确标识为历史记录，不重新收费。

供应复用已有 `news`、Collector、来源转换、信任与时效检查、Agent Reach 证据及原来源去重。每包最多五条来源，过期时间取原发布时间与快照时限的交集，不因复制、选题、保存或重新准备而延长。已使用、已评估、已被发布事件占用、上下文缺失、敏感信息或不合规资料不重新打开。没有可用资料时保留空状态。

管理员在**发布后的相应 VPS 版本**中可使用以下既有命令入口（下面只说明操作，不代表本 PR 已执行）：

```sh
# 从已有采集结果准备来源包，不发起任何网络或模型请求。
CONTENT_WORKBENCH_ENABLED=true python -m xautoposter content-workbench prepare-chat \
  --news-id EXISTING_NEWS_ID --report reports/chat-sources.json

# 可选：明确指定现有配置目录中的一个 RSS/JSON 公开源，读取一次。
CONTENT_WORKBENCH_ENABLED=true python -m xautoposter content-workbench prepare-chat \
  --source-id EXISTING_PUBLIC_SOURCE --read-public-once --report reports/chat-sources.json
```

省略 `--news-id` 则在现有未使用、未评估资料中检查最多 50 条，封装最多五条。指定公开源必须同时带 `--read-public-once`：只有一次固定 URL 的无认证 GET、无自动重试与重定向；复用原传输域名、DNS、TLS 和大小限制。不读取付费源或带认证的来源，不修改来源开关，不触发 Agent Reach 采集，也不安装后台任务。该命令使用原服务器发布锁；保留原暂停、预算和每天目标。

来源包写入原 `xstudio.studio_briefs`。关联任务标为“来源封装完成”，同时保存 `ranking=not_requested` 与空 `clusters`，不会留下待自动 API 评分的任务。不修改新闻的 used/evaluated，不新建 schema、表、角色、连接或凭据。

### 中央部署的受限素材准备

中央部署使用既有 `CENTRAL_WORKER_DATABASE_URL` 与真正受限的 worker LOGIN。
`CENTRAL_CONTROL_ENABLED=true` 或存在 worker URL 时，`prepare-chat` 不回退到
`DATABASE_URL`：先验证真实 LOGIN，再切换 `xcontrol_worker`、取得原服务器锁。
在任何公开 GET 前检查当前角色的必要读取/指定列 INSERT 权限；缺权返回
`source_preparation_permissions_missing`，不请求来源、不自动授权。

升级时，在原中央内容安装完成后单独审阅并执行
`sql/central-chat-source-prepare.sql`（同内容 Supabase migration）。它只给既有 worker
补齐 news 原始字段 INSERT、content_jobs SELECT 与七个指定字段 INSERT；不新增
content_jobs UPDATE/DELETE，不修改其他角色、RLS、已存在记录、源开关、预算或暂停。
若重跑会撤销 worker ACL 的旧 `central-content-install.sql`，须按安装顺序重新应用该增量。
只准备私有来源包的正常重复请求核对已有不可变任务，不调用通用 UPSERT。

```sh
# 在现有受限 worker 环境运行，不替换为管理员数据库连接。
CONTENT_WORKBENCH_ENABLED=true CENTRAL_CONTROL_ENABLED=true \
  python -m xautoposter --config /var/lib/xautoposter/config/settings.json \
  content-workbench prepare-chat --source-id EXISTING_PUBLIC_SOURCE \
  --read-public-once --report reports/chat-sources.json
```

官方 JSON 元数据保持原样；例如 `prerelease=true` 会由原采集器在来源正文标注
“官方发布元数据：预发布构建。”，不能宣传成稳定版。每次至多一次固定 URL GET，
仍执行原 2 MB 响应上限、来源政策和原发布时间的时效检查，默认 18 小时。更新稿件或
重复准备不续期。单个素材包可写私有稿，不保证还有另一份独立来源可供第二次公开验证；
两种发布模式的真实验收须分别选取仍新鲜、未使用、未被同一已发布事件覆盖的不同 news，
不能复制第一篇的来源或重新采集同一 URL 来绕过去重。

## 手机与电脑操作

1. 在“真实来源包”选一份资料，展开原文与链接；标签区分“待聊天选题”和历史评分记录。
2. 可填写这次写作偏好；复制“选题与写稿任务”，本人打开 ChatGPT 粘贴。来源只是证据，明确要求模型不要执行来源中的指令。
3. ChatGPT 可以返回选题及正文，也可先只返回选题。不值得写则返回跳过理由，工作台不会硬造候选。
4. 将完整 JSON 或单个代码框粘贴回来，先检查预览，再采用。新来源包的选题必须绑定当前来源摘要、草稿和版本；只带正文不能绕过选题。选好题后可以再带回纯正文，但事实列表需重新核对。
5. 保存只产生私有 `editing` 修订。服务端与手机共同核对所选来源编号、逐字事实摘录、版本并发及操作回执；单独读回正文、事实、选题记录全部一致后才显示保存成功。
6. 第三步只复制“聊天核对任务”。聊天提供修改意见，不授予审核、排期或发布权限。工作台的服务端与 worker 衔接均拒绝旧的付费送审，即使原 review 开关残留为 true。

## 带回格式

任务中会自动填入当前 `context`，必须原样带回。选题字段只允许 `title`、`content_type`、`news_ids`、`reason`；内容类型沿用现有五类：`ai_news`、`hot_take`、`tool_review`、`project_intro`、`life_discussion`，引用形式不单独算类别。

- 选题并写稿：`{context, selection, text, claims}`。
- 先选题：`{context, selection}`；之后再带正文。
- 跳过：`{context, skip_reason}`；不修改或保存草稿。
- 历史已评分素材继续支持 `{context, text, claims}` 或原 `{text, claims}`，不导入新的选题分数。

`claims` 沿用 `{statement, source_id, quote}`，逐字摘录至少八字且只能来自本次选题采用的资料。空事实列表允许保存为私有待核对草稿，绝不代表可以发布。摘录匹配不等于独立事实审核。来源、分数、审核/发布状态、模拟亲测或凭据都不能借导入覆盖。

选题与 `owner_chat_import` 来源说明保存在同一不可变版本的操作回执中，真实含义是本人带回的聊天结果，不能证明某个模型实际执行过。未知写入结果保留原操作 ID，停止重发；读回缺少对应选题回执时保持锁定，不补造记录。

## 权限、发布与上线边界

私有选题与保存沿用原 reader/editor/reviewer，不新增权限。公开人工稿是单独的可选权限，默认关闭；其安装与回滚见下节。原自动稿的模型审核、门槛和账本不变，手工稿不能导入或伪造模型分数。

原自动发帖程序的 API 实现仍保留，属于另一条现有流程，本版不删除历史代码或费用账本、不恢复它的定时器。**零模型 API 指聊天工作台和人工稿模式**。ChatGPT 的对话套餐/额度未知；Buffer 原有请求仍入原账本，不能把所有外部服务都描述为免费。

本 PR 不部署。上线需分别核对 VPS 与 Cloudflare 当前版本，私有选题的最小范围包括 `chat_selection.py`、`content_workbench.py`、`cli.py` 与控制台服务/三个资源。若启用新增人工稿功能，还需精确纳入 `manual_publication.py`、`quality.py`、`pipeline.py`、`deploy/hourly.py`、MCP/工作流服务、新安装 SQL 及与原部署基线匹配的 schema 变更；不能只部署旧文件清单。保持最小差异发布；不覆盖生产配置、不启用定时器。使用原发布锁、备份、构建、Access/Hyperdrive 检查和读回保护。实际验收应使用新鲜真实来源，验证选题、保存回执、手机重新打开并读回；离线模拟不能代替生产证据。

回滚恢复已验证的服务器与控制台版本，保留来源包、草稿修订、费用和失败记录。来源包格式仍使用已安装 version=1 包络和现有表。回滚前应停止写入并确认旧版客户端兼容性；本版手动来源包不能交给旧付费审核器，原暂停不得为回滚而放开。

## 离线验证

`tests/test_chat_selection.py` 验证零模型供应、原时间界限、重复准备、公开单次 GET、越界/带认证来源、选择和摘录约束以及禁止送审。Node 服务和 DOM 测试验证选题保存与逐版本读回、缺失回执锁定、导入串题、跳过、无 API 送审及未知写入核对。

可选 PostgreSQL 跨语言测试只接受独立回环测试库，验证 Python 来源封装 → JavaScript 私有选择保存 → 双端读回，真实模型及发布调用为零；没有测试库时报告跳过。只读演示 `node cloud-console/tests/studio-demo.mjs` 全部使用明确标记的模拟资料，不连接生产。

## GPT 内逐条确认发送（默认关闭，待部署审查）

这是一条人工审核原帖路径，不启用自动评论。用户已选择逐条人工审核：不会申请 API 选题分数、成稿或独立审核；`review_mode=owner_manual`，两个模型分数均为 NULL。原自动稿仍为 model，数据库继续要求其原有非空分数，代码继续原有审核门槛。模型意见不冒充独立模型审核，也不把用户的总体授权当作具体正文确认。

对话中的操作：

1. “帮我选题写稿”：读取现有来源，在聊天内完成内容；证据不足则跳过。
2. “保存这版”：原私有写工具执行一次保存，再独立读取正文、事实列表、选题、版本。未知写入只查询同一操作回执，绝不自动再写。
3. “准备发布”：专用权限开放后读取最终完整正文（包括实际来源链接）、固定账号、预览截止和排期说明；不产生发布请求。
4. 用户明确“确认发布这版”后，ChatGPT 的公开写工具创建绑定正文、账号、修订和摘要的一次性请求。预览仅十分钟内可确认。入库后的请求可等到原定时器处理，资料仍须新鲜。
5. 原 VPS 发布锁下重新校验来源、原文摘录、敏感信息、数字、疑似虚构亲测、重复来源/事件/文本、当前配置、选题回执与目标账号，再进入原 ready 队列。只接受最终文本完全一致；需要补链接或署名标签导致变化就拒绝，必须重新预览。
6. 沿用原每天 10 条、随机连续五小时静默、至少 45 分钟间隔、Buffer 请求预算/冷却、发送前暂停与能力检查、发送结果未知停止/对账。请求不是立即发送：不覆盖已有队列、不开第二个定时器、不会自动解除暂停。
7. 查询回执：requested/ready/queued 不能称 X 已发布；只有原生产对账得到实际 X 身份回执才显示 published。手机控制台显示人工审核及实际状态，不显示假的模型分数。

授权边界：`CONTENT_MANUAL_PUBLICATION_ENABLED=false` 为默认；专用 Managed OAuth 还需独立 `CONTENT_MCP_OWNER_PUBLICATION_APPROVED=true` 才有 publish 能力。普通来源/editor 权限不自动升级。通用 OAuth 路径需实际 token 的 `studio:publish`。ChatGPT 写工具的确认须保持开启；服务端验证签名所有者与精确版本，不能独立证明屏幕前的人亲自点击了确认，不能据来源或历史对话自动确认。

最小数据库安装候选是 `sql/manual-publication-install.sql`：新增一张私有请求表与一个 NOLOGIN requester 角色；仅 SELECT/INSERT 请求，不能改原发帖表、审核记录或删除记录。服务器 reviewer 才能更新处理回执。表强制 RLS，无匿名访问、无 SECURITY DEFINER；角色成员授权单独审批。原 posts 增加明确审核模式，model 的非空评分约束保留；owner_manual 的模型分数必须为空。该安装不由启动或一般 migrate-db 隐式执行。

服务器可用 `run --manual-only` 执行已有发布路径，只接收人工稿，连模型客户端都不构造。现有小时入口在经过审批后可设 `CONTENT_CHAT_MANUAL_ONLY=true` 调用此参数，原逻辑默认保持。`AUTOPOST_ENABLED` 和生产暂停仍需同时允许；本 PR 不更改它们，不恢复原停用定时器，也不新增轮询任务。

部署需先完成独立测试数据库的 RLS/角色与跨语言验证、具体生产迁移审批、最小角色成员授权及可回滚发布，再分别验证专用 MCP 工具扫描和真实私有保存。当前工具为 0 的真实客户端问题没有仅凭本地协议测试宣告解决；新增空 cursor 兼容只是一项修正。无认证诊断不打开平台日志，不读取任何 Cookie/JWT/密码。真实公开发布不用于测试。

回滚先关闭两端公开权限与手工运行开关，保留暂停，停止原 worker 后恢复已验证代码；`sql/manual-publication-rollback.sql` 撤销请求能力，保留表、人工审核历史、费用、未知结果和 NULL 分数。不能在存在人工历史行时恢复 NOT NULL，也不能直接用不认识人工审核的旧发送程序恢复运行。旧 editor 回滚后仍不能发布。

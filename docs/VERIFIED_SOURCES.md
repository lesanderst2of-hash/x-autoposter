# 官方资料核实记录

核实日期：2026-10-11（Asia/Shanghai）。在线页面被实际读取；这是当次公开文档核实，不是你个人账户的权限验证。账号差异以部署 preflight 的实际响应为准。本次没有访问真实账号 API。

| 项目 | 已核实内容 | 官方来源 |
|---|---|---|
| Buffer Free | 最多 3 channels；每频道 10 scheduled，可发布后补充；1 API key；3,000 请求/30 日 | https://buffer.com/pricing |
| Buffer API | `https://api.buffer.com`，GraphQL，Bearer token | https://developers.buffer.com/llms.txt |
| 创建排期 | `createPost`、automatic、customScheduled、dueAt；PostActionSuccess 与 MutationError | https://developers.buffer.com/examples/create-scheduled-post.html |
| 字段/类型 | CreatePostInput、PostsInput、PostInput、ChannelInput、DailyPostingLimitsInput；post 状态 draft/error/needs_approval/scheduled/sending/sent | https://developers.buffer.com/reference.html |
| 分页 | first/after，edges，pageInfo；不能用截断结果断言提交未发生 | https://developers.buffer.com/examples/get-paginated-posts.html |
| 频道读取 | channel(input:{id})；service、isQueuePaused 等 | https://developers.buffer.com/examples/get-channel.html |
| 频道列表 | channels(input:{organizationId}) | https://developers.buffer.com/examples/get-channels.html |
| 帖子生命周期 | scheduled → sent 或 error | https://developers.buffer.com/guides/posts-and-scheduling.html |
| 错误 | HTTP 200 也可能为 typed mutation / GraphQL errors；必须解析 body | https://developers.buffer.com/guides/error-handling.html |
| 限流 | 开发文档Free 100/15分钟、250/24小时、3,000/30日；但产品API页写100/24小时。v1.3.1默认每天90次，按更低口径留余量，仍遵守429/Retry-After；上线以账户及响应头复核 | https://developers.buffer.com/guides/api-limits.html 、 https://buffer.com/api |
| X 长度 | Free 280 weighted；URL=23，emoji=2；程序保守计数 | https://developers.buffer.com/guides/character-limits.html |
| X 政策 | 允许合规的 RSS/信息类自动原创帖子；禁止 spam/实质重复、自动操纵趋势、非 API 网页脚本；AI 自动回复另有批准要求 | https://help.x.com/en/rules-and-policies/x-automation |
| Actions 费用 | GitHub Free 私库 2,000 minutes 与 500 MB artifact allowance；标准公库 runner 免费 | https://docs.github.com/en/billing/concepts/product-billing/github-actions |
| Actions 调度 | 可能延迟/漏跑；默认 UTC；默认分支运行；公库 60 天无活动自动关闭 schedule | https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows |
| Supabase Free | 500 MB DB、5 GB egress、2 active projects、一周无活动暂停；不含自动备份 | https://supabase.com/pricing |
| Supabase 连接 | Session pooler 用于 IPv4，示例 5432；不能把本项目 session lock 放进 transaction pooler | https://supabase.com/docs/guides/database/connecting-to-postgres |
| OpenAI 模型 | GPT-4.1 mini：输入 $0.40/1M，输出 $1.60/1M；Responses 和 Structured Outputs；snapshot 2025-04-14 | https://developers.openai.com/api/docs/models/gpt-4.1-mini |
| 用户选定模型 | API ID gpt-6.1-sol；Responses/Structured Outputs；low/medium/high/xhigh/max，不能none/minimal | https://developers.openai.com/api/docs/models/gpt-6.1-sol |
| Sol Standard费率 | 短上下文/global：输入$2、缓存读$0.10、写$2.50、输出$10/百万；>272K整请求涨价 | https://developers.openai.com/api/docs/pricing |
| 缓存行为/计费 | input_tokens_details.cached_tokens/cache_write_tokens；explicit无断点不读写缓存 | https://developers.openai.com/api/docs/guides/prompt-caching |
| 请求参数 | service_tier=default显式Standard；max_output_tokens包含可见输出与推理 | https://developers.openai.com/api/reference/python/resources/responses/methods/create |
| API与订阅 | 普通API key用量遵循API价格，与ChatGPT订阅用量分开 | https://learn.chatgpt.com/docs/pricing |
| Structured Outputs | Responses `text.format` 的 json_schema / strict；需处理 refusal/incomplete | https://developers.openai.com/api/docs/guides/structured-outputs |
| PostgreSQL脚本 | Psycopg无绑定参数时支持一次执行多条SQL；不能简单按分号切割SQL脚本 | https://www.psycopg.org/psycopg3/docs/basic/from_pg2.html#multiple-statements-in-the-same-query |
| Windows时区 | ZoneInfo依赖系统IANA库或tzdata；Windows应声明tzdata依赖，已加入2026.5 | https://docs.python.org/3/library/zoneinfo.html#data-sources 、 https://pypi.org/project/tzdata/ |

价格不自动随时间保持不变。Buffer 公开页显示 Essentials $5/channel/month 是年付 $60 的展示价；没有把它写成未经确认的月付价，也没有假设 Buffer 需要 €15 订阅。任何付费套餐都没有开通。

实现范围只包括单账号、独立文本帖。没有自动回复、私信、点赞、关注、趋势操控、浏览器发布或限制绕过。

## v1.5.0连接核实 · 2026-10-11

官方帮助页本轮重新读取：Buffer支持X官方连接和发布；Free包含API、1个PAT/3,000请求30天。邮箱须已验证，当前组织所有者才可创建Key；Personal Access PAT的权限名为accountRead/postsRead/postsWrite，本轮仅使用这三项。不混用OAuth字符串形式的scope。创建页面支持选择到期时间，重生Key立即撤销旧Key，不能为第二个Key未经授权开通付费。

来源：https://support.buffer.com/articles/using-xtwitter-with-buffer-nA84XnWtuU 、 https://support.buffer.com/en-us/articles/how-to-create-your-buffer-api-key-ShIgYVwM6j 、 https://support.buffer.com/en-us/articles/what-is-buffers-api-GtIYIQilz5 。账户本身尚未访问，额度在Mac测试时再次读取；没有将公开页面视为真实账号已通过。

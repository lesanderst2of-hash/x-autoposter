# 单条真实新闻联调 · v1.6.0

固定连通性帖已在用户Mac由Buffer报告sent，用户确认X可见。本入口验证另一条链路：真实公开RSS→gpt-6.1-sol选题/撰写/独立审核→一条Buffer排期→X。完整真实新闻联调尚未实际执行，本轮开发只用fixture服务。

## Mac操作

关闭旧控制台，完整解压新版到独立文件夹，双击新版update-mac.command。收到“已更新桌面x-autoposter到v1.6.0”后使用原桌面项目；旧配置/代码有备份，原密钥、虚拟环境、报告及数据库不复制或清空。不要直接覆盖整个文件夹。

北京时间2026-10-12 08:00后双击原项目test-news.command。它等价于在原目录执行 `python3 test-news.py --paid --publish-one`；凭据只从原私有.env读取，不放命令参数。复用已连接账号和本机TLS代理，不重新申请Key或付费。

默认 `python3 test-news.py` 只进行Buffer及公开RSS预检，既不读OpenAI Key也不消费AI。`python3 test-news.py --paid` 允许在原限额内生成合格预览，零创建。单条入口明确使用--publish-one，最多一次create请求。

## 检查与预算

先检查目标频道/时区/暂停、队列容量10、配置的日目标与Buffer当日额度，再运行AI。跨运行费用与旧模拟、真实预览共用reports/ai-cost-tests.db；$0.10/UTC日、$0.30/UTC月、单批$0.10，不上调或重置。生产$0.15/UTC日及$4.50/月保持。本地北京时间午夜不重置UTC额度。

合格结果最多一条；选题、撰写、独立审核各最多一次，新批次最多三次计费。之前已经成功的阶段可以按有效检查点补齐；不确定计费不能自动重试。2026-10-11最新测试当日已用$0.074266，旧待audit素材已过18小时，不能因新额度恢复就复用过期草稿。

独立审核凭据存于私有AI数据库，包含原来源、证据摘录、正文、严格布尔审核结果、规则指纹和已结算audit请求。程序校验收据哈希/语义、配置、来源身份/时效、政治与重复情况及X长度；再次读取后才创建。公开news-preview.json或手改news-live-test.json不能成为发布依据。收据不是对拥有本机数据库写权限者的密码学认证；来源可能有误，模型可能漏审，不代表事实绝对正确。

Buffer队列更新后再查重、选择未来配置时段：默认最少提前10分钟、与现有帖子间隔至少45分钟、最多向后6小时；素材在实际计划时间也必须仍新鲜。没有合适时段就停止。正文附原来源，RSS可读不代表X热度。

Buffer联调共用reports/buffer-live-test.db、请求限额与文件锁；新闻试验的频道唯一键与固定连通性试验分开，但不能通过换新素材反复发新闻。原测试/新闻账本不应删除、重建、跨电脑并发执行。只有已有失败明确被拒绝且无未知副作用时，下一次手动执行才可复用已审核草稿再次尝试。

## 报告与状态

| 状态 | 含义与后续 |
|---|---|
| preflight_only | 免费RSS/Buffer预检；零AI、零创建 |
| approved_preview_only | 已独立审核，尚未提交；后续可复用未过期凭据 |
| scheduled / sending | Buffer排期或发送中；看scheduled_at_local，重复执行仅查询原帖 |
| sent | Buffer确认已发布；用户在X核对可见 |
| news_not_approved | 数据少、预算或审核未通过；看preview状态，允许零条 |
| approval_or_preflight_blocked | 凭据/配置改变、过期、重复、暂停或没有合适时段；error_code为固定原因 |
| queue_or_daily_limit / definitively_rejected | 队列/额度或明确拒绝；没有自动重试 |
| request_budget_or_lock_blocked | 请求限额、冷却或另一个任务在运行；不要删除锁/账本 |
| delivery_unconfirmed | 发布副作用不明；保留账本，之后只读核对，绝不因超时直接重发 |

反馈原项目reports/news-live-test.json即可，txt供本机看内容和时间。即使产生Buffer ID也不能只凭ID认定X已发布。不要上传.env、私有数据库或连接串。若窗口被中断，AI费用或Buffer结果可能已接受；账本优先于报告，重复执行先核对。

Buffer已经收到的帖子由云端按排期发布，电脑关机不影响这条；本机测试入口不会变成云端自动任务。随时停止该已排期帖，到Buffer暂停相应队列；避免恢复队列时顺带放出其他旧帖子。

## 后续云端验收

真实新闻通过后还要连续验证合法信息供给、真实用量和不合格比例。当前四源18小时仅一候选，不能证明每天15–20条或$5以内。

Supabase/GitHub尚未连接，全天AUTOPOST_ENABLED保持false。正式启用前需要数据库角色/迁移/真实PostgreSQL测试、Secrets、手动云端dry-run、网络和源检查，以及将本地新闻试验的已用来源/内容/Buffer ID纳入生产历史避免重复。不要把本机私有AI/Buffer数据库公开上传进Git仓库。之后才能在已授权范围内启用无人值守调度。

# ChatGPT 与私有原帖内容工作台

> 当前聊天选题版以 [手动聊天流程](MANUAL_CONTENT_STUDIO.md) 为准：新增无分数来源包，选题、写稿与核对均不调用模型 API。控制台付费送审入口和自动 worker 审核桥接已停止调用；旧 review 开关不能恢复它。下文原 API 审核适配保留为历史实现与数据状态说明，不能当作当前工作台可用入口。原自动发帖主流程独立保留，生产开关及暂停不由本版改动。

本文不是生产上线回执。默认关闭，不修改现有每日目标、预算、审核门槛、随机停发、暂停或生产定时器；评论系统继续保持移除状态。

## 数据流

1. VPS 在原发布锁内，从已有 `selected/drafted/complete` 内容任务冻结仍有效、已真实评分且未被发布队列使用的资料。不会因打开页面额外采集、重跑选题或编造分数。原成稿审核失败但来源评分合格的任务可作为改稿素材；不修改原失败记录。若没有这样的资料，工作台显示空候选，不把原始热点自动当作已合格选题。
2. ChatGPT 通过独立 OAuth MCP 工具读取资料并保存草稿，或由本人复制资料、粘贴正文及 claims。来源、类别、时效与策略指纹由服务器冻结，外部输入不能覆盖它们。
3. 保存产生不可变修订及操作回执。`operation_id` 防止同一请求重复保存，`expected_revision` 防止旧页面覆盖新稿。草稿不进入原帖 `ready` 队列。
4. 只有本人在 Access 保护的控制台确认提交，才将当前版本排入审核。MCP 没有送审或发布工具。审核需服务器双开关、原暂停状态、可用排期及原费用预留全部允许。
5. VPS 使用原 `OpenAI.audit`、事实/来源检查、去重、媒体授权和审核门槛；保存真实审核费用凭证。合格版本以同一事务进入原 `ready` 队列，由原排程负责后续提交。任何编辑必须重审；已进入原 ready 发布队列、正在审核或结果未知的版本锁定，不能在网页中改稿后留下旧版继续发送。

候选不独占保留，正常自动任务可能先采用同一来源；控制台没有扩大权限去读取原发布表。当前列表是有时效的资料快照，实际可用性在 worker 领取后、付费审核前重新核验。已被采用的事件会明确拒绝且不发起审核调用。实用供应主要来自选题合格但先前成稿或审核未通过的任务；本 PR 不承诺稳定数量，也不挤占或暂停现有自动内容供应。

## 状态与费用

| 数据状态 | 页面含义 | 后续行为 |
| --- | --- | --- |
| editing | 草稿 | 可修改、保存新版本；证据齐全才可提交审核 |
| queued | 待审核 | 等原 worker；修改后回到 editing |
| auditing | 审核中 | 锁定编辑；任务中断后转 unknown |
| rejected | 需修改 | 保留失败/费用；保存新版本后才可重新提交 |
| approved | 审核通过 | 已关联原 ready 帖子；不是已发布证明 |
| expired | 已过期 | 不延长旧资料寿命，不重开旧稿 |
| unknown | 结果待核对 | 停止自动审核重试，保留费用预留 |

聊天用量无法从本系统核实，保存为未知，不写成 `$0`。保存和查看不调用模型；每次有效审核最多新增一次独立 audit 请求，仍由原预算原子预留。预算不足、鉴权失败、限流、缺证据或源文过期都不会退化成免审核发布。界面不承诺固定美元额度，实际上限由有效模型费率与原配置决定。

写入超时、连接断开或返回格式不完整，客户端保留原操作编号并锁定再次提交。先查操作回执，再读最新草稿；查不到回执不代表第一次没有提交。不会换新编号自动重试。

## 文件与权限

- `xautoposter/content_workbench.py`：可信候选供应、版本、原 worker 独立审核衔接。
- `cloud-console/studio-service.mjs`：控制台/MCP 共用的私有草稿服务。
- `cloud-console/studio-console.mjs`：原 Access 所有者认证、CSRF、同源校验与审核提交。
- `cloud-console/studio-mcp*.mjs`：独立 OAuth resource server，只提供四个有限工具。
- `cloud-console/assets/studio.*`：手机单栏步骤和电脑三栏工作台；仍使用原六个主导航。
- `sql/content-workbench-install.sql` 与同内容的 Supabase migration：私有 `xstudio` 四表，全部强制 RLS；不授 PUBLIC 访问。
- `sql/content-workbench-rollback.sql`：关闭访问，保留历史；不删除数据或恢复/改写原发布队列。

`xstudio_reader` 只读；`xstudio_editor` 只能保存修订和申请审核，数据库也禁止它伪造 approved、审核凭证、来源或 audit 操作；`xstudio_reviewer` 供原 VPS worker 审核。安装脚本不自动给任何生产登录角色授权。部署前需单独审查角色成员资格、继承属性和连接身份；MCP 的数据库身份只应获得 reader/editor，不应具有生产发布凭据。不得把控制台 Access Cookie 用作 MCP OAuth 令牌。

## 部署前置条件（本 PR 不执行）

1. 精确核对待发布代码、VPS 当前版本与配置、控制台版本。独立于 PR55；不得顺带部署未批准的学习实验或其他 main 差异。
2. 在维护窗口备份并经批准安装私有迁移、最小角色成员权限；先验证 RLS 和真实身份读取。没有该权限时保持功能关闭。
3. 发布控制台及 VPS 代码，但保持 `CONTENT_WORKBENCH_ENABLED=false`、`CONTENT_WORKBENCH_REVIEW_ENABLED=false`。不新增定时器。
4. 经批准配置独立 MCP Worker、HTTPS 地址及兼容的 OAuth 授权服务器。MCP 只实现资源端；授权服务器的 PKCE、客户端注册、同意页、刷新和撤销能力必须另外完成实际验证。详见 [连接说明](CHATGPT_CONNECTOR.md)。不收集 ChatGPT 密码、Cookie 或 session JSON。
5. 单独批准启用免费供应/草稿服务，再核验真实 owner 登录、手机页面与 ChatGPT 保存读回。连接不成功时保留手工往返能力。
6. 经批准启用原 worker 的审核桥接；自然运行使用既有排期与费用账本。测试通过、代码合并、OAuth 配置存在都不等于真实云端端到端验收成功。

关闭功能应先同时关闭 VPS/控制台审核及工作台开关、MCP 开关；对已在审核的任务等待当前原发布锁释放，再切换版本。暂停新草稿不会撤回已有 Buffer 队列。回滚不清零费用、不删除版本/失败记录、不再发送或重新审核结果未知的任务。

## 离线验证

常规 `python -m unittest discover -s tests -v`、`npm test` 包含工作台单元和界面测试。原生 PostgreSQL 测试使用明确的本机隔离库，禁止 `DATABASE_URL` 自动回退；无测试库时报告跳过，不能声称权限链路已验证。

`TEST_STUDIO_DATABASE_URL` 仅接受 loopback 的 `studio_*` 测试库，执行 `node --test cloud-console/tests/studio-postgres.test.mjs` 可验证实际 editor RLS 的创建、修订、送审、拒稿后修订、幂等和禁止越权。该测试会重建隔离测试库的 xstudio schema，绝不能指向生产。

跨语言测试 `cloud-console/tests/studio-roundtrip.test.mjs` 仅接受 `TEST_STUDIO_ROUNDTRIP_DATABASE_URL=postgresql://test@127.0.0.1:55439/studio_test`，以 `TEST_PYTHON_BINARY` 指定已装测试依赖的 Python。它重建这个一次性测试库的 xstudio/xautoposter schema，使用真实 JavaScript 服务写入两版草稿、提交审核，再经 Python 原独立审核适配器、模拟 HTTP 响应、测试费用账本进入原 ready 队列，最后由 JavaScript 读回。实际模型和发布调用均为零；模拟审核分数和费用不得视为线上结果。

MCP 单元测试使用本机生成的测试签名/公钥，无真实 OAuth 账户。独立 Worker 可以用 `wrangler deploy --config wrangler.studio-mcp.example.jsonc --dry-run` 构建，不执行真实部署。真实 ChatGPT 授权、Cloudflare/Hyperdrive、真实 AI 审核、生产预算扣费及 X 发布均不属于离线通过范围。

2026-10-23 本机验证：Python 3.14 全量 1,562 项，1,561 通过、1 项可选上游采集器跳过；包含 4 项真实隔离 PostgreSQL 16 权限测试。Node 全量及原有 DOM 检查通过，另完成上述跨语言数据库往返、两种 Worker 的 dry-run 构建和 Python 3.12 wheel 构建（核实包含新 schema）。手机 390×844 与电脑 1440×960 浏览器视窗已用虚构离线数据检查，无真实账号联调。GitHub 的 Linux/Windows CI 仍须在本 PR 的实际提交上独立通过，不能由本机结果替代。

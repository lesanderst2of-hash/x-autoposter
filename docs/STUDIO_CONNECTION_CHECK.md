# 把已有 X 工作台连接到 ChatGPT

工作台代码、数据库、Cloudflare 部署与 ChatGPT 工具导入是四个不同的检查点。仓库已有 `studio-mcp.mjs`，现有控制台部署工作流不会发布这个独立入口；没有 MCP 部署工作流也不能证明服务从未被人工部署。应先读取实际配置，避免重复建立账号、数据库或 Worker。

## 1. 从 GitHub 读取实际部署

运行 **Actions → X workbench connection check → Run workflow**，选择 `main`。修改这项工作流或它的诊断脚本并合并到 `main` 时，也会自动检查一次。

工作流只使用既有的 `CLOUDFLARE_CONSOLE_TOKEN` 做 Cloudflare GET 请求，固定在本仓库原部署账号内读取工作台 Worker、Access 与 Hyperdrive 配置。它不创建或修改资源、不获取数据库密码、不启动服务器任务。相关离线测试在授予该步骤凭据之前执行。PR 不运行带凭据的检查。

报告位于 Actions Summary 和保留三天的 `x-workbench-connection-<run_id>` 工件中：

| 报告 | 检查内容 | 不能据此认定的结果 |
| --- | --- | --- |
| `studio-cloudflare.json` | 实际 MCP 地址、认证模式、部署开关、Access 保护、数据库连接配置 | ChatGPT 已完成账号授权 |
| `studio-discovery.json` | 不带凭据的 OAuth metadata、401 challenge 与 issuer/resource 是否一致 | 私有读取、保存或发布成功 |

`ready` 仅表示该报告检查的前置条件通过。`blocked` 表示发现明确缺项；`unknown` 表示无法取得足够证据。两个报告始终注明 `chatgpt_connection: unverified`。令牌缺失、权限不足、超时或服务无法确认时，工作流会给出失败或未知结果，不会伪装为“已接通”。

OAuth 发现以实际 401 的 `WWW-Authenticate` 指定文档为准。Cloudflare 官方使用同源 `/.well-known/cloudflare-access-protected-resource/`；检查器仅在真实 challenge 指向该精确路径时额外读取它。未采用的根路径文档可以描述另一个资源，不会否决已选中的文档。若选中文档声明裸 origin，而连接地址为 `/mcp`，会单独标记 `same_origin_parent` 与客户端兼容性 `unknown`，不擅自把两者视为完全相等，也不修改服务端鉴权。

匿名检查的目标来自实际 Worker 配置；没有读到地址就停止，不把模板中的 Worker 名称拼成“已部署”URL。脚本不读取浏览器 Cookie、ChatGPT 会话或 OAuth 凭据，也不调用 OpenAI API。

本机也可以分别执行：

```sh
# CLOUDFLARE_CONSOLE_TOKEN 应通过本机的受控环境注入；不要粘贴到聊天或提交到仓库。
node cloud-console/scripts/inspect-studio-connection.mjs

# 只使用上一步实际读出的地址，不带账号凭据。
node cloud-console/scripts/verify-studio-connection.mjs --resource '<实际 HTTPS /mcp 地址>'
```

## 2. 把真实地址导入现有插件

2026 年 10 月 25 日，GitHub 实际读取现有 Cloudflare 配置，确认工作台 Worker 已部署、Managed OAuth 与独立数据库连接检查通过。真实连接参数为：

| 项目 | 实际读取值 |
| --- | --- |
| Server URL | `https://x-content-studio-mcp.lesanderst2of.workers.dev/mcp` |
| 服务端认证模式 | `cloudflare_managed_owner_app` |
| OAuth issuer | `https://muddy-base-8981.cloudflareaccess.com` |
| ChatGPT 认证选项 | OAuth |

这份配置读回记录不代替本人 OAuth 授权和工具导入验收。首次检查记录见 [Actions 40175023639](https://github.com/lesanderst2of-hash/x-/actions/runs/40175023639)；其中原匿名探针未识别 Cloudflare 官方 discovery 路径，后续已修正判定，应以最新检查与真实客户端结果为准。

在 **ChatGPT Plugins → X 内容工作台** 核对 Server URL，使用检查报告中实际读取的完整 HTTPS `/mcp` 地址。当前服务器在初始化及工具列表阶段都要求认证，因此应选择 **OAuth**；不要选 “OAuth or no authentication” 混合模式，也不要用关闭 Access 的方式绕开认证。

完成本人 OAuth 登录后，在现有插件页面选择 **Refresh**，确认工具列表发生变化，再新开会话验收。无需重复新建同名插件。

预期基础工具为：`get_workbench_status`、`list_candidates`、`get_content_brief`、`find_drafts`、`get_draft_status`；具备写入权限时另有 `save_draft_revision`。公开发送另有三项可选工具，取决于实际发布开关、权限、请求表与后台消费者；ChatGPT 的“允许所有操作”设置不会代替这些后端条件。

## 3. 验收实际接入

在启用该插件的新会话中，先调用 `get_workbench_status`，再调用 `list_candidates`，参数 `limit=1`。必须展示真实响应；空资料与接口失败是不同结果。此步骤不新增素材、不保存、不送审、不排期、不发帖。

只读接入通过后，按用户的具体指令使用已有草稿流程。保存成功需读取原操作回执和对应版本；公开发送必须通过已有人工确认、排期与身份回执流程。连接验收不改变系统原来的暂停状态，不新建第二套发帖定时器。

## 根据报告定位问题

### 授权成功但工具仍为 0：无凭据分步诊断

`studio-connection-diagnostic.mjs` 默认关闭。只有经审查的临时部署同时提供严格小写 `CONTENT_MCP_DIAGNOSTIC_ENABLED=true`、精确 UTC 起止时间以及 `MCP_DIAGNOSTIC` 私有服务绑定时才记录。窗口最多 30 分钟，接收器总上限 64 条，不能通过重启、改时间或重复读取重开已封存窗口。未启用、缺配置、到期或接收器失败时不影响原鉴权与草稿操作。

辅助 Worker 使用 `wrangler.studio-diagnostic.example.jsonc`，无公开域名、预览、路由、日志、凭据或业务数据库连接。它单独持有 SQLite Durable Object，MCP Worker 只通过私有绑定发送 `stage/status/method/protocol` 四个固定枚举。未知字符串只归为 `other`，额外字段全部拒绝；不接收 Request、请求头、认证信息、账号标识、正文、工具参数、URL 或错误原文。测试中的 `tests/fixtures/studio-diagnostic-inspection.mjs` 只能用于本机验证存储清理，严禁进入任何部署包。

现有所有者通过同样的签名、身份、Origin 和读取能力校验后，可 `GET /connection-status` 查看重建的聚合白名单。该路径不访问业务数据库、不新增 MCP 工具、不记录自身；响应未知、超时或计数不一致时显示 unavailable。`initialize/ok` 与 `tools_list/ok` 仅表示服务端走到对应返回分支，不代表 ChatGPT 已接受目录，更不代表调用或保存成功。没有记录也需区分流量未到达、窗口或绑定未工作，不能直接判断为平台故障。

部署必须备份当前代码与配置、校验辅助资源的无公开入口和日志关闭、核对精确绑定及绝对时间，再在同一发布锁内切换。诊断完成或到期后恢复准确原 MCP 版本与配置；异常或切换结果未知时先读回，禁止盲重试或覆盖其他操作者版本。强制杀进程或网络中断下，绝对窗口仍停止收集，但版本恢复必须以实际读回为准。辅助资源不含业务资料；到期 alarm 清除当前聚合计数并保留封口标记，不宣称物理擦除平台历史备份。不得因此升级套餐或增加模型/API 预算。代码和本机测试不等于已启用这条诊断或已修复连接。

| 现象 | 下一步 |
| --- | --- |
| 没有部署令牌或 Cloudflare API 拒绝访问 | 在 GitHub 的既有 Secret 配置中更新获授权的部署令牌；不要扩大到无关账号，不在聊天中发送令牌 |
| 未找到已有 MCP Worker | 核对现有插件 Server URL 与真正的托管位置，再按 `CHATGPT_CONNECTOR.md` 准备部署；不能据此重复创建数据库 |
| Access 返回浏览器登录跳转 | 核对该独立应用是否启用了 Managed OAuth，以及允许的实际 ChatGPT 回调 |
| Worker resource、OAuth issuer 或 Access audience 不一致 | 对照实际部署修正对应配置，保留独立所有者应用与现有控制台保护 |
| 匿名检查通过但会话没有工具 | 完成本人 OAuth 授权、刷新插件目录并在新会话验证；匿名诊断不代替这一步 |
| 可以列工具但业务调用失败 | 核对实际工作台开关、专用 Hyperdrive、数据库角色和表结构；不要重建已存在的数据 |

官方依据：[OpenAI 连接与刷新](https://developers.openai.com/plugins/deploy/connect-chatgpt)、[OpenAI 自定义 MCP 认证模式](https://developers.openai.com/api/docs/guides/custom-mcp-server)、[Cloudflare Managed OAuth](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/managed-oauth/)。

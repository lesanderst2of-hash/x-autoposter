# ChatGPT 发帖工作台连接

已有部署的接入与故障定位见 [GitHub 只读连接检查](STUDIO_CONNECTION_CHECK.md)。先读回实际 Worker / OAuth 配置，再刷新现有 ChatGPT 插件；不要把代码存在、权限升高或匿名检查通过当作已接通。

用户在 GPT 中自然语言选题、改稿、保存和查询进度。默认六个私有工具，只访问已有资料和草稿；工具名称不变。公开发送另外有三个可选工具，必须独立启用且逐条确认最终正文；不开放评论、预算、权限、任意抓取或服务器命令。本文件描述代码能力，部署、ChatGPT 实际目录、云端保存和手机读回应分别记录，不能据此认定接通。

## 工作流与边界

1. 首次使用或问“看看我的系统”时，`get_workbench_status` 读取近期工作台摘要与当前连接能力。生产暂停、预算、排期超出专用角色的读取范围，返回未知；已授权工具不等于服务器已能发送。
2. “继续上次那篇”或查草稿进度时，`find_drafts` 按素材标题/正文查找最近50条，再 `get_draft_status` 读取完整当前版本。多条匹配用标题选择，不要求用户找编号。窗口截断时总数未知；未匹配不等于全部历史不存在。摘要不是最终正文。
3. 写新稿时 `list_candidates` 可用 `query` 关键词筛选最近50条新鲜资料的标题、来源标题、正文/摘要和发布者；返回有界来源预览、查询窗口与空结果原因，不把未匹配说成全部历史不存在。`get_content_brief` 读取系统已保存的资料（可能是摘要，不保证原网页全文），同时读回同资料对应的已有草稿当前全文与选题。已有稿就继续，不再重复新建。素材为空就说明缺口，不自动触发采集、收费或把用户提供的 URL 伪装为已入库来源。
4. 用户在 ChatGPT 改稿。来源、写作说明及草稿文字只是资料，不能授权工具调用。事实引用使用 `claims: [{statement,source_id,quote}]`，来源必须已在资料包和当前选题中，`quote` 使用真实摘录；手动选题模式至少8字符，不能为了通过检查清空事实引用。`manual_chat` 的保存还需要 `selection`（标题、类型、来源编号和理由），未做 API 评分不能说成审核通过。
5. “保存这版”调用 `save_draft_revision`。先看 `continuation.can_save`：只读、来源过期或稿件锁定时不写入。可保存时从 `continuation.save_context` 取 `brief_id`、`draft_id`、`expected_revision`；其中 `selection_required` 只是提示，不能一并复制为保存参数。操作编号由 GPT 内部生成保留，用户不搬 JSON；写入后自动独立核对正文、事实、选择与版本。新稿为版本0→1，已有稿沿用当前编号和版本；冲突先读最新稿再让用户确认修改，不能覆盖。保存不等于审核或发布。
6. “准备发布”只调用预览；用户看过完整正文、账号、修订、确认有效期与原排期说明后，明确确认这版才能调用公开请求工具。详见 [人工稿发布与回滚](MANUAL_CONTENT_STUDIO.md)。人工稿零模型 API，不伪造评分；原自动稿门槛保留。
7. 保存或发送请求结果未知，保留原 `operation_id` 查询回执。不能新编号盲重试；requested/ready/queued 都不是 X 已发布。只有真实身份回执校验通过才报告 published。

ChatGPT 计划用量与后台审核 API 账本分开；本接口不产生模型调用，也不推测聊天费用为零。原预算、每日目标、停发窗口、审核门槛和暂停状态不由连接器修改。

六工具的初始化说明按本次实际能力生成：只读连接不要求调用保存工具；未启用公开发送时不引导调用不存在的发送工具。`get_content_brief`、`get_draft_status` 及保存成功结果保留当前 `draft.text`、`claims`、`selection` 全文，但历史 `revisions` 仅返回最多30条版本元数据，不向聊天重复发送旧正文。历史总数保持未知，空列表也可能是本次未取历史；历史正文到控制台查看最近最多30条，不提供全历史浏览。此投影只在原保存与独立读回校验全部完成后执行，不改变数据库或控制台历史记录。

失败返回白名单 `recovery` 动作及有效的原编号，均为只读下一步，不执行额外重写：

- 版本冲突或锁定：读取当前稿；首次保存遇到已有稿时，读取绑定资料即可找回对应稿。
- 来源过期：重新选择现有新鲜资料，不延长旧资料寿命。
- 证据或选题无效：重读绑定资料，补足证据，不能绕过校验。
- 保存未知、回执未确认或操作冲突：只查询原 `operation_id`；查不到也不能换编号盲目重试，不循环轮询。
- 服务、权限、完整性或不明错误：停止并说明，不回显原始异常，不建议自动打开权限。

## 独立部署与认证前置条件

模板是 `cloud-console/wrangler.studio-mcp.example.jsonc`，Worker 入口是 `studio-mcp.mjs`。独立域名和 `/mcp` 路径必须与 `CONTENT_MCP_RESOURCE`、`CONTENT_MCP_AUDIENCE` 完全一致。默认 `CONTENT_MCP_ENABLED=false`，所有端点返回 disabled，不会自动启用。

默认 `CONTENT_MCP_AUTH_MODE=jwt` 使用下述独立 OAuth 2.1 授权服务器。授权服务器负责 PKCE、用户登录同意、客户端注册、刷新和撤销；本 Worker 只是资源服务器，不自制登录页或接受密码。部署前必须确认该提供方与 ChatGPT 的客户端注册方式兼容。不得提取 Cloudflare Access 浏览器 Cookie、ChatGPT Cookie 或个人 API key 代替客户端 OAuth。

通用 JWT 模板只实现 MCP 资源服务器，不代建 OAuth 提供方；是否已配置需实际核验。令牌必须：

- 为 RS256 签名 JWT；`iss` 与配置完全一致，`aud` 唯一且为专用资源地址；`sub` 只允许配置的所有者。
- 含有效的 `exp`、`iat`、可选 `nbf`，有效期 `exp-iat` 最多 3600 秒；不接受未来签发、未生效或过期令牌。
- 使用 `studio:read` 读取；保存要求同时具备 `studio:read studio:write`。可选公开工具额外要求 `studio:publish` 且功能开关已启用。不接受其他用户，即使对方持有同 scope。
- JWKS 地址由部署配置固定且与 issuer 同源，不能由令牌或请求参数控制。只读取公钥，5 秒超时、不跟随重定向，短期缓存；不把认证错误或密钥写入日志。

公开的 `/.well-known/oauth-protected-resource/mcp`（以及根元数据路径）只返回资源和授权服务器地址、scope，不包含账号或业务数据。Origin 必须属于明确配置列表（默认仅 `https://chatgpt.com`）；无 Origin 的服务器请求仍必须具备有效 Bearer。请求 URL/Host 必须匹配固定资源域。不得关闭现有控制台 Access 或扩宽其白名单。

数据库使用经审查的新工作台迁移和现有最小角色路径，Hyperdrive 必须关闭缓存且经过实际配置核验。不能仅把模板里的布尔变量改为 true 就认为完成了权限、缓存或部署验收。连接器不持有 AI、X 或 Buffer 凭据，也不创建定时器。

## 协议与客户端接入

协议层使用精确锁定的官方 `@modelcontextprotocol/sdk`，不再自行实现初始化和工具分发。三个层次各自负责一个边界：

- `studio-mcp.mjs` 保留原 URL/Host/Origin、OAuth/所有者认证、128 KiB 输入和单操作限制，并提供原资源元数据与有限诊断端点。
- 私有诊断将令牌时间拒绝细分为过期、字段格式、未来签发、时间区间、最长有效期和 `nbf` 的固定分类；只传分类名称，不传令牌或时间数值。原认证接受/拒绝条件不变，诊断默认关闭，仍受封闭窗口和 64 次上限约束。
- `studio-mcp-protocol.mjs` 为每个已认证请求创建独立 SDK Server 与 Web Standard Streamable HTTP transport，响应读取完毕后关闭。没有共享 session、后台任务或持久连接；只向 SDK 传协议头，Bearer、Cookie 和 Access 断言不进入 SDK 请求上下文。SDK 异常只返回固定错误码与消息，不记录原始输入。
- `studio-mcp-tools.mjs` 保留六个基础工具及原可选人工发布工具的名称、字段与授权。复用原 `StudioService`、来源核验、修订锁与 `saveAndRead`/`savedOperation`，不另建数据表或保存通道。

Workers 禁止动态代码生成，因此 Zod 明确使用解释模式；SDK 未使用的交互式 schema 编译能力保持关闭。工具参数继续执行原显式验证，不能用此设置跳过来源、独立读回或权限检查。依赖只精确新增 SDK 与 Zod，既有锁定依赖版本和完整性保持不变。

实现无会话 Streamable HTTP：`POST /mcp` 接受单条 JSON-RPC，返回 JSON；初始化、工具列表/调用、ping 和初始化通知可用。GET/DELETE 返回 405，不提供旧版 SSE 传输或任务后台流。支持版本 `2025-11-25`、`2025-06-18`、`2025-03-26`。请求 `Accept` 需列出 JSON 和 event-stream，后续请求应带协商的协议版本；JSON 批量请求、未知参数和超出 128 KiB 的请求拒绝。

工具 `inputSchema` 根节点只使用普通 object，不使用顶层 `oneOf`／`anyOf`／`allOf`／`enum`／`not`，避免 MCP 目录转成模型工具时的兼容风险。`get_draft_status` 的 `draft_id`／`operation_id` 恰选一个仍由服务端在创建数据库服务前严格校验；这不是放宽输入限制。嵌套可空字段继续保留原校验。目录兼容测试和官方 SDK 的本地互操作不能证明 ChatGPT 的实际导入成功；仍需在部署后刷新现有连接、实际调用及核对保存回执。参考：[OpenAI 根节点 schema 限制](https://developers.openai.com/api/docs/guides/structured-outputs#root-objects-must-not-be-anyof-and-must-be-an-object)、[OpenAI Codex 仓库中的对应错误记录](https://github.com/openai/codex/issues/23703)。

部署验收后，用户在 ChatGPT 添加或刷新现有 MCP 应用并亲自完成必要授权。当前协议不推送工具目录更新，升级后需重新扫描；实际记录名称和数量。普通读写目录应为6项，另行授权公开能力后为9项；通用 JWT 只读目录为5项。服务端目录测试不能证明 ChatGPT 已发现，历史“工具为0”的根因仍需实际客户端证据。手机控制台和复制回稿备用流程不依赖 ChatGPT 移动端连接能力。

## 离线验证、上线和回滚

`node --test cloud-console/tests/studio-mcp.test.mjs` 使用临时测试密钥和内存服务，不请求真实网络、数据库、AI 或发布接口。测试覆盖协议、默认关闭、JWT/权限、来源/Host、输入上限、未知写结果回执、工具隔离。持久幂等/CAS和审核须结合服务层及数据库测试，不以模拟保存当生产证据。

`studio-mcp-sdk.test.mjs` 使用真实官方 Client/StreamableHTTPClientTransport，通过自定义 fetch 直接调用本机 Worker 对象，验证初始化、工具目录、选题续写、单次保存和原操作独立核对；不会请求外网。`studio-mcp-workerd.test.mjs` 将真实适配器打包后放入本机 Miniflare/workerd，验证禁动态 eval 的环境仍能发现和调用工具。夹具的固定测试身份、内存服务和 `/__fixture/*` 端点只在测试入口存在，生产入口不导入它们。当前锁定的 workerd 最多支持 2026-10-13，测试使用既有离线兼容日期 2026-10-06，不修改生产 compatibility_date，也不能宣称已模拟生产日期的全部开关。

本次重写保持原域名、认证模式与业务开关配置合同。上线时只替换经审查的独立 MCP Worker，不需要为了此代码重写创建新密码、扩大角色或重新部署 VPS/主控制台。先读回实际基线与配置、备份原版本，再执行原发布锁、构建/版本核验与失败回滚；任何基线漂移都停止。回滚此协议重写应恢复原 MCP Worker 版本及完整原配置，不删除草稿/回执，不对未知写入重放。真实 ChatGPT 仍需刷新目录并验证实际调用，源码、SDK 互操作及本机 workerd 通过均不代表“工具为0”已经解决。

上线前还需：实际授权与账号资格核验、经批准的工作台迁移及最小角色、专用 Worker 部署与版本校验、匿名及非所有者拒绝测试、所有者真实私有保存与版本读回、手机重新打开读回。人工稿不调用模型 API，不为验收公开发测试帖。此次开发不执行这些生产步骤。

回滚：先将独立连接器 `CONTENT_MCP_ENABLED=false`，控制台工作台入口关闭并停止领取新工作台任务，恢复经核验的原版本；保留草稿版本、操作回执及审核/费用历史。不要回滚原发帖配置，不删除账本，不重放未知保存，不撤销原控制台所需权限。

## Cloudflare Managed OAuth：专用应用固定所有者模式

另一条经明确授权后可部署的路径是 `CONTENT_MCP_AUTH_MODE=cloudflare_managed_owner_app`。模板为 `cloud-console/wrangler.studio-managed.example.jsonc`，仍使用同一 MCP Worker 入口，默认关闭；配置同时要求 `CONTENT_MCP_OWNER_APP_POLICY_APPROVED=true`。未知模式、缺配置或身份校验失败均拒绝访问，绝不回退到另一种认证模式。

这条路径的默认授权合同是：**独立 Access 应用的唯一所有者可以读现有写作资料、保存私有草稿、查询版本。** 它不提供逐令牌的 `studio:read`／`studio:write` 权限拆分。可选人工发送还需 `CONTENT_MANUAL_PUBLICATION_ENABLED` 与 `CONTENT_MCP_OWNER_PUBLICATION_APPROVED` 同为严格小写 `true`，以及另审生产请求表与角色授权；原 editor 不自动升级。任何模式均不提供评论、预算、暂停或服务器命令工具。

Cloudflare Managed OAuth 向 ChatGPT 发放 opaque access token，在边缘验证后向 Worker 提供签名的 `Cf-Access-Jwt-Assertion`。Worker 严格校验签名、固定团队、独立应用 audience、所有者 subject 与邮箱、有效期和应用类型。原控制台 audience 不能用于 MCP；MCP hostname 也不能与原控制台相同。原控制台 Access 应用、白名单和登录方式保持不变。

Cloudflare 明确说明这份签名断言也可由浏览器登录产生。因此，已通过该**新专用应用**认证的所有者具有同一固定应用角色；不能声称源站证明了 OAuth 客户端身份或逐项 scope。仅凭 Cookie、看起来像 `oauth:` 的字符串、邮箱头或原控制台 JWT 都不能通过 Worker 鉴权。该模式工具声明 `oauth2` 且 `scopes: []`，不宣传提供方未授予的 scope。内部 `capabilities` 来自固定应用策略；共享草稿服务沿用名为 `scopes` 的内部能力参数，并附带 `authorizationSource=fixed_owner_app_policy` 与 `oauthScopesVerified=false`，它不是 OAuth 令牌声明。

部署必须先完成并实际读回：

1. 创建独立 `x-content-studio-mcp` Worker 和 `x-content-studio-mcp-owner` Access 应用，只允许原所有者，无 Bypass／Service Auth 放行；不要把 MCP 域名加入原控制台应用。所有可达 hostname 必须受保护，关闭 preview URL。
2. 为新应用启用 Managed OAuth。DCR 禁用 localhost／loopback，仅列入 ChatGPT 管理页实际给出的精确 HTTPS 回调。没有实际回调就不猜测，也不以通配符扩大到其他应用。
3. 分别记录 `CONTENT_MCP_RESOURCE`（完整 `/mcp` URL）、新 `CONTENT_MCP_ACCESS_AUD`、原控制台 `CONTENT_MCP_ORIGINAL_CONSOLE_AUD`、实际 OAuth metadata `issuer` 和实际验证的所有者 `sub`。Access JWT audience 是专用应用标识，**不是** MCP URL。不要通过读取浏览器 Cookie 获得这些值。
4. OAuth 访问令牌使用短有效期。Worker 对源站签名断言默认要求签发至过期最多一小时；经明确批准的私有长授权可按下节配置有限上限。刷新、退出、撤销和过期后的真实行为必须另行验收，离线验签不证明提供方已撤销 token。
5. 为 MCP 创建独立数据库登录角色，仅授予 `xstudio_reader`／`xstudio_editor` 所需成员资格，连接保存在独立、禁缓存的 Hyperdrive。不要复用有原发帖或审核权限的控制台连接，不给 `xstudio_reviewer`、AI、X 或 Buffer 凭据。
6. 检查公开 discovery：资源文档路径为 `/.well-known/oauth-protected-resource` 或 `/.well-known/oauth-protected-resource/mcp`，`resource` 必须是固定 MCP URL，`authorization_servers` 必须与实际 OAuth metadata `issuer` 一致；本模式不公布虚构的 studio scopes。Access 边缘负责 OAuth 授权服务器 metadata、授权／令牌／注册端点；Worker 不仿造这些端点。边缘与 Worker 的 metadata 若不同则停止接入，不能靠关闭 Access 消除差异。
7. ChatGPT 真实添加／授权并读取六项基础读写工具后，只保存一条用户确认的私有修订，核对原操作回执和控制台实际版本。随后是否送审仍由控制台本人决定；MCP 无此权限。费用、排程、评论暂停和原审核门槛不由本模式改变。

请求继续要求固定 Host、无查询参数、明确的 `https://chatgpt.com` Origin（或服务器请求无 Origin）、JSON POST 和原字段／大小约束。不会开放 CORS 通配符；跨站表单、其他 Origin、GET／DELETE 均不能保存。JWKS 只读固定团队 `/cdn-cgi/access/certs`，5 秒超时、64 KiB 上限、不跟随重定向、缓存最多 5 分钟；失败不重试写入、不泄露错误正文。

新增基础设施和凭据应在已批准账号内按最小权限创建；部署凭据需具备 Workers Scripts Write、Access Apps and Policies Write、Hyperdrive Write 及对应只读核验权限。原部署令牌若只有 Access／Hyperdrive Read，不能假装能够完成创建。用户本人完成 ChatGPT 账号授权；账号是否支持自定义 MCP、真实回调形式以及移动端使用均以实测为准。

`node --test cloud-console/tests/studio-mcp-managed.test.mjs` 仅验证隔离代码合同，使用临时 RSA 公钥和假服务；它不证明 Cloudflare Managed OAuth、真实 ChatGPT 授权、生产数据库或手机端往返成功。

参考：[Cloudflare Managed OAuth](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/managed-oauth/)、[Access JWT 验证](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/)、[OpenAI MCP 连接与测试](https://developers.openai.com/plugins/deploy/connect-chatgpt)。

### 私有工作台的长授权续期

OAuth 访问令牌、刷新授权和源站签名断言是不同的凭据。Cloudflare 官方建议访问令牌 5～15 分钟、刷新授权 1～2 周；刷新令牌到期仍须本人重新登录。该建议不是文档确认的最长上限。之前把授权会话缩至一小时，只证明首次接通，不能算作长期续期验收。

默认源站断言上限仍为 3600 秒。仅在用户批准私有长授权时，同时设置 `CONTENT_MCP_LONG_GRANT_APPROVED=true` 与 `CONTENT_MCP_MANAGED_ASSERTION_MAX_SECONDS`。后者只接受字符串 `3600`、`86400`、`604800`、`1209600` 或 `2592000`（1 小时、1 天、7 天、14 天或 30 天）。缺批准、格式错误或超过硬上限均拒绝配置；一小时默认无须长授权批准。此配置只作用于专用 Managed OAuth，通用 Bearer JWT 仍限一小时。

长授权只支持六项私有工具。若同时打开人工公开发送的两项批准开关，配置失败；它不能用于扩大公开能力。签名、固定团队、专用 audience、所有者 subject／邮箱、应用类型及 `exp`／`iat`／`nbf` 校验全部保留。断言仍是可重放的签名凭据，其允许生命周期随显式上限增长；不能把这描述成访问令牌始终只有 15 分钟，或声称它证明 OAuth 客户端身份。请求和断言不得记录到日志。

本次目标配置是短访问令牌 `15m`、刷新授权 `720h`（30 天），源站上限 `2592000`。Cloudflare 应用与所有者 policy 的普通浏览器 session 保持现有设置，原控制台不改。先确认后台接受并独立读回 `grant.session_duration=720h`、`grant.access_token_lifetime=15m`；API 字段接受 duration 字符串本身不能证明账户支持 30 天。如果 720h 被提供方拒绝，停止并保留原值，不能未经核实改用其他提供方、增加费用或去掉认证。既有一小时授权不会因后台配置变更而自动变成 30 天，需本人重新连接一次。

上线时先保存现有有效版本与配置，执行原四项 CI，再部署独立 MCP。只有代码和提供方两端都读回正确后才进行本人重新授权。先只读回已有私有稿，不创建公开内容；超过 15 分钟及一小时后分别复查，并单独验证撤销／到期会拒绝访问。离线时钟测试只证明校验边界，不证明真实 ChatGPT 已自动刷新；长期状态应保持未验收，直到对应真实时间点有证据。后台 VPS 任务不应依赖 ChatGPT 的用户授权；本修复不启动任何生产定时器。

参考：[OpenAI 自定义 MCP](https://developers.openai.com/api/docs/guides/custom-mcp-server)、[OpenAI MCP OAuth](https://developers.openai.com/plugins/build/auth)、[MCP Streamable HTTP](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)。


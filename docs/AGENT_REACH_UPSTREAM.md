# Agent Reach / X 后端核验记录

核验日期：2026-10-13。调查和开发均在独立目录进行。未访问生产数据库、
未读取已登录浏览器的 Cookie，未执行任何 X 账号写操作、Buffer 调用或 AI 推理。

## 核验的官方来源

| 项目 | 固定提交 / 版本 | 依据 |
| --- | --- | --- |
| Agent Reach | `94f06c1969dfc1834001269d79d3ad0972d9dee6` | [README](https://github.com/Panniantong/Agent-Reach/blob/94f06c1969dfc1834001269d79d3ad0972d9dee6/README.md)、[安装说明](https://github.com/Panniantong/Agent-Reach/blob/94f06c1969dfc1834001269d79d3ad0972d9dee6/docs/install.md)、[X 渠道](https://github.com/Panniantong/Agent-Reach/blob/94f06c1969dfc1834001269d79d3ad0972d9dee6/agent_reach/channels/twitter.py) |
| twitter-cli | `7c634e0d396b1e7af9f63315b414925fe4f29ae7`，源码包版本 `0.8.6` | [项目源码](https://github.com/public-clis/twitter-cli/tree/7c634e0d396b1e7af9f63315b414925fe4f29ae7)、[版本声明](https://github.com/public-clis/twitter-cli/blob/7c634e0d396b1e7af9f63315b414925fe4f29ae7/pyproject.toml) |
| OpenCLI | `0f8fd4470793e141e7df2146a2008dbbca830db8`，`1.8.8` | [官方 X 文档](https://github.com/jackwener/OpenCLI/blob/0f8fd4470793e141e7df2146a2008dbbca830db8/docs/adapters/browser/twitter.md) |
| Exa MCP | `e9c3b0126a3373eb1aeaca162e84d0791ff4c7f7`；实际公共服务 `3.4.2` | [官方服务文档](https://exa.ai/docs/get-started/exa-mcp)、[advanced 检索源码](https://github.com/exa-labs/exa-mcp-server/blob/e9c3b0126a3373eb1aeaca162e84d0791ff4c7f7/src/tools/webSearchAdvanced.ts) |
| bird 遗留后端 | npm `@steipete/bird` `0.8.0` | [npm 官方包页面](https://www.npmjs.com/package/@steipete/bird)；registry 官方 latest 元数据声明停止支持 |

Agent Reach 负责安装、配置、能力检查和选择后端，当前没有可供本项目直接调用的
稳定通用 X 搜索 API。实际采集调用的是具体上游读取后端。

## 真实命令和数据结构

经源码核验，twitter-cli 的命令是：

```text
twitter search QUERY -t Latest --max 10 --json
twitter user-posts HANDLE --max 10 --json
twitter tweet POST_ID --max 10 --json
```

这些仅是上游命令参考，本项目不直接运行原版 `twitter` 命令。真实 CLI JSON 是
`{ok:true,data:[...]}` 或原始数组；帖子字段含 `id`、`text`、
`author.{id,name,screenName}`、`createdAt/createdAtISO`、
`metrics.{likes,retweets,replies,quotes,views,bookmarks}` 和 `isRetweet/isPromoted`。
[序列化源码](https://github.com/public-clis/twitter-cli/blob/7c634e0d396b1e7af9f63315b414925fe4f29ae7/twitter_cli/serialization.py)
显示，上游模型把缺失互动值补为零，所以不能把该 CLI 输出的零默认值当成真实观测。
本适配器从原始 GraphQL 响应保留逐项缺失值 `null`，只保留实际带时区的发布时间。

## 为什么使用受限子进程

[上游认证源码](https://github.com/public-clis/twitter-cli/blob/7c634e0d396b1e7af9f63315b414925fe4f29ae7/twitter_cli/auth.py)
在显式凭据验证失败时会自动读取浏览器 Cookie；
[上游客户端源码](https://github.com/public-clis/twitter-cli/blob/7c634e0d396b1e7af9f63315b414925fe4f29ae7/twitter_cli/client.py)
会初始化 Chrome TLS 伪装和 ClientTransaction。为遵守本项目的认证和访问边界：

- 不导入 `twitter_cli.auth/client/cli`，不执行原版 CLI。
- 导入前校验六个纯模块的固定 SHA256；只使用 `graphql/constants/parser`
  及它们的纯数据模型，不调用动态 query-ID 扫描或升级功能。
- 使用普通 HTTPS、真实的 `XAutoposter-ReadOnly` User-Agent，禁代理继承、重定向、
  TLS 伪装、交易头生成和验证码处理。
- 凭据仅接受进程环境中的 `TWITTER_AUTH_TOKEN` 与 `TWITTER_CT0`，只发给 `x.com`。
  不接受浏览器 Cookie 自动读取，不接受网页中的命令。
- 只有 `SearchTimeline` 允许固定的只读 POST（上游检索确已迁至 POST）；
  `UserByScreenName`、`UserTweets`、`TweetResultByRestId` 仅允许 GET。
  不存在通用 GraphQL mutation 或账号写命令入口。
- 每次最多 20 条、一次时间线页面；每个子进程最多 3 个请求，整个 reader 实例
  最多 6 个请求。Unix 增加 CPU、文件描述符、文件大小和内存限制（Mac 不设置
  不可靠的地址空间限制）；各系统都有父进程时间和输出上限。
- 子进程不继承 OpenAI、Buffer、数据库、代理和其他认证环境变量。只使用固定程序
  路径、JSON stdin，不使用 shell。stdout/stderr 各有 2MB 上限，错误只返回固定码。
- 401/403、429、超时、接口变化或挑战直接停止，不尝试绕过或自动切换代理。

普通 HTTPS 是否可在用户授权的 X 登录态下读取，**尚未验证**。静态 query ID
也可能已失效；404 等必须显示不可用，由维护者重新核对后人工更新适配器。

## 实际安装验证

`pip install twitter-cli==0.8.6` 实际失败。官方 PyPI JSON 的 latest 是 `0.8.5`，
`https://pypi.org/pypi/twitter-cli/0.8.6/json` 返回 404。
因此 `requirements-x-reader.txt` 锁定上述官方 GitHub 提交归档，不能写一个不可安装的
PyPI 版本号。该归档已在专用临时虚拟环境实际成功构建安装，metadata 为 `0.8.6`，
六个纯模块 SHA256 与该提交官方原始源码完全一致。上游依赖可能包含认证或伪装库，
本适配器不会导入或调用它们；没有运行 Agent Reach 的整套系统安装器。

## 官方备选与实际联网结果

Agent Reach 的[故障排查](https://github.com/Panniantong/Agent-Reach/blob/94f06c1969dfc1834001269d79d3ad0972d9dee6/docs/troubleshooting.md)
提供 `mcporter call exa.web_search_exa query="site:x.com 搜索词" numResults=5` 备选。
但实际公共服务的 simple tool schema 已新增必填 `objective`，与仓库源码不完全一致。
本项目改用已真实读取 schema 的 `web_search_advanced_exa`，限制 X 域、结果数和正文长度，
关闭 summary/highlights，不允许付费 `agent_run`。没有写入用户的 mcporter 配置。

本次无登录诊断证据如下，失败也必须作为失败展示：

| 诊断 | 实际结果 | 是否取得可用原帖 |
| --- | --- | --- |
| Exa 公共 MCP `initialize` | HTTP 200，实际 `exa-search-server` 版本 `3.4.2` | 只证明服务可连接 |
| Exa `tools/list` | HTTP 200，读取实际 advanced 搜索 schema | 只证明工具契约可读取 |
| Exa 最多 3 条近期中文币圈检索 | HTTP 200，JSON 只有 requestId/searchTime，没有 results | 否，结构不完整 |
| Exa 最多 3 条不限日期 X 币圈检索 | HTTP 200，同样没有 results | 否，结构不完整 |
| 本项目隔离 adapter 的 Exa 备选检索 | 1 个真实 HTTP 请求，`index_status=invalid_response`，主状态 `missing_credentials` | 否，没有原帖或索引结果 |
| Jina browser 引擎读已知公开单帖 | HTTP 403 `AbuseAlleviationError`，公共 X 域匿名暂时封锁 | 否，已停止 |
| twitter-cli 有效账号只读检索 | 未提供授权登录态，没有执行 | 未验证 |

Exa 索引结果只有 `discoveries`，即使给出 `publishedDate` 或摘要，也不是完整 X 原帖，
不得伪造 `created_at`、作者身份、互动值或写作资格。未来若实际读到完整原帖、作者和
真实发布时间，再通过严格原帖转换和原有证据检查；此处不把 URL 索引当成热点。

OpenCLI 需要桌面 Chrome、Browser Bridge 和已授权的登录会话；本次未授权复用该会话，
也不能假设 GitHub Actions 有桌面浏览器。因此没有将它当成自动云端备用。
bird 官方 npm 包已明确 deprecated，`steipete/bird` 仓库访问 404，不建议新安装。

没有获得任何有效 X 登录态，不能声称真实 X 检索已通过；RSS 独立工作能力保留。
离线合成测试明确标为测试数据，不进入线上热点快照。

# 远程中文控制台

生产入口：**[打开远程中文控制台](https://your-subdomain.workers.dev)**。在 Cloudflare Access 页点击 **Cloudflare**，使用 `you@example.com` 的现有 Cloudflare 账号登录；当前采用 Cloudflare 身份提供商，不是邮箱验证码。

匿名拦截、所有者登录、真实生产读取和暂停/恢复均已实际验证。控制台显示生产数据库状态、独立审核通过的备选、已排期与已发布记录、完整正文、任务统计、AI 费用，以及与 Python 一致的今日/明日计划。费用按 UTC 日/月账本显示，计划使用上海时间；验证快照见 [云端部署记录](../docs/CLOUD_DEPLOYMENT.md)。

控制台可以暂停或恢复**原帖的新提交**。控制操作只更新发帖数据库记录，不调用 AI、Buffer 或 X 发布接口。已经排进 Buffer 的帖子仍会发送，需要在 Buffer 单独暂停队列。打开页面或查看内容不会触发生成或发帖。

## 已配置的服务

- Cloudflare 账号 `44ac2478ce27cab51a0ca088c4032d87` 已启用 Workers Free、Hyperdrive Free 与 Access Free，Workers 子域为 `lesanderst2of`。
- Access 应用覆盖控制台完整主机，只允许 `you@example.com`；没有额外放行或公开业务路径。服务端也验证所有者 JWT，公开登录壳不含生产数据。
- 私有仓库 `lesanderst2of-hash/x-` 已配置限定账号与权限的 `CLOUDFLARE_CONSOLE_TOKEN`。值不写进源码、日志、聊天或前端。
- 原有 `DATABASE_URL` 继续留在仓库 Secrets；专用运行角色的数据库连接已按授权传给 Hyperdrive，缓存已实际读回确认为关闭。连接串不写入 Worker 配置或部署工件，OpenAI 与 Buffer 凭据不迁移。

部署令牌的当前有效期以 Cloudflare 设置为准；历史令牌已更换，不应继续照抄旧到期时间。临时本机部署令牌由本人输入且不保存，不能假定下次仍可复用。令牌到期只影响后续部署维护，已经部署的控制台、服务器定时任务和 Buffer 排期独立运行；不要为此重新注册子域、初始化数据库或扩大权限。

## 查看与控制

- **运行概览**：读回数据库的新提交开关、帖子计数和费用；不要把“允许新提交”当作 Buffer 的实时队列状态。
- **备选与帖子**：`ready` 是独立审核通过的备选；`queued`、`published` 是生产账本与对账状态。提交或排期不能代替 X 原帖可见验证。
- **任务记录与计划**：查看真实运行统计及每日计划；当前每天 10 个随机时刻，两天不同且避开整点。质量、时效或容量不足时可以少发或零条。
- **华语热点**：旧热点页读取官方 X API 的 v1 快照；服务器当前使用的 Agent Reach v2 不能据此页面的“未启用”判定为采集断线，也不能把它冒充已经接入本页。任务完成不等同于原文或事实已通过核验。
- **暂停/恢复**：已完成真实暂停和恢复测试并核对 Supabase 事件，最终恢复为 `paused=0`。请求仍受 Origin、CSRF、任务锁和未确认提交检查；活跃任务时暂缓控制，提交结果未确认时拒绝恢复。

写请求始终不自动重发。结果未知时先手工核对；已确认 POST 成功但随后状态读取失败，会区分“操作已成功”与“刷新失败”。仅纯读的新连接或事务开始阶段遇到 `CONNECTION_CLOSED` 时可安全重连 1 次，不重试已执行的查询或写入；暂时读取失败可刷新核对。

## 后续部署维护

运行 **Actions → Remote Chinese console → Run workflow**。任务仅接受默认分支的手动触发，没有定时部署或来自 PR 的凭据入口。它检查锁定依赖与测试，核验 Access 和禁用缓存的 Hyperdrive，生成不含凭据的配置并部署 Worker；已有同名对象不符合要求就停止，不自动放宽权限。

`scripts/provision-access.mjs` 与 `scripts/provision-hyperdrive.mjs` 默认只核验，只有显式 `--apply` 才允许首次创建。Hyperdrive 的 `caching.disabled=true` 须通过 API 读回，环境变量不能代替它。预览网址关闭，生产业务数据禁止缓存。匿名验证严格检查三个受保护入口的 Access 登录跳转，最多 5 次、总计 30 秒，不跟随重定向或读取正文。

精确源码、CI、部署编号与真实验收结果保存在本机“部署准备”目录的独立 JSON 收据；[部署状态说明](../docs/CLOUD_DEPLOYMENT.md)记录稳定的使用入口与核心运行证据。

## 离线检查

使用 Node 24：

```sh
cd cloud-console
npm ci --no-audit --no-fund
npm test
WRANGLER_SEND_METRICS=false npm run build
```

测试中的邮箱、JWT、数据库与采样数据都是未签发的假夹具；测试不读真实凭据、不发帖、不连接生产数据库。排程测试将 JavaScript 的 7,686 个年度每日计划与 Python 基准逐一比较。依赖版本和下载完整性固定在 `package-lock.json`。

## 验证边界

真实验收与离线检查分开记录：匿名用户被 Access 拦截，所有者成功登录并读取生产内容，实际暂停和恢复都有数据库事件。Node、DOM 和排程夹具只验证程序行为，不证明真实登录、生产连接、内容合格率或实际发帖数量。控制按钮不会在页面打开时自动执行。

正式补队列已由服务器定时器负责；GitHub Actions 保留手动维护入口，不能再同时启动第二套正式发帖定时器。服务器任务和 Buffer 排期不依赖 Mac 开机。免费托管有使用额度，不等同于无限资源或可用性承诺。[Workers Free](https://developers.cloudflare.com/workers/platform/pricing/)、[Hyperdrive Free](https://developers.cloudflare.com/hyperdrive/platform/pricing/)、[Access 设置](https://developers.cloudflare.com/cloudflare-one/setup/)。

## 发帖与流量工作台

控制台保留发帖概览、帖子、运行、热点、流量和设置六个入口。宽屏使用侧栏，手机使用底部导航。评论审核页面、评论 API、草稿编辑入口及其静态资源已从源码移除；历史评论数据库、回执和备份不在本次删除范围内。原生引用帖仍由正常发帖流程负责。

`console-worker.mjs` 组合发帖控制台与流量分析；二者继续共用 Access 验证、Hyperdrive 和 `postgres` 依赖。移除评论模块不会删除这些共用能力。连接提示只说明当前页面读取状态，不能代替采集、生成或实际发帖的核验。请求结果不明时应先刷新读回，不自动重复写入。

源码变更仍需单独部署控制台后才会影响线上页面。离线测试不证明生产版本已更新。

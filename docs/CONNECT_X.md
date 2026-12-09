# Mac连接Buffer/X与固定连通性测试 · v1.6.0

用户Mac已完成以下固定连通性试验：Buffer报告sent、再次查询零创建，用户确认X可见。当前无需重连；继续真实新闻单条联调请使用test-news.command，见NEWS_LIVE_TEST.md。以下保留首次接入说明，全天自动发布关闭；工作环境没有你的Buffer Key，未直接操作真实账号。

## 1. 免费账号及官方授权

在Mac同一浏览器先登录要运营的X账号，再登录Buffer Free并验证邮箱。打开 https://account.buffer.com/channels → Connect a Channel → X，确认目标账号后完成官方OAuth授权。需要本人拥有的X账号，委托权限不适用于此连接。若已有其他频道，Free频道数量限制按账户页面检查，不为本测试开通付费计划。

在Buffer目标X频道Settings中设置Timezone为 `Asia/Shanghai`，或与你的 `config/settings.json` 中 `schedule.timezone` 一致。连接程序会检查时区、频道所属组织、X类型、是否断开/被锁；不自动修改其他频道或暂停/恢复队列。若队列暂停，先核对已有待发内容，再在Buffer人工处理；本程序不会顺带恢复其他帖子。

## 2. 最小权限API Key

打开 https://publish.buffer.com/settings/api → Personal Access → New Key。

- 名称：X Autoposter。
- 取消其他默认勾选，仅保留 `accountRead`、`postsRead`、`postsWrite`。分别用于账号/频道核对、查询帖子/队列、创建本次测试帖。
- 到期：可先选30天做设置，长期运行可选1年并记录到期日期；后续必须续期。
- Generate API Key → Copy key，复制完整token，不要手抄屏幕上的遮罩值。

API需要已验证邮箱；当前仅组织所有者可创建Key。Free仅1个Key且API包含在免费计划中；若已有可用Key，先核对上述权限并复用。重新生成会使旧Key失效，不要为获得第二个Key升级付费，也不要中断其他工具的Key。只通过本机终端隐藏输入，不粘贴到聊天、命令参数、网页控制台或代码。

## 3. 离线更新与连接

关闭旧Mac控制台终端；完整解压本版为独立 `x-autoposter-v1.6.0` 文件夹，不替换桌面原目录。双击新版 `connect-buffer.command`。它离线校验文件、备份代码与配置，更新 `~/Desktop/x-autoposter`，保留原OpenAI Key、reports账本、.venv以及v1.4起的预算/运营偏好。更新失败就停止，不接入账户。

程序在本机终端提示粘贴Buffer Key。粘贴时没有字符显示是正常的，回车后会列出已核验的X频道；输入对应数字再回车，即使只有一个账号也需选择。输出 `connected_readonly` 说明只读认证、频道校验与保存成功；仍没有发帖。

凭据仅原子保存在原项目 `.env`（Mac权限600）；不会加载OpenAI Key为环境变量、调用AI或修改AI费用账本。连接同时保存 `AUTOPOST_ENABLED=false`，不创建GitHub任务、不访问Supabase、不启用生产worker。两份本机凭据写入共用锁以保护原OpenAI Key。不要上传 `.env`。

Mac使用当前已启用的127.0.0.1 HTTPS系统代理，端口自动读取，不固定33210；代理只允许 `api.buffer.com:443`，TLS校验保留，明文CONNECT不带Key，不继承任意环境代理，失败不回退直连。GitHub Actions路径不读取Mac代理。没有通过浏览器模拟点击发帖。

## 4. 提交与核对一条

双击 `test-x.command`。固定正文为：

> 【发布链路测试】正在验证程序→Buffer→X的连接与发布流程。这是一条测试帖。正式内容将附来源，并区分事实与判断。

正文是无外部新闻事实的连通性说明，不调用AI；不会使用之前未完成审核的新闻草稿。程序通过官方GraphQL `createPost`、`customScheduled`、`automatic` 排期约2分钟后发布。排期不是精确可见时间保证。

测试前检查频道、时区、暂停状态、免费队列容量（默认10条）及API返回的当日发布上限。只预留并发送最多1个create请求。请求前把文字/频道/时间及sending状态持久化；同一组织+频道的固定测试ID跨运行保持一致。

首次已创建之后，无论尚在队列、已发布、错误、草稿或待批准，再次双击都查询原帖；不会因状态error自动再建。超时、连接中断、坏成功响应或本地落盘失败也只进行只读核对：精确匹配频道/正文/排期，唯一匹配才绑定ID。没有找到或多条匹配时继续停住，不能根据“暂时没找到”直接重发。不要删除/替换 `reports/buffer-live-test.db`、复制项目到另一台机器重复发测试，或直接调用create绕过账本。明确拒绝或调用前额度停止没有已接收副作用，排除问题后手动再执行可以进行一次新的尝试。

等待2–3分钟后到目标X账号核对；再双击测试入口读取Buffer状态。程序不自动刷新轮询，防止不必要请求。Buffer返回sent并有有效sentAt才标记其报告已发布；本程序不直接读取X API，无法单凭Buffer状态证明公开可见，也不会编造X帖子链接。

| 状态 | 意义与处理 |
|---|---|
| connected_readonly | 认证、频道和保存成功；没有发帖 |
| no_x_channel | Buffer认证成功但未找到X频道；先在Channels完成官方连接 |
| timezone_mismatch | Buffer时区与配置不一致；修改目标频道后重新连接 |
| scheduled / sending | Buffer接受排期/正在发送；等待后读取原帖 |
| sent | Buffer报告已发布；到X确认实际可见 |
| queue_paused | 频道暂停，未创建；核对旧队列后人工决定是否恢复 |
| queue_or_daily_limit | 队列/当日上限阻止创建；不要购买套餐或集中补发 |
| request_budget_or_lock_blocked | 滚动请求额度、冷却或并发锁阻止；等待后再只读核对 |
| delivery_unconfirmed | 副作用未确认；保留账本，下次只核对，不重发 |
| error / draft / needs_approval | 原帖尚未成功发布；查看Buffer原帖，不自动重建 |
| definitively_rejected | 远程明确拒绝；检查权限、连接与限额后手动处理 |
| connection_failed | 网络/权限/频道/本地错误；反馈安全报告，保留原文件 |

## 5. 反馈与范围

报告在原桌面项目 `reports/buffer-connection.json` 与 `reports/x-live-test.json`，均600权限，不含Key、远程错误正文或未审核草稿。反馈上传JSON；它含账号名称或ID，如公开转发可先自行遮盖。不要上传任意数据库或凭据文件。

此测试使用Buffer Free支持的API，不开通付费、不调用OpenAI、AI费用为0。通过测试并不证明15–20条/天真实合格供给、完整内容三阶段成本、Supabase权限、云端任务或无人值守运行。正式连续发布应在完整真实新闻审核、生产数据库、GitHub Secrets与云端预检完成后另行启用。

官方核实：2026-10-11；账户实际额度/权限以本次响应为准。

- X官方连接：https://support.buffer.com/articles/using-xtwitter-with-buffer-nA84XnWtuU
- PAT创建与权限：https://support.buffer.com/en-us/articles/how-to-create-your-buffer-api-key-ShIgYVwM6j
- Free/API额度：https://support.buffer.com/en-us/articles/what-is-buffers-api-GtIYIQilz5
- 排期接口：https://developers.buffer.com/examples/create-scheduled-post.html
- 字段/状态：https://developers.buffer.com/reference.html
- X自动化政策：https://help.x.com/en/rules-and-policies/x-automation

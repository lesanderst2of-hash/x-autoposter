# 只连接OpenAI API

你此前已在Mac完成只读认证和三阶段模拟生成；上传的 `ai-cost-test.json` 显示5条模拟草稿合格、3次生成请求、合计$0.048684。本工作环境没有你的API Key，无法直接操作Mac。已有本机密钥不需要重新填写；后续云端仍须配置GitHub Secret。下文接入步骤留给新安装或主动换Key时使用。脚本不会连接Buffer/X、读取新闻、修改发布开关、创建订阅或操作生产数据库。

## Mac最少步骤

1. 已有项目升级到v1.4.0，使用新包的 `update-mac.command` 保留旧Key/账本。新安装才需要执行以下接入步骤。升级方法见README。
2. 已有Python 3.11+时，先双击 `diagnose-ai.command` 检查网络，不用Key。Mac会使用已启用的127.0.0.1本机HTTPS代理端口；截图中的当前端口为33210，不写死在程序中。若代理软件关闭或端口改变，需要先核对其系统代理设置。
3. 网络请求收到响应后，双击 `connect-ai.command`。如果无法双击，进入项目目录运行 `bash connect-ai.command`。
4. 在终端提示处粘贴你自己的Platform API Key，按回车。输入不显示字符是正常行为；不要把密钥发到聊天、截图或填入网页控制台。
5. 看到“API认证与模型信息已核验，密钥已保存”表示只读接入成功。报告状态为 `connected_readonly`。这不证明Responses生成权限、余额或实际内容质量。

没有Key时，在自己的 [OpenAI Platform API Keys页面](https://platform.openai.com/api-keys) 创建项目API Key。此流程需要Models读取权限；后续生成测试需要Responses写入权限。页面中的权限名称可能变化，以当前项目设置为准。普通API使用按API账单计费；程序不会自动购买余额。

密钥保存为项目 `.env` 中的 `OPENAI_API_KEY`，Mac文件权限为600。该文件是本地权限受限的文本文件，已被Git忽略并排除在项目下载包之外。成功保存会保留其他环境配置；失败不会覆盖旧密钥。上线到GitHub后仍需将密钥放入GitHub Secrets，本机保存不会自动配置云端。

## 命令行等效入口

从项目根目录运行：

```bash
python3 -m xautoposter connect-ai
python3 -m xautoposter check-ai
```

不接受 `--key` 参数，也不接受管道输入；避免密钥进入进程参数、Shell历史或终端回显。只读核验向固定官方HTTPS地址请求所选模型信息，不请求生成。默认模型仍为 `gpt-6.1-sol`，不会在权限失败后换用其他模型。

如果终端已经设置 `OPENAI_API_KEY` 环境变量，主程序和 `check-ai` 会优先使用该环境变量。`connect-ai`核验刚输入的Key并保存；发现不同的环境变量时会提醒。请核对使用的是哪个项目Key，勿将其值发给协作者。

## 验证真正的生成

只读成功后，若愿意进行一次小额生成测试，显式运行：

```bash
python3 -m xautoposter check-ai --paid
```

这会先读取模型信息，再最多发送一次小型Responses请求。使用所选模型、Standard档位、Sol的low推理、严格JSON输出；总输出最多256token（包括推理），不输出新闻帖子、不发到X。成功状态为 `verified_inference`。

诊断账本为 `reports/ai-diagnostics.db`，限额取实际项目预算与每天0.02美元、每月0.10美元两者中较低值；超时保留费用预留，不自动重试。该限制是本地账本控制，不是Platform账户硬额度；删除或换用账本会丢失记录，也不约束其他程序。它与将来Supabase生产账本独立；项目4.50美元月预算不变，诊断另留至多0.10美元月预算。实际价格、税费及其他调用仍以Platform账单为准。

输出被截断或usage缺失时不声称推理通过；调用可能已经计费。请先看报告，避免连续重复测试。需要完整内容流程时，之后还要配置领域、合法来源和数据库，再运行付费 `run --dry-run`。

## 状态与排错

### Mac网络路径（v1.3.5）

实际截图已确认：直连 `api.openai.com:443` 的TCP连接超时；Mac的HTTP/HTTPS/SOCKS系统代理都启用，地址127.0.0.1、端口33210。旧程序强制直连，因此没有使用该系统代理。这个路径不匹配已修正；你的代理自身能否访问官方API、Key权限和余额仍待真实核验。

AI入口现在读取Mac已经启用的HTTPS代理字段，只接受字面地址127.0.0.1和合法HTTP端口。使用HTTP CONNECT到固定的 `api.openai.com:443`，随后按系统信任库验证HTTPS证书及域名，验证通过后才发送认证HTTP请求。CONNECT中没有API Key或Proxy-Authorization，不更换官方接口域名、不使用API中转站、不关闭证书校验、不自动回退直连。不可信代理或其安装的额外根证书仍需由你管理；这里使用标准TLS验证，没有宣称额外的证书固定能力。

默认自动读取当前端口；可以在项目目录明确指定本机端口，或单独对比直连：

```bash
python3 -m xautoposter diagnose-ai --proxy-port 33210
python3 -m xautoposter connect-ai --proxy-port 33210
python3 -m xautoposter check-ai --proxy-port 33210
python3 -m xautoposter diagnose-ai --direct
```

这些参数不包含Key。`--proxy-port`与`--direct`不能同时使用。后续显式 `check-ai --paid` 也使用相同路径，仍遵守小额账本与不重试规则。独立离线控制台/doctor不读取Mac代理配置；RSS、Buffer不使用这个OpenAI专用代理。GitHub Actions始终默认直连，而且拒绝显式本机代理端口，不会尝试访问你关机后的Mac。

终端显示的 `OpenAI网络：本机HTTP代理 127.0.0.1:33210` 表示本轮选择了该路径，不表示认证已成功。无密钥诊断的HTTP401只证明收到了响应；真实connect得到401则按认证错误排查。

| 新错误代码 | 下一步 |
|---|---|
| `proxy_unreachable` | 确认本机代理软件已启动，端口仍正确 |
| `proxy_tunnel_failed` | 本机代理不能建立官方API的HTTP CONNECT隧道；检查代理网络和协议支持 |
| `proxy_settings_invalid` | 核对HTTPS代理是127.0.0.1上的HTTP端口，拒绝远端地址、带认证地址、非法端口 |
| `proxy_detection_failed` | 可明确用 `--proxy-port 33210` 指定当前本机HTTP端口；不要填写订阅链接 |
| `proxy_cloud_not_allowed` | 云端使用直连，不指定Mac的本机端口 |

如果旧版只显示“连接或凭据保存失败”，这个提示不足以判断Key是否有效。v1.3.4改为显示错误代码、失败阶段、实际Python路径；认证通过但保存失败会分别记录，避免把本地保存错误当成认证错误。

先双击 `diagnose-ai.command`，或在项目目录运行：

```bash
python3 -m xautoposter diagnose-ai
```

此入口不需要Key、不读 `.env`、不发送Authorization、不调用生成或生产数据库。它检查项目目录写入，并向固定官方模型信息接口发送一次无密钥GET。使用与主程序相同的DNS、HTTPS和代理策略。`https_reachable` 表示收到了HTTPS响应；无密钥诊断收到401可能是正常现象，不证明Key有效、所选模型可用或账号具备服务访问条件。与实际 `connect-ai` 收到401的含义不同。

诊断结果写入 `reports/ai-network.json`。可发终端中的“状态、错误代码、失败阶段、HTTP状态”；无需发 `.env`。Python路径可能包含本机用户名，转发前可自行隐藏。报告不保存代理地址或环境变量的值。

| 错误代码 | 下一步 |
|---|---|
| `tls_certificate` | 核对当前Python根证书与系统时间。若使用python.org官方Mac安装包，运行当前Python版本自带的 `Install Certificates.command`；脚本只在确实找到匹配入口时显示路径，不自动安装或关闭校验 |
| `tls_handshake` | 核对网络及当前Python的TLS配置 |
| `dns_failed` / `dns_empty` | 核对系统DNS及网络连接 |
| `non_public_dns` | DNS返回私网、保留地址或Fake IP等非公网地址，程序已安全阻止；请让网络管理员核对正常DNS解析，不修改程序允许私网目标 |
| `network_timeout` / `connection_refused` | 核对网络、官方服务状态或防火墙；不会自动重发 |
| `invalid_json` | 可能收到网络登录页或异常响应，未确认认证；不显示响应正文 |
| `local_permission` | 把完整项目放入你可写的普通目录；不要用sudo运行或修改系统Python |
| `local_disk_full` | 释放本地磁盘空间或处理配额限制后再试 |
| `credential_file_error` | 检查本地凭据目标的类型、占用和目录权限；旧文件不会被主动覆盖 |

程序不会继承 `HTTPS_PROXY` 或 `ALL_PROXY` 环境变量。v1.3.5只支持上述Mac本机HTTP代理；远端组织代理、带代理认证地址、PAC自动脚本及纯SOCKS端口尚未支持。若官方接口返回服务访问限制，应按官方支持的地区与账号条件处理，不通过改变网络身份规避。

| 输出 | 含义与下一步 |
|---|---|
| `connected_readonly` | 输入的Key通过模型信息核验并已保存；实际推理未验证 |
| `verified_readonly` | 当前优先使用的Key通过只读核验；未检查实际生成/余额 |
| `verified_inference` | 小型Responses生成成功；不表示云端已部署 |
| 401 | 核对Key是否完整、已撤销或属于错误项目 |
| 403 | 核对项目/模型/Models读取权限及服务访问条件；不绕过限制 |
| 404 | 核对模型ID和项目访问权限；保留所选模型 |
| 429 | 可能是余额、额度或速率限制；在Platform查看原因，不自动加余额或重试 |
| 请求未获确认 | 核对网络/服务状态。不会自动重试付费请求 |
| `test_budget_blocked` | 本地诊断预算、冷却或锁已限制本次请求 |
| `inference_unconfirmed` | 输出截断、结构或计费信息不完整，可能已计费 |

失败报告只记录状态和安全提示，不包含Key、Authorization、账号资料或远程错误正文。可把错误状态发给我；无需发Key。Windows文件权限机制不同，目前本地凭据权限策略主要针对你的Mac；真实Mac启动和HTTPS连接仍需在你的机器核对。

网页控制台继续提供离线演练，不读取 `.env`，不展示真实API接入状态。点击“免费演练”仍使用虚构素材，不因保存Key而变成付费任务。

## 官方资料

- 认证与密钥：https://developers.openai.com/api/reference/overview
- 模型读取接口：https://developers.openai.com/api/reference/resources/models/methods/retrieve
- 所选模型与价格：https://developers.openai.com/api/docs/models/gpt-6.1-sol
- Responses与严格结构输出：https://developers.openai.com/api/docs/guides/structured-outputs
- Python官方Mac证书安装：https://docs.python.org/zh-cn/3.13/using/mac.html （使用与你实际安装的Python版本匹配的入口）

接口资料已核对，但本次未使用真实Key，所有接入测试为模拟HTTP或本地终端检查。没有宣称你的真实API已经连接成功。

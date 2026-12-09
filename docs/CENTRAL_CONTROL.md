# 中央控制台：实现与上线手册

本次改动按 [完整方案](CENTRAL_CONSOLE_PLAN.md) 实施，开发基线为 main `04dd3803f0e2fc71776da7edd4c68161967db7fd`。逐项证据和未完成的现场验收见 [49 项验收矩阵](CENTRAL_ACCEPTANCE.md)。本文描述候选实现及受控安装步骤，不能代替真实部署收据。

## 当前可运行的链路

```mermaid
flowchart LR
  A[所有者中央面板] --> B[持久命令和版本配置]
  B --> C[业务执行器]
  C --> D[TikHub 四平台有界采集]
  D --> E[原帖版本与热点归并]
  E --> F[固定证据包]
  F --> G[原生 Gemini 正文和标签]
  G --> H[独立模型审核]
  H --> I[所有者批准当前修订]
  I --> J[原有 ready 库存]
  J --> K[独立发布器和原随机排程]
  K --> L[Buffer 完整对账与回执]
  B --> M[独立管理代理]
  M --> N[受限 root 服务与备份管理]
```

浏览器只显示状态和创建命令，不执行采集或生成。三个后台 lane 分为 business、publisher、management；慢模型或采集不占用发布锁，关闭浏览器不取消后台规则。业务规划器每 15 秒检查有界库存，默认自动准备、人工批准，绝不自动制造人类批准。

中央面板是最高业务权限入口。reader、owner operator、worker、维护 proof reader 和凭据 manager 使用独立数据库权限。MCP 仍是可选私有草稿入口，无审核、发布、部署权限。操作记录、目标账号、修订号和配置版本均绑定到持久任务；202 只表示受理，最终结果由服务器执行和读回。

## 已实现的控制与真实性边界

- `/central` 有总览、热点、内容、排期、任务、系统管理六个工作区。总览轻量轮询，正文与媒体按需加载，断线保留旧数据但关闭写操作；90 秒没有有效观测显示过期。
- 全局与模块暂停、版本配置、日/月/单次预算、旧数据库发布暂停分别检查。配置保存后必须请求应用，服务器写入私有文件并读回后记录 applied；启用中央运行时还核对磁盘与数据库，漂移阻止新业务动作。 配置历史只追加，列表只按需加载版本信息，选中版本后读取完整快照并明确确认；恢复以新 CAS 版本保存为 pending，须另行应用。历史配置含当时的启用项和预算限额，界面先展示这些影响；恢复不回退费用账本、暂停规则、任务或发布历史。旧安装仅保留实际尚存的期望/生效快照，不补造缺失版本。
- TikHub 支持四平台搜索/热门及有界详情接口；知乎问题/回答/回答列表、B站 BV/aid 和按需字幕有单独契约。API 返回的缺失值保留为缺失；没有字幕文本时不会把简介称作字幕。供应商具体响应和价格仍需小样本实连确认。
- 原帖身份、正文修订、独立热度快照、游标和证据包可追踪。人工屏蔽、命名、归并、拆分保留；资料过期或被编辑会阻止旧稿批准/投递。
- Gemini 使用官方原生接口和服务器请求头凭据，正文、标签、精确引文分别校验。temperature 传递请求值；模型是否采纳取决于模型能力。未知模型或拒绝不会静默换模型重试。
- 模型审核为追加历史；最新同修订/策略结果决定能否批准，旧通过不能覆盖新失败。内容策略哈希包括模型、风格、长度、标签等；更改预算不撤销内容批准，更改内容策略需要重新审核。
- 图片使用真实文件完全解码、字节与像素哈希、私有本地资产、可选 R2 托管及 HTTP 实际读回。所有者须实际加载预览并确认当前哈希；optional 降级也建立新修订、重审并重新批准。历史引用素材不自动清理。
- 原有 `posts/topics`、唯一键、随机算法和 Buffer 历史仍为正式账本；不新建第二套发布历史。来源准备与正式发布解耦，缺稿允许少发。
- Buffer 新增提交、改期、撤回分别绑定任务、当前租约、操作证明与远端指纹。仅支持受验证的待发纯文/原生引用改期和单条撤回；修改正文、媒体、线程需退出旧排期并重新审核，不伪造编辑成功。
- 在途 HTTP 无法保证撤回；全局停止不等于远端既有队列已暂停。结果未知进入 uncertain，保留预算，不盲目重投或重复付费。

## 当前尚不能当作生产验收的事项

本候选默认关闭。代码和离线测试不能证明 TikHub/Gemini 账号、计费、模型、Buffer 权限、媒体 URL 或服务器已经接通。未提供或未验证的密钥不视为可用；不向聊天发送密钥，不用生产库做恢复测试。

首次安装仍需受控交接。版本模块已有短期预检、精确 main SHA、四项真实 CI、暂停与回退读回、一次性执行回执，且已接入固定受管 launcher、独立 root manager 和真实数据库/文件/systemd 观察器；具体路径及安装顺序见 [受控部署运行入口](CENTRAL_RELEASE_RUNTIME.md)。现场兼容性尚未验收；初装策略保持关闭，不能把可安装代码写成自动部署已经启用。保护变更必须人工检查，不绕过既有部署锁、CI、预算或 protected-change 规则。代码回退不恢复数据库、不恢复旧 timer、不自动恢复发布。 配置历史恢复与代码回退分开：数据库历史、操作者、不可变操作回执及请求哈希必须匹配，损坏或未知快照拒绝恢复。文件替换后数据库 applied 写回失败仍关闭新动作，不能假装应用成功，也不自动用旧快照覆盖并发产生的新配置。

隔离持久 SQLite 基准已记录 1 万条历史任务、200 个正式样本/指标，包含慢任务存在时的实际控制读、暂停受理与领取；这是本地存储基线，不能外推为线上 API 或浏览器性能。图片 R2、真实移动端、生产压力/延迟 P50/P95、实际重启与故障恢复、首批自然运行窗口均需现场记录。旧 ChatGPT 工作台 30 天 OAuth 续期不再是中央控制台主链前提。

## 数据库安装顺序与身份

不在应用启动时执行生产 DDL。获得本次具体安装授权后，在备份和预检通过的单写窗口，由安装身份显式执行：

1. 保留既有 `xautoposter` 核心表与 `xstudio` 工作台 schema；检查其安装版本。
2. `sql/central-control-install.sql`：控制、配置、任务、操作、审计、预算、批准证明。
3. `sql/central-content-install.sql`：原帖、快照、主题、证据、内容元数据、追加审核与媒体引用；复用既有工作台稿件。
4. `sql/central-manager-install.sql`：只读维护证明角色。
5. `sql/central-credentials-install.sql`：仅凭据专用角色可读的密文信箱。
6. `sql/central-release-install.sql`：独立只读观察角色和不可重置的发布交接 UUID/epoch。

SQLite portable schema 只用于隔离夹具。安装脚本使用事务与安装锁，强制 RLS，清理对应应用角色的表/列历史权限；不创建 LOGIN、不设密码、不授成员、不创建 API key、不启用服务。不要把这些脚本当作任意旧实验 schema 的自动迁移；检查列与约束后再执行。

| 身份 | 允许 | 必须禁止 |
| --- | --- | --- |
| xcontrol_reader | 脱敏状态、内容与任务结果读取 | 任务租约、密文 envelope、写入 |
| xcontrol_operator | 所有者期望规则、配置、业务命令、不可变批准与加密信箱写入 | 伪造 worker 执行结果、直接插正式 ready 帖、读信箱密文 |
| xcontrol_worker | 领取/续约/完成任务、受限 planner、业务内容与原发布账本 | 修改期望规则、伪造 owner 管理命令或批准、读密文 |
| xcontrol_manager | 仅维护类 task/op/audit 原始证明 SELECT | 普通业务内容、写表、读取凭据密文 |
| xcontrol_credential_manager | 仅凭据 task/op 与专用密文信箱 SELECT | 所有业务写入与普通 worker/operator 成员资格 |

独立 LOGIN 的首次加密交付见 [初始化工具](../deploy/central-bootstrap/README.md)：密码由数据库内随机生成，仅 SCRAM verifier 进入角色 DDL、仅 OpenPGP 密文离开数据库，root 接收器写入新的私有暂存片段并明确不自动启用。先以独立只读备份身份完成完整备份和隔离恢复，再安装业务 schema/LOGIN。

NOLOGIN 角色与真正连接 LOGIN 分离。运行 LOGIN 必须 NOINHERIT、非管理员、无 BYPASSRLS/建库/建角色等权限；维护与凭据各用独立单一用途 LOGIN。worker 校验真实 `session_user`，不能用管理员连接后 SET ROLE 冒充受限身份。

控制台沿用既有 Access 所有者认证、同源/CSRF/CSP、无共享缓存。Hyperdrive 必须真正禁用查询缓存；不能只设置一个声称已禁用的变量。

## 服务与固定路径

新 unit：`x-central-worker.service`、`x-central-publisher.service`、`x-central-control-agent.service`、`x-central-manager.service`。前三个为非 root；独立 root manager 只接受固定本机 socket、固定服务和固定文件操作，并从自己的只读连接重新读取不可变 owner 证明。仅拥有 worker UID 不能凭空控制服务。

非 root 三个 lane 通过 root 所有的固定 launcher 解析 `/opt/xautoposter-deploy/current`，核对本次 SHA、完整源清单和自己的虚拟环境；business/publisher 持有原共享发布锁，management 按 tick 重新解析版本且不持部署锁。root manager 使用独立固定 app/venv，不随 current 被替换。具体文件和 systemd 策略见 [受控部署运行入口](CENTRAL_RELEASE_RUNTIME.md)，禁止猜测路径或启动旧 `/opt/xautoposter` 模板代码。root manager 不执行候选程序作为任意 shell。

- 业务状态：`/var/lib/xautoposter`；配置 `config/settings.json`、`config/central.json`；图片 `media/`。
- root 管理收据与备份：`/var/lib/x-central-manager`，root 0700。
- root 凭据收据：`/var/lib/xautoposter-manager/credential-receipts`，root 0700；祖先不得由 worker 写入。
- Unix socket：`/run/x-central-manager/control.sock`；受限允许 UID 和组，不对公网暴露。
- 新业务运行环境：`/etc/xautoposter/central-runtime.env`，root 0600，仅含受限 worker LOGIN、Buffer 目标/凭据及中央运行开关；禁止整份复制旧 runtime.env，禁止携带原管理员 DATABASE_URL、operator/manager 登录或旧 OpenAI 凭据。旧 `/etc/xautoposter/runtime.env` 只留给已停用的旧入口；provider overlay `central-provider.env` 必须先创建为空的 root 0600 文件，再作为必需的最后一项加载；不能设为 optional，避免文件丢失时旧 key 回生。文件保持 root 0600；撤销写空值覆盖旧环境，防止旧凭据回生。
- 独立 root 环境：`/etc/xautoposter/manager.env`，root 0600，绝不复用包含所有业务密钥的 runtime.env。

新 unit 不自动打开 `CENTRAL_CONTROL_ENABLED`、`CENTRAL_JOBS_ENABLED` 或 `AUTOPOST_ENABLED`。初装默认全局/发布暂停、预算零、平台与模型关闭。约 1GB 主机先保持单业务执行器，发布器与管理代理独立；先测内存与队列再增加并发，不因界面卡顿扩预算。

## 凭据安全通道

浏览器以 RSA-OAEP SHA256 + AES256-GCM 混合加密，只提交密文和不可变请求上下文。Worker、普通业务任务、日志、审计不能读取明文；已有 key 永不回显。公钥发布不代表 manager 在线。

独立 root manager 使用固定 root 私钥与只读凭据连接，自行读回请求、最新同供应商请求、有效期、当前租约和取消状态。过期/旧撤销不会撤掉较新 key。默认没有授权 verifier 时，仅返回 pending_verification，不解密、不探测、不替换旧 key。

元数据探测需要单独明确授权；可能收费的探测也不能假定免费。元数据认证仅说明此请求认证，不证明推理、图片模型权限、余额或费用。更换后必须实际读回对应服务的新环境；失败恢复旧文件并核对，恢复不明保持 uncertain。撤销只停止并确认本机相关业务，不销毁供应商账户中的 key。

## 离线复现与检查

```sh
python -m pip install -r requirements-dev.txt
python -m ruff check xautoposter scripts tests
python scripts/validate_project.py
python -m unittest discover -s tests -v
python -m xautoposter demo
cd cloud-console
npm ci --no-audit --no-fund
npm test
npm run build
```

原生 PostgreSQL 使用既有 CI 的一次性 loopback PostgreSQL 16，不得替换为生产 URL。它检查真实受限 LOGIN、RLS、列权限、planner→采集→生成→owner 批准→随机 Buffer 离线传输，以及隔离恢复。没有 PostgreSQL 的机器明确跳过，不能称通过。

显式 SQLite 夹具：

```sh
python -m xautoposter.central_worker status --local-db /tmp/x-central-fixture.sqlite --initialize-local
python -m xautoposter.central_worker tick --local-db /tmp/x-central-fixture.sqlite
```

`--local-db` 忽略生产数据库与供应商环境，不会构造真实 Buffer 客户端。默认不执行付费业务；生产执行须两个中央开关、受限 LOGIN 和已应用配置同时满足。

macOS 的安全路径测试若系统临时目录经过符号链接，应使用真实的私有 TMPDIR，不降低符号链接防护。所有日志和截图只存放开发工作区，不打包运行时数据库、密钥、原帖缓存。

## 受控上线与验收顺序

以下为待授权执行清单，不是本批已完成的生产操作。

1. 精确核对 PR head、main、四项 CI 的实际运行步骤；零步骤/额度拦截/取消不通过。审核最终 diff、依赖、SQL 与 49 项矩阵。
2. 只读刷新生产版本、有效配置哈希、暂停、原 timer/所有手动发布入口、在途与 uncertain、本地 next due、Buffer 完整远端队列。停止新动作、保存 root 私有备份与回退点，做隔离恢复验证。
3. 准备独立 LOGIN 与安全环境、root 私钥/公钥、必要存储；保留现有历史。显式安装 SQL，实际用各身份读写验证最小权限。
4. 安装候选代码、固定 launcher、unit 与控制台。先启动管理与只读状态，确认控制台、服务器、root bridge、数据库、配置读回和过期状态；原 timer 保持关闭。
5. 以暂停、零预算、关闭模型验证所有发布入口 fail-closed；数据库故障与心跳过期不得显示绿灯。验证 emergency stop 不受慢任务阻塞。
6. 经明确限额许可后，用安全通道接入 TikHub/Gemini，四平台各小样本验证字段和端点；对一次生成、审核、图片分别记录实际用量、未知费用与预算扣账。
7. 先纯文字私有试运行，人工看证据与批准，不公开发送。通过后再取得具体的首次 Buffer 投递范围许可，确认唯一 publisher、目标账号与配置后开启指定范围。
8. 实际验证 Buffer 接受、完整对账、平台状态及原帖可见性；只读对账可以在暂停时继续。演练未知回执、重启、撤回/改期和恢复，保留真实收据。
9. 记录约定样本规模下的页面和 API P50/P95、内存、数据库查询量、队列年龄和失败原因。慢采集不得堵住总览、暂停按钮或已批准库存交付。
10. 逐项填写现场验收与未通过项，只有实际读回才能恢复对应能力。回滚先暂停、核对在途，再切代码；不清账本、不自动开旧 timer。

## 已知线上快照

2026-10-26 22:39（上海）的只读收据：release `d8343ca9f5876dca53348d6446df0d0af2477607`；配置 SHA256 `bd7ff159f008af3270f70c4a30f38fc204c7022886290a4d3e243d93b5304132`；原 timer 关闭；AUTOPOST_ENABLED=false、数据库 paused=1；published 74、expired 8，没有本地 ready/queued/sending/uncertain。Buffer 远端未请求，新 xcontrol 未安装，TikHub/Gemini 运行时凭据未配置。此快照会过期，安装前必须重查。

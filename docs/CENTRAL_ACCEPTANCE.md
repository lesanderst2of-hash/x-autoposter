# 中央控制台逐项验收矩阵

> 当前主流程已切换为 GitHub 发帖箱，优先遵循 [方案 1.4–1.7](CENTRAL_CONSOLE_PLAN.md#14-新方向的优先级与迁移边界)。原 D/G 项保留作历史兼容能力清单，不再作为本轮收稿发布链路必须接入 TikHub/Gemini 的依据。下列 PB 项是新方向必须逐条验收的追加门槛，不能被旧离线数量覆盖。

| 编号 | 新方向实现与证据位置 | 本轮状态与现场要求 |
| --- | --- | --- |
| PB01 | `github_postbox.py`、新发帖箱安装 SQL：固定仓库/分支，同一 commit/tree 文件快照 | 代码待最终集成；GitHub 真实身份、权限及首个提交快照待实连，浏览器不能换账号/仓库。 |
| PB02 | `central_config.py` / `central-config.mjs`：默认关闭、布尔/间隔/280 长度边界、旧供应商互斥 | 定向 Python/Node 离线回归；旧 rawJSON/hash 历史兼容已覆盖；生产 applied 与磁盘读回待验证。 |
| PB03 | `central-workflow-service.mjs`：三个任务严格载荷、当前配置版本、单次尝试、持久 owner 操作账本 | SQL 记录器与 owner/CSRF 路由离线覆盖；真实 LOGIN/RLS/并发须最终 NativePG 及现场验证。 |
| PB04 | `central_postbox_items` 不可变修订、latest 列表、按需原文详情、core_post_id 关联 | 离线列表/详情覆盖；真实重复同步、同修订篡改、旧远端稿新修订冲突待整合及实连。 |
| PB05 | `assets/central.*` 五工作区，移除旧采集/模型/凭据表单，保留中央运行、排期、配置历史与备份 | 真实 DOM 离线覆盖原文惰性读取、HTML 惰性文本、丢响应不重发、断线/过期禁用、注销清除；线上设备/Access 待验收。 |
| PB06 | 原始 alt_text、像素资产、hosting_state/hosted_json、同源签名 URL、安全 DTO；仅 verified 托管及预览实际 load 后人工接受 | 离线验证同源/外域过滤和加载失败；pending 图片网关、真实媒体 bytes 与私有交付须实连，不以图片元数据冒充已看图。 |
| PB07 | `central_postbox_sync` 实际状态/计数/源提交/错误，postbox 独立模块和开关 | UI/API 离线覆盖真实失败与无记录；正式新鲜心跳、暂停后无新对外动作、恢复和重启待现场。 |
| PB08 | 原 `posts`/随机算法/Buffer 投递/远端指纹管理；接受仅进库存 | UI 保留 fixed/random_daily 与原 seed、已提交修订无覆盖；原流程整合、Buffer 真实核对与单帖投递须授权验收。 |
| PB09 | `central_postbox_cleanup` 独立状态及源提交冲突保护 | UI/API 显示各清理状态；独立 root broker 校验真实 Git blobs 与官方 Buffer 回执、两阶段 root journal/CAS、未知只读核对；离线及真实受限 LOGIN/共享 90 请求竞争已覆盖。真实 root 文件、凭据及成功清理仍待现场授权验收。原 core 表 RLS 保持既有状态，manager 的实际数据库边界是指定列只读，已发布范围由固定 root 程序再核验，不能把新增 policy 当成已启用的行隔离。 |

本轮定向离线测试只说明代码行为：Node `central-ui.test.mjs`、`central-service.test.mjs`、`central-console.test.mjs`，以及 Python `test_central_config`。最终数量和同一候选完整 CI 以主代理运行回执为准；未执行任何真实 GitHub 删除、Buffer 发帖、供应商付费调用或生产切换。

核对日期：2026-10-27。依据 [完整方案第 19 节](CENTRAL_CONSOLE_PLAN.md#19-验收清单) 的 49 条验收项；这是当前开发分支的代码及证据清单，不是生产验收通过证明。`CENTRAL_CONTROL.md` 的 M0 线上读回是历史快照，其早期 M1 范围说明不能代表此后新增功能。

状态含义：**代码/离线**＝已有实现与可重复夹具；**待 NativePG CI**＝仍须同一候选提交的 PostgreSQL 16 原生角色、RLS、并发及跨平台 CI 实际步骤；**待实连/部署**＝供应商、线上配置、服务或设备尚未真实验收；**尚未实现**＝列明的具体能力仍缺。状态可以并存，任何一项离线通过均不自动变为线上通过。

本次独立复测 `test_tikhub`、`test_topics`、`test_gemini`、`test_content_media`、`test_central_media_delivery`、`test_central_remote`、`test_central_content_media` 共 **169 项通过**，全部使用隔离数据或注入传输，无真实爬虫、付费模型、Buffer 写入或生产变更。下表其他测试名用于定位证据，是否通过以最终候选提交的实际运行记录为准；不据此声称完整测试集或远端 CI 已通过。

| 编号 | 当前实现与证据位置 | 当前验收状态与仍需完成的检查 |
| --- | --- | --- |
| C01 | `central_control.MODULES`、`central_observability.py`；`test_central_control` 模块目录测试 | 代码/离线；静态登记和未知状态已覆盖，新增模块须同步登记；待真实全模块盘点。 |
| C02 | `central-console.mjs`、`central-service.mjs`、安装 SQL；`central-console.test.mjs`、`test_central_*_postgres` | 代码/离线；待 NativePG CI 和真实 Access/reader/operator/worker 身份分别验证。 |
| C03 | `central_control.py`、`central_observability.py`、`assets/central.js`；状态/读回测试 | 代码/离线；受理、观测、外部状态分开；待实连，当前供应商未验证不能显示已接通。 |
| C04 | 心跳新鲜度及过期处理；`test_central_control`、`central-ui.test.mjs` | 代码/离线；待线上断线、时钟偏差与进程退出演练。 |
| C05 | 增量事件游标、操作回执及界面状态版本；`test_central_control`、`central-ui.test.mjs` | 代码/离线；待 NativePG CI、断网恢复和跨设备连续读取。 |
| C06 | 控制写入直达、`side_effect_guard`、`central_runtime.py`；`test_central_submission`、`test_central_workflow` | 代码/离线；停机阻止新动作，不能召回已发 HTTP；待所有真实入口验证。 |
| C07 | 持久控制表、发布/回滚保留暂停；`test_central_control`、`test_central_release` | 代码/离线；待 NativePG CI、真实重启/部署/回滚读回。 |
| C08 | 持久任务、独立 service、DB 不可用关闭新副作用；`test_central_worker`、`test_central_submission` | 代码/离线；待部署及关浏览器、数据库失联演练。 |
| C09 | 中央运营任务、内容/配置/维护界面；`central-ui.test.mjs`、`test_central_workflow` | 代码/离线；不支持能力会拒绝；远端正文/媒体改期尚未实现，真实端到端运营待验收。 |
| C10 | operations/audit/task 元组、版本和结果；`test_central_control`、`test_central_remote` | 代码/离线；待 NativePG CI、真实写入超时后按操作号核对。 |
| C11 | 认证清除私有状态、诊断及 release preflight；`central-console.test.mjs`、`test_central_release` | 代码/离线；待真实登录/控制 API/数据库链路及上线恢复路径验收。 |
| D01 | `tikhub.py` 四平台发现/详情；`test_tikhub` 46 项 | 代码/离线；知乎问题/回答/回答列表、B站 BV/aid 已有契约；官方示例 data:null，四平台仍待授权小样本实连。 |
| D02 | 有界 calls/pages、指纹游标、会话与过期；`tikhub.py`、`central_content` cursor、`test_tikhub` | 代码/离线；缺分页状态拒绝续页；待重启后真实会话有效性和重复付费检查。 |
| D03 | 平台独立任务、business/publisher lane；`central_worker.py`、`test_central_control`、`test_central_workflow` | 代码/离线；待独立服务与数据库连接部署，真实慢采集时仍能发布的压力验收。 |
| D04 | 顶层/业务错误和未知费用保留；`tikhub.py`、`CallBudget`、`test_tikhub` | 代码/离线；待供应商计费账单核对，未知费用不按免费处理。 |
| D05 | SocialPost、不可变来源 revision；`test_tikhub`、`test_central_content` | 代码/离线；缺作者/时间/正文保留缺失；待原帖与供应商字段逐项实连比对。 |
| D06 | `topics.py` 事件归并、来源关系/人工分合；`test_topics`、`central_workflow.topic_action` | 代码/离线；转载不自动等于独立证明；待真实跨平台样本和误合并/漏合并评估。 |
| D07 | 平台内归一化、metric snapshots、双观测增长；`test_topics`、`test_central_content` | 代码/离线；待真实采样间隔、缺失指标与平台变化评估。 |
| D08 | batch 输入/输出/重复/拒绝/停止原因、任务回执；`test_tikhub`、`central_workflow.collect` | 代码/离线；待真实任务各阶段数量读回，长期统计及过滤原因覆盖继续核验。 |
| G01 | 原生 `gemini.py` 与独立费用预留；`test_gemini` 26 项 | 代码/离线；模型/价格由配置提供；待有效运行时密钥、账号模型能力与用量实连。 |
| G02 | 标签独立组装、加权长度、当前策略校验；`test_gemini`、`test_central_content_media` | 代码/离线；待目标账号订阅能力及 Buffer/X 接受长度验证。 |
| G03 | 冻结证据、精确引文、指令/资料分隔、独立审核；`test_gemini`、`test_central_content` | 代码/离线；不将模型审核等同事实证明；待真实内容回放及人工事实质量评估。 |
| G04 | 修订/媒体绑定失效、最新审核 ordinal、中央策略哈希；`test_central_content_media` 17 项 | 代码/离线；标签/审核模型变更阻旧审核及库存；预算变化不撤销内容批准；待 NativePG CI。 |
| G05 | operation 幂等、task 费用操作号及不可重复预留；`test_central_control`、`test_central_workflow` | 代码/离线；重新生成须新操作，结果未知不自动重付；待真实多标签页连点验收。 |
| G06 | 单次请求、未知 usage/超时费用保留；`test_gemini`、`test_central_workflow` | 代码/离线；待供应商真实限流/延迟、usage 与账单对照。 |
| G07 | Pillow 全像素解码/尺寸/格式/双哈希、实际预览加载后 owner 确认；`test_content_media`、`central-ui.test.mjs` | 代码/离线；图文语义由明确人类确认承诺，未实现自动视觉事实鉴定；待真实设备看图验证。 |
| G08 | none/optional/required 与显式新修订降级；`test_content_media`、`test_central_content_media` | 代码/离线；降级需重审/重新批准，依赖图片正文被拒绝；待实际生图失败链路。 |
| G09 | 本地真实 bytes、托管 GET 读回、排期后有效期、历史 asset_refs；媒体交付及集成测试 | 代码/离线；R2 未 provision、托管默认关闭；待真实 URL 到 Buffer 读取及过期验证。 |
| P01 | 复用 `scheduling.py`/原 Pipeline 库存入口；`test_random_schedule`、`test_central_workflow` | 代码/离线；待最终候选完整随机回归和生产有效配置等价读回。 |
| P02 | DB due_at、Buffer 完整快照/分页、界面下条状态；`test_system` 分页测试、`central-workflow-service.mjs` | 代码/离线；当前未真实读取 Buffer 队列，不能从本地记录推断远端为空。 |
| P03 | 原随机槽位/过期/库存不足规则；`test_random_schedule`、`test_system`、`test_central_workflow` | 代码/离线；待空库存、静默窗口及跨日自然运行样本。 |
| P04 | DB claim/锁、投递意图和独立 publisher lane；`test_system`、`test_quote_delivery` | 代码/离线；待 NativePG CI 并发和真实重启，不保证供应商提供原子 exactly-once。 |
| P05 | sending/uncertain、完整远端核对、持久 started/receipt；`test_quote_delivery`、`test_central_remote` | 代码/离线；待真实响应丢失/本地写回失败演练，不自动重投未知意图。 |
| P06 | 来源有效性、冻结/批准/媒体及中央门禁；`test_central_content_media`、`test_central_submission` | 代码/离线；待部署后所有发布入口及实际外部请求前检查。 |
| P07 | RemoteManager 官方 editPost/deletePost、完整前后读回、owner 指纹；`test_central_remote` 33 项 | 代码/离线；仅纯文/原生引用改期和单条撤回；Buffer 权限/读回未实连，正文和带媒体改期尚未实现。 |
| P08 | 本地状态、Buffer 回执、平台可见性区分；`central_observability.py`、`test_central_remote` | 代码/离线；删除确认仅代表 Buffer 排期撤回，不能声称已删除 X 原帖；平台可见性待真实验证。 |
| P09 | 独立 publisher service、锁、原 timer 状态与 release 检查；`test_central_maintenance`、`test_central_release` | 代码/离线；新服务未部署；正式切换必须重新确认旧 timer/入口全部关闭及唯一发布者。 |
| P10 | Pipeline claim 前、Buffer mutation 前的中央 gate；`test_central_submission`、`test_central_runtime_postgres` | 代码/离线；待 NativePG CI 与所有旧执行环境安装同一受控版本。 |
| P11 | 固化 publication intent、全分页和无 ID 关联核对；`test_quote_delivery`、`test_system` | 代码/离线；漏页/不匹配保持 uncertain；待真实延迟、可见性窗口和跨进程核对。 |
| O01 | 配置 CAS、不可变完整历史、按需预览与新版本恢复、原子私有文件、应用读回及策略哈希；`test_central_config_history`、`test_central_control_postgres`、`central-service`/`central-ui` 测试 | 代码/离线；真实 Node/Python 双向快照和数值哈希兼容已测。恢复须明确确认并单独应用，不回退账本或全局暂停；缺失/损坏历史拒绝。最终 NativePG CI、真实应用失败后显式恢复及线上配置读回仍须现场验收。 |
| O02 | day/month 原子预留、保留未知、不自动增加限额；`test_central_control`、`test_central_workflow` | 代码/离线；待 NativePG CI 多连接并发与真实账单，不把估价等同供应商硬扣费上限。 |
| O03 | no-store/CSRF/CSP、脱敏错误、来源白名单、凭据密文通道；控制台/凭据/Gemini 测试 | 代码/离线；待真实日志、代理缓存、浏览器及权限穿透检查，正常证据文本会按明确用途传给模型。 |
| O04 | lease fencing、unknown 不重放、分 lane 与持久管理收据；worker/remote/release 测试 | 代码/离线；待 NativePG CI、真实进程终止、机器重启及迟到结果演练。 |
| O05 | 备份清单/hash、隔离 SQLite 恢复、受限 PG 恢复接口；`test_central_maintenance` | 代码/离线；NativePG 隔离恢复与真实备份演练待验收，禁止用生产库作恢复测试目标。 |
| O06 | 精确 main SHA、CI 实际步骤、workflow 指纹和时效门禁；`test_central_release` | 代码/离线；当前候选的真实 CI 仍须通过，零步骤、配额拦截、取消、旧成功均不能放行。 |
| O07 | 原 release controller、固定受管 launcher、独立 root manager、真实 systemd/DB/文件观察器和单调发布交接水位；`test_central_release`、`test_central_release_runtime`、`test_central_release_postgres` | 代码/离线；已接实际 builder/callback，缺 root 策略/私有只读凭据/可信安装时关闭。最终 CI 仍须通过；初装人工受控，自动部署策略默认 false。真实 current/版本/配置切换和回滚尚待授权现场验收。 |
| O08 | 执行耗时/模块观测、分页及局部刷新；`central_observability.py`、`central-ui.test.mjs`；独立持久 SQLite 1 万历史任务、每指标 200 样本基准 | 本地基准已记录 raw/P50/P95，慢任务存在时暂停受理 P95 约 1.4ms；不能外推线上 API/网络/UI。最近任务读取出现扫描排序，待 PostgreSQL 真实计划与负载复核。线上目标及真实浏览器验收仍未完成。 |
| O09 | RSA-OAEP+A256GCM 待验证凭据、明确激活/本地撤销、owner proof；凭据模块及测试 | 代码/离线；待 NativePG CI 和真实供应商验证/轮换；本地撤销不冒充供应商侧 token 撤销。 |
| O10 | 只持久化操作编号、未知写入按号查回、失去认证清空私有内容；`central-ui.test.mjs` | 代码/DOM 夹具；手机与桌面真实设备核心流程、弱网恢复及流畅性验收尚未完成。 |

## 启用前必须补齐的外部条件

- TikHub/Gemini 尚缺已验收的运行时凭据、模型/四平台权限和实际价格记录；现有 Buffer 配置存在与否不证明新任务链路或队列已接通。不得在报告、日志或配置页面输出原始密钥。
- 独立中央数据库 reader/operator/worker 连接、schema/RLS/函数安装、Hyperdrive/控制台绑定及 Access owner 配置均须真实身份读回；本地 SQLite 不能替代 NativePG CI。
- 图片 R2 bucket/binding、固定 origin、HMAC secret、保留策略未创建；默认关闭，未产生资源或托管开支。字幕仅信息/URL时仍不可读，不隐式下载视频或调用 ASR。
- 自动发布、受限 manager、release helper/controller 的初次安装与新旧服务交接须走现有受控人工发布流程；部署能力不会自举安装自己，不自动启用第二个发布器或增加预算。
- 30 天 OAuth 续期是旧 MCP 工作台链路的历史待验收项，不作为新 `/central` 控制台＋后台服务主链路启动前提；新控制台登录、运行时密钥与数据库连接须各自验收。
- 外部验收按“私有影子/草稿 → 授权额度内小样本读取与生成 → 单条真实排期/回执 → 自然运行”逐步补证。真实付费、生产部署、公开发布和预算调整需要各自明确授权；代码、CI、部署与线上读回分别记录。

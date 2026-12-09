# 中央台部署：固定运行入口与受控交接

本文对应方案 O07。实现、隔离测试、CI 和实际服务器验收分别记录。代码可安装不表示自动部署已经启用，也不表示本次已经切换生产版本。首次安装、SQL、依赖、凭据或部署控制变更仍须按受控安装步骤处理。

## 实际运行入口

`central_maintenance.main` 调用 `central_release_runtime.build_release_manager`。默认没有 `CENTRAL_RELEASE_ENABLED=true`，或缺少任何受信配置、观察身份、GitHub 只读凭据、原 controller 时，返回真实不可用能力。不会用常量通过预检。

| 组件 | 固定位置／行为 |
| --- | --- |
| 受管版本 | `/opt/xautoposter-deploy/current` 指向 `releases/<40 位精确 SHA>`；核对 `verified.json` 和完整源文件哈希 |
| 非 root 启动器 | `/usr/local/lib/xautoposter-central/launch.py`，由 `deploy/central-launch.py` 人工安装；只用系统 Python 标准库 |
| business / publisher | 固定启动器解析同一 current，设置 `CENTRAL_RUNTIME_SHA`，执行该版本自己的 venv 与 source；全生命周期持有原 `release.lock` 的共享锁 |
| management | 同一固定启动器每次重新解析 current，运行一个最多领取一项任务的 tick；原任务续租到其回执完成，下一项使用新的 current |
| 独立 root manager | Python `/usr/local/lib/x-central-manager/venv/bin/python`；只导入 `/usr/local/lib/x-central-manager/app` 的人工审阅副本；不随业务 current 切换 |
| 原部署 controller | `/usr/local/lib/xautoposter-deploy/controller.py`，要求现有固定 SHA256；仍使用原 deploy、release、hourly 锁与隔离验证 |
| 运行策略 | `/etc/xautoposter/central-release.json`，root 所有、不可被 group/other 写；默认全关闭 |
| 本地回执 | `/var/lib/x-central-manager/releases`，root 0700；预检、消费标记、未知结果和单调历史水位持久化 |

管理 tick 不持有部署锁，避免它等待 root 切换时自行阻塞。业务和发布 lane 必须先停止，才能取得原 controller 的独占锁。root manager 独立完成结果读回，业务停止不会杀死它。更新后不会自动恢复业务、发布器或旧 timer。

启动器拒绝非 root 所有、可被普通用户写入、含源文件符号链接、超限、哈希漂移、未验证的版本；正常启动也拒绝 HOLD 和 transition。观察器可只读解析恢复中的 current，以准确显示这些阻断状态；这不授予启动或跳过恢复的能力。venv 及解释器路径也必须受 root 保护。

## 真实观察与权限

安装顺序在 control/core 之后增加 `sql/central-release-install.sql`。它创建 `xcontrol_release_observer` NOLOGIN 角色和 FORCE RLS 的单例 `central_release_lineage`，初值为新 UUID、epoch=1、owner=unknown。重装不重置历史。普通 operator、reader、worker 不能改或读取交接记录。

观察器通过单独 LOGIN 连接 `CENTRAL_RELEASE_OBSERVER_DATABASE_URL`。运行时先验证实际 `session_user=current_user`、LOGIN、NOINHERIT、唯一直接成员为 observer、无管理员权限、无对象所有权、无额外写权限；随后 SET ROLE 并启用只读事务。管理员 URL 不能通过 SET ROLE 冒充受限连接。

观察身份仅能读控制修订和暂停、global 开关、已应用配置、交接 UUID/epoch/owner、`posts.status` 与旧 `control.id/paused`。不能读帖子正文、来源、任务 payload、密文或普通业务表。对已有 core 不擅自开启 RLS，以免切断旧 publisher；列级 ACL 始终限制 observer，已有 RLS 时使用专门 SELECT policy。

每次预检和实际切换前检查以下真实数据：

- current 精确版本、源文件 manifest、上次回退点 manifest、原 controller/settings/helper 哈希。
- 三个新服务的 systemd 实际状态、固定 unit 文件哈希和 ExecStart；禁止未审阅的 drop-in、额外前后启动命令。
- 旧发帖和旧更新 timer 均 disabled/inactive，旧 worker/updater 无活动进程，business/publisher 已停止。
- global、中央 publication、旧核心数据库三处均暂停；配置 desired=applied，磁盘 applied 内容与数据库一致。
- 没有 sending/uncertain、没有转换/HOLD；schema 与人工审阅基线一致，publication owner 已人工交给 central。
- history UUID 与 root 策略一致，ownership epoch 与不可变事件水位不倒退。观察记录在本机锁内更新。

root 策略和 manager 源码哈希在每次能力检查、GitHub 读取和切换前重新核验。删除权限或文件漂移保持不可用。文件、数据库、systemd 查询失败不会伪造健康状态。

## 初次人工安装清单

这份清单供已获授权的安装使用，不由 worker 或候选版本自动执行。生产写入必须按根任务的授权范围进行。本次暂停私有安装可以保留自动发布关闭、全局/发布暂停和预算零；不因此获得真实供应商调用许可。

1. 通过最终候选完整四项 CI 的真实步骤，核对 exact head/main。保存数据库、原配置、unit、controller/settings、current 与回退点的私有备份，并做隔离恢复。生产 PG17 的备份客户端必须为 pg_dump17 或更高；PG16 测试通过不代表可备份 PG17。
2. 保持旧发帖与旧更新 timer 关闭，停止业务、publisher，读回在途与未知结果。在确认单写窗口后安装 schema；禁止用生产 DB 运行测试。
3. 通过原有人工安装程序建立此次准确 SHA 的受管 release、完整已验证源清单和 root 所有 venv。新增依赖/SQL/部署代码不能借自动 controller 首次自举。保留稳定的原 release/hourly 锁 inode；不能删除重建正在使用的锁。
4. root 人工安装 `deploy/central-launch.py` 至上述固定位置，目录 root 0755、文件 root 0644。受管 source/venv 对 worker 只读，worker 不得拥有可写祖先。
5. 将已审阅应用包及所需资源独立安装到 manager app，使用固定 manager venv 安装已锁定依赖。该 app/venv、祖先和解释器均由 root 维护；禁止链接到 worker 可写目录或 `/current`。
6. 安装新四个 unit。base manager 的 RW 范围除已有维护目录外，只增加原受管部署树、部署状态树和两个固定锁；这些路径不存在时不会阻止其他维护能力。新 lane 使用必需且最后加载的 `central-provider.env`。先建空 overlay，不能丢失后回生旧凭据。
7. 显式执行 release SQL，分别创建无管理员权限的独立 LOGIN；不把密码放入命令行、日志、文档或聊天。只给观察 LOGIN 授 observer 一个角色，URL 只放 root 0600 的 manager.env。
8. 对旧入口关闭、中央暂停、配置读回和在途清空完成现场核验后，由安装身份人工更新 lineage：核对原 history/epoch 后 CAS 更新 owner=central、epoch+1，并读回恰好一行。FORCE RLS 不能被普通 operator 绕过；需要受控安装身份。不得重置 UUID 或降低 epoch，也不能仅因安装成功自动填写 central。
9. 初装 root 策略保持关闭。先启独立 manager 和 management，核对受限 socket、实际身份与读回；随后按本次授权启 business 私有暂停运行，publisher 保持关闭。业务服务的 process active 不代表业务模块获准调用付费 API。

只读生成安装基线的入口（在固定 manager 安全环境内由 root 使用）：

```sh
/usr/local/lib/x-central-manager/venv/bin/python -P -m xautoposter.central_release_runtime inspect-installation
```

该命令需要固定 manager app 的 PYTHONPATH 和 root 专用观察 URL；它只输出基线哈希与 lineage UUID，不输出 URL/token，不授予所有权、不联系 GitHub、不写策略。输出中三个授权开关均为 false。人工复核输出、unit 与可信原 controller 后，将此对象安装为 root 策略；绝不能把不完整输出补成“健康”。

以后确实授权自动受控版本操作时，再人工：

- 明确 GitHub 只读凭据授权，将现有安全 token 通过 systemd LoadCredential 提供给 root manager。它不进入任何业务 EnvironmentFile。
- 将 `deploy/x-central-manager-release.conf` 安装为 manager 专用 drop-in；基础 manager 不加载 token，缺少自动部署前提仍可提供其他维护功能。
- 复核策略 `enabled`、`github_read_approved`、`execution_enabled` 三项，只有授权范围内同时为 true 才具备能力。`ttl_seconds` 为 1–300 秒；当前基线为 180 秒。
- reload/restart 独立 manager，读回真实能力。观察器数据库失败、缺 token、旧 timer 仍开或 baseline 不匹配均不得继续。

## 控制台执行顺序

所有者先暂停 global/publication，再提交固定 service_action 停止 business/publisher，随后请求 release_preflight：明确 deploy/rollback 和精确 candidate SHA。预检绑定 owner、CI run/attempt、当前版本/配置/交接修订、回退点和短有效期。

deploy 只接受精确 main push SHA 和原四项真实 CI；PR 通过、同名 job、零步骤额度拦截、旧 attempt、被取消或改过工作流均不通过。现有保护变更、锁、debounce、候选沙箱、健康验证及事务回滚均保留。没有增加 force 开关，也不恢复旧自动更新 timer。

所有者对当前预检另发一次执行命令，绑定 `preflight_id`、`preflight_digest`、`candidate_sha`。独立 root 服务从专用连接读回原始任务/operation/audit、当前租约和取消状态，不能相信 worker 自报 owner。切换前再次核验 pause/CI/哈希/水位；过期则重新预检，不延长旧批准。

客户端对 deploy/rollback 最多等待 900 秒，执行任务持续续租。超时、断线或回执不明视为 uncertain；查询原 request ID 的 receipt，不自动重放。成功必须看到实际 pointer、状态、manifest 和新版本读回。原 controller 的等待/保护变更/回滚不能显示为部署成功。

回滚只切代码，不还原 DB、配置、媒体、账本或批准历史；同样核验已验证回退点和 CI。恢复业务/发布必须另行读回、对账与授权，不能顺手启用旧 timer。急停阻止后续动作，不能声称已撤回发出的请求。

## 测试证据与现场待验收

- `tests/test_central_release.py`：exact CI、owner proof、预检时效、一次性消费、原 controller 路径与未知回执。
- `tests/test_central_release_runtime.py`：固定实际适配器、默认关闭、systemd 契约、配置/lineage/水位漂移、source 哈希、transition/HOLD、共享锁与管理进程独立、固定 unit。
- `tests/test_central_release_postgres.py`：隔离 PG16 上真实 LOGIN、列 ACL/RLS、只读角色污染拒绝、core 权限保留、lineage 不重置；本机 14 项通过。
- 四项原 CI 必须在最终候选上重新实际运行；本地测试不代替 CI。真正 root 文件所有权、systemd sandbox、服务器资源、current 初装、GitHub 权限、更新与回滚现场读回仍须在授权窗口逐项验收。真实 API、费用、发帖不属于这些隔离测试。

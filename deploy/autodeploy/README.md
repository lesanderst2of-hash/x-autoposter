# main → DigitalOcean 安全自动部署

这是现有发帖服务的独立版本检查器，不重建项目，不运行发帖 CLI，不使用 GitHub Actions。它不会操作 Cloudflare 账户、Access、Hyperdrive、域名或控制台部署工作流。手机状态界面的代码仍由原有 Cloudflare 发布流程单独上线。

## 核查结论与边界（2026-10-16）

仓库基线：`lesanderst2of-hash/x-` 的 main `d76476271a0e7bdc4dc81759197ff9f2bba41ffa`。本功能独立于此前未合并的证据/库存修复，不把另一工作目录的未提交文件带入发布。

以下是仓库文件声明，**不是本次服务器实测结果**：

| 项目 | 现有声明 |
| --- | --- |
| 主机 | 203.0.113.10，Ubuntu 24.04，1 vCPU / 1 GB / 25 GB |
| 旧源码及环境 | `/opt/xautoposter`、其中 `.venv` |
| 运行用户 | `xautoposter`，无登录 shell |
| 密钥 | `/etc/xautoposter/runtime.env`，不进入发布目录 |
| 有效配置 | `/var/lib/xautoposter/config/settings.json` |
| 数据与报告 | 原 PostgreSQL、`/var/lib/xautoposter/reports` |
| 发帖定时器 | `x-autoposter.timer`，每小时 UTC 第 17 分钟，原设置不改 |
| 原发帖互斥 | `/var/lib/xautoposter/hourly.lock` |
| 当前发布入口 | `deploy/hourly.py`，没有拉取源码步骤 |

本次严格只读 SSH 连接返回 `Network is unreachable`；环境也没有可用 SSH 身份。因此实际线上 SHA、有效配置、预算开关、systemd 状态、已有 drop-in 及是否有人正在部署，均待服务器核实。仓库默认 `ai.budget_limits_enabled=false` 不能代表服务器实际状态。安装器默认仅 `inspect`，只输出白名单字段，不输出运行凭据。

现有 `bootstrap.sh` / `install-runtime.sh` 会安装依赖并生成配置，**自动更新器不调用它们**。首次安装如果发现线上文件不同于指定提交、unit 被改过、已有 drop-in 或部署状态，会停止并要求人工核对。

已核对的旧目录附加文件仅允许 `DEPLOYED_COMMIT`（内容必须等于指定基线 SHA）和 `reports/discovery-assistant.html` 两个普通文件；安装时原地保留，不复制进不可变源码。符号链接、其他附加文件或任意源码内容差异仍会阻止安装。

权限路径检查将既有的 `cloud-console/tests/security.test.mjs` 识别为测试文件，不将其名称视为生产权限变更；其他敏感路径及工作流仍需人工核对。控制器修正必须由操作员核验固定提交与文件指纹后原子更新，保留旧控制器及失败提交记录，不能由候选源码自行更新。

## 资源与费用预估（启用前）

- 每次服务结束后约 120 秒检查 main，另有最多 10 秒抖动；空闲时最多约 720 次 GET/天，使用 ETag。没有新 SHA 时不下载源码、不复制依赖、不测试、不启动发帖任务、不重启服务。
- 稳定 120 秒才验证，连续提交合并到最新版本；通常发现并开始验证约需 2–4 分钟。验证期间 main 再变化，会放弃切换旧候选。
- 普通检查预计是短时、数十 MB 内存、少量 CPU 和每天数 MB 级网络；这不是主机实测。控制器上限 160 MB / 25% CPU，独立验证进程上限 256 MB / 20% CPU / 360 秒。只有 worker 空闲才开始重验证；worker 在验证期间启动时，切换继续等待。1 GB 主机的并发内存余量仍须上线时测量。
- 不自动安装任何包。沿用已批准的 venv，依赖声明变化直接转人工复核。保留当前、上一可用版本以及暂存候选，原目录也保留；预留空间检查为一份 venv 大小加 512 MB。日志约 4 MB 轮转。
- 可选状态上报只向**现有私有 events 表**写脱敏事件，约最多 720 条/天，增加现有数据库的少量存储与连接使用。默认关闭；不增加新服务，不假定现有额度无限。
- 不创建 AI/Buffer 请求、额外帖子、付费服务，不改变预算及开关，不清除预留。GitHub 凭据由用户批准后单独配置。

GitHub 官方说明：[分支读取权限](https://docs.github.com/en/rest/branches/branches#get-a-branch)、[条件请求](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#use-conditional-requests-if-appropriate)。

## 版本与隔离

控制器固定读取本仓库 `branches/main`，按返回的完整 40 位 SHA 下载归档，不读取开发分支、本地 checkout 或 PR 文件。归档限制大小、文件数和路径，拒绝链接、设备及目录穿越；重定向仅允许本仓库的 GitHub API / codeload，Authorization 不转交 codeload。

```
/opt/xautoposter-deploy/releases/<sha>/source
/opt/xautoposter-deploy/releases/<sha>/venv
/opt/xautoposter-deploy/releases/<sha>/verified.json
/opt/xautoposter-deploy/current -> releases/<sha>
/usr/local/lib/xautoposter-deploy/  （人工安装、root 持有的稳定控制代码）
/etc/xautoposter-deploy/           （root 持有的设置和只读 GitHub 凭据）
/var/lib/xautoposter-deploy/       （状态、脱敏日志和无密钥配置检查快照）
```

候选代码不以 root 执行。验证使用专用无登录用户、私有网络 namespace、只读系统、权限及资源限制，隐藏生产运行目录、密钥和 systemd credentials。仅复制无密钥配置做兼容检查，生产文件不写入。测试完成后校验源码与 venv 未被测试修改，再由 root 收回所有权。发布代码/依赖都不属于运行账号可写目录。

`verify.py` 校验导入、配置、`pip check`、内存中编译与固定 mock 回归套件；健康检查只做导入、配置、依赖与语法，不连接数据库、Buffer、X 或 AI。健康检查不证明第三方服务畅通、已有排期成功或帖子已公开。

## 互斥、切换、中断与回退

稳定 worker launcher 先持有 `release.lock`，固定解析当前发布，再 exec 原 hourly 入口；锁 fd 随 exec 保留至整轮结束。原 `hourly.lock`、数据库互斥和发送对账机制继续生效。部署持有独立 `deploy.lock`，切换必须同时拿到 release/hourly 两把锁并确认 systemd worker 空闲。

切换前再次检查当前指针、有效配置哈希和 GitHub main。先 fsync 事务日志，再写持久 transition 屏障，然后原子换指针。屏障存在时新 worker 拒绝启动。新版本无副作用健康检查通过才提交状态、解除屏障；失败换回旧指针并检查旧版。旧版也不健康则保留 `HOLD`，阻止自动部署及后续发帖，等待人工处理。

进程在切换任一关键窗口中断，下轮检查先取得互斥锁并保守回退，不在未确认的新版本上继续发帖。验证失败、下载失败、受保护变更、回退的目标 SHA 均持久记录；重复触发只读取结果，不再次下载或测试。测试前及失败后清理失效暂存；清理失败只写固定日志原因，不把已健康上线的版本误判失败。

**代码指针回退不撤销数据库变化、AI 费用或外部发送。** 本方案在 worker 空闲窗口切换，健康检查无外部副作用；不对任意迁移或已提交 Buffer 的内容声称可回滚。部署不补跑被跳过的发帖周期、不启动发帖测试。

## 高风险变化

以下改动默认停止自动上线，状态 `manual_review_required`：

- SQL、迁移、schema、数据库适配层或新增运行代码中的明显 DDL/授权 SQL；
- requirements、锁文件、pyproject、pip 配置、子模块及依赖来源；
- `deploy/` 内控制代码、systemd 单元或安装器；
- 生产配置文件及配置解释器；
- CI 权限、凭据、权限或安全相关代码。

静态分类是保守门禁，不能证明任意程序没有隐含迁移。涉及这类变化的 PR 仍须人工审查，不要通过改名或拼接 SQL 规避门禁。破坏性/不可回退迁移需先另行说明影响并获确认；先备份和验证恢复路径，再单独安排操作。

唯一例外是首次人工核对并安装的**一个准确 bootstrap SHA**：仅允许它包含已经人工安装的 `deploy/` 控制代码；不豁免数据库、依赖、配置或权限变化。后续控制器变化必须再次人工安装，不能让候选提交以 root 自更新控制器。

## 手机状态与告警

现有受保护控制台的设置页增加只读状态：GitHub main SHA、线上 SHA、上次检查/尝试/成功部署时间、固定失败原因与回退结果。`GET /api/deployment` 沿用现有所有者认证，禁止参数，白名单返回；认证失效会清空内容。超过十分钟无有效检查记录标为过期，不把数据库里残存的旧记录当在线证明。

可选 relay 只由 root 安装的固定代码执行，以原 worker 数据库身份做参数化 events INSERT；不执行候选代码，不新增 schema/权限，不输出 DSN 或原始异常。此渠道是已有私有控制台，不是推送通知。

仓库记录目前没有独立外部宕机告警。先用现有控制台和 journal 查看失败/过期；若服务器本身离线，relay 也会停，页面只会显示过期。新增邮件、Telegram、webhook 或持续监控访问均未配置，须另行批准。

## 首次安装：必须先核实及确认

以下步骤是待执行操作，本次没有操作服务器：

1. 恢复已有 SSH 访问，核对真实 source SHA、未提交文件、生产配置的有效预算开关、现有 unit/drop-in/timer、最近发布记录及其他部署任务。不要贴出 runtime.env 内容。
2. 确认 main 上的待安装提交已人工审核。安装器需要准确 `BASELINE_SHA`（当前线上源码）与 `BOOTSTRAP_SHA`（已合入 main 的本功能）。它会按 SHA 下载并核对全部安装文件，不接受工作目录未提交内容。
3. **需确认的持续权限**：仅对 `lesanderst2of-hash/x-` 的 Contents: read GitHub fine-grained token；不授予 write、Actions、administration 或其他仓库权限。有效期由用户确定，到期轮换，过期时继续旧版。现有托管连接凭据不能擅自导出到服务器。凭据由批准的安全通道写入 root 拥有的 `/etc/xautoposter-deploy/github-read-token`（目录 700、文件 600），不得提交、打印或放命令行。
4. **需确认的主机变更**：新建无登录、无附加组的验证账号；安装 root 控制器、新 timer/service 和原 worker 的一个 ExecStart drop-in；创建发布/状态目录和共享锁。原发帖 timer、EnvironmentFile、运行数据与配置保持。已有定制或权限不符则停止。
5. 是否复用现有数据库状态渠道由 `--reuse-existing-status-channel` 决定；默认不上报。不会新建外部通知渠道或授予数据库权限。

只读核查（在已确认的固定源码目录内）：

```sh
python3 deploy/autodeploy/install.py
systemctl show x-autoposter.service -p ActiveState -p ExecStart -p FragmentPath -p DropInPaths
systemctl list-timers x-autoposter.timer x-autoposter-update.timer --all
```

获批准后，先安装但不启用 updater（以下 SHA 是操作者核实的完整提交，不是示例字符串）：

```sh
sudo python3 deploy/autodeploy/install.py --apply \
  --baseline-sha "$BASELINE_SHA" --bootstrap-sha "$BOOTSTRAP_SHA" \
  --github-read-access-approved --host-changes-approved
```

需要既有私有控制台状态时另加 `--reuse-existing-status-channel`。安装器持有两把 worker 锁，忙则退出；不会中断 worker。安装前下载/核对/健康检查失败不会改 worker 入口。安装中途系统操作失败时保持原发帖 timer，不自动重试安装；检查安装器输出与 unit/drop-in 后人工完成或移除新增 drop-in 并 `daemon-reload`，不得删除锁文件或清空生产配置。原目录一直保留，首次配置完成后的基线仍指向原版本。

核对安装结果与无副作用健康检查后，才启用独立检查器：

```sh
sudo systemctl enable --now x-autoposter-update.timer
systemctl is-enabled x-autoposter-update.timer
systemctl list-timers x-autoposter-update.timer --all
```

这里启动的只是检查器，不是 `x-autoposter.service`。安装器可用 `--enable` 合并此步，但仅在批准全部主机变更后使用。不要调用 `hourly.py --mode health` 作本方案的无副作用验收：原命令可能探测 Buffer；应使用本方案固定 verifier 的 health 模式。

## 运维与验收

- 读取 `/var/lib/xautoposter-deploy/status.json`、`journalctl -u x-autoposter-update.service`、`current` 指针和该目录 `verified.json`，与 GitHub main 的完整 SHA 逐项对照。
- 单独报告“代码已提交”“updater timer 已启用”“线上版本已核实”，三者不得互相替代。核实 timer enabled/active、最近 result/退出码、真实 current SHA、验证时间和状态是否新鲜。
- 在自然更新周期观察发现→稳定等待→验证→切换；在自然发帖周期核对原发帖结果。任务退出成功不等于帖子公开发布。不要额外发帖验收。
- 验证下载/网络失败时旧版继续运行；用本地 mock 测失败与回退，不在生产故意造坏提交。
- 暂停自动更新只需 `systemctl disable --now x-autoposter-update.timer`，不改变原发帖 timer。不要删除正被 flock 持有的锁 inode。
- 人工修复后优先提交一个新 SHA。同一失败 SHA 的重试需要先停检查器、核实无 worker/部署占锁、明确修复原因并人工调整私有状态；没有自动重试开关。`HOLD` 只能在人工核实旧版健康及未决发送后解除。
- 发布目录/指针应由 root 管理。任何手动覆盖会被检测并阻止下一次自动切换；先核对真实状态，不自动覆盖他人部署。

离线回归：`python -m unittest discover -s tests -p 'test_safe_autodeploy.py' -v`。它不调用 SSH、真实 systemd、GitHub、数据库、发布或 AI；完整应用与控制台测试命令见同目录 `VALIDATION.md`。

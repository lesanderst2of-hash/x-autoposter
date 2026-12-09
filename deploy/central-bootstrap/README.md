# 独立数据库 LOGIN 的加密初始化

此工具只准备首次私有安装的凭据通道。它不执行数据库 SQL，不上传秘密，不启用服务，不调用采集、模型或发布接口。生产执行仍由主安装流程统一安排。

`bootstrap.py generate` 只读取临时 OpenPGP **公钥**并生成可审查 SQL。数据库事务内生成每个 LOGIN 独立的 48 字节随机值，以 96 个十六进制字符作为密码；临时 `pg_temp` 函数执行 PBKDF2-HMAC-SHA256 4096 次并构造 PostgreSQL SCRAM verifier。`CREATE ROLE` 的 PASSWORD 参数仅含 verifier，不能传入明文密码。密码组成的 JSON 立即用 RSA OpenPGP 公钥加密，角色 COMMENT 仅保留密文。临时函数与临时表在同一事务内删除，不新增永久函数、管理员 LOGIN 或业务表。

`bootstrap.py receive` 从标准输入接收密文，使用 `/usr/bin/gpg` 在内存中解密，核对实际解密密钥 fingerprint、MDC、阶段、项目、UUID、时间及精确角色集合。它只向新的 UUID 目录写入 0700/0600 配置片段，拒绝覆盖、符号链接、宽松权限、过期信箱或旧凭据复制。输出仅含状态、文件名和 `activated=false`。不要把标准输出改为打印解密结果，也不要把数据库连接串放进命令参数。

## 固定角色

| 阶段 | 新 LOGIN | 属性与授权 | 私有配置片段 |
| --- | --- | --- | --- |
| backup | xcentral_backup_login | NOINHERIT、BYPASSRLS，仅现有应用 schema 的 USAGE、表及序列 SELECT，无角色成员关系 | backup.database.env |
| application | xcentral_console_login | NOINHERIT、NOBYPASSRLS；仅 xcontrol_reader / xcontrol_operator 成员 | console.database.env |
| application | xcentral_worker_login | NOINHERIT、NOBYPASSRLS；仅 xcontrol_worker 成员 | worker.database.env |
| application | xcentral_manager_login | NOINHERIT、NOBYPASSRLS；仅 xcontrol_manager 成员 | manager-control.database.env |
| application | xcentral_credentials_login | NOINHERIT、NOBYPASSRLS；仅 xcontrol_credential_manager 成员 | manager-credentials.database.env |
| application | xcentral_release_login | NOINHERIT、NOBYPASSRLS；仅 xcontrol_release_observer 成员 | manager-release.database.env |

所有新 LOGIN 均无 SUPERUSER、CREATEDB、CREATEROLE、REPLICATION；业务 LOGIN 无 BYPASSRLS。备份例外是与运行进程隔离的专用只读账号，不能授给 worker、控制台或管理证明账号。生成器不会复用或改写已有同名 LOGIN；发现碰撞即整笔回滚，交由安装人核查，不能通过删除旧角色强行重试。

备份范围固定为 `xautoposter`、`xstudio`、`xcontrol`。备份阶段仅授权当时已存在的 schema。迁移后必须显式执行 `backup-refresh` 生成的 SQL，重新授予新应用表 SELECT；不改变默认权限、不扩到 auth/storage/vault。新角色本身拥有的 PUBLIC 函数权限仍受 PostgreSQL/Supabase 默认行为影响；`default_transaction_read_only=on` 是安全默认值，并非不可绕过的沙箱。因此该凭据只交由 root 持有，并且仅用于固定备份流程。首次生成还会拒绝应用 schema 中通过 PUBLIC 等来源获得的有效写权限。

## 安装顺序

1. 主流程先完成服务器文件、旧配置及运行状态备份，记录当前提交、暂停和发布所有权。
2. 在服务器 root 私有临时目录建立专用 GNUPGHOME（0700），用现有 GPG 生成 **RSA 3072 位或更高的签名/认证主钥，再添加一个独立 RSA 3072 位或更高的加密子钥**。pgcrypto 不支持把加密主钥作为接收钥，也不支持多个子钥；不能只生成一把用途为 encr 的主钥。密钥及 agent 留在服务器；仅导出公钥和 40 位大写 fingerprint。导出前用 `gpg --with-colons --list-keys <主钥 fingerprint>` 核对恰有一个 RSA pub 主钥（本钥含小写 s、不含小写 e）和一个 RSA sub 子钥（含小写 e）；主钥可能显示聚合的大写 E，这是子钥可加密能力，不是本钥用途。不要使用不受 pgcrypto 支持的 ECC 接收密钥。测试里的空口令仅用于一次性 CI 测试密钥，生产密钥保管方式由 root 安装流程确定。
3. 以新的 UUID、正确项目 reference、公钥和 fingerprint 生成 backup SQL。默认领取窗口 30 分钟，最多 60 分钟。SQL 文件只含公钥、固定角色、公开元数据和数据库内的密码生成逻辑，不含真实密码。
4. 主流程审核后，用现有受信管理员连接执行 SQL。Supabase 是否允许该管理员创建 BYPASSRLS 角色必须现场确认；若失败，事务回滚并停止，不能换成 `--enable-row-security` 继续。
5. 通过受信管理员查询新角色 COMMENT，核对 `format=x-central-bootstrap-cipher-v1`、bootstrap_id 和 stage，只取其 ciphertext 字段。加密信箱可由数据库目录读取，里面不得加入密码、URL 或 verifier 明文。
6. 将 ciphertext 经受信通道输入服务器 `receive`。接收脚本从 root 私有旧 runtime.env 只读取数据库连接端点，创建新的 LOGIN URL，不复制旧 DATABASE_URL 中的用户名/密码或其他 API 密钥。仅接受 Supabase 对应项目的 direct endpoint 或 session pooler 5432，强制 TLS；拒绝 transaction pooler 6543。新片段进入 UUID 私有目录，尚未安装到服务环境。
7. 使用备份 LOGIN，现场读回属性、成员关系、有效应用权限及受 FORCE RLS 保护表的完整行数；随后执行完整应用 schema 的 pg_dump、完整性检查与隔离恢复验收。pg_dump 版本须匹配服务端或更高，不得用截断行数据的选项让导出“成功”。角色、函数依赖、序列和跨 schema 引用也要通过恢复确认。
8. 完整备份通过后，主流程安装中央 schema 及 NOLOGIN 权限角色，再生成并执行 application 阶段 SQL。相同加密通道交付五个独立 LOGIN；执行 `backup-refresh`，把新增 xcontrol 表纳入后续备份。
9. 安装人明确把各片段合入相应私有环境。worker 只能获得 worker 片段；manager 的各独立只读连接保留在 root manager.env；console 片段仅用于私有 Hyperdrive origin 配置，不能作为前端环境变量下发。`receive` 不执行这些启用动作。
10. 读回所有角色约束、真实连接和服务加载情况，之后删除角色 COMMENT 中已领取的密文，停止该临时 GPG agent 并按保管要求销毁或移走私钥。保留不含秘密的领取回执、权限验收与备份证据。

TLS 参数属于连接端点的一部分。`receive` 保留旧受信连接中单值的 `sslmode` 和可选 `sslrootcert`，不把 `verify-full` 降为 `require`。CA 可为 `system`（须同时显式使用 `verify-full`），或管理员配置的规范绝对常规文件路径；文件及每级父目录必须由 root 控制、无符号链接、无普通用户写权限。重复参数、相对路径、不安全 CA、额外 `options`/角色等连接参数会拒绝，不能静默丢掉。CA 文件来自已有受信配置或 Supabase 官方 Database Settings，不能把未核验的网络证书直接加入信任。

独立 root manager 的备份与隔离恢复同样将经校验的 `sslrootcert` 写入私有 PGservice，供 pg_dump/pg_restore 使用，与 Python 连接保持一致；该路径只来自管理员私有环境，不接受控制台任务 payload 指定。无 CA 的既有连接仍保持原 SSL 模式；现场使用 `verify-full` 时必须提供可读取的正确 CA 并验证实际连接，不能仅凭片段生成成功判定可用。

manager 优先使用固定 `/usr/local/lib/x-central-pg17/bin/pg_dump` 与 `pg_restore`，包括归档目录检查和实际隔离恢复。它检查 root 控制且不可普通用户写入的路径、无符号链接、已安装 PGDG 官方签名回执、可执行权限和工具实际 17.x 版本；固定安装存在但异常时拒绝，不能悄悄退回 PATH 的旧版本。路径不从任务或环境开放选择，不改全局 PATH/wrapper/unit。仅在私有 PG17 安装完全不存在的开发/CI 环境，保留原系统命令兼容；本机原生 PostgreSQL16 的真实导出恢复测试继续运行。生产仍须验收新 manager 的实际备份回执；无隔离验证目标时，归档可读不能冒充完整恢复通过。

生成用途的命令顺序是 `--quick-generate-key <临时身份> rsa3072 sign 1d`，读取主钥 fingerprint 后执行 `--quick-add-key <主钥 fingerprint> rsa3072 encr 1d`，最后按主钥 fingerprint 导出整个公钥。根接收端核对 GPG 的 DECRYPTION_KEY，可接受实际加密子钥或其主钥 fingerprint；不能把“导出成功”当作 pgcrypto 已验证可加密。

## 领取期限与运行期限

`expires_at` **只约束 SQL 的执行及密文领取窗口**，不会把运行中的数据库 LOGIN 设成半小时后失效。工具故意不设置短期 `VALID UNTIL`，避免刚启用的服务随后断联。数据库密码持续有效，直到管理员显式轮转或 `ALTER ROLE <固定角色> NOLOGIN` 撤销；它不是 OAuth 管理 token。安装记录必须明确保管人和轮转/撤销责任。不要因为 UI 显示已领取就声称已经完成连接、权限或上线验收。

若密文过期、密钥丢失、同名 LOGIN 已存在或连接读回失败，应停止该阶段并保留真实回执，核对是否已经安装或使用该角色，再由主流程执行显式撤销/轮转；不应自动删除角色、覆盖环境或重新生成密码。

## 命令接口

生成 SQL（参数均为公钥或公开元数据）：

```text
python -P deploy/central-bootstrap/bootstrap.py generate --stage backup|application \
  --bootstrap-id <UUID> --project-ref <PROJECT_REF> --key-fingerprint <FINGERPRINT> \
  --public-key <ROOT_PRIVATE_PUBLIC_ASC_PATH> --output <NEW_REVIEW_SQL_PATH>
```

接收标准输入密文（只生成新的私有配置片段）：

```text
python -P deploy/central-bootstrap/bootstrap.py receive --stage backup|application \
  --bootstrap-id <UUID> --project-ref <PROJECT_REF> --key-fingerprint <FINGERPRINT> \
  --gpg-home <ROOT_PRIVATE_GNUPGHOME> --base-env /etc/xautoposter/runtime.env \
  --output-dir <ROOT_PRIVATE_PARENT>/<UUID>
```

迁移后准备备份 SELECT 权限刷新 SQL：

```text
python -P deploy/central-bootstrap/bootstrap.py backup-refresh --output <NEW_REVIEW_SQL_PATH>
```

生成器不会覆盖已有 SQL 文件；接收器不会覆盖已有 UUID 目录，也不会在命令输出中回显秘密。禁止使用调试 shell 的命令展开、`set -x`、命令行密码参数或把私有片段复制到聊天/PR/构建日志。

## 验证边界

离线测试覆盖固定 allowlist、SQL 注入拒绝、过期/错项目/错密钥/未知角色拒绝、私有文件及目录权限、拒绝覆盖、无旧秘密复制及无凭据输出。原生 PostgreSQL 测试在新建、限定回环地址的 disposable test DB 执行真实 SCRAM SQL，并与 Python 固定 fixture 比对；有 GPG 的 CI 还执行真实 pgcrypto→GPG 领取、独立账号认证、NOINHERIT/成员关系、FORCE RLS 全读、应用写拒绝和重复初始化拒绝。本机缺失 GPG 时不能把该完整回环描述为通过。

生产 Supabase 的 CREATEROLE/BYPASSRLS 特例、session pooler 用户名、项目端点、完整应用备份与隔离恢复、Hyperdrive 配置及服务实际读回，始终属于授权安装现场验收。

依据：[Supabase 官方备份/RLS 说明](https://supabase.com/kb/troubleshooting/pg_dump-fails-with-query-would-be-affected-by-row-level-security-policy)、[PostgreSQL pgcrypto](https://www.postgresql.org/docs/16/pgcrypto.html)、[RFC 7677](https://www.rfc-editor.org/rfc/rfc7677)。

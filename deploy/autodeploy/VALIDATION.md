# 离线交付核验（2026-10-16）

## 结论

代码基于远端 main `d76476271a0e7bdc4dc81759197ff9f2bba41ffa`，本地还原的基线 tree `7d2b53e92eaac905727b77ceef77ab9f11b9a266` 与远端完全一致。再次读取 main 未发现并行更新。本功能使用独立工作目录和分支，未混入此前未合并的证据/库存补丁。

**服务器自动部署未启用，线上版本未实测核实。** 严格只读 SSH 在握手前返回 `Network is unreachable`；当前环境无可用服务器身份。未创建访问凭据、系统账号或权限，未安装服务器 unit，未发帖、未调用付费 AI、未修改生产配置或预算，未部署 Cloudflare。

## 已完成验证

| 验证 | 结果 |
| --- | --- |
| `python -m unittest discover -s tests -v` | 1006 项，成功，跳过 6 项 |
| 自动部署专用 `test_safe_autodeploy.py` | 39 项全部通过，包含于上项 |
| 独立 verifier 的固定应用回归套件 | 98 项全部通过，无错误/失败 |
| `python -m ruff check xautoposter scripts tests deploy/autodeploy` | 通过 |
| `python scripts/validate_project.py` | 结构、配置、调度、schema、语法通过 |
| `systemd-analyze verify` 新 service/timer | 静态检查通过；未运行真实 systemd 沙箱 |
| `cd cloud-console && npm test` | 214 项 Node 测试、23 个 DOM 场景通过 |
| `WRANGLER_SEND_METRICS=false npm run build` | dry-run 构建通过，未部署 |
| `git diff --check` | 通过 |

6 项跳过：1 项可选 twitter-cli 实际解析器、5 项需要显式提供专用 PostgreSQL 的集成测试；其余离线替身与解析器测试运行。没有连接生产数据库。独立 verifier 使用本地临时 venv，复制已有的 psycopg 包、继承已有运行库，不联网安装；固定套件里的告警输出是 mock 故障场景，父控制器会丢弃这些原始输出。

## 自动部署覆盖

| 场景 | 检查证据 |
| --- | --- |
| 正常更新及无新提交 | 原子切换一次；后续不下载、不验证、不重启 |
| 测试失败、下载失败 | 原指针不变，失败 SHA 持久记忆，无重复重试 |
| 连续提交/验证中又有提交 | 稳定窗口合并、切换边界重新读取 main，旧候选不上线 |
| 重复触发 | deploy.lock 只允许一个执行者 |
| 发帖任务已运行/验证时启动 | 先延后重验证；已验证候选等待，拿到两把锁后再切换 |
| 原 hourly 入口持锁 | 即使没有新 launcher，也阻止切换 |
| 切换中断、状态提交后中断 | 持久屏障阻止新 worker；下一轮恢复并保守回退 |
| 新版健康失败、旧版也失败 | 回退并记录；旧版失败设置 HOLD，后续 main 变化也不能解除 |
| 配置变化及配置保护 | 原字节保留，验证时变化禁止切换；含密钥配置拒绝复制 |
| 依赖/数据库/权限等高风险改动 | 人工审查状态；不执行测试或安装依赖 |
| 下载安全 | 拒绝目录穿越、符号/硬链接、设备、跨前缀及跨主机/仓库重定向 |
| 凭据和日志 | codeload 不接收 Authorization，原始异常和密钥不进入状态 |
| 验证进程篡改源码/venv | 指纹不一致即拒绝发布 |
| 清理失败 | 只写固定原因，不把健康版本变成失败 SHA |
| 安装边界 | inspect 只读、访问与主机变更需分别确认、拒绝已有高权限验证账号 |
| 手机状态 | 认证、只读 SQL、白名单、过期提示、回退可见、失效认证清空页面 |

测试使用 FakeGitHub/FakeHost、临时文件、真实本地 flock 和 mock 连接，不运行 SSH、真实 GitHub 下载、systemd、数据库或发布 API。没有把 mock 通过视为服务器已经部署。

## 保持不变的文件

以下相对路径逐字节比较基线成功；列出 SHA-256 便于复核：

| 文件 | SHA-256 |
| --- | --- |
| `.github/workflows/console.yml` | `2db7d097a8a8eb8f8fabf3314076e11b9a552d1e76dcee7d974bed17a8691640` |
| `cloud-console/wrangler.example.jsonc` | `de2ad05a0b471a9b07e6714fbd506671c459d4e0471c535febe328131ed1fa37` |
| `cloud-console/scripts/provision-access.mjs` | `16a0dc58d7e00c96a8985fee3af98ba3cfff7c3dde35ab867e85cd460dd83331` |
| `cloud-console/scripts/provision-hyperdrive.mjs` | `ed0e8af3c92ea5a060dba6e2db3a0976199fbc575e03fce604c4317c3a2f6807` |
| `deploy/hourly.py` | `d20d70f1018f1414ebaac3bf178100b5d83bca6b2a00ce53384338cac412f10a` |
| `deploy/x-autoposter.service` | `fccc62424f58fe4468e8743bd49c6a29633cf775daffdf31615e6a5c189ea679` |
| `deploy/x-autoposter.timer` | `1a11c37bdb28e02e209fb76fa60e69ce7b0d709bb08319dcf14c314a8033a01a` |
| `config/settings.json` | `25e617a4e30b0e9963c7932edfb4b0134f1c3579098bc67e53d0a9fb34807bbb` |
| `config/production-profile.json` | `a285af5f1de5c0c62c6c3541fb9f2886d785f7219030114062e8d56f2760805c` |

Python/Node 依赖声明与锁文件也未改。原 worker service 文件保持，首次安装通过单独 drop-in 接入稳定入口。

## 待批准与待现场验证

完整步骤及资源预估见 [README.md](README.md)。需确认仅本仓库 Contents: read 的持续凭据及到期方式、首次验证账号/systemd/目录与共享锁安装；若复用私有控制台状态，上报约最多 720 条 events/天。新增外部通知未配置。

恢复已有服务器访问后，先核对线上真实 SHA、有效配置（含预算开关）、unit/drop-in、当前 worker、现有部署和磁盘/内存。安装器拒绝覆盖不同源码或定制 unit。再安装、无副作用健康检查、启用 updater timer，分别记录 timer 状态、current SHA、verified.json 和新鲜状态记录。最终用自然更新及发帖周期核验，不额外发帖测试。

尚未验证真实 GitHub 凭据、codeload 的服务器网络、systemd transient 沙箱、1 GB 主机资源余量、真实数据库状态 relay、实际 Cloudflare 页面部署与身份登录。无副作用健康检查不能替代外部发布结果核验；代码回退不撤销数据库或外部发送。

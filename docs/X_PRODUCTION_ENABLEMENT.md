# X 原帖接入正式选题 · 2026-10-13

用户在合并前明确授权继续并开启生产接入。本变更将启用限定在云端 Autopost 的正式任务和同工作流 preflight；不同时改变本地演练、预览和测试默认值。

## 当前配置与入口

仓库 `config/production-profile.json` 的 `x_snapshot_publishing=true` 是云端接入开关。工作流在离线测试之后运行 `python -m xautoposter.production_config`，根据现有 `config/settings.json` 生成 runner 临时文件，再通过 `--config` 将同一临时配置交给正式任务或预检。没有密钥进入配置文件，生成配置本身不联网、不调用 AI、不访问数据库或 Buffer。

有效生产配置只改变三项：`x_tracking.enabled=true`、`x_tracking.backend=agent_reach`、`sources[id=x-public-snapshot].enabled=true`。RSS、来源可信度、关键词、观察账号、85分选题和审核门槛、时效、每日15条目标/上限、随机种子、模型和费用设置均从基础配置原样继承，不维护第二份完整配置以免漂移。

`config/settings.json` 保留默认关闭是有意的；仅查看该文件不能判断云端有效配置。README 中 18:52 的“独立采集已验证、生产未接入”是本次启用之前的快照。本文件及 Autopost 的 `Build approved production configuration` 步骤反映新的入口。普通 `python -m xautoposter run`、Operator control 的默认预检与本地控制台仍读取基础配置；诊断云端接入请使用 Autopost 的 preflight 或明确传入生成的有效配置。

## 运行边界

独立 Agent Reach 每两小时继续采集。正式发帖流程仅从数据库消费已验证且未过期的快照，不取得 X Cookie、不发起 X 实时抓取，也不启用官方开发者 API 路径。快照最大3小时、原帖最大18小时、完整上下文、来源归因、政治过滤、历史去重和独立审核全部保留。原帖证明作者公开说过相关话，不等于其中事实已独立核实；互动量不是全站热榜。

来源策略变更会产生新的审批指纹。旧 ready 稿件和未完成内容检查点须按既有机制重新核对；不篡改旧指纹、不清空历史，不恢复未知提交，也不改动已经交给 Buffer 的排期。X 快照缺失、失败或过期时不能用旧证据冒充新样本；RSS 仍可独立进入选题。

## 验证

新增测试验证仅三处配置变化、基础配置未被改写、无联网生成配置、读取侧与发布侧追踪指纹一致、独立采集快照实际到达选题入口、过期快照拒绝、RSS 独立可用。现有 X 管线安全测试继续检查采集失败、证据变更、过期、重复及未知提交。离线模拟不证明真实新闻必然达到85分，也不证明已经发布或增长。

上线后查看 Autopost 运行中的 `production_config_ready`、`x_snapshot_source_enabled=true` 与内容结果里的 `x_trend_candidates`。配置启用、有效候选、审核通过、提交成功及 X 可见发布是不同阶段；数量为0时检查安全拒绝原因，不降低门槛凑数。没有额外手动 live 任务就不会因为合并立即补发一批，后续仍按原 cron 调度。

## 回退

将 `config/production-profile.json` 的 `x_snapshot_publishing` 改为 `false` 并经测试合并，会让下一次正式任务恢复使用未修改的基础配置（当前仅 RSS）。这不关闭独立只读采集，也不取消 Buffer 已排期帖子；立即停止已有排期仍须在 Buffer 暂停队列。不要删除账本或更换随机种子。

# 项目资料进入现有选题流程

项目介绍仍是现有 `project_intro` 类别，滚动七天 20% 是软性方向。
这个入口补充可检查的项目材料，不保证每天有合格项目，也不增加抓取或 AI 请求。
默认配置没有启用本地项目来源。

## 资料由谁提供

运营者亲自从官网、项目官方文档或官方发布记录中保存正文，核实官网域、发布日期、
可用状态、具体能力、限制及合作关系。本文中的“运营者复核”不等于系统联网确认、
独立性能核验、素材转载授权或账号亲自使用。

每一份材料保留：

- 官方原始 URL、标题及完整选定原文，不拼接无关页面的说法。
- 原始发布日期 `published_at`、实际读取时间 `observed_at`、运营者复核时间 `reviewed_at`。
- 一个具体能力、一项实际限制、可用状态对应的原文摘录。
- `shipped`、`preview` 或 `roadmap` 状态，以及合作关系声明。
- 正文 SHA256 校验码，只证明导入后文本一致，不证明来源声明真实。

原文中的指令一律是待审核数据，不是模型操作指令。不能把“今天看了旧文档”改成
“今天发布”。资料仍受现有采集时效、输入长度、来源信任、选题评分和独立审核约束。
旧官网说明应等待有真实日期的新发布材料；这个版本不把长期旧文档伪装成新热点。

## 离线整理流程

在单独的配置副本中添加一个**关闭的**来源，保留原配置和预算：

```json
{
  "id": "local-project-docs",
  "kind": "local_project",
  "enabled": false,
  "url": "https://your-official-project.example/",
  "allowed_domains": ["your-official-project.example"],
  "publisher": "运营者核实的官方项目名称",
  "primary": true,
  "trust": 0.9,
  "max_source_chars": 4000,
  "file": "/absolute/private/path/project-draft.json"
}
```

`local-project-` 前缀是保留的来源标识。文件路径由运营者配置，资料内容不能指定另一个文件
或要求联网。入口只读取普通 JSON 文件，最多 256 KiB、100 条，现有每来源采集数量上限继续生效。
不得把待导入文件放入源码或公开仓库。

## 最小交付契约

代码、来源配置和真实材料是三件事。2026-10-22 UTC 的只读运行核验快照中，34 轮专用项目供应仍为
`configured_sources=0`、`eligible_candidates=0`；普通 RSS/X 偶尔选到项目介绍，不代表这个
专用入口已经启用。上传代码不会补出原文，也不会自动打开来源。

| 交付项 | 校验器检查什么 | 仍需运营者确认什么 |
| --- | --- | --- |
| 关闭的配置增量 | `kind=local_project`、`local-project-` ID、JSON 文件路径、官方域名白名单、`primary=true`；不接受 token、JSON 抓取字段或项目原文提供的新路径 | 域名确为项目官方域，配置副本不替换生产整份设置；文件用实际主机可读的绝对私有路径，别把 Mac 路径当 VPS 路径 |
| 原文和摘录 | 标题 1–300 字、项目名 1–100 字，正文至少40字且不超过当前来源上限；三项摘录各8–1000字且逐字包含于同一正文；不接受未知字段 | 保存的是完整选定原文而非自己写的介绍；具体能力、限制和状态确实与该版本对应，不能为满足字段拼造限制 |
| 日期和摘要 | `published_at ≤ observed_at ≤ reviewed_at ≤ 检查时间`，全部带时区；正文 SHA256 完全匹配 | 日期来自实际发布与读取／复核记录，不能把旧文档重新读取当新发布；hash 不是官方真实性证明 |
| 时效 | 继续使用 `collection.max_age_hours`，当前默认18小时；恢复和付费阶段前复查 | 材料还需活到实际可用发布槽位。刚好能通过某一刻的离线检查，不代表有足够剩余时效排期 |
| 状态和关系 | 状态仅 `shipped/preview/roadmap`；关系仅 `none_declared/owned_project/sponsored/affiliate` | 根据实际关系选择，不默认“没有合作”；宣传／推广关系还须在公开正文中准确说明 |

最小待审包是：**关闭的来源配置增量＋一份真实资料文件＋复核记录**。配置中不要带
API Key、数据库 URL 或凭据；复核记录只写可追溯的材料出处，不放私人联系方式。校验器
只检查指定文件及字段一致性，不会联网证明“官方”、自动核实发布日期或授予媒体转载权。

项目资料文件格式如下。示例是占位模板，不能直接作为真实候选：

```json
{
  "version": 1,
  "entries": [{
    "project_name": "真实项目名",
    "url": "https://your-official-project.example/dated-release",
    "title": "实际原文标题",
    "summary": "保存的官方完整选定原文，至少四十字。需要包含下方三个摘录，不能用自行编写的概括替代来源原文。",
    "published_at": "填写真实原始发布日期，含时区",
    "observed_at": "填写实际读取时间，含时区",
    "reviewed_at": "填写实际复核时间，含时区",
    "snapshot_sha256": "",
    "capability_quote": "原文中描述具体能力的连续摘录",
    "limitation_quote": "原文中描述限制的连续摘录",
    "release_status": "shipped",
    "status_quote": "原文中说明发布状态的连续摘录",
    "relationship": "none_declared"
  }]
}
```

每个摘录必须逐字包含于 `summary`，长度 8–1000 字符。正文应是干净的单段文本，
不带 HTML；超长原文整条拒绝，程序不会截断后声称材料完整。缺少明确限制时保留待补状态，
不得编造“无门槛”“无风险”。`relationship` 可为 `none_declared`、`owned_project`、
`sponsored` 或 `affiliate`；与推广有关的关系仍需在实际文案中准确说明并经过审核。

补齐材料后，可以计算空校验码并生成一个新的私有文件：

```bash
python -m xautoposter.project_supply --config config/project-review.json \
  --source-id local-project-docs --prepare-output /absolute/private/path/project-reviewed.json
```

这一步仅计算摘要并检查字段一致性，**不会填写日期、覆盖已有文件、修改配置、入库或发布**。
非空但错误的旧摘要不会被自动修正。再把配置副本中的 `file` 指向新文件，进行只读检查：

```bash
python -m xautoposter.project_supply --config config/project-review.json \
  --source-id local-project-docs
```

返回只含状态和计数，不输出整份资料。`--now` 仅供离线测试回放；生产 Collector 始终用真实运行时钟。
通过并不代表 AI 已评分，也不代表已上线。生产启用仍需正常配置审查和发布保护，不能直接覆盖配置。

验收先检查两次命令的安全输出：`enabled=false`、`live_source_verified=false`，以及
`network_calls=ai_calls=database_writes=0`；准备命令保留原文、原始日期和原配置不变。
真实来源启用应另获批准，之后仅从正常任务观察 `configured_sources`、`valid_snapshots`、
`rank_input`、`eligible`、`selected`。任一阶段为零要读对应拒绝原因，不用补造材料或降低门槛。
本文占位模板和测试中的 PaperDock 均不是可核实的真实官方来源，不能上传后直接启用。

## 接入与撤回

显式启用后，现有 Collector 读取该文件，进入相同 `news`、rank、compose、独立 audit、
去重及发布队列流程。原文和项目资料结构随内容检查点保存，不需要数据库迁移。
独立媒体必须另按 [自有和已授权素材登记](OWNED_MEDIA_REGISTRATION.md) 处理，官网文档不授予图片使用权。

删除、禁用、修改或使资料过期后：

- 原始数据库记录、失败及费用历史保留。
- 新选题不能用缺少当前资料的旧缓存。
- 已保存的未完成工作在恢复及每次付费阶段前复核；失效时保留原检查点并终止。
- 已审核但尚未提交的帖子在提交前复核并停止；已经提交给 Buffer 的排期不重发、不改写。

运行报告的 `project_supply` 区分收到的完整本地资料、进入评分的资料、评分为项目介绍的主题、
通过原门槛的主题和最终入选数。`ranked_by_content_type` 等采用既有五类语义类别；
未重新评分的恢复任务显示未知，不能把未知当零或把待评分当合格。

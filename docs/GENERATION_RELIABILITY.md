# 生成中断与恢复 · 2026-10-14

## 这次修复什么

2026-10-13 20:43（北京时间）的正式任务已读取 RSS 和3条 X 快照、完成选题，但写稿请求未得到可用响应。数据库事件为 `generation_deferred`，请求账本的 compose 仍为 `reserved`，检查点停在 selected。约26秒的时间跨度与原25秒超时相符，但旧事件未保存具体网络类型，不能追认该历史错误一定是超时。

原 CLI 将 Buffer 的25秒等待设置也传给 OpenAI。现在只为 CLI 正式生成和 `run --dry-run` 的 AI 传输设置独立的120秒 timeout；Buffer、RSS、X读取和单轮8分钟 Actions 上限不变。120秒是 urllib 阻塞操作的等待参数，不是严格端到端总时长，也不是服务可用性保证。连接检查和其他独立工具不在此次改动范围。

这项传输参数作为 CLI 运行常量而不是编辑配置字段，不改变内容审批/检查点指纹；模型、推理设置、token上限、金额策略、85分门槛、15条上限和发布时间均保持。没有改变重试次数，没有把生成请求标为可安全重试，没有清空任何生产账本或队列。

## 状态与排查

进入生成后记录固定 `generation_stage`：collect、rank、compose、draft_check、audit、persist。该字段表示到达的阶段，不代表该阶段已成功完成。

生成网络异常会设置：

```json
{
  "status": "deferred",
  "editorial_outcome": "generation_deferred",
  "generation_stage": "compose",
  "generation_deferred": true,
  "generation_error_code": "network_timeout"
}
```

上述为故障测试示例，并非本次线上实际结果。固定错误代码区分超时、DNS、TLS、限流和服务端异常；未知或恶意异常代码统一为 network_unconfirmed，不记录远端正文、密钥或异常自由文本。模型输出不完整/不合契约时为 model_output_deferred + invalid_model_output。新诊断事件使用错误发生时的实际时钟，不再把延迟请求的错误记为开工时间。

独立审核正常拒绝低分草稿仍是 `complete` + `audit_rejected`，不能将质量不足误判为网络故障。金额/冷却门控单独标记 ai_budget_limited。生成中断后，先前已独立审核且仍有效的库存仍可按原保护规则提交；即使提交库存成功，整体补稿结果也为 deferred，并保留真实 submitted 计数。暂停及未知发布结果保护优先于 deferred。

CLI 对 deferred 返回非零；GitHub Actions 的 Live worker 因此不再绿色掩盖这类中断，现有 Failure notice 也会执行。远程控制台已有“暂缓执行”的状态映射，无需更改前端即可读取新状态；具体 generation_stage 和 generation_error_code 目前在 Actions JSON/私有数据库中查看，不能宣称旧控制台已展示所有新字段。

## 恢复与边界

保留原有检查点恢复：下一次允许的任务重新核对有效期、来源指纹和 X 证据后，从 selected/drafted 继续，不重复已经完成的选题。单轮不重试未知结果请求，同一个运行 ID/时间桶仍防重复；Buffer 未知提交仍必须先对账，绝不通过重发来确认。

不修改过去 reserved 的费用为0，不伪造已确认用量。没有拿到历史请求的服务商对账证据就继续保留预留记录。更长等待时间减少“在25秒提前放弃”的风险，但不能保证每个候选都达标或保证每日发满。

修复准备期间只读查询到旧版另一轮 `38448589863` 已于2026-10-14 02:40—02:41（北京时间）生成并提交1条；这是修复合并前的自然恢复，不能算本补丁的生产验收，也不等同 X 页面可见。

回归测试覆盖阶段失败、真实传输模拟超时只发一次且保留费用预留、严格错误白名单、审核拒稿、已审核库存、鉴权暂停、同轮防重、下一时间桶检查点恢复及 CLI 超时/退出码。使用本地临时 SQLite、假 AI/Buffer和拦截网络，不调用真实服务。合并后应核对新的正式任务 SHA、生成/审核/提交计数；源码/CI通过不能代替真实新版本发帖验收。

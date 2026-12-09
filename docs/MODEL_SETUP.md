# GPT-6.1 Sol 接口与密钥准备

本次工作环境完成了代码适配和模拟测试，尚未获得你的真实密钥。发布开关关闭，没有执行真实API调用或购买余额，个人项目权限尚未验证。密钥由你在本机终端或GitHub Secrets中输入，不发送到聊天。

v1.3.3已增加实际可执行的本地接入入口，你可以在Mac终端安全输入Key，而无需提供给聊天。操作见CONNECT_AI.md。本次工作环境仍未获得真实Key，真实权限尚未验证。仅接AI时无需先配置生产数据库：先用 `connect-ai`，再决定是否进行 `check-ai --paid` 小额测试；完整内容流程仍需下面的数据库和来源设置。

## 当前设置

- API模型ID：`gpt-6.1-sol`。名称带连字符；不使用聊天显示名gpt6.1sol。官方页面未列出日期snapshot，本项目使用该alias，后续更新需重新验证质量。
- 官方HTTPS Responses API，严格JSON schema输出，选题/写作/审核三个阶段均用Sol，不自动切换模型。
- `reasoning.effort=low`；官方支持low/medium/high/xhigh/max，不能none/minimal。
- `service_tier=default`：显式Standard，不继承项目auto档位，不启用Fast/Ultrafast。
- `prompt_cache_options.mode=explicit`，默认无断点。按官方文档，这种配置不读写提示缓存，适合每轮变化且相隔数小时的新闻。可配置implicit，但写缓存可能增加费用。
- 每阶段1800/3000/1600总输出token上限，包括推理。低成本上限可能导致incomplete；程序计费但拒绝不完整内容，不自动加大上限。真实联调后应看截断率调整。
- 输入UTF-8字节+1024作为保守大小估计，默认100,000，允许配置到200,000；为272K涨价门槛留余量。这是保守估计，不是官方token计数器。
- 月预算$4.50、日预算$0.15保持不变。缓存计数缺失会按最贵输入单价记账，超时保留预留；账本可能高于真实发票。不能控制其他程序、其他数据库账本、税费和未来改价。

## 成本影响

官方Standard/global、短上下文单价（每百万token）：普通输入$2、缓存读取$0.10、缓存写入$2.50、输出$10。推理已经计入output_tokens，不重复计费。超过272K输入整请求采用更高费率；本项目限制输入。区域、Fast/Ultrafast等溢价不在本项目支持的费用模式内。

按30天、每个活跃任务三阶段合计30,000输入/4,000总输出估算：

| 方案 | 每天任务 | 普通输入估算/月 | 所有输入写缓存时/月 |
|---|---:|---:|---:|
| 当前Sol四次任务 | 4 | $12.00 | $13.80 |
| 可选Sol六次任务 | 6 | $18.00 | $20.70 |
| 历史mini比较，不会自动采用 | 4 / 6 | $2.208 / $3.312 | 不适用Sol写缓存溢价 |

没有真实用量数据，不能承诺这些是实际月账单。保留现有预算意味着可能只完成部分批次，不能保证15～20条/天。可先缩减候选/摘要/历史上下文并测实际质量，再决定少发、明确选择混合模型或调整预算；本次没有上调预算。每次任务固定成本并不与发帖数量线性变化。

## 以后最少需要你做的步骤

1. 在自己的OpenAI Platform项目中准备有Responses权限的API key，并确认项目有Sol访问权限和可用余额。普通Platform API key按API计费，不能假设包含在ChatGPT订阅里。OAuth“Sign in with ChatGPT”是另一种路线，本项目当前未实现。
2. 在GitHub仓库 Settings → Secrets and variables → Actions 添加Secret `OPENAI_API_KEY`。密钥只由服务器/Actions读取；不要粘贴聊天、写进JSON、提交Git或放网页前端。
3. 正式连接阶段再配置数据库。保持AUTOPOST_ENABLED=false，执行一次`run --dry-run`验证真实模型、来源和费用；它会产生API费用，只隔离发布，不是免费demo。Buffer只读preflight不能验证Sol权限。
4. 查看内容、截断率和usage账本，再进行少量Buffer联调及启用发布。接入失败只提供脱敏错误码/请求ID，不提供key或请求Authorization内容。

现在只需离线运行：`python -m xautoposter demo`、`python -m xautoposter plan`、`python -m unittest discover -s tests -v`。

## 可维护的模型配置

当前配置在`config/settings.json`，已核实单价在`xautoposter/models.py`，加载时校验价格防止低估。价格变化先重新查官方文档，再同时更新两处与对应测试。

离线切换可执行`python scripts/set_model.py gpt-6.1-sol`。若你以后明确选择mini，可执行`python scripts/set_model.py gpt-4.1-mini-2025-04-14`。脚本同时更新模型/单价/兼容参数，保留预算、领域和发布开关，不连接账号。

官方参考及本次核实记录见VERIFIED_SOURCES.md。API真实权限、token分布及内容质量仍需后续联调。

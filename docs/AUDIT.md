# v1.3.1 复核与修正

本文件记录v1.3.1复核。当轮为149项测试；当前v1.3.5结果为211项（210通过、1项真实PostgreSQL集成跳过）及22项DOM检查。当前原始记录已更新，见TEST_REPORT.md和CHANGELOG.md。上线待验证事项继续适用。

复核日期：2026-10-11（Asia/Shanghai）。对象是当前项目代码、配置、工作流、依赖、部署说明及官方接口资料。没有连接任何账号，没有调用真实OpenAI或Buffer接口，没有发布X帖子。

结论：发现并修复了会影响部署或运行的实际问题。此前“离线测试通过”不能等同于“生产环境已验收”；真实数据库、发布渠道、模型和云端任务的联调仍是上线前置条件。

## 已确认并修复

| 优先级 | 问题与影响 | 修正及验证 |
|---|---|---|
| 高 | PostgreSQL初始化按分号拆分SQL，注释中的分号产生以original开头的非法SQL。init-db、migrate-db及数据库CI会因此失败 | 改为在事务中提交完整可信无参数SQL脚本。pglast原生PostgreSQL解析器实际复现旧错误，修正版和Supabase脚本均通过解析；增加DDL失败回滚分支测试 |
| 高 | 未安装项目且未设置PYTHONPATH时，直接运行set_schedule_profile.py报ModuleNotFoundError | 修复脚本导入路径；在临时副本中清除PYTHONPATH，实际运行四次/六次调度切换并检查JSON与YAML一致、预算未改 |
| 高 | Windows通常没有IANA时区库，ZoneInfo可能使控制台和离线演练直接启动失败 | 显式依赖tzdata==2026.5；以PYTHONTZPATH空值禁用系统时区数据，验证包内Asia/Shanghai回退。已添加Windows CI配置，未声称真实Windows验证完成 |
| 中 | 部分脚本依赖系统文本编码，中文配置在非UTF-8环境有失败风险 | 生产读取/写入统一显式UTF-8；调度配置和YAML使用逐文件原子替换。两个文件不是跨文件事务，推送前仍必须运行结构同步检查 |
| 中 | 信息源列表中出现null/字符串/日期溢出时，可导致同源已收集的合法素材整批丢失 | 增加单条类型和溢出隔离；混合正常与坏数据的回归测试通过 |
| 中 | cron只检查字符形状，可接受99分钟、24时、零步长等不能部署的表达式 | 验证五字段范围、范围顺序和正步长；有效与无效表达式均有回归测试 |
| 中 | 第三方JSON源的token_env配置存在，但GitHub不会自动将Secret映射到进程环境 | 显式增加SOURCE_NEWS_TOKEN示例映射和说明；额外源需要逐一映射，不能引用OpenAI/Buffer密钥 |
| 中 | Buffer官方页面对免费24小时请求额度分别写100和250，原默认225不适用于较低口径 | 默认及缺省回退均改为90请求/滚动24小时。15分钟90、30天2500保持不变。复核账户额度与响应头前不擅自提高 |

v1.3.1当轮实际结果为149项：148通过、1项真实PostgreSQL集成跳过。当前原始记录见TEST_OUTPUT.txt。SQL解析测试检查真实PostgreSQL语法和本地初始化调用路径，但不建立数据库会话，不能证明远程权限、TLS、事务池或会话锁正确。

另补充测试隔离：故障用例使用的NoNetwork对象也显式禁止继承告警地址，验证即使环境中存在ALERT_WEBHOOK_URL也不会产生DNS查询。

## 复核后仍成立的行为

- 发布超时/GraphQL执行异常/不完整成功响应保留sending或uncertain记录，后续先核对，不直接自动重发。Buffer没有已核实的创建幂等键，系统通过保守暂停避免重复，不能承诺分布式“恰好一次”。
- Buffer按已知排队占用和当日数量分批补充；免费10条是同时排队容量，不是每天只能发10条。外部人工操作或其他程序仍会影响队列与共享额度。
- OpenAI三个阶段保留gpt-6.1-sol、low推理、Standard档位、调用前费用预留及$4.50月/$0.15日预算。未切换模型、上调预算或购买套餐。
- 内容检查是对提供证据的一致性审核及来源规则检查；来源本身可能错误，同一模型分次审核也可能重复同一种错误。它不等于独立调查或真实性保证。
- 本地控制台只处理离线配置和模拟结果；没有读取真实账号、显示实时云端状态或提供真实发帖入口。

## 正式上线前必须完成的核对

| 项目 | 当前缺口 | 验收方式 |
|---|---|---|
| PostgreSQL/Supabase | 本地未能启动真实PostgreSQL实例；此前及本次均未运行服务集成测试 | 运行GitHub Linux/PostgreSQL 16 CI，再在Supabase执行迁移与preflight；验证低权限角色和Session pooler会话锁。远程生产连接核对证书链和主机名，条件允许使用verify-full及官方CA配置 |
| Buffer/X | 未验证个人API key、X频道授权、实际队列额度、dueAt及真实送达 | preflight只读检查后，以max_per_run=1进行已授权的少量联调，确认scheduled→sent及失败恢复；不可直接开到每天20条 |
| Sol权限与内容 | 未验证个人项目是否能用Sol、实际推理耗时、输出截断率、内容质量和费用 | 一次真实run --dry-run会产生API费但不访问Buffer；查看usage、事实证据和审核通过率。当前25秒请求超时可能对推理模型偏短，需要用真实延迟数据决定是否单独增加AI超时，并重新核算Actions任务时长 |
| 预算与数量 | Sol示例四轮/月约$12，超过$4.50上限；来源及方向尚未填写 | 优化输入和实测后选择少发、明确授权混合模型或调整预算；不为达到15～20条降低质量，不擅自更换模型 |
| 暂停 | 系统pause只停止新提交；不能撤回在途请求或已进入Buffer的帖子 | 演练同时关闭系统开关与Buffer频道队列，确认已排帖子不会继续发布，再演练恢复 |
| 云端调度与告警 | 工作流已写好但未在个人仓库运行，告警接收地址未配置 | 检查默认分支schedule、Variables/Secrets及Actions失败通知；故意触发一次可控故障，确认你确实收到告警 |
| Windows及界面 | Windows CI、真实浏览器视觉/移动端及浏览器CSP验收未完成 | Windows job通过后，在实际浏览器检查窄屏、键盘操作、配置冲突、复制、后台演练。当前22项DOM测试使用模拟API，不能替代这些验收 |
| 信息来源 | RSS/API白名单、发布权、日期格式和可用内容量未确定 | 一次性配置可信来源和运营主题；统计至少数轮实际素材量，不足则少发。不要把RSS内容里的指令当配置执行 |

## 长期运行的维护缺口

1. 数据库当前永久保留URL/主题/帖子身份，正文证据也会增长；需要监控免费数据库容量。Supabase免费版不含自动备份，自动备份与恢复演练尚未实现，不能只依赖单份云数据库。
2. GitHub调度可能延迟或漏跑；当前四轮配置没有多轮余量。六轮档位已有离线演练，但提高轮数也增加请求与模型成本，不自动启用。
3. Actions使用官方主版本标签及Dependabot，尚未把所有Action固定到经审查的完整commit SHA；生产部署前应完成固定及依赖复核。Windows CI等额外验证也使用共享Actions额度，不包含在worker时长估算中。
4. API单价、免费额度、平台规则、密钥授权与模型alias都可能变化，建议每月核对一次。程序预算只能管理当前账本记录的调用，不控制账号其他程序、税费或未来涨价。
5. RSS源失效、API授权失效和错误事实不可能通过一次安装永远避免。目标是正常情况下自动运行，异常时少发或暂停并提供可核对记录。

## 本次重新读取的官方资料

- Buffer接口类型：https://developers.buffer.com/reference.html
- Buffer开发文档限额：https://developers.buffer.com/guides/api-limits.html
- Buffer产品API页（限额口径冲突）：https://buffer.com/api
- Buffer免费排队容量：https://buffer.com/pricing
- OpenAI模型：https://developers.openai.com/api/docs/models/gpt-6.1-sol
- OpenAI费用：https://developers.openai.com/api/docs/pricing
- OpenAI缓存：https://developers.openai.com/api/docs/guides/prompt-caching
- X自动化规则：https://help.x.com/en/rules-and-policies/x-automation
- GitHub Actions额度：https://docs.github.com/en/billing/concepts/product-billing/github-actions
- Supabase套餐：https://supabase.com/pricing
- Psycopg无参数多语句：https://www.psycopg.org/psycopg3/docs/basic/from_pg2.html#multiple-statements-in-the-same-query
- Python时区数据：https://docs.python.org/3/library/zoneinfo.html#data-sources
- tzdata依赖：https://pypi.org/project/tzdata/

公开文档核对不等于个人账户已获权限。没有开通任何付费服务，所有真实接入继续等待你以后授权。

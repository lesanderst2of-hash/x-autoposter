# 接入真实账号与单帖表现

动态策略需要先确认“哪个账号、哪一条帖子”，再收集同一时间窗口的真实表现。本流程使用现有 Buffer 只读权限、发布请求账本与私有分析表；不安装定时器、不改发帖配置，也不触发公开测试帖。

下列命令在已审核代码的根目录、已载入原服务环境的维护会话中执行。不要把 API 密钥、数据库连接串或服务器私钥贴到聊天、命令参数或版本库。`ACCOUNT_ID`、`LOCAL_POST_ID`、`PATH_TO_REAL_CSV` 是需要替换的占位符。

## 1. 核验账号身份

先查看计划；不带 `--execute` 时不读取配置、凭据或数据库，也不调用 API：

```sh
python -m xautoposter.analytics_bootstrap account
```

实际核验使用已有服务器配置，读取一次配置中指定的 Buffer 频道：

```sh
python -m xautoposter.analytics_bootstrap --config /var/lib/xautoposter/config/settings.json --execute account
```

工具校验 Buffer 频道 ID、所属组织、`twitter` 服务及连接状态，再使用 `Channel.serviceId` 核验 X 数字账号 ID。Buffer 的频道 ID、用户名与被引用帖的作者 ID 都不能替代它。已有账号配置或环境变量与读取结果不一致时停止。

此命令仅返回身份核验结果，不修改服务器或控制台配置。发布任务和控制台应使用同一个已经核验的 `ANALYTICS_ACCOUNT_ID`；生产配置变更仍走现有人工审查，保留当前有效配置中的每日目标与其他设置。

官方依据：[Buffer Channel 字段](https://developers.buffer.com/types/Channel.html)、[查询参考](https://developers.buffer.com/reference.html)。字段文档核对于 2026-10-18；实际账号身份必须由已授权频道的真实返回确认。

## 2. 登记已发布帖子

先用核验得到的账号 ID 检查已有发布账本，再显式登记：

```sh
python -m xautoposter.analytics_cli --cloud --account ACCOUNT_ID inventory
python -m xautoposter.analytics_cli --cloud --account ACCOUNT_ID inventory --apply
```

登记只写既有分析表，不改正文、Buffer 队列或发送状态。登记后仍可能不知道该帖实际的 X ID；来源链接及原生引用目标不能作为自身帖子身份。

旧帖的格式推断标签不会自动成为新策略的训练标签。需要人工按原内容确认目的分类时，使用现有 `label` 命令追加明确依据，保留旧记录。不要因为某条曝光高就改它的分类。

## 3. 核验并绑定一条真实 Buffer 回执

选择一条已经登记、状态为已发布的本地帖子，核验真实回执：

```sh
python -m xautoposter.analytics_bootstrap --config /var/lib/xautoposter/config/settings.json --execute post --account ACCOUNT_ID --post-id LOCAL_POST_ID
```

核对结果后，可用同一命令显式保存绑定：

```sh
python -m xautoposter.analytics_bootstrap --config /var/lib/xautoposter/config/settings.json --execute post --account ACCOUNT_ID --post-id LOCAL_POST_ID --apply
```

每次最多进行一次账号查询和一次指定帖查询，不遍历历史、不自动重试。回执必须与指定 Buffer 帖 ID、频道、已发送状态、实际发送时间及固定发布内容一致；原生引用还要验证引用目标。返回的 `externalLink` 必须属于实际发布的自身 X 帖，不能等于被引用原帖。

保存绑定只调用现有分析身份接口，依据记为 `buffer_receipt`。如果已登记账号、Buffer ID、文本摘要、时间或已有 X ID 不一致，停止处理，不覆盖旧身份。该操作不隐式登记帖子、不安装表、不写表现值。

身份查询不请求 `metrics`，不需要为了绑定帖子而启用 Insights。真实执行仍会消耗已有 Buffer 请求额度，并写入原来的费用／调用账本及必要的限流状态；在月、日及十五分钟窗口内都至少预留 10 次调用给正常发布。额度或冷却不允许时停止，不能称为零数据库写入或无限免费读取。

## 4. 生成采样清单

```sh
python -m xautoposter.analytics_cli --cloud --account ACCOUNT_ID collection --days 28 --limit 200
```

这是完全只读的 JSON 清单，不调用 API、不写数据库。它列出已登记帖的本地 ID、Buffer ID、已核验的 X ID／链接、目的标签与依据、发布时间、72 小时采样开始时间及 96 小时截止时间。

清单优先列出当前可采和即将可采的帖子，再展示已经错过窗口的帖子，并明确范围与截断情况。没有登记帖、身份未绑定、标签仍属旧格式推断或指标不完整时，保留相应缺口；不会把空清单称为数据已接通。

清单中的空白 CSV 行仅供填写真实导出值。指标保持未知，`source_updated_at` 与 `observed_at` 保持空白，不预填当前时间或窗口时间。现有快照的覆盖情况另行显示，避免把模板当作已测量数据。

## 5. 按真实时间与原始口径导入

先检查原始导出的列名和统计含义，再映射到单帖 CSV：

```sh
python -m xautoposter.analytics_cli --cloud --account ACCOUNT_ID csv posts PATH_TO_REAL_CSV
python -m xautoposter.analytics_cli --cloud --account ACCOUNT_ID csv posts PATH_TO_REAL_CSV --apply
```

`source_updated_at` 表示来源指标实际更新到的时间；`observed_at` 表示取得数据的时间。用于 72 小时策略的来源时间必须在发布后 72 至 96 小时内。现在取得的旧帖累计值不能倒填成历史快照；真实保存于该窗口的旧导出可以之后再导入。

分析固定选取窗口内最早的真实快照。如果它缺少某项指标，之后导入的较晚快照不会替换这份已选证据；同一来源更新时间也不能用不同数值覆盖。采样清单显示的缺口以这份实际选中的快照为准。

曝光、回复、单帖主页点击及单帖归因新增关注分别填写。来源明确给出零才填 `0`；没有这一指标就留空。账号日主页访问、净增关注或粉丝总数使用账号日导入，不分摊给各条帖子。

目前实现的 Buffer 与 X 官方适配器都不能提供完整的 X 单帖归因新增关注。CSV 的可填写列不证明真实导出包含它。只有来源实际提供该指标时才填入；否则可以查看已知表现，动态比例继续积累样本。[策略规则与来源能力](ADAPTIVE_CONTENT_STRATEGY.md)保持不变。

## 6. 验收接入结果

先查看真实报告与不落库的策略预览：

```sh
python -m xautoposter.analytics_cli --cloud --account ACCOUNT_ID analyse --provider csv --hours 72
python -m xautoposter.analytics_cli --cloud --account ACCOUNT_ID adaptive --provider csv --config /var/lib/xautoposter/config/settings.json
```

验收应同时核对：实际部署版本、有效账号配置、分析登记／绑定、真实快照时间和字段覆盖，以及下一次自然发布运行记录中的 `content_strategy`。表已经存在、代码已经合并或手动生成过报告，单独一项都不能证明生产任务已经采用动态策略。

没有足够完整样本时，正确结果是继续积累，不能通过补零、换成点赞、清空历史或放宽门槛让它看起来已经开始调整。维护期间不额外运行发帖周期，不以公开发测试帖验证接入。

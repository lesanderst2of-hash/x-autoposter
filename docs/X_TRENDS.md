# X华语热点追踪

这个模块为选题提供可核对的公开帖子样本：按单帖互动与新鲜度排序，保留原帖和来源依据；同一帖取得多次有效快照后再比较增长，报告同时显示样本中的作者数。合格素材交给已有撰写与审核流程。界面显示的是本项目监测池中的热度，不是“全X华语圈官方热榜”。它不会因为热度高就把传闻、个人指控或行情猜测当成事实，也不保证帖子流量。

默认追踪关闭。没有X API读取凭据时，可以查看配置和待连接状态，不会向X发起请求或产生新增X读取费用。已有每天15条随机发布排程仍由原发布控制管理，保存读取凭据不会改变发帖开关。

## 数据来源与覆盖范围

采集只通过官方 `https://api.x.com`，主要使用：

| 用途 | 请求 |
| --- | --- |
| 最近7天内的关键词、标签与观察账号帖子 | `GET /2/tweets/search/recent` |
| 刷新上一轮已观察帖子的公开互动数 | `GET /2/tweets?ids=…` |
| 可扩展的指定用户公开时间线 | `GET /2/users/{id}/tweets` |

搜索结果每页可取10–100条，本项目默认每2小时只取一页10条，不自动追分页。第二轮起，对仍在素材时间范围内的上一轮帖子另做一次批量刷新，最多与每轮采样数相同；刷新不展开作者。这样新帖发现和旧帖增长都能观察，避免只读取最新10条而一直没有可比较的帖子。[官方近期搜索](https://docs.x.com/x-api/posts/search-recent-posts)、[帖子查询](https://docs.x.com/x-api/posts/lookup/introduction)、[用户时间线](https://docs.x.com/x-api/users/get-posts)。

检索范围由关键词和观察账号池决定，不能覆盖全部华语用户。官方当前语言运算符表分别列出 `lang:zh-CN` 和 `lang:zh-TW`；`lang:` 需要结合关键词、`from:` 等独立条件。语言识别也可能漏掉中英混写，不能据此判断作者的国籍或身份。[官方搜索运算符](https://docs.x.com/x-api/posts/search/integrate/operators)。

地域趋势与个性化趋势可以提供候选词，但它们分别按地点或账号兴趣返回，并没有一个“全部华语用户统一排名”的语言维度接口。因此本项目用“监测池热点”描述结果。[地域趋势](https://docs.x.com/x-api/trends/trends-by-woeid/introduction)、[个性化趋势](https://docs.x.com/x-api/trends/personalized-trends/introduction)。

## 指标与全文

帖子样本保留原帖ID、作者ID、原链接、发布时间、实际采集时间与公开互动快照。当前报告使用 `public_metrics` 的点赞、回复、转帖、引用和展示次数，分数结合互动总量、同帖增长和新鲜度；这是启发式样本排序。缺失值必须保留为未知，不能伪造为0，也不能根据互动数推出某项新闻属实。互动增长需要同一帖子至少两次有效采集，首轮只能标成静态热度。[官方公开指标](https://docs.x.com/x-api/fundamentals/metrics)。

长帖应优先读取完整正文，不能从截断文本补写作者观点。官方Data Dictionary将 `note_tweet` 描述为长帖全文；采集、归因和写稿都以实际取得的正文为边界。引用帖、转帖、同来源转载也不能自动算成独立事实核验。[官方Data Dictionary](https://docs.x.com/x-api/fundamentals/data-dictionary)。

官方文档目前存在字段命名差异：Recent Search Reference列出 `post.fields`、`note_post`、`referenced_posts`，而Quickstart、Fields和Data Dictionary仍使用 `tweet.fields`、`note_tweet`、`referenced_tweets`。程序采用成熟的 `tweet.fields` 请求方式，并兼容识别返回对象的对应名称；本轮没有真实X API联调，不能声称账户访问或别名已实测。取得凭据后需要一次明确授权的付费只读验证。[Reference](https://docs.x.com/x-api/posts/search-recent-posts)、[Quickstart](https://docs.x.com/x-api/posts/search/quickstart/recent-search)、[Fields](https://docs.x.com/x-api/fundamentals/fields)。

## 读取凭据与启用

读取公开数据需要X开发者账户和应用的Bearer Token。这项凭据保存为 `SOURCE_X_BEARER_TOKEN`，与Buffer发帖凭据分开。[官方获取访问权限](https://docs.x.com/x-api/getting-started/getting-access)。

以后取得凭据时，可以双击项目根目录的 `connect-x-tracker.command`，或在项目终端运行：

```sh
python3 scripts/connect_x_tracker.py
```

工具只接受本机交互式终端的隐藏输入，把读取凭据原子保存到项目 `.env`（Mac权限600），保留原有密钥和开关。它不联网、不验证认证与余额、不自动启用追踪，不接受命令参数或管道中的凭据，也不安装软件。成功提示“仅保存本机读取凭据，尚未验证访问资格”。不要将 `.env` 上传到仓库或把Token发到聊天。

云端启用需要同时完成：

1. 私有仓库GitHub Actions **Secret**：`SOURCE_X_BEARER_TOKEN`。
2. GitHub Actions **Variable**：`X_TRACKER_ENABLED=true`。
3. 项目配置：`x_tracking.enabled=true`。

本机保存不会自动把Token传到GitHub，也不会改变以上开关。正式启用之前，需要按自己的X API账户确认访问资格、余额和读取费用，再进行真实只读联调。关闭追踪时不调用X；正常发帖仍需要已有发布控制全部满足。

`python -m xautoposter track-x` 只查看本机状态或已保存的 `reports/x-trends.json`，不读取凭据或联网；加 `--paid` 才进入付费读取流程，仍须以上启用条件全部满足。云端 `.github/workflows/x-tracker.yml` 每2小时独立触发，手动运行默认 `status`，选择 `sample` 才进入付费读取步骤。产物名为 `x-trends-public-sample`。它不调整现有每日15条随机发帖排程，也不执行发帖。

## 独立于AI的X费用

截至2026年10月12日，X官方文档列出按资源读取计费：帖子 `$0.005/条`、用户 `$0.010/个`。作者expansions会返回用户资源，因此可能产生额外读取费。API访问使用预购积分；本项目不会替用户开户、买积分或开启自动充值。[官方定价](https://docs.x.com/x-api/getting-started/pricing)。

在默认一页10帖的采样下，首次搜索若返回10个新帖子和10个新作者，按公开单价估算约 `$0.15`。后续采样若另外刷新10个旧帖，把这些资源也全部按本轮收费估算，则约 `$0.20/轮`；每2小时一轮、每天12轮约 `$2.40/天`，30天约 `$72`。这是按返回资源数和公开单价计算的容量估算，不是固定账单、硬上限或实际费用回执；调整采样数会改变估算。

官方通常在一个UTC日内对同一已收费资源去重，但明确将它称为软保证；不能承诺刷新旧帖免费。真实费用还受返回数量、作者复用、失败请求的计费结果、账户单价和服务状态影响。OpenAI费用账本不代表X账单；取消AI金额上限也不会自动充值X账户。[官方计费与去重说明](https://docs.x.com/x-api/getting-started/pricing)。

请求速率限制和费用是两件事。官方提供 `x-rate-limit-*` 响应头，可供后续访问额度诊断使用；当前采样遇到429、余额不足、网络失败或响应无法确认时停止本轮，不自动追加分页或立即重复调用。官方自助Recent Search查询长度为512字符，文档中的4096是更高访问级别的上限。[官方速率限制](https://docs.x.com/x-api/fundamentals/rate-limits)、[搜索级别限制](https://docs.x.com/x-api/posts/search/integrate/operators)。

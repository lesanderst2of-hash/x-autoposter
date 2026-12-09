# X 来源使用原生引用帖

更新：2026-10-17。

## 发布后的形式

正文实际引用 X 原帖时，发布适配器把一条经过审核的来源链接转换为原生引用帖：自己的评论在上方，来源原帖卡片在下方。被引用原帖的链接从发送正文中移除，归因由引用卡片承载。原帖的图片、视频随引用展示，不再作为自己帖子的独立附件重复提交。

此功能适用于带有实际引用证据的 `x.com` / `twitter.com` 帖子地址，包括采集器使用的 `https://x.com/i/web/status/<id>`。资料不足、未实际引用的链接、个人主页、短链接和普通新闻网页不转换。多个不同来源中只引用一条 X 原帖，其他来源链接继续保留，避免丢失出处。

审核通过的正文、来源 ID、事实证据和私有审批凭据保持原样保存；只有交给 Buffer 的发布表示发生变化。因此历史记录或审批页中仍可能看到完整来源链接，这不等同于实际发送的正文。

## Buffer 接口

使用现有 `createPost` 调用与原定 `dueAt`，无需新的 X API 凭据或额外采集请求。输入为：

```json
{
  "text": "审核通过的评论",
  "assets": [],
  "metadata": {
    "twitter": {
      "retweet": {
        "id": "原帖的数字 ID",
        "comment": "审核通过的评论"
      }
    }
  }
}
```

以上仅展示发生变化的字段；频道、排期方式及其余现有参数沿用原流程。输入中的 `retweet.comment` 是 Buffer 官方提供的引用评论字段。顶层 `text` 同步为相同评论，便于读取并核对发布结果；接口文档未承诺两者不一致时的优先级，程序不发送不一致值。引用帖不设置仅供原创帖使用的 `metadata.twitter.isAiGenerated`。

所有创建、列表和按 ID 查询共同读取：

```graphql
metadata {
  __typename
  ... on TwitterPostMetadata {
    retweet { id url }
  }
}
```

返回的引用身份位于 `post.metadata.retweet.id`，不是输入的 `metadata.twitter` 层级。程序同时核对评论、被引用的原帖 ID、频道和排期。名义上创建成功但没有正确引用身份时，仍作为发送结果不明处理。

## 失败恢复与旧记录

- 自动流水线在原子领取待发记录时，把实际评论及原帖 ID 写入已有 `evidence_json.publication`，先保存发送意图，再调用创建接口。
- 手动单条新闻流程在私有本机账本中保存实际评论和 `quote_id`。旧账本自动增加一个可空字段；恢复时无需重新生成正文或重开审批凭据。
- 超时、未知响应、引用身份不符时只核对，不自动重新创建。原生引用明确被拒绝时也不改成裸链接再次尝试。
- 已有普通新闻附件仍使用原来的媒体提交方式；只有明确的媒体输入错误才允许既有的一次清空附件重试。
- 更新前已领取、排队或结果不明的记录没有新的发送意图，继续按原始完整正文核对。不能把一条新引用帖错误认作旧裸链接帖，也不能把缺失引用的返回误认作新提交成功。
- 平台字数检查使用实际发送的评论；审核证据和内部去重仍使用保存的完整版本。

## 生效范围

代码更新到实际运行实例后，新提交的合格 X 来源帖子自动采用引用格式，包括此前已生成、尚未提交的待发稿。每日随机连续五小时停发、现有发帖总量和排期时间继续由原调度器控制。

已经进入 Buffer 的旧排期以及已经发布的帖子不会被这次代码更新自动修改。需要调整旧排期时，应在 Buffer 中核对具体帖子并编辑为引用；避免删除后盲目重发。

本次无需修改主数据库表结构、依赖或有效配置。`xautoposter/database.py` 的原子领取代码属于现有部署保护范围，仍须通过服务器的正常发布流程，不能用合并到 main 代替实际运行版本确认，也不能修改保护规则来跳过检查。发布完成后应核对运行版本，并查看随后正常排期的第一条引用帖在 Buffer 和 X 上的实际呈现。

回归测试使用离线响应和临时数据库，覆盖引用身份、旧记录兼容、超时恢复、来源证据、平台字数、媒体与去重。它们验证本地实现；实际账号的 Buffer 受理及 X 卡片显示需要上线后的真实回执确认。

## 官方接口依据

- [RetweetMetadataInput：原帖 ID 与引用评论](https://developers.buffer.com/types/RetweetMetadataInput.html)
- [TwitterPostMetadataInput：retweet 字段](https://developers.buffer.com/types/TwitterPostMetadataInput.html)
- [CreatePostInput](https://developers.buffer.com/types/CreatePostInput.html)
- [Buffer 类型参考：TwitterPostMetadata 与 RetweetMetadata](https://developers.buffer.com/reference.html#TwitterPostMetadata)


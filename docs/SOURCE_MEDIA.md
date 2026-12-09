# 来源图片、视频与适度转载审核

更新：2026-10-18。沿用已有素材分享，新增具体媒体使用授权的核对；本文说明代码候选，线上生效须同时核对实际运行版本与有效配置。完整变更和本次离线结果见 [项目介绍与文风说明](PROJECT_EDITORIAL.md)。

## 发出来是什么样

普通新闻帖子由简短来源说明或评论、该来源的图片/视频、原文链接组成。实际引用 X 原帖时，默认采用[原生引用卡片](NATIVE_X_QUOTES.md)：自己的评论在上方，原帖在下方，移除这条来源的裸链接，也不重复提交原帖的图片/视频。新稿只有在所有者明确登记独立附件用途，并在独立审核前固定素材意图时，才可采用附件加原文链接；已有引用意图及排期不变，具体见[自有或明确授权素材登记](OWNED_MEDIA_REGISTRATION.md)。只有正文实际引用的来源可以提供附件；模型不能自行找图、拼接无关来源或把他人素材说成自己拍摄。短小原文摘录由程序明确标注；普通中文转述也可以独立成帖。

素材来自已有采集结果：RSS 的 enclosure、media:content、正文 img/video，官方 JSON 明确提供的媒体字段，以及已通过现有验证的 X 原帖快照。X 扩展媒体字段与原帖关联保留，不增加新的采集任务或自动回复。已知 X/Twitter 页面、t.co 链接及与原文相同的地址不能当作附件或缩略图。合法无扩展名的 CDN 地址仍可作为候选，是否实际返回兼容媒体由 Buffer 最终校验。

优先选择实际引用的一手来源；同一帖只取一个来源的素材。支持最多4张静态图、1个GIF或1段视频；视频存在时优先视频，其次GIF、静态图。只使用公开 HTTPS 媒体地址，已知含临时签名、凭据或本地地址的链接会被丢弃。程序不下载、上传或新建媒体存储服务。

已知超过限制的文件会被跳过：静态图5MB、GIF15MB、视频512MB；已知视频时长须为0.5至140秒。未知大小或时长不直接阻止尝试，最终兼容性由 Buffer/X 决定。无法使用视频时可取来源提供的预览图；没有合格附件则保留文字和来源链接。来源的文字上下文仍是事实依据，不能根据文件名、缩略图地址或未读取的视频猜测画面、对白和结果。

## 审核设置

以下均为 `editorial` 下的配置：

| 设置 | 默认值 | 作用 |
|---|---|---|
| `min_value_score` | `65` | 新鲜、有具体看点且来源充分的素材可进入撰写 |
| `min_quality_score` | `70` | 清楚、准确、归因完整的成稿可通过独立审核 |
| `allow_attributed_reposts` | `true` | 允许有出处的转述及可信一手来源的短摘录 |
| `include_source_media` | `true` | 从实际引用来源携带已有使用授权的可用图片、GIF或视频 |
| `source_media_permissions` | 缺失等同 `[]` | 所有者确认的逐素材授权；未匹配则只省略附件 |
| `include_source_url` | `true` | 保留原文链接，也是转载和媒体功能的必要条件 |
| `min_trust` | `0.8` | 沿用来源可信度门槛 |

不强制每条提供新观点、反转、笑点或精巧结尾。审核的 `original` 字段检查是否如实归因；正确标明来源的分享可以通过。逐字摘录限于一个实际引用的可信一手来源，正文最多280字符，程序添加“原文摘录（来源见链接）”标识；二手报道仍需准确转述，不冒充已核对的原话。政治排除、事实与数字核验、时效、去重和账号平台约束继续执行。

预览展示层不再写死85分：只展示上游已审核通过的记录，审核门槛由有效配置决定。图片、视频的可选性不会单独造成正文拒稿。

### 具体素材授权

公开地址、原文链接或图片旁的归因不能证明有重新上传到 X 的权利。`source_media_permissions` 只从所有者的本地有效配置读取，不接受 RSS、页面、X 快照或模型输出中自述的授权。每项精确绑定 `source_url`、`media_url`、`scope=x_attachment`、`basis` 与核对记录 `reference`，最多 200 项；`basis` 可为 owned、permission、license、public_domain，后两者还必须有 `evidence_url`。这些是所有者核对记录，程序不代替权属或许可条款判断。

下面只演示字段，所有地址和记录号都是占位内容，未写入实际配置，也不是可用授权：

```json
{
  "source_url": "https://example.com/project-demo",
  "media_url": "https://example.com/assets/demo.png",
  "scope": "x_attachment",
  "basis": "permission",
  "reference": "EXAMPLE_ONLY-owner-checked-permission-record"
}
```

素材选择及实际创建前都检查当前授权；移除授权后旧的媒体证据不能绕过检查，视频预览图也须匹配自身地址。未授权时保留正文、引用和出处，已经提交给 Buffer 的帖子不改。没有新增下载、图像生成、上传或视觉识别调用；未读取的画面不能成为文中事实。

## 发送失败与状态

普通新闻媒体使用 Buffer 的 `CreatePostInput.assets` 有序数组，图片/GIF采用 `image.url`，视频采用 `video.url`，正文和来源链接与独立审核通过的版本一致。X 原生引用使用 `metadata.twitter.retweet` 和空 `assets`，其来源归因由卡片承载；保存的审核正文及事实证据仍然完整。

- 明确收到媒体相关 `InvalidInputError`：允许再提交一次完全相同的正文、频道与排期，只把 `assets` 清空。记录 `media_delivery.status=text_fallback`，保留原始媒体证据和来源。
- 超时、连接中断、GraphQL错误、未知响应或提供方结果不明：不再次创建帖子，进入既有只读核对流程。
- 队列、账号权限或非媒体输入错误：按既有流程处理，不把它们伪装成媒体失败重试。
- 确认受理媒体后记录 `media_delivery.status=attached`。这表示 Buffer 接收了带附件的提交，不等同于已经在 X 上可见。

自动流水线在文字回退前再次检查暂停状态；手动单条新闻入口则把一次回退绑定到已批准的同一请求，仍最多创建一条新帖。任何路径都不允许第三次创建尝试。

本机预览与云端控制台展示来源素材数量、查看链接和附件状态。云端已保存帖子仅在 `ready` 且无回执时显示“待附加”；已经提交、但经只读恢复仍没有媒体回执时显示“素材状态未确认”。控制台不自动加载第三方图片/视频，也不返回整份内部证据。

## 保存与旧数据兼容

媒体保存在既有内容任务检查点和帖子的 `evidence_json` 中；不增加数据库表、字段、SQL迁移或访问权限。旧的无媒体记录继续作为文字帖处理。

RSS 的历史新闻表沿用原字段。新采集的媒体只有在来源、地址、标题、摘要和发布时间均与候选一致时才补到候选上，避免新页面素材误配旧事实。已开始的内容任务可从持久检查点恢复媒体；若旧新闻未保留媒体且本轮来源不可用，则继续走文字路径。

## 更新到正在运行的实例

仓库默认配置不等于服务器实际配置。现有服务器从 `/var/lib/xautoposter/config/settings.json` 读取配置；更新时备份原文件，只把上表中的目标值与现有运营设置合并，保留已有来源、运行频率、队列和费用设置。`include_source_media` 缺失时兼容为开启；`allow_attributed_reposts` 缺失时仍为关闭，因此仅更新代码不足以启用所有转载规则。

服务器的 `deploy/autodeploy/controller.py` 会把本次涉及的 `config/`、`xautoposter/config.py` 和 `xautoposter/database.py` 归为受保护改动，进入 `manual_review_required`。即使没有数据库迁移，也要按现有人工发布流程检查精确版本、配置备份、隔离验证、工作锁、健康检查和回滚。不能用 main 已合并或本地测试通过代替运行版本确认。详细流程见 [服务器部署说明](../deploy/README.md) 与 [自动更新边界](../deploy/autodeploy/README.md)。云端控制台还需发布对应 Worker/静态资源。

2026-10-17 的原媒体版本使用离线夹具和临时账本验证，未调用真实 AI、Buffer 创建接口或公开发帖；其历史结果为 Python 1170 项中 1165 通过、5 跳过，Node 284 项通过，本机 DOM 76 项与云端 DOM 29 项通过。2026-10-18 增量的完整结果见 [本次验收](PROJECT_EDITORIAL.md)，不能把两次计数相加。媒体最终能否被线上 Buffer 拉取、在 X 正常呈现，仍需获准上线后核对实际发布结果。

## 接口依据

- [Buffer AssetInput](https://developers.buffer.com/types/AssetInput.html)
- [Buffer CreatePostInput](https://developers.buffer.com/types/CreatePostInput.html)
- [Buffer 媒体托管要求](https://developers.buffer.com/guides/hosting-media.html)
- [Buffer API调用与创建重试说明](https://developers.buffer.com/guides/efficient-api-usage.html)
- [Buffer 对 X 的媒体支持](https://support.buffer.com/en-us/articles/using-xtwitter-with-buffer-nA84XnWtuU)

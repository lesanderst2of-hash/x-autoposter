# 信息源扩充与零素材诊断 · v1.6.3

用户上传news-live-test.json显示2026-10-12 00:37北京时间Buffer认证成功，最近18小时合格素材0，AI调用0、新增费用0、创建0。source_errors为空不等于所有文章都新鲜；原报告缺少逐条筛选统计，不能断言都是过期。

## 免费Mac入口

已经扩源的当前用户用新版repair-rss.command免费复查即可。新安装需要扩源时：关闭旧控制台，完整解压新版为独立文件夹，双击新版expand-sources.command。先校验/备份并更新桌面原x-autoposter，再对原配置执行明确扩源，随后免费抓取公开RSS诊断。使用原Python，清除不可信PYTHONPATH/PYTHONHOME，不自动安装、不读.env、不连接AI/Buffer/生产数据库，不启用连续发布。

完成后反馈原项目reports/source-diagnostic.json。reports/source-expansion.json记录追加了哪些ID，不含Key。现在可执行，不需等北京时间08:00；该时间只关系到后续付费测试的UTC日额度。

命令行可在原目录运行 `python3 scripts/expand_sources.py --check` 只检查、不改配置；不带--check执行追加。随后 `python3 scripts/source_diagnostic.py` 单独读取RSS。无需登录RSS提供方，无需购买套餐。

## 新配置

| 来源ID | 官方地址 | publisher与用途 |
|---|---|---|
| cloudflare-changelog | https://developers.cloudflare.com/changelog/rss/workers-ai.xml | Cloudflare Workers AI产品更新（范围收窄），模型能力/价格机制/开发平台变更，细微更新须通过价值审核 |
| cloudflare-blog | https://blog.cloudflare.com/rss/ | Cloudflare，互联网/网络/开发产品解释；与同公司changelog不算独立来源 |
| aws-whats-new | https://aws.amazon.com/about-aws/whats-new/recent/feed/ | AWS，公开产品更新；并非使用AWS付费推理或部署 |
| google-research | https://research.google/blog/rss/ | Google，研究和方法；以“研究报告/机构称”表述，不夸成已经独立验证 |

原四个默认源保留，明确执行后通常为8个；已有自定义或关闭项可能使实际数量不同。配置在config/sources.expansion.json，全部公开RSS、窄域名白名单、无token，trust默认0.90仅为可改的机构身份先验，不能担保内容真伪。

核验日期2026-10-12北京时间。Cloudflare官方[RSS目录](https://developers.cloudflare.com/fundamentals/new-features/available-rss-feeds/)和[消费说明](https://developers.cloudflare.com/fundamentals/new-features/consuming-rss-feeds/)明确提供changelog订阅；AWS[What's New](https://aws.amazon.com/new/)提供RSS入口；Google[Research Blog](https://research.google/blog/)确认官方研究渠道。RSS地址的公开抓取服务返回XML/RSS内容类型，但无法交付原始XML用于本程序解析，不能算Mac/Actions运行验证。

本工作环境也真实尝试了全部八源，均dns_failed，AI/Buffer为0，详见SOURCE_EXPANSION_NETWORK.json。没有绕过网络限制或降低TLS要求。用户Mac最新8源报告确认其中6源可读（包括新增Cloudflare Blog和AWS），剩余两个未完成请求；新增网络原因尚需进一步核对。机构周末更新可能很少，扩源并不能保证马上产出新闻。默认18小时、最多12候选、每源25条、并发3、质量/政治规则都保持。

核验中未采用NVIDIA RSS，其官方[订阅条款](https://www.nvidia.com/en-us/about-nvidia/rss/)限制非商业用途；也没有把Hugging Face混有社区投稿的博客统一标成官方一手公告。未来扩展可在满足授权/来源身份要求后单独配置。

## 偏好与恢复

只追加不存在的catalog ID；相同ID已有禁用、自定义地址、trust或publisher均不覆盖。再次执行是幂等无修改；删除整个ID后再次明确扩源会追加它。普通update-mac保持源列表不变。总来源数超过20、重复/坏catalog、私网/非HTTPS/鉴权源、符号链接或配置正在保存时，在写配置前停止。

普通更新修正默认Cloudflare源时会改变规则指纹，旧未发布审核收据可能失效；原费用继续保留，已过期素材仍不得复用。

同一个控制台配置锁保护读改写；新增前写私有config/before-source-expansion.json备份，配置原子替换。若配置落盘失败，旧配置保持；备份不含.env或账本。恢复时关闭控制台，检查该备份后手动恢复config/settings.json；不要删除AI/Buffer账本。报告保存失败不能据此再次清空或覆盖来源。

新增来源改变规则指纹，旧未发布草稿可能失效；历史费用仍保留。当前旧待audit素材本已过期，应重新收集新素材，不强制发布。

## 报告含义

news-preview.json及news-live-test.json内的preview新增source_diagnostics，每源含采样数、初筛合格数、filter_counts、最新声明发布时间或固定读取失败原因；不保留原始错误/正文/凭据。免费source-diagnostic.json还提供七天诊断计数，七天绝不用于生产发布。

collection_outcome区分all_sources_unavailable、no_enabled_public_sources、no_eligible_items、post_collection_filtered和candidates_available。为兼容旧工具，零候选status仍是no_recent_news，但消息和计数明确说明原因。post_collection_filter_counts显示信任不足、同URL/标题重复、复查时效/政治和候选上限。采样数受每源上限影响，不能据此推断全部发文量。

达到本地初筛仍要三阶段AI/证据核对和最终Buffer检查。真实内容审核、费用和X发布未通过；全天自动发布保持关闭。生产$0.15/UTC日/$4.50月，共享测试$0.10/UTC日/$0.30月保持，不因扩源提高预算。

## 最新Mac结果与默认RSS修正

2026-10-12 01:24北京时间，用户新报告8源、6可读、2不可用。6个可读源采样110条均超过18小时。七天57条初筛仅诊断，未去重/AI审核，不表示全天产量。Cloudflare全站Changelog为response_size_limit（超过2,000,000字节），Google Research为network_timeout；两个错误不会丢弃其余6源。见SOURCE_EXPANSION_MAC.json。

官方[RSS目录](https://developers.cloudflare.com/fundamentals/new-features/available-rss-feeds/)列出Workers AI产品；[RSSButton说明](https://developers.cloudflare.com/style-guide/build-the-page/components/rss-button/)给出小写连字符产品名的/changelog/rss/{changelog}.xml规则。因此配置为https://developers.cloudflare.com/changelog/rss/workers-ai.xml；公开抓取仅确认application/xml类型，未获取原始XML，本环境直连DNS失败，不能视作生产解析/大小/时效验证。采用产品订阅的范围小于全站订阅，但实际响应是否低于2MB仍须Mac复查。

v1.6.3的普通安全升级仅当id=cloudflare-changelog、kind=rss、旧全站URL完全匹配、allowed_domains恰为developers.cloudflare.com、publisher=Cloudflare、primary=true、无token_env时改URL；只有原默认说明会改为产品说明。关闭状态、信任分、自定义说明及预算全部保留；其他自定义来源不改，缺少该源时不添加。原配置在upgrade-backups保留；落盘失败原配置/代码回退。新扩源catalog也用相同产品RSS，已存在的源仍按扩源规则保留。

2MB响应/结构/TLS/SSRF限制不变，不通过扩大上限、截断XML或更换RSS代理解决。当前用户双击新版repair-rss.command即可先备份更新再免费复查，无AI/Buffer费用。Google的超时保守隔离；不能据此判定永久不可用或整条采集网络失效。

本次电脑连接仍未提供Mac桌面；实际本机更新、真实内容发帖和GitHub/Supabase部署未执行。北京时间08:00只恢复UTC日测试额度，不保证新素材。

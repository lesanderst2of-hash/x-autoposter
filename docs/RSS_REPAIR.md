# RSS 采集修复 · v1.4.1

依据用户2026-10-11 15:50:59（上海时间）生成的 `source-diagnostic.json`。该次真实Mac检查读取了公开RSS，没有读取密钥、调用AI或Buffer、修改配置或发布帖子。没有从报告外推任何账号热度或生成质量。

| 来源 | 报告中的观察 | 处理 |
|---|---|---|
| Apple中文Newsroom | 20条样本均早于18小时窗口，最新标注2026-10-10 08:58:31；七天内仅2条通过当地过滤 | 保留；不放宽日期限制 |
| Microsoft旧中文RSS | 10条样本最新标注2025-02-18，七天内0条 | 将仍使用旧默认地址的源迁到官方全球博客入口 |
| OpenAI News | 25条样本均早于18小时窗口，最新标注2026-10-09 15:00:00；七天内14条当地过滤通过、1条政治过滤拦截 | 保留；七天数量不计入生产候选 |
| GitHub Changelog | 已下载54,814字节RSS，检测到DOCTYPE字符串，旧解析器拒绝整份响应 | 修复正文字符串误拦；真正XML声明仍禁止，实际GitHub响应类型须新报告确认 |

## 修复范围

旧代码通过查找整份响应中的 `<!DOCTYPE` / `<!ENTITY` 字符串拒绝RSS，会误拒含有此类文字的CDATA正文或XML注释。已用模拟材料复现这种缺陷，但用户原诊断没有记录字符串所在的XML结构，不能据此认定当前GitHub响应一定只是正文。

新版先用标准库Expat结构事件检查：真正DOCTYPE、实体声明、外部引用立即拒绝，尚未构建ElementTree；不创建外部解析器，不加载DTD，不解析参数实体，不请求外部资源。CDATA/注释里的文字保留为数据，仍经过现有不可信来源处理、政治过滤和AI提示隔离。响应≤2MB，层级≤128，元素≤25,000；HTML或其他XML不再误报为一个可用的空RSS。

诊断与生产共享同一检查。报告增加 `rss_xml_policy: xml-events-1` 和 `actual_xml_declaration_blocked`；如果DOCTYPE文字仅在数据/注释中，会标记 `declaration_marker_scope: literal_text_or_comment`。实际声明仍显示 `xml_declarations_blocked`，不会自动剥离声明或关闭安全检查。

Microsoft新地址为 `https://blogs.microsoft.com/feed/`，来源是[微软官方博客](https://blogs.microsoft.com/)，发布语言通常为英文，输出仍为简体中文。为兼容历史记录，配置保留 `microsoft-cn` ID。官方博客页面有近期2026年公告，网页工具返回RSS内容类型，但本工作环境不能成功直接读取实际RSS正文。新源的日期、摘要和可用候选仍须Mac检查；没有假定它能填足每天15条，也没有启用未经核实的Source Asia RSS地址。

参考：[W3C XML CDATA与文档声明规范](https://www.w3.org/TR/xml/)、[Python 3.14 Expat事件文档](https://docs.python.org/3.14/library/pyexpat.html)。不改变TLS验证、域名/IP限制、禁止自动跳转、来源可信度、政治边界、18小时时效窗口、每天15条目标或AI预算。

## Mac一次完成升级与检查

1. 关闭旧控制台，下载并完整解压 `x-autoposter-v1.4.1.zip`。保留独立的新文件夹与原桌面 `x-autoposter`。
2. 双击新文件夹里的 **repair-rss.command**。它先备份更新原项目，再检查公开RSS。无须安装依赖或提供Key。
3. 看到“报告已保存”后，在Finder按Command+Shift+G，输入 `/Users/you/Desktop/x-autoposter/reports`，发送最新 **source-diagnostic.json**。

更新不读取或复制 `.env`、`.venv`、reports账本或数据库。v1.4配置保留运营偏好、预算、时区、发布数量、来源开关、自定义URL；只替换旧微软默认URL和域名。修改过的微软URL不会被覆盖，关闭的来源不会被打开。完整性失败或配置错误在写入前停止；写入失败恢复原代码与配置，保留备份。旧v1.3配置应用此前已批准的账号定位。已有source-check.json保持原样。

详细诊断只对公开RSS发起有限安全读流程，最多2次请求尝试、每次连接/读取超时12秒；DNS由系统处理，可能花费更久。鉴权源和非RSS源跳过，不读取SOURCE_* Token。报告只记录来源ID、格式、日期、数量和固定错误代码，不包含新闻正文、Key、账号信息或原始异常文本。

也可手动运行原项目中新入口：

```bash
cd "/Users/you/Desktop/x-autoposter"
/Library/Frameworks/Python.framework/Versions/3.14/bin/python3.14 -u scripts/source_diagnostic.py
```

若诊断仍无当天素材：不要调用AI尝试凭空生成。四个机构公告源覆盖偏科技商业、更新节奏不均匀，不能保证华语X热点覆盖或每日15条。后续需要增加经过核对且更新充分的非政治来源，继续执行原帖语境和证据要求；提高目标或机械重复旧公告不能解决供给不足。

本轮开发验证使用模拟源与Linux，未连接新的用户账号或实际AI Key。原生Mac升级、修复后的GitHub真实RSS和新微软源的实际可用性需要以上新报告确认。

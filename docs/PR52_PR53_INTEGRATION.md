# 文风修复与评论移除组合验收

候选基线为 `main@7f0d9fc476e0ecb99be1adf1ccdbdff6e11ebab2`，按顺序集成：

1. [Draft PR52](https://github.com/lesanderst2of-hash/x-/pull/52) 的 `ba367ee6d491475bd61a053142fc550f650bd009`。
2. [Draft PR53](https://github.com/lesanderst2of-hash/x-/pull/53) 的 `fff5c2d1874745003ac2ae0a871c1a1ec901ef66`。
3. 在独立工作树解决两份说明／测试的上下文冲突，并按最终集合重建上传清单。

本候选未合并main、未部署，未修改PR53源分支。推荐在审查两份功能PR后，
使用本组合候选作为一次上传的固定版本；若分次合并，顺序为PR52→PR53→本页所列
冲突处理与最终清单重建。生产发布仍需批准。

## 组合处理与保留项

- `cloud-console/README.md` 同时保留每日10条和评论入口移除说明。
- `cloud-console/tests/deploy-config.test.mjs` 同时保留真实仓库配置校验、
  新的 `console-worker.mjs` 入口及唯一保留的发帖控制台工作流测试。
- 组合曾暴露发布清单三字段与卸载清单四字段不兼容，PR52生成器已修复：
  从当前受审升级器的 `RETIRED_COMMENT_FILES` 生成精确完整的36项，
  不能漏项、夹带路径、与现有文件交叉或在源包残留。
- 最终清单包含345个有效文件和36个移除路径，不包含清单自身、凭据、运行数据或依赖。
- `worker.mjs`、安全投影、写作诊断和分析指标契约保留；新入口直接组合主站与分析。
  评论HTTP入口在所有者认证后返回404，不读取评论数据库或旧静态资源。
- 发布准备器过时的每日15条校验已对齐既有10条；这是准备阶段修复，
  没有写入运行配置、生产绑定或放宽日目标、45分钟间隔和5小时停发。

## 离线证据

- Python完整1532项：1531通过，1项可选reader未安装而跳过；隔离PostgreSQL检查已执行。
- Node273项、UI38项、DOM76项、健康告警7项通过；Wrangler dry-run通过。
- Ruff、项目结构、清单字节／SHA／Git完整文件集合、diff检查通过。
- 打包及升级专项35项通过：使用真实最终源码包，将移除前main的36份原始文件放入
  临时旧安装，逐项核对备份与移除；再次升级移除数为0。
  注入中途unlink失败后，旧源码、文件模式、配置、旧清单及账本逐字节恢复。
- 升级保留自定义persona、关闭来源、暂停状态、ready／queued／published记录、
  固定due_at、内容检查点、未确认费用和冷却；凭据及历史数据不进入备份或删除目标。
- 没有调用真实模型、X／Buffer接口、生产数据库或公开发帖。demo的`submitted=0`。

复核命令（`TEST_DATABASE_URL` 仅指一次性测试数据库）：

```bash
python scripts/file_manifest.py
TEST_REMOVED_SOURCE_REF=7f0d9fc476e0ecb99be1adf1ccdbdff6e11ebab2 \
  python -m unittest discover -s tests -v
python -m ruff check xautoposter scripts tests
python scripts/validate_project.py
npm --prefix cloud-console test
NODE_PATH=cloud-console/node_modules node scripts/test_ui_dom.cjs
node --test scripts/posting_health_issue.test.mjs
WRANGLER_SEND_METRICS=false npm --prefix cloud-console run build
```

`TEST_REMOVED_SOURCE_REF`只读取本地Git历史；归档包无历史时，不设置它即可使用
明确标为虚构的旧文件内容验证同一精确路径集合。实际本轮35项演练使用了真实旧文件。
云CI尚未核实为通过，本地结果不能替代受保护发布审批。

## 仍需运行环境或真实材料的步骤

1. 取得实际运行完整SHA及有效模块哈希，结合受保护部署流程制定最小文件发布范围。
   当前部署状态与真实writer5并存，不能整仓覆盖或据短SHA判断全部功能版本。
2. 获批后部署固定Python候选与控制台Worker／资源，保留实际配置、账本及旧队列；
   评论服务／定时器已可恢复卸载，生产源码和Cloudflare旧页面尚未随本候选替换。
3. GitHub旧评论手动工作流禁用、两评论变量关闭需要可用管理会话；本轮没有执行。
4. 项目专用来源仍无配置，独立媒体缺权属／托管／最终附件验收，动态学习缺真实同帖
   归因转化指标。按[统一清单](PR52_RELEASE_CHECKLIST.md)提供资料和审批；
   不能把代码通过、离线夹具或切换provider当作这些外部前置已经完成。
5. 仅从正常排期抽查新writer6、原帖引用及真实附件展示，不另外公开测试帖或增加付费轮次。

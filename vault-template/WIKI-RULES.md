# Wiki 操作规则

本 Vault 保存当前用户自己的知识。原始资料留在 `raw/`，可复用知识编译到扁平 `wiki/`，候选和检查报告放 `artifacts/`。

工作知识从 `wiki/index-work.md` 进入，生活和通用研究从 `wiki/index-life.md` 进入。一个事实只有一个 canonical 页面，其他位置用 `[[链接]]` 引用。先查标题和 aliases，避免同一实体多建页面。

事实用 `[verified]`、`[observed]`、`[synthesis]`、`[unverified]` 区分证据，附 `[source: 文件或URL]`。外部信息经权威来源确认后才标 verified；用户转述本身只证明用户说过，不能证明外部主张。变化信息附 `(as of YYYY-MM-DD)`。推断标 synthesis，回链原证据。冲突同时保留；新事实替代旧事实时保留旧内容的划线和日期。

页面至少含 YAML `type`、`created`、`updated`、`sources` 和 `tags`。常用类型：`wiki-topic`、`wiki-workflow`、`wiki-faq`、`wiki-building`、`wiki-entity`、`wiki-regulation`。别名放 `aliases`。

客户事务、日记、原始录音、账号、凭证和即时库存不混入通用知识页。当前租金、优惠及房源库存由业务数据系统管理。未配置业务数据库时，工具不会替你核对地址或库存。

每次知识写入必须使用 `.wiki-kit/scripts/wiki_kit.py apply`，同时提交完整内容页、相关索引和日志候选。完整候选须绑定生成时的 base SHA；已有页不允许用 null。保留源材料，任何 gate、锁或版本冲突均先停止相关写入。复杂页面按 gate 的绑定审批协议复核。对客输出前运行 client-check，并回源核实过期信息。

`wiki/log.md` 新条目按日期倒序置顶，已有历史不改。只读查询不自动收录。同步、备份、订阅、提醒和发信均不随安装自动启用。

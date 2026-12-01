# Obsidian Wiki Kit

[English](README.md) · [安装指南](INSTALL.md)

AI 准备同时更新笔记、索引和日志。这时你手动改了索引。工具会核对每一页的旧内容，只要其中一页发生变化，就拒绝整批写入。

## 在临时笔记库里复现一次冲突

在项目根目录执行下列命令，使用 Python 3.11 或更新版本。虚拟环境请放到项目目录外，方便校验发行清单。

~~~sh
python -m pip install -r requirements.txt
python -B install.py --verify
python -B -m unittest discover -s tests -p test_kit.py -k stale_base -v
~~~

示例会在临时目录创建笔记库、修改索引，并检查新页面和日志更新都没有写入。把筛选参数换成 `-k end_to_end`，就能运行一次完整的收录、检索和更新。

适用于 Windows 和 macOS，为当前用户建立自己的知识库工作流。无需 GitHub 权限。

本包提供查询、资料收录、工作/生活双索引、证据与来源日期、完整页面写入门、并发锁、生成时 base SHA 核对、整批提交与可验证回滚，以及 lint 和对客引用预检。原始写入器和检测器保留并发与失败状态语义，适配记录见 `PORTING.json`。

不包含其他用户的笔记、个人资料、数据库、账号、凭证、历史会话或模型。房产业务数据库地址核对属于可选集成，默认明确排除；不会因未配置而宣称核对通过。日记写入、邮件反馈、云端同步、自动收录、定时 lint 和备份任务不随安装启用。Obsidian 原生图谱可直接使用页面之间的 wikilinks。

先读 `INSTALL.md`。安装器默认只给计划，`--apply` 才落盘。对已有笔记、索引和治理文件只保留；自定义的同名技能或工具发生冲突时在任何文件写入前停止。重复执行不覆盖旧回执。建议为首次验证使用独立空 Vault，再由用户决定实际资料如何迁入。

本包将技能装到接收方自己的 `~/.agents/skills/obsidian-wiki-kit/`。Python 虚拟环境、目标 Vault 和安装包源码目录应互相分开。不会修改全局 AGENTS、模型、config、hooks、MCP、权限或系统任务。

安装后用新 Codex 会话验证发现和实际调用，完成一条虚构资料的收录、检索和更新。测试通过仅证明测试覆盖的契约；接收端真正运行结果以该电脑回执为准。

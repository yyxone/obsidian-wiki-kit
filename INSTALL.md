# 安装与验收

先将 ZIP 下载并完整解压到本机普通目录，避免在 Google Drive 同步目录中直接运行或存放正在写入的 Vault。安装包、Python 环境和 Vault 分开放。

## 1. 核对文件

使用随包提供的 SHA256SUMS.txt 核对 ZIP；macOS 用 `shasum -a 256 <ZIP>`，Windows 用 `Get-FileHash -Algorithm SHA256 <ZIP>`。核对来源后再解压。文件清单能发现损坏，不是来源的数字签名。

在解压后的源码目录执行 `python3 install.py --verify`。Windows 可用 `py -3.11` 或已经核实的 Python 3.11+ 完整路径。Python 命令的存在不证明版本正确，先查 `--version`。

## 2. 准备独立环境

用 Python 3.11+ 在用户选择的、安装包和 Vault 之外的目录创建虚拟环境，再用该环境的 Python 执行 `-m pip install -r <安装包完整路径>/requirements.txt`。

macOS 示例：

```bash
python3 -m venv "$HOME/.local/share/obsidian-wiki-kit/venv"
"$HOME/.local/share/obsidian-wiki-kit/venv/bin/python" -m pip install -r requirements.txt
"$HOME/.local/share/obsidian-wiki-kit/venv/bin/python" -B install.py --verify
"$HOME/.local/share/obsidian-wiki-kit/venv/bin/python" -B install.py --vault "$HOME/Obsidian/MyWiki"
"$HOME/.local/share/obsidian-wiki-kit/venv/bin/python" -B install.py --vault "$HOME/Obsidian/MyWiki" --apply
```

Windows PowerShell 示例：

```powershell
py -3.11 -m venv "$env:LOCALAPPDATA\obsidian-wiki-kit\venv"
& "$env:LOCALAPPDATA\obsidian-wiki-kit\venv\Scripts\python.exe" -m pip install -r requirements.txt
& "$env:LOCALAPPDATA\obsidian-wiki-kit\venv\Scripts\python.exe" -B install.py --verify
& "$env:LOCALAPPDATA\obsidian-wiki-kit\venv\Scripts\python.exe" -B install.py --vault "$env:USERPROFILE\Obsidian\MyWiki"
& "$env:LOCALAPPDATA\obsidian-wiki-kit\venv\Scripts\python.exe" -B install.py --vault "$env:USERPROFILE\Obsidian\MyWiki" --apply
```

安装默认技能目录为当前用户 `~/.agents/skills`，可以用 `--skills-root <完整路径>` 明确指定。先检查计划中的目标，再执行同一范围的 apply。默认接收端只安装 Codex 技能，不写其他 CLI 的私有目录。

## 3. 本机验收

1. 用刚才的虚拟环境 Python 执行 `<Vault>/.wiki-kit/scripts/wiki_kit.py doctor`。
2. 在 Obsidian 中打开该 Vault。已存在的笔记、索引和治理文件应保持不变。
3. 创建一个新的 Codex 会话，读取安装后的技能，核实路径和治理，然后收录一条明确标为虚构示例的资料，再检索、更新。内容页、索引和日志必须在同一批次提交。
4. 检查安装回执 `<Vault>/.wiki-kit/install-receipt.json`；原始素材不自动移动。

对客预检命令为 `wiki_kit.py client-check <页面名.md>`。lint 是检查报告，不是事实核验，也不代表无问题。高风险内容仍应回源核实。

## 写入 plan 与复核

读取 snapshot 后为每个目标生成完整候选，plan 示例见技能文件。existing base SHA 不能在失败后直接换成当前 SHA 再试。

gate exit 3 需要真实只读复核。审批 JSON 字段为 `schema: wiki-write-gate-review-v1`、`decision: approve`、`reviewer: codex|claude|owner`、`reviewed_at: UTC ISO8601`、`path: gate 输出的规范化目标完整路径`、`content_sha256: gate 输出的规范化内容哈希`，以及非空 `evidence: 实际复核结论和证据`。字段以 tooling/wiki_write_gate.py 的 `load_review_approval` 为最终接口；不手工猜测哈希或虚构通过结果。将记录的完整路径放在相应 plan row 的 `review_approval_file`。复杂审阅不绕过本机更严格的授权要求。

所有非 0 结果先检查原因。exit 5 表示页面已写入但收尾失败，exit 6 表示回滚状态未明，不能盲重试或删锁。保留恢复日志和候选，核对真实字节后再处理。

## 可选与恢复

`WIKI_BUILDINGS_DB` 只接受显式指定的本机完整数据库路径，且须使用受支持的 buildings schema。未配置时默认排除地址/实体数据库核对；显式配置但缺失或空库时 fail closed。

本安装版本不会覆盖或升级自定义工具。需要新版本时先生成计划，保留旧环境与回执，审阅差异；冲突不自动处理。安装失败只回滚本次新建且哈希未变的文件。卸载和内容迁移由用户单独决定，不附自动递归删除命令。完整资料备份由接收方独立配置和验收。

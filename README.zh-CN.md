# Obsidian Wiki Kit

[English](README.md)

Obsidian Wiki Kit 让你用 Codex 整理自己的研究笔记。把论文摘录、读书笔记或实验记录放进一个文件夹，告诉 Codex 想记住什么。它会把结论整理成 Obsidian 里能打开的 Markdown 页面，标上出处和日期。下次再问这个问题，你能从答案找到当时的原文。

## 一条实验记录，过几周还能查到什么？

假设你在 `raw/summary-test.md` 记下了这样的观察。「这次测了 10 篇文章，用提示词 B 生成的摘要有 8 篇保留了原文引用。」你可以在笔记库里这样告诉 Codex。

> 把这次摘要实验收进工作知识库。保留样本数和原文出处，只记录这次观察到的结果。

收录后，`raw/summary-test.md` 还在原处。`wiki/` 里多了一页带出处的实验笔记，工作索引链接到它，`log.md` 记录了这次收录。过几周再问「提示词 B 保留引用的效果怎么样？」，就能找到 **8/10** 这个结果，翻回原文，确认当时只测了十篇。这是一个虚构的用法示例。

如果你在 Codex 准备更新期间手动改了索引，它会停下整批写入，保住你的修改。这样你可以一边在 Obsidian 里写，一边让 Codex 整理同一个库。

## 建一个空库试试

在 Windows PowerShell 或 macOS 终端里操作。示例将在你的主目录下创建 `MyWiki`，请选用尚未使用的文件夹名。使用 Python 3.11 或更新版本，准备一个位于源码目录外的 Python 虚拟环境并激活。已有 Git 的用户可以执行下面的命令。也可以从[发布页](https://github.com/yyxone/obsidian-wiki-kit/releases)下载并解压安装包，从第三行开始。

```sh
git clone https://github.com/yyxone/obsidian-wiki-kit.git
cd obsidian-wiki-kit
python -m pip install -r requirements.txt
python -B install.py --vault "$HOME/MyWiki"
```

最后一行会列出准备创建的笔记和 Codex 技能文件。确认位置后，再安装并检查笔记库。

```sh
python -B install.py --vault "$HOME/MyWiki" --apply
python -B "$HOME/MyWiki/.wiki-kit/scripts/wiki_kit.py" doctor
```

看到 `"status": "ready"` 后，在 Obsidian 中选择「打开本地仓库」，打开主目录下的 `MyWiki` 文件夹。把一份 Markdown 原文放进 `MyWiki/raw/`，以 `MyWiki` 为工作目录新开 Codex 会话，让它收录这份资料。Obsidian 用来浏览和手改笔记，也可以直接用文本编辑器。

安装器会将技能放到当前用户的 `~/.agents/skills/obsidian-wiki-kit/`。要自定义位置、已有同名技能，或需要分系统的虚拟环境命令，请看[安装指南](INSTALL.md)。如果遇到某篇笔记无法收录，欢迎附上虚构原文和报错，在 [GitHub Issues](https://github.com/yyxone/obsidian-wiki-kit/issues) 反馈。项目使用 [MIT 许可证](LICENSE)。

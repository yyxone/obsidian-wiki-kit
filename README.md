# Obsidian Wiki Kit

[简体中文](README.zh-CN.md)

Obsidian Wiki Kit is a Codex skill and a set of local tools for turning research material into an Obsidian wiki. Drop a paper excerpt, a reading note, or an experiment log into a folder and tell Codex what you want to keep. It writes a Markdown note with a date and a reference to the original. When you ask about the result later, you can open the source and check it yourself.

## From experiment log to a note you can find again

Suppose `raw/summary-test.md` says, “In a trial of ten articles, eight summaries written with prompt B kept the original citations.” In a vault with the kit installed, you could ask Codex to file it.

> Add this experiment to my work wiki. Keep the sample size and link to the source. Record the result as an observation from this trial.

The original stays in `raw/summary-test.md`. The result goes on a page in `wiki/`, the work index links to the page, and `log.md` records the addition. Weeks later, asking “How well did prompt B preserve citations?” leads back to the **8 out of 10** result and the note it came from. This example uses fictional data.

You can keep editing in Obsidian while Codex prepares an update. If you change the index before Codex writes the batch, the kit stops and preserves your edit.

## Try it in a fresh vault

In Windows PowerShell or a macOS terminal, choose a new folder named `MyWiki` under your home directory for this example. Activate a Python 3.11+ virtual environment located outside the source directory. Clone the repository below, or extract the installer from [Releases](https://github.com/yyxone/obsidian-wiki-kit/releases) and start with the third command in the extracted folder.

```sh
git clone https://github.com/yyxone/obsidian-wiki-kit.git
cd obsidian-wiki-kit
python -m pip install -r requirements.txt
python -B install.py --vault "$HOME/MyWiki"
```

The last command previews the vault and skill files the installer plans to create. Once the locations look right, install the kit and check the vault.

```sh
python -B install.py --vault "$HOME/MyWiki" --apply
python -B "$HOME/MyWiki/.wiki-kit/scripts/wiki_kit.py" doctor
```

Look for `"status": "ready"`. In Obsidian, choose **Open folder as vault** and select `MyWiki`. Put a Markdown source in `MyWiki/raw/`, start a new Codex session in `MyWiki`, and ask it to file the source in your wiki. You can also read and edit the resulting notes in a text editor.

The installer places the skill in `~/.agents/skills/obsidian-wiki-kit/` for the current user. For alternative locations, conflicts with an existing skill, and platform-specific environment commands, see the [installation guide (Chinese)](INSTALL.md). If a note fails to import, a fictional source and the error message make a useful [issue](https://github.com/yyxone/obsidian-wiki-kit/issues). [MIT license](LICENSE).

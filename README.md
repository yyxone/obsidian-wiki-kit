# Obsidian Wiki Kit

[中文说明](README.zh-CN.md) · [Installation](INSTALL.md)

Give a coding agent a Markdown vault it can update without losing someone else's edits. Each proposed page carries its original file hash. When a person edits a page after the plan was prepared, the entire batch is rejected, including the proposed index and log changes.

## Try a conflict in a disposable vault

With Python 3.11+ and PyYAML installed, run these commands from the repository root. Install the dependency into an environment outside this directory so the file manifest can be checked.

~~~sh
python -m pip install -r requirements.txt
python -B install.py --verify
python -B -m unittest discover -s tests -p test_kit.py -k stale_base -v
~~~

The test creates a temporary vault, edits the index between planning and applying, and checks that the proposed page and log update are both withheld. To exercise intake, search and update in that same style, replace the test filter with `-k end_to_end`.

An independent-user, Windows/macOS knowledge workflow for Codex and Obsidian.
It provides retrieval, source intake, work/life indexes, evidence/date tracking,
whole-page write gates, lock and base-hash concurrency protection, transactional
batch writes with verified rollback, lint and client-output checks.

The writer and detectors are ported from maintained private Vault tooling.
`PORTING.json` records the exact component hashes and adaptations. This is a
standalone edition with optional building-database checks, not a copy of an
existing user's Vault, profile, accounts, content, synchronization or schedules.

Requirements: Python 3.11 or later and PyYAML 6.0.3. Obsidian is the optional
visual reader; the CLI can read and write a Vault without launching the app.
No GitHub account, API key or language-model API connection is required by the
kit. The receiving Codex application uses its own normal login.

Read `INSTALL.md` and `README.zh-CN.md`. Verify the archive SHA-256 before
extraction, then run `python install.py --verify`. Run the test suite with
`python -B -m unittest discover -s tests -v` in an isolated Python environment.

Source installation, recipient runtime, fresh-session discovery, authentication,
backup and synchronization are separate acceptance states. Local tests cannot
establish that the recipient computer has completed installation.

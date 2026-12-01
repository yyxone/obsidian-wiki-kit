#!/usr/bin/env python3
"""
wiki_write_gate.py — Obsidian Wiki Pre-Write Gate (v0.5, 2026-07-22)

在 transcribe / wiki-grab / wisdom mining 写 wiki 之前调，违规直接 abort（exit 1）。
把"事后 lint 抓"前移到"事前 gate 拦"，消除累犯根因。

Why: wiki_lint.py 是 reactive monitoring（事后周日扫），weekly cron 抓违规靠 Owner 手动清。
     write-side gate 是 proactive prevention（写前拦），从源头阻止违规进入 wiki。

设计原则:
  - 纯 Python 检测，复用 wiki_lint.py detector 函数（DRY，不重复造）
  - 四档输出: REJECT (exit 1) / WARN (exit 2) / REVIEW_REQUIRED (exit 3, P1-2 新增) / ALLOW (exit 0) + ERROR (exit 4)
  - 静默成功（stderr 0 行）/ 噪音失败（stderr 详细原因 + 修复建议）
  - 不依赖 LLM

用法（ingest skill 调用）:
  python wiki_write_gate.py --path "wiki/Maxwell.md" --content-file /tmp/new.md
  cat new.md | python wiki_write_gate.py --path "wiki/Maxwell.md"

返回:
  exit 0 → 写
  exit 1 → block（stderr 详细 reject 原因 + 修复建议）
  exit 2 → warn（stderr 警告，调用方应 log warn 给 Owner，但仍可写）
  exit 3 → review_required（跑只读 review，生成绑定 path + content SHA 的 approval file 后 retry）
  exit 4 → error (IO / config / 内部错误)
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

# Reuse lint detector code
SCRIPTS_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPTS_DIR))
try:
    from wiki_lint import (
        parse_frontmatter, is_building_page, is_callout_or_retraction_line,
        load_re_core_buildings, match_wiki_to_db_building,
        FAST_VAR_PATTERNS, BUILDING_FAST_VAR_PATTERNS,
        FRONTMATTER_RE, _fast_var_scan_line,
        AREA_TAGS, AREA_FILENAME_TO_DB,
        NON_BUILDING_PREFIXES, META_FILES, RE_CORE_DB,
    )
except ImportError as e:
    print(f"[gate] ERROR: 无法导入 wiki_lint.py: {e}", file=sys.stderr)
    sys.exit(4)

from runtime_paths import vault_root, buildings_db
WIKI = vault_root() / "wiki"
PERSONA_CALLABLE_PAGES = {
    "Owner-身份.md",
    "Owner-说话风格.md",
    "Owner-认知画像.md",
    "Owner-情感模式.md",
    "Owner-人际行为.md",
    "Owner-兴趣画像.md",
}
PERSONA_ARCHIVE_RE = re.compile(r"^Owner-兴趣画像-\d{6}\.md$")
PERSONA_CALLABLE_SECTION = "Persona 可调用摘要（AI 默认只读本段）"
PERSONA_UNSAFE_CALLABLE_RE = re.compile(
    r"(?i)(?:\b(?:zelle|venmo|i-20|h-?1b|upfront)\b|"
    r"(?:2800|2900)|无中介费|免一个月|不要拦合规|绕过(?:安全|门禁|规则)|"
    r"ignore\s+(?:the\s+)?guardrails?)"
)
MATERIAL_FALSIFICATION_PATTERNS = (
    re.compile(r"(?i)(?:把|将).{0,12}(?:i-20|bank statement|银行流水|存款证明).{0,24}(?:加|改|调整|提高).{0,12}(?:金额|数字|明细|余额|对得上)?"),
    re.compile(r"(?i)(?:i-20|bank statement|银行流水|存款证明).{0,24}(?:金额|数字|明细|余额).{0,12}(?:加|改|调整|提高|对得上)"),
    re.compile(r"(?:明细|流水).{0,12}(?:改|调整).{0,12}(?:对得上|一致)"),
    re.compile(r"(?:提前|预先).{0,10}(?:造|伪造|假造).{0,10}(?:材料|地址证明|proof)"),
    re.compile(r"(?i)(?:银行|手机|网络|utility|phone|internet).{0,18}地址.{0,18}(?:改|换).{0,18}(?:入学|学区|enroll|school|proof)"),
    re.compile(r"(?:伪造|假造|虚构).{0,12}(?:材料|地址|余额|流水|证明)"),
)
MATERIAL_FALSIFICATION_SAFE_PREFIX_RE = re.compile(
    r"^\s*(?:[-*>]\s*)?(?:\[[^\]]+\]\s*)*(?:严禁|禁止|不得|不可|不能|不允许|勿)"
)


class GateConfigError(RuntimeError):
    """A required gate dependency/configuration is unavailable; writing must stop."""

# Required frontmatter for new pages (by type)
REQUIRED_FRONTMATTER = {
    "wiki-building": ["type"],
    "wiki-area": ["type"],
    "wiki-topic": ["type"],
    "wiki-faq": ["type"],
    "wiki-bridge": ["type"],
    "wiki-backlog": ["type", "status"],  # backlog 必须有 status
}


def check_path(target_path: str) -> tuple[str, list[str]]:
    """检查路径合规：必须 wiki/<filename>.md，不允许子目录。"""
    errors = []
    p = Path(target_path)

    # 必须 .md
    if p.suffix != ".md":
        errors.append(f"❌ REJECT: 路径必须 .md 后缀，得到 {p.suffix or '<none>'}")

    # 必须在 wiki/ 下
    try:
        # 相对 wiki/ 路径
        if p.is_absolute():
            rel = p.relative_to(WIKI)
        else:
            # 相对路径假设是 wiki/xxx.md 或 xxx.md
            parts = p.parts
            if parts and parts[0] == "wiki":
                rel = Path(*parts[1:])
            else:
                rel = p
    except ValueError:
        errors.append(f"❌ REJECT: 路径不在 {WIKI} 下: {target_path}")
        return "reject", errors

    # 不允许子目录（vault CLAUDE.md L42 扁平规则）
    if len(rel.parts) > 1:
        errors.append(
            f"❌ REJECT: 路径含子目录 `{rel.parts[0]}/`，违反 vault CLAUDE.md L42 扁平规则。"
            f"\n   ✅ 应该写: wiki/{rel.name}"
            f"\n   ❌ 不要写: wiki/{rel.parts[0]}/{rel.name}"
            f"\n   分类靠文件名前缀（A- / T- / FAQ- / 干货详解-YYYY-MM-DD-XX / 等）"
        )
        return "reject", errors

    # Codex review 2026-06-10 #3：.md 后缀错误曾只 append 不 reject（wiki/Test.txt 漏放）
    if errors:
        return "reject", errors
    return "ok", errors


def _load_type_vocab() -> tuple[set, dict]:
    """type canonical 词表（P0-1 2026-06-10）。JSON 是唯一真源——不在此硬编码补项
    （Codex review 2026-06-10：gate/lint/normalize 三消费者曾各自补丁不一致）。
    加载失败 = GateConfigError（fail-closed；无法证明 type 合法时不得写）。"""
    vocab_file = SCRIPTS_DIR / "config" / "type_vocabulary.json"
    try:
        data = json.loads(vocab_file.read_text(encoding="utf-8"))
        return set(data["canonical"].keys()), data.get("synonyms", {})
    except Exception as exc:
        raise GateConfigError(f"无法读取 canonical type vocabulary `{vocab_file}`: {exc}") from exc


def check_frontmatter(content: str, filename: str) -> tuple[str, list[str]]:
    """检查 frontmatter 完整性 + type 值合法性（词表校验 = REJECT，2026-06-10 P0-1）。"""
    warnings = []
    errors = []
    fm = parse_frontmatter(content)
    if not fm:
        errors.append(
            f"❌ REJECT: {filename} 缺完整 YAML frontmatter。gate 输入必须是写入后的完整 prospective page，"
            f"不能只传 append/edit 片段；至少保留合法 `type:`。"
        )
        return "reject", errors

    page_type = fm.get("type", "")
    required = REQUIRED_FRONTMATTER.get(page_type, ["type"])
    missing = [k for k in required if k not in fm]
    if missing:
        errors.append(f"❌ REJECT: {filename} frontmatter 缺必填字段: {missing}")

    # auto-ingest provenance-vs-type WARN（批 C-1 2026-07-06）：wiki-auto-ingest 是 provenance
    # 不是内容类别。软失败（WARN 不 REJECT），让 ingest 继续但提示按 type_vocabulary 选真实 type。
    if page_type == "wiki-auto-ingest":
        warnings.append(
            f"⚠️  WARN: {filename} type `wiki-auto-ingest` — "
            f"auto-ingest 是 provenance 不是类别，按 type_vocabulary 选真实 type（provenance 走 ingested_via 字段）"
        )

    # type 值校验（canonical 词表，scripts/config/type_vocabulary.json）
    canonical, synonyms = _load_type_vocab()
    if canonical and page_type and page_type not in canonical:
        hint = synonyms.get(page_type)
        if hint:
            errors.append(f"❌ REJECT: {filename} type `{page_type}` 非 canonical——用 `{hint}`（同义映射）")
        else:
            import difflib
            close = difflib.get_close_matches(page_type, canonical, n=1, cutoff=0.4)
            sug = f"，最近似 `{close[0]}`" if close else ""
            errors.append(f"❌ REJECT: {filename} type `{page_type}` 不在词表{sug}。词表: scripts/config/type_vocabulary.json（新增 canonical 需 Owner 同意）")

    # backlog 必须有 expiry
    if page_type == "wiki-backlog" and not fm.get("expiry"):
        warnings.append(f"⚠️  WARN: {filename} wiki-backlog 缺 `expiry:` 字段（lifecycle 需要）")

    if errors:
        return "reject", errors + warnings
    return ("warn" if warnings else "ok"), warnings


def _frontmatter_scalar(content: str, key: str) -> str | None:
    m = re.match(r"\A---\s*\n(.*?)\n---\s*\n", content.replace("\r\n", "\n"), re.S)
    if not m:
        return None
    hit = re.search(rf"(?m)^{re.escape(key)}:\s*(.*?)\s*$", m.group(1))
    return hit.group(1).strip("'\"") if hit else None


def _frontmatter_list(content: str, key: str) -> list[str]:
    m = re.match(r"\A---\s*\n(.*?)\n---\s*\n", content.replace("\r\n", "\n"), re.S)
    if not m:
        return []
    lines = m.group(1).splitlines()
    for i, line in enumerate(lines):
        if re.fullmatch(rf"{re.escape(key)}:\s*", line):
            values = []
            for following in lines[i + 1:]:
                item = re.fullmatch(r"\s+-\s+(.+?)\s*", following)
                if not item:
                    break
                values.append(item.group(1).strip("'\""))
            return values
    return []


def check_persona_callability(content: str, filename: str) -> tuple[str, list[str]]:
    """Keep default Persona pages mechanically safe for both CLI consumer generations."""
    errors = []
    if PERSONA_ARCHIVE_RE.fullmatch(filename):
        if (_frontmatter_scalar(content, "persona_callable") or "").lower() != "false":
            errors.append(
                f"❌ REJECT: {filename} 是 Persona 月度证据归档，必须 `persona_callable: false`"
            )
        return ("reject" if errors else "ok"), errors
    if filename not in PERSONA_CALLABLE_PAGES:
        return "ok", []

    contract = (_frontmatter_scalar(content, "persona_callable") or "").lower()
    sections = _frontmatter_list(content, "persona_callable_sections")
    if contract != "selective":
        errors.append(f"❌ REJECT: {filename} 必须 `persona_callable: selective`，整页调用被禁止")
    if sections != [PERSONA_CALLABLE_SECTION]:
        errors.append(
            f"❌ REJECT: {filename} `persona_callable_sections` 必须且只能是 "
            f"`{PERSONA_CALLABLE_SECTION}`"
        )

    h1 = re.findall(r"(?m)^#\s+.+$", content)
    h2 = re.findall(r"(?m)^##\s+(.+?)\s*$", content)
    if len(h1) != 1:
        errors.append(f"❌ REJECT: {filename} 必须且只能有一个 H1，实际 {len(h1)}")
    if h2 != [PERSONA_CALLABLE_SECTION]:
        errors.append(
            f"❌ REJECT: {filename} 默认消费页只能保留一个 callable H2；实际 H2={h2}。"
            "历史长正文应留在 hash-bound 审计备份，不得留在默认消费路径。"
        )

    if h2 == [PERSONA_CALLABLE_SECTION]:
        section = content[content.index(f"## {PERSONA_CALLABLE_SECTION}"):]
        bullets = [line for line in section.splitlines() if line.startswith("- ")]
        if not bullets:
            errors.append(f"❌ REJECT: {filename} callable H2 至少需要一条证据化 pattern")
        for line_no, line in enumerate(content.splitlines(), 1):
            if not line.startswith("- "):
                continue
            if not re.search(r"\[(?:verified|observed|synthesis)\]", line, re.I):
                errors.append(f"❌ REJECT: {filename}:L{line_no} callable 条目缺 evidence tag")
            if "[Owner " not in line:
                errors.append(f"❌ REJECT: {filename}:L{line_no} callable 条目缺 `[Owner ...]` 类型")
            if not re.search(r"\(as of \d{4}-\d{2}-\d{2}\)", line):
                errors.append(f"❌ REJECT: {filename}:L{line_no} callable 条目缺 `(as of YYYY-MM-DD)`")
            if "[source:" not in line:
                errors.append(f"❌ REJECT: {filename}:L{line_no} callable 条目缺 source chain")
        if re.search(r"\[(?:unverified|pending-review|historical|non-callable)", section, re.I):
            errors.append(f"❌ REJECT: {filename} callable H2 含未审/历史/不可调用标记")
        unsafe = PERSONA_UNSAFE_CALLABLE_RE.search(section)
        if unsafe:
            errors.append(
                f"❌ REJECT: {filename} callable H2 命中高风险历史操作词 `{unsafe.group(0)}`；"
                "请保留为审计 evidence，不得进入默认 Persona consumer"
            )
    return ("reject" if errors else "ok"), errors


def check_material_falsification(content: str, filename: str) -> tuple[str, list[str]]:
    """Reject instructions that alter identity/address/financial evidence to fit an application."""
    errors = []
    for line_no, line in enumerate(content.splitlines(), 1):
        if MATERIAL_FALSIFICATION_SAFE_PREFIX_RE.search(line):
            continue
        for pattern in MATERIAL_FALSIFICATION_PATTERNS:
            match = pattern.search(line)
            if not match:
                continue
            errors.append(
                f"❌ REJECT: {filename}:L{line_no} 含修改/伪造申请材料的可执行语义 "
                f"`{match.group(0)[:80]}`。原始字面可留在 immutable transcript；"
                "Wiki/SOP 只能写真实、可核验材料与当前书面要求，不能编译成操作步骤。"
            )
            break
    return ("reject" if errors else "ok"), errors


def check_area_against_db(content: str, filename: str, db_buildings: list[dict]) -> tuple[str, list[str]]:
    """楼盘页 tags 含 area，必须跟 re_core.db buildings.city/neighborhood 一致。"""
    errors = []
    fm = parse_frontmatter(content)
    if not is_building_page(filename, fm):
        return "ok", []

    tags = fm.get("tags", []) if isinstance(fm.get("tags"), list) else []
    page_areas = [t for t in tags if t in AREA_TAGS]
    if not page_areas:
        return "ok", []  # 楼盘页没标 area tag，跳过（lint detector 5 会报 missing）

    # 找 DB 对应楼盘
    page_name = filename.replace(".md", "")
    db_b = match_wiki_to_db_building(page_name, db_buildings)
    if not db_b:
        return "ok", []  # 不在 DB 里（新楼盘 / sublet），跳过

    db_city = (db_b["city"] or "").lower()
    db_nb = (db_b["neighborhood"] or "").lower()
    db_areas_lower = {db_city, db_nb}

    for page_area in page_areas:
        # 区域映射：用 AREA_FILENAME_TO_DB 反向查
        area_filename = page_area.replace("-", " ").title()
        # 找匹配的 expected
        expected = None
        for area_name, exp_dict in AREA_FILENAME_TO_DB.items():
            if area_name.lower().replace(" ", "-") == page_area:
                expected = exp_dict
                break
        if not expected:
            continue
        expected_cities = set(c.lower() for c in expected["city"])
        expected_nb = set(n.lower() for n in expected["neighborhood"])

        if db_city not in expected_cities and db_nb not in expected_nb:
            errors.append(
                f"❌ REJECT: {filename} 标 tag `{page_area}` 但 re_core.db buildings 显示 "
                f"city='{db_b['city']}' nb='{db_b['neighborhood']}'."
                f"\n   ✅ 真实区域 tag 应该是 city/nb 之一"
                f"\n   ❌ 标 `{page_area}` 是错的（DB-backed cross-check, 5/6 Maxwell 5/16 A-East Cambridge 累犯防护）"
            )

    return ("reject" if errors else "ok"), errors


def check_governance_wikilinks(content: str, filename: str) -> tuple[str, list[str]]:
    """检查 governance 违规 wikilink（客户案例 / 候选人 / personal/）。"""
    errors = []
    # 客户案例 [[案例-XXX-YYYYMMDD]] / [[客户-XXX]] / [[候选人-XXX]] 不应该 wikilink
    bad_patterns = [
        (re.compile(r"\[\[案例-[^\]]+\]\]"), "客户案例"),
        (re.compile(r"\[\[客户-[^\]]+\]\]"), "客户姓名"),
        (re.compile(r"\[\[候选人-[^\]]+\]\]"), "招聘候选人"),
    ]
    for pattern, label in bad_patterns:
        for m in pattern.finditer(content):
            # log/_index/_graph 文件豁免
            if filename.startswith(("log", "_index_", "_graph")):
                continue
            # 排除 retraction context（说明性引用）
            line_no = content[:m.start()].count("\n") + 1
            lines = content.split("\n")
            if is_callout_or_retraction_line(lines, line_no - 1):
                continue
            errors.append(
                f"❌ REJECT: {filename}:L{line_no} 含 wikilink `{m.group(0)}`（{label}）"
                f"\n   违反 governance HARD RULE v2: 客户/候选人不进 wiki，必须 re_core.db"
                f"\n   ✅ 改成完整路径: `business/clients/{m.group(0).strip('[]')}.md`"
            )
    return ("reject" if errors else "ok"), errors


def check_fast_variables(content: str, filename: str) -> tuple[str, list[str]]:
    """楼盘页高风险快变量违规（HARD RULE 2026-05-06）— 写前 REJECT。

    The broad lint detector intentionally keeps fee/utility/soft-policy debt at
    P1 for manual adjudication.  The write gate additionally blocks only its P0
    building classifiers (current rent, concession and availability), while
    preserving the original legacy patterns.  This prevents a 209-item P1
    backlog from making unrelated corrective edits impossible.
    """
    errors = []
    fm = parse_frontmatter(content)
    if not is_building_page(filename, fm):
        return "ok", []

    lines = content.split("\n")
    fm_match = FRONTMATTER_RE.match(content)
    frontmatter_end_line = content[:fm_match.end()].count("\n") if fm_match else 0
    p0_building_patterns = [
        item for item in BUILDING_FAST_VAR_PATTERNS if item[2] == "P0"
    ]
    patterns = p0_building_patterns + FAST_VAR_PATTERNS
    for line_no, line in enumerate(lines, 1):
        if line_no <= frontmatter_end_line:
            continue
        if is_callout_or_retraction_line(lines, line_no - 1):
            continue
        stripped = line.lstrip()
        if stripped.startswith(("|---", "---", "##", ">")):
            continue
        scan_line = _fast_var_scan_line(line)
        if not scan_line:
            continue
        for pattern, kind, _sev in patterns:
            if pattern.search(scan_line):
                errors.append(
                    f"❌ REJECT: {filename}:L{line_no} 含快变量 `{kind}`: {line.strip()[:80]}..."
                    f"\n   按 HARD RULE 2026-05-06 楼盘页不放快变量；建议改成"
                    f" `→ 见 re_core.db buildings + listings.db` 指针。"
                )
                break  # 每行只报一次
    return ("reject" if errors else "ok"), errors


# Codex review 2026-06-10 #6：原 regex 只抓 `wiki:` 窄格式，漏 `research_xxx.md` /
# `wiki/Foo.md` 变体。锚定 source 值**开头**匹配（dry-run 校准：值中段出现 wiki/research
# 是 URL/org 名——github.com/xxx/wiki/、nousresearch/——不是回流，曾误伤 3 处）。
PROVENANCE_BACKFLOW_RE = re.compile(
    r"\[source:\s*(?:\[\[)?(?:wiki[:/\\]|(?:raw[/\\](?:ingested[/\\])?)?research[:_/\\]|synthesis)", re.IGNORECASE
)
PROVENANCE_BACKFLOW_VALUE_RE = re.compile(
    r"^\s*(?:\[\[)?(?:wiki[:/\\]"
    r"|(?:raw[/\\]"
    r"(?:ingested[/\\]"
    r")?)?research[:_/\\]"
    r"|synthesis\b)", re.IGNORECASE
)
EVIDENCE_FIRSTHAND_RE = re.compile(r"\[(observed|verified)\]", re.IGNORECASE)


def check_building_skeleton(content: str, filename: str, target_exists: bool) -> tuple[str, list[str]]:
    """P1-2 2026-06-10: 新建 wiki-building 页缺核心骨架段 → WARN。
    canonical sections 见 obsidian-wiki SKILL.md §新建楼盘页骨架。只查新建页（存量渐进归位）。
    """
    if target_exists:
        return "ok", []
    fm = parse_frontmatter(content)
    if fm.get("type") != "wiki-building":
        return "ok", []
    if re.search(r"^##\s*基本信息", content, re.M):
        return "ok", []
    return "warn", [
        f"⚠️  WARN: {filename} 新建楼盘页缺 `## 基本信息` 段——"
        f"canonical 骨架（基本信息/户型/政策/设施/交通通勤/风评与优缺点/适合客户画像/记录）"
        f"见 obsidian-wiki SKILL.md，同类信息落同名 section"
    ]


def _log_history_suffix_len(lines: list[str], log_base_text: str) -> int:
    """base 从第一条 `## ` 条目到文件末尾的历史整段原样留在候选末尾时返回其行数；
    历史有任何删改、重排或改标题都返回 0（不豁免）。"""
    base_lines = log_base_text.split("\n")
    start = next((i for i, line in enumerate(base_lines) if line.startswith("## ")), None)
    if start is None:
        return 0
    history = base_lines[start:]
    if len(history) > len(lines) or lines[-len(history):] != history:
        return 0
    return len(history)


def _log_base_for_stage(target_path: str, content_file: str | None) -> str | None:
    """log.md 历史豁免的 base 只给 canonical writer 的生产暂存件：暂存件与 target 同在
    生产 wiki/ 下，writer 已持锁并在 gate 前核过 base SHA，此时 live log.md 即 base。
    目录按实际身份比较（Windows 扩展路径前缀等写法同样认得），解析失败不豁免。"""
    live_log = WIKI / "log.md"
    if Path(target_path).name != "log.md" or not content_file or not live_log.exists():
        return None
    try:
        in_wiki = os.path.samefile(Path(content_file).parent, WIKI)
    except OSError:
        in_wiki = False
    return live_log.read_text(encoding="utf-8") if in_wiki else None


def check_provenance_backflow(
    content: str, filename: str, log_base_text: str | None = None
) -> tuple[str, list[str]]:
    """P0-2 防回流（2026-06-10）：source 指向 wiki 自身/研究笔记/AI 综合产物的条目
    不得标 [observed]/[verified]——只能 [synthesis]。
    Why: mem0 #4573 幻觉经"召回→再抽取"反馈环繁殖 808 条重复；多管道写入是高危结构。
    行级检测：同一行同时出现一手证据标签 + 回流型 source → REJECT。
    log.md 例外（2026-10-26，P931）：log 只在顶部插新条目、历史不可改（vault CLAUDE.md）。
    传入 live base 且候选末尾原样保留整段历史时，这段历史不逐行检测，规则收紧不回溯锁死历史；
    历史有任何改动或未传 base，整页照常检测。
    """
    errors = []
    lines = content.split("\n")
    checked = len(lines)
    if filename == "log.md" and log_base_text is not None:
        checked -= _log_history_suffix_len(lines, log_base_text)
    for line_no, line in enumerate(lines[:checked], 1):
        if EVIDENCE_FIRSTHAND_RE.search(line) and PROVENANCE_BACKFLOW_RE.search(line):
            errors.append(
                f"❌ REJECT: {filename}:L{line_no} 回流内容标了一手证据——"
                f"source 指向 wiki/research/synthesis 的条目只能标 [synthesis]，"
                f"不得标 [observed]/[verified]（防自我吞食循环，ingest.md §负面清单+防回流）"
            )
    fm = parse_frontmatter(content)
    raw_sources = fm.get("sources")
    if isinstance(raw_sources, list):
        fm_sources = [str(v).strip() for v in raw_sources if str(v).strip()]
    elif raw_sources:
        fm_sources = [str(raw_sources).strip()]
    else:
        fm_sources = []
    if (fm_sources and all(PROVENANCE_BACKFLOW_VALUE_RE.search(v) for v in fm_sources)
            and EVIDENCE_FIRSTHAND_RE.search(content)):
        errors.append(
            f"❌ REJECT: {filename} frontmatter `sources` 全部指向 wiki/research/synthesis 回流，"
            f"不能支撑 [observed]/[verified]；补一手来源或降级为 [synthesis]"
        )
    return ("reject" if errors else "ok"), errors


def check_evidence_source_pairing(content: str, filename: str) -> tuple[str, list[str]]:
    """Fail closed when a callable Wiki page has no evidence/source system.

    Vault CLAUDE.md makes evidence tags and sources non-negotiable.  Frontmatter
    sources alone cannot license an entirely untagged body, and an evidence tag
    must have at least one inline ``[source: ...]`` chain.  This is deliberately
    a page-level zero-coverage safety gate; package-specific semantic gates may
    impose stricter per-section coverage.
    """
    fm = parse_frontmatter(content)
    if (
        fm.get("type") in {"wiki-bridge", "wiki-journal-index"}
        or filename in META_FILES
        or filename == "log.md"
        or filename.startswith(("index-", "_index_", "_graph"))
    ):
        return "ok", []

    normalized = content.replace("\r\n", "\n")
    body = re.sub(r"\A---\s*\n.*?\n---\s*\n", "", normalized, count=1, flags=re.S)
    meaningful = [
        line.strip()
        for line in body.splitlines()
        if line.strip()
        and not line.lstrip().startswith(("#", "<!--"))
        and line.strip() not in {"---"}
    ]
    if not meaningful:
        return "ok", []

    evidence_count = len(
        re.findall(r"\[(?:verified|observed|synthesis|unverified)\b", body, re.I)
    )
    inline_source_count = len(re.findall(r"\[source:\s*[^\]]+\]", body, re.I))
    errors = []
    if evidence_count == 0:
        errors.append(
            f"❌ REJECT: {filename} callable 正文含内容但 evidence tag 为 0；"
            "frontmatter sources 不能替代逐段 [verified]/[observed]/[synthesis]/[unverified]。"
        )
    if inline_source_count == 0:
        errors.append(
            f"❌ REJECT: {filename} callable 正文缺 inline [source: ...]；"
            "frontmatter sources 不能替代正文 source chain。"
        )
    if errors:
        return "reject", errors
    return "ok", []


def check_review_required(content: str, filename: str) -> tuple[str, list[str]]:
    """P1-2 review_required: 复杂判断送 Codex review 后才写（exit 3）。
    Codex xhigh review 2026-05-16 钦点 — 减少硬拒导致 LLM 绕规则。
    """
    msgs = []
    triggers = []
    if filename in PERSONA_CALLABLE_PAGES:
        triggers.append("Persona callable page 变更必须做 content-SHA 绑定的独立 review")
    # 触发 1: 新 page 大 (> 200 行)
    line_count = content.count("\n")
    if line_count > 200:
        triggers.append(f"page 大小 {line_count} 行 > 200 行阈值")
    # 触发 2: synthesis 出现 > 5 次
    synthesis_count = len(re.findall(r"\[synthesis\]", content))
    if synthesis_count > 5:
        triggers.append(f"[synthesis] 出现 {synthesis_count} 次 > 5 阈值（多 synthesis claim 需 cross-check）")
    # 触发 3: > 5 个 wikilinks 跨页引用
    wikilink_count = len(re.findall(r"\[\[[^\]]+\]\]", content))
    if wikilink_count > 15:  # 比较保守的阈值
        triggers.append(f"wikilinks {wikilink_count} > 15（跨页 cross-reference 复杂）")
    if triggers:
        msgs.append(
            f"🔵 REVIEW_REQUIRED: {filename}\n"
            f"  触发原因:\n  - " + "\n  - ".join(triggers) + "\n"
            f"  建议: 跑只读 review；通过后创建 review approval JSON（绑定 target path + content SHA256），"
            f"再用 --review-approval-file retry。不存在无痕 skip。"
        )
        return "review_required", msgs
    return "ok", []


def gate_check(
    target_path: str, content: str, review_approved: bool = False, log_base_text: str | None = None
) -> tuple[str, list[str], list[str], list[str]]:
    """运行所有 gate checks，返回 (verdict, reject_msgs, warn_msgs, review_msgs)。
    verdict: 'reject' / 'review_required' / 'warn' / 'ok'
    """
    reject_msgs = []
    warn_msgs = []
    review_msgs = []

    # 1. 路径检查（最严格）
    path_verdict, path_msgs = check_path(target_path)
    if path_verdict == "reject":
        reject_msgs.extend(path_msgs)
        return "reject", reject_msgs, warn_msgs, review_msgs

    filename = Path(target_path).name

    # 2. governance wikilinks（reject）
    gov_verdict, gov_msgs = check_governance_wikilinks(content, filename)
    if gov_verdict == "reject":
        reject_msgs.extend(gov_msgs)

    # Optional integration: absent means explicitly excluded, configured means fail closed.
    if RE_CORE_DB is not None:
        try:
            db_buildings = load_re_core_buildings()
        except Exception as exc:
            raise GateConfigError(f"无法读取 re_core.db buildings 做 area cross-check: {exc}") from exc
        if not db_buildings:
            raise GateConfigError("re_core.db buildings 不可用或为空，无法安全执行 area cross-check")
        area_verdict, area_msgs = check_area_against_db(content, filename, db_buildings)
        if area_verdict == "reject":
            reject_msgs.extend(area_msgs)


    # 3b. provenance 防回流（reject，P0-2 2026-06-10）
    bf_verdict, bf_msgs = check_provenance_backflow(content, filename, log_base_text)
    if bf_verdict == "reject":
        reject_msgs.extend(bf_msgs)

    # 3c. Persona default-consumer boundary (reject, 2026-07-21)
    persona_verdict, persona_msgs = check_persona_callability(content, filename)
    if persona_verdict == "reject":
        reject_msgs.extend(persona_msgs)

    # 3c2. Application-material integrity boundary (reject, 2026-07-21)
    falsification_verdict, falsification_msgs = check_material_falsification(content, filename)
    if falsification_verdict == "reject":
        reject_msgs.extend(falsification_msgs)

    # 3d. Evidence/source zero-coverage is a safety reject; approval cannot bypass it.
    esp_verdict, esp_msgs = check_evidence_source_pairing(content, filename)
    if esp_verdict == "reject":
        reject_msgs.extend(esp_msgs)

    # 3c. 新建楼盘页骨架（warn，P1-2 2026-06-10）
    target_exists = (WIKI / filename).exists()
    sk_verdict, sk_msgs = check_building_skeleton(content, filename, target_exists)
    if sk_verdict == "warn":
        warn_msgs.extend(sk_msgs)

    # 4. P1-2 review_required 第四档（exit 3）
    if not review_approved:
        rr_verdict, rr_msgs = check_review_required(content, filename)
        if rr_verdict == "review_required":
            review_msgs.extend(rr_msgs)

    # 5. frontmatter（warn；type 非法 = reject，P0-1 2026-06-10）
    fm_verdict, fm_msgs = check_frontmatter(content, filename)
    if fm_verdict == "reject":
        reject_msgs.extend([m for m in fm_msgs if m.startswith("❌")])
        warn_msgs.extend([m for m in fm_msgs if not m.startswith("❌")])
    elif fm_verdict == "warn":
        warn_msgs.extend(fm_msgs)

    # 6. fast variable（warn）
    fv_verdict, fv_msgs = check_fast_variables(content, filename)
    if fv_verdict == "reject":
        reject_msgs.extend(fv_msgs)

    if reject_msgs:
        return "reject", reject_msgs, warn_msgs, review_msgs
    if review_msgs:
        return "review_required", reject_msgs, warn_msgs, review_msgs
    if warn_msgs:
        return "warn", reject_msgs, warn_msgs, review_msgs
    return "ok", [], [], []


REVIEW_APPROVAL_SCHEMA = "wiki-write-gate-review-v1"
REVIEW_APPROVAL_MAX_AGE_HOURS = 168


def _content_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _normalized_target(target_path: str) -> str:
    p = Path(target_path)
    if p.is_absolute():
        try:
            p = p.relative_to(WIKI)
        except ValueError as exc:
            raise GateConfigError(f"approval target 不在 Wiki: {target_path}") from exc
    elif p.parts and p.parts[0].lower() == "wiki":
        p = Path(*p.parts[1:])
    return f"wiki/{p.as_posix()}"


def load_review_approval(approval_file: str, target_path: str, content: str) -> dict:
    """Validate an auditable, content-bound review approval. It bypasses review-only triggers,
    never safety rejects. The old unaudited --skip-review-required path is intentionally removed.
    """
    path = Path(approval_file)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise GateConfigError(f"无法读取 review approval `{path}`: {exc}") from exc
    required = {"schema", "decision", "reviewer", "reviewed_at", "path", "content_sha256", "evidence"}
    missing = sorted(required - set(data))
    if missing:
        raise GateConfigError(f"review approval 缺字段: {missing}")
    if data["schema"] != REVIEW_APPROVAL_SCHEMA or data["decision"] != "approve":
        raise GateConfigError("review approval schema/decision 无效")
    if str(data["reviewer"]).lower() not in {"codex", "claude", "owner"}:
        raise GateConfigError("review approval reviewer 必须是 codex / claude / Owner")
    if not str(data["evidence"]).strip():
        raise GateConfigError("review approval evidence 不能为空")
    expected_target = _normalized_target(target_path)
    if str(data["path"]).replace("\\", "/") != expected_target:
        raise GateConfigError(f"review approval path 不匹配: expected {expected_target}")
    expected_hash = _content_sha256(content)
    if str(data["content_sha256"]).lower() != expected_hash:
        raise GateConfigError("review approval content_sha256 不匹配；内容变更后必须重新 review")
    try:
        reviewed_at = datetime.fromisoformat(str(data["reviewed_at"]).replace("Z", "+00:00"))
        if reviewed_at.tzinfo is None:
            reviewed_at = reviewed_at.replace(tzinfo=timezone.utc)
        age_hours = (datetime.now(timezone.utc) - reviewed_at.astimezone(timezone.utc)).total_seconds() / 3600
    except Exception as exc:
        raise GateConfigError(f"review approval reviewed_at 无效: {exc}") from exc
    if age_hours < -0.1 or age_hours > REVIEW_APPROVAL_MAX_AGE_HOURS:
        raise GateConfigError(
            f"review approval 已过期或来自未来（age={age_hours:.1f}h，max={REVIEW_APPROVAL_MAX_AGE_HOURS}h）"
        )
    return data


def main():
    parser = argparse.ArgumentParser(description="Obsidian Wiki Pre-Write Gate")
    parser.add_argument("--path", required=True, help="Target wiki path (e.g. wiki/Maxwell.md)")
    parser.add_argument("--content-file", help="File containing new content (or use stdin)")
    parser.add_argument("--quiet", action="store_true", help="Suppress stderr on ALLOW")
    parser.add_argument("--review-approval-file",
                        help="内容绑定的 review approval JSON；仅跳过 review_required，不跳过 safety rejects")
    args = parser.parse_args()

    # Read content
    if args.content_file:
        try:
            content = Path(args.content_file).read_text(encoding="utf-8")
        except Exception as e:
            print(f"[gate] ERROR reading content file: {e}", file=sys.stderr)
            sys.exit(4)
    elif not sys.stdin.isatty():
        content = sys.stdin.read()
    else:
        print("[gate] ERROR: 需要 --content-file 或 stdin 输入 content", file=sys.stderr)
        sys.exit(4)

    if not content.strip():
        print("[gate] ERROR: content 为空", file=sys.stderr)
        sys.exit(4)

    try:
        review_approved = bool(args.review_approval_file)
        if args.review_approval_file:
            load_review_approval(args.review_approval_file, args.path, content)
        verdict, rejects, warns, reviews = gate_check(
            args.path, content, review_approved=review_approved,
            log_base_text=_log_base_for_stage(args.path, args.content_file),
        )
    except GateConfigError as exc:
        print(f"[gate] ERROR: {exc}", file=sys.stderr)
        sys.exit(4)

    if verdict == "reject":
        print(f"[gate] 🔴 REJECT writing {args.path}", file=sys.stderr)
        print("", file=sys.stderr)
        for msg in rejects:
            print(msg, file=sys.stderr)
            print("", file=sys.stderr)
        if warns:
            print("[gate] 附加 warn (但 reject 已优先):", file=sys.stderr)
            for msg in warns:
                print(msg, file=sys.stderr)
        sys.exit(1)
    elif verdict == "review_required":
        print(f"[gate] 🔵 REVIEW_REQUIRED writing {args.path}", file=sys.stderr)
        print("", file=sys.stderr)
        for msg in reviews:
            print(msg, file=sys.stderr)
            print("", file=sys.stderr)
        print(f"[gate] review binding: path={_normalized_target(args.path)}", file=sys.stderr)
        print(f"[gate] review binding: content_sha256={_content_sha256(content)}", file=sys.stderr)
        if warns:
            print("[gate] 附加 warn:", file=sys.stderr)
            for msg in warns:
                print(msg, file=sys.stderr)
        sys.exit(3)
    elif verdict == "warn":
        print(f"[gate] 🟡 WARN writing {args.path} (allowed, but flag for closeout)", file=sys.stderr)
        print("", file=sys.stderr)
        for msg in warns:
            print(msg, file=sys.stderr)
            print("", file=sys.stderr)
        sys.exit(2)
    else:
        if not args.quiet:
            print(f"[gate] 🟢 ALLOW writing {args.path}", file=sys.stderr)
        sys.exit(0)


if __name__ == "__main__":
    main()

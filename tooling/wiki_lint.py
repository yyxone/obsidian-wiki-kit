#!/usr/bin/env python3
"""
wiki_lint.py v0.3 — Obsidian Wiki Lint (Consolidated)

吸收：
  - vault root wiki-lint.py (orphan / evidence / source / stale / dupe / subdir)
  - 新：area cross-check DB-backed（用 re_core.db buildings 表作真相源，不信楼盘页 tags）
  - 新：backlog _index_*.md lifecycle
  - 新：fast-variable HARD RULE 2026-05-06 全 wiki 扫
  - 新：稳定 finding ID + history diff（新增 vs carryover）

设计原则：
  - 不自动 fix，只 surface（karpathy.human_control_loop_ai_side_effects）
  - 纯 Python，不依赖 LLM
  - 历史趋势写到 _graph/_lint_history.jsonl

Detector 治理 SOP（2026-06-10，借鉴 GitLab Vale 规则准入治理）：
  - 准入：新 detector 上线前必须全库 dry-run（--detector <name> --dry-run），
    命中 >30 条 = 规则太宽，先收窄再上线（噪声预算，防刷屏疲劳）
  - 晋升：新 detector 一律以 P2/WARN 级上线 → 存量清零后才允许升 P0/P1 或进 gate REJECT
  - 退役：suppression 中某 detector 占比长期 >50%（看 _lint_suppressions.json 分布）
    = signal/noise 失衡，进退役评审（收窄规则或下线）
  - 反面案例：规则膨胀 → 噪声疲劳 → disable all（GitLab 明文警告）。
    规则数量不是能力指标，signal/noise 比才是。

用法:
  python wiki_lint.py                    # weekly trend report → artifacts/wiki-lint/_index_lint_weekly.md
  python wiki_lint.py --daily            # daily P0 only → artifacts/wiki-lint/_index_lint_daily_p0.md
  python wiki_lint.py --dry-run          # 不写文件
  python wiki_lint.py --detector area    # 跑特定 detector
"""
from __future__ import annotations
import argparse
import hashlib
import json
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, date, timezone
from pathlib import Path
from urllib.parse import unquote
from uuid import uuid4

try:
    import yaml
except ImportError:  # schema detector fails closed with an actionable error; other helpers remain importable
    yaml = None

if sys.stdout:
    sys.stdout.reconfigure(encoding="utf-8")
if sys.stderr:
    sys.stderr.reconfigure(encoding="utf-8")

from runtime_paths import vault_root, buildings_db
WIKI = vault_root() / "wiki"
VAULT = WIKI.parent
RAW_DIR = VAULT / "raw"
GRAPH_DIR = VAULT / "artifacts" / "wiki-kit"
HISTORY_LOG = GRAPH_DIR / "_lint_history.jsonl"
FINDINGS_LOG = GRAPH_DIR / "_lint_findings.jsonl"  # 稳定 ID 历史
SUPPRESSIONS_FILE = GRAPH_DIR / "_lint_suppressions.json"
RE_CORE_DB = buildings_db()
REPORT_DIR = VAULT / "artifacts" / "wiki-lint"
WEEKLY_OUTPUT = REPORT_DIR / "_index_lint_weekly.md"
DAILY_OUTPUT = REPORT_DIR / "_index_lint_daily_p0.md"

# Dual-CLI 治理文件漂移监视（report-only P2）：vault/Claude 侧 vs Codex 侧
DUAL_CLI_VAULT_CLAUDEMD = VAULT / "CLAUDE.md"
DUAL_CLI_CLAUDE_SKILL = Path.home() / ".claude" / "skills" / "obsidian-wiki-kit" / "SKILL.md"
DUAL_CLI_CODEX_SKILL = Path.home() / ".agents" / "skills" / "obsidian-wiki-kit" / "SKILL.md"
DUAL_CLI_DRIFT_DAYS = 7  # 前两者任一比 Codex 侧新 >N 天 → 提示核对 Sync Gate

# 月切逾期宽限期（每月 1-N 号）。宽限内不因"当月初刚滚动的边界"误报（见 detect_log_rollover 注释）。
ROLLOVER_GRACE_DAYS = 7

TODAY = date.today()

# Stale rules per page type (吸收 wiki-lint.py page_stale_threshold + Codex 5/10 review)
PAGE_TYPE_RULES = {
    "A-": (180, "area"),
    "R-": (90, "regulation"),
    "W-": (90, "workflow"),
    "T-": (90, "topic"),
    "FAQ-": (30, "faq"),
    "TEAM-": (180, "team"),
    "P-": (30, "platform"),
    "G-": (180, "guide"),
    "GEAR-": (180, "gear"),
    "C-": (60, "company"),
    "_index_": (9999, "backlog-meta"),
    "log": (9999, "log-archive"),
    "干货详解-": (180, "lecture-archive"),
}
FAST_TOPIC_30D = {"T-市场分析汇编", "T-Buildium平台", "FAQ-价格与费用", "T-Broker佣金速查"}
DEFAULT_BUILDING_STALE_DAYS = 90  # 楼盘慢变量默认；快变量按 claim context 单独 30d
BUILDING_CLAIM_STALE_RULES = [
    (re.compile(r"价格|租金|月租|concession|优惠|broker\s*fee|中介费|application\s*fee|申请费", re.I),
     30, "building-fast"),
    (re.compile(r"通勤|步行|分钟|地铁|transit|commute", re.I),
     60, "building-commute"),
    (re.compile(r"风评|口碑|噪音|优缺点|review|reputation", re.I),
     60, "building-reputation"),
    (re.compile(r"amenit|设施|户型|floor\s*plan|management|管理公司", re.I),
     90, "building-slow"),
]

# 区域 tag 集合
AREA_TAGS = {
    "allston", "brighton", "cambridge", "east-cambridge", "east-boston",
    "everett", "fenway", "back-bay", "brookline", "newton", "lexington",
    "somerville", "winchester", "chestnut-hill", "malden", "watertown",
    "waltham", "medford", "assembly", "chelsea", "downtown",
    "boston", "quincy", "revere", "jamaica plain", "west end",
}
# wiki A-XX 文件名 → re_core.db city/neighborhood 候选映射
AREA_FILENAME_TO_DB = {
    "Allston": {"city": ["Allston", "Boston"], "neighborhood": ["Allston"]},
    "Brighton": {"city": ["Brighton", "Boston"], "neighborhood": ["Brighton"]},
    "Cambridge": {"city": ["Cambridge"], "neighborhood": []},
    "East Cambridge": {"city": ["Cambridge"], "neighborhood": ["East Cambridge", "Cambridgeport"]},
    "East Boston": {"city": ["Boston"], "neighborhood": ["East Boston"]},
    "Everett": {"city": ["Everett"], "neighborhood": ["Everett"]},
    "Fenway": {"city": ["Boston"], "neighborhood": ["Fenway"]},
    "Back Bay": {"city": ["Boston"], "neighborhood": ["Back Bay"]},
    "Brookline": {"city": ["Brookline"], "neighborhood": []},
    "Newton": {"city": ["Newton"], "neighborhood": []},
    "Lexington": {"city": ["Lexington"], "neighborhood": []},
    "Somerville": {"city": ["Somerville"], "neighborhood": []},
    "Winchester": {"city": ["Winchester"], "neighborhood": []},
    "Chestnut Hill": {"city": ["Chestnut Hill", "Brookline", "Newton"], "neighborhood": ["Chestnut Hill"]},
    "Malden": {"city": ["Malden"], "neighborhood": []},
    "Watertown": {"city": ["Watertown"], "neighborhood": []},
    "Waltham": {"city": ["Waltham"], "neighborhood": []},
    "Medford": {"city": ["Medford"], "neighborhood": []},
    "Assembly": {"city": ["Somerville"], "neighborhood": ["Assembly Square"]},
}

# 2026-07-27 假阴性修复（synthetic regression：某 A-Brighton 条目实际在 Allston，lint 未报）。
# 根因：Boston 内部分区（Allston/Brighton/East Boston/Fenway/Back Bay）在 buildings.city 里
# 粒度不一致——有的填具体区名（某 Allston 条目被抓到），有的填泛称 'Boston'
# （fixture building = 'Boston'，命中 expected_cities 后 and 短路 → 静默放行）。
# 'Boston' 只说明"不矛盾"，不构成"属于本区"的证据，必须由 neighborhood 定夺。
GENERIC_CITIES = {"boston"}

# neighborhood 反向词表：DB 的 nb 是复合串（'BU nearby / Allston'、'Brighton / BC Green Line'），
# 精确相等比不出来，必须子串匹配；命中"别的区"的 token = 明确错配信号。
ALL_NB_TOKENS = {
    n.lower() for cfg in AREA_FILENAME_TO_DB.values() for n in cfg["neighborhood"]
}

# group(1)=page target（同页 heading link 时可为空）, group(2)=heading/block anchor,
# group(3)=display alias。保留 group(1) 语义，兼容 area/deprecated detectors。
WIKILINK_RE = re.compile(r"\[\[([^\]|#]*?)(?:#([^|\]]+?))?(?:\|([^\]]+))?\]\]")
FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)
AS_OF_RE = re.compile(r"\(as of (\d{4}-\d{2}-\d{2})\)")
EVIDENCE_RE = re.compile(r"\[(verified|observed|synthesis|unverified)\]")

# 快变量违规 patterns (HARD RULE 2026-05-06)
FAST_VAR_PATTERNS = [
    (re.compile(r"免\s*[一二三四五六七八九十0-9]+\s*个?月\s*(?:房租|租金|free)"), "concession_text", "P1"),
    (re.compile(r"broker\s*fee\s*promotion", re.IGNORECASE), "broker_fee_promotion", "P0"),
    (re.compile(r"无中介费(?!.*=.*对|.*指)"), "no_broker_fee_text", "P1"),  # 排除"无中介费 = 对客户而言"这种规则解释
    (re.compile(r"^\s*[-*|]\s*.*\$[0-9],?[0-9]{3}\s*/月", re.MULTILINE), "price_quote_monthly", "P0"),
    (re.compile(r"Available\s*Now\b", re.IGNORECASE), "availability_now", "P0"),
    (re.compile(r"当前空置|当前.{0,3}可租"), "current_vacant", "P0"),
]

# Building-only semantic patterns.  Building pages are the compiled/client-facing
# layer, while current rent, fee, availability, utilities and soft acceptance
# policies belong in re_core.db/listings.db.  These broader patterns deliberately
# do not run on topic/SOP pages, and frontmatter source descriptions are skipped.
BUILDING_FAST_VAR_PATTERNS = [
    # P0 is reserved for the three facts that can immediately misstate a live
    # offer: availability, concession and residential rent.  Keep the precise
    # classifiers ahead of fee/policy classifiers; the generic monthly-dollar
    # fallback comes last so pet/parking/utility amounts stay P1.
    (re.compile(
        r"(?:\b(?:one|two|three|four|five|six|seven|eight|nine|ten|\d{1,2})\s*"
        r"(?:weeks?|months?)\s*(?:base\s+rent\s+)?free\b|"
        r"免\s*[一二三四五六七八九十0-9]+\s*(?:周|星期|个?月))",
        re.IGNORECASE,
    ), "building_concession", "P0"),
    (re.compile(
        r"(?:当前.{0,4}可租|当前空置|现有.{0,4}可租)"
        r"|(?:available|availability|vacan(?:t|cy))"
        r".{0,35}(?:now|today|current|status|#\s*[A-Za-z0-9]|"
        r"20[0-9]{2}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}/\d{1,2})"
        r"|(?:起租期|起租日|move[- ]?in).{0,20}"
        r"(?:20[0-9]{2}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}/\d{1,2})",
        re.IGNORECASE,
    ), "building_availability", "P0"),
    (re.compile(
        r"(?:\bbroker(?:'s)?\s+fee\b|中介费).{0,45}"
        r"(?:no\b|none|free|waiv|paid|pays?|month|%|\$|无|免|房东(?:付|承担|不付)|租客(?:付|承担|自付)|由.{0,10}(?:承担|支付))"
        r"|(?:no\s+broker(?:'s)?\s+fee|无中介费|免中介费|"
        r"(?:landlord|owner).{0,20}(?:pays?|paid|does\s+not\s+pay).{0,20}broker(?:'s)?\s+fee|"
        r"房东(?:付|承担|不付).{0,20}中介费|租客(?:付|承担|自付).{0,20}中介费)",
        re.IGNORECASE,
    ), "building_broker_fee", "P1"),
    (re.compile(
        r"(?:pet|parking|amenity|application|move[- ]?(?:in|out)|guarantor|"
        r"security\s+deposit|deposit|宠物|停车|设施|申请|搬入|搬出|担保|押金).{0,50}"
        r"\$\s*[0-9][0-9,]*"
        r"|\$\s*[0-9][0-9,]*.{0,50}(?:pet|parking|amenity|application|"
        r"move[- ]?(?:in|out)|guarantor|security\s+deposit|deposit|"
        r"宠物|停车|设施|申请|搬入|搬出|担保|押金)",
        re.IGNORECASE,
    ), "building_fee_amount", "P1"),
    (re.compile(
        r"(?:heat|hot\s+water|water|sewer|electric(?:ity)?|gas|utilities|"
        r"供暖|暖气|热水|水费|电费|燃气|杂费).{0,50}"
        r"(?:included|not\s+included|tenant\s+pays?|包(?:含)?|不包|自付|另付|\$\s*[0-9])",
        re.IGNORECASE,
    ), "building_utility_policy", "P1"),
    (re.compile(
        r"(?:(?:undergrad(?:uate)?|student|pet|guarantor|co-?signer|本科|学生|宠物|担保)"
        r".{0,45}(?:accept|allow|not\s+accept|no\b|premium|拒绝|不接|接受|允许|禁止|加价|[0-9](?:\.[0-9]+)?\s*(?:x|倍))"
        r"|(?:accept|allow|not\s+accept|premium|拒绝|不接|接受|允许|禁止|加价)"
        r".{0,45}(?:undergrad(?:uate)?|student|pet|guarantor|co-?signer|本科|学生|宠物|担保))",
        re.IGNORECASE,
    ), "building_soft_policy", "P1"),
    (re.compile(
        r"(?:(?:base|gross|net|effective|market|asking)\s+rent|房租|租金|起(?:步)?价)"
        r".{0,30}\$\s*[1-9][0-9,]{3,}(?:\.[0-9]+)?"
        r"|\$\s*[1-9][0-9,]{3,}(?:\.[0-9]+)?.{0,30}"
        r"(?:(?:base|gross|net|effective|market|asking)\s+rent|房租|租金|起(?:步)?价)",
        re.IGNORECASE,
    ), "building_price", "P0"),
    (re.compile(
        r"\$\s*[1-9][0-9,]{3,}(?:\.[0-9]+)?\s*"
        r"(?:/\s*(?:mo(?:nth)?|月)|per\s+month)",
        re.IGNORECASE,
    ), "building_price", "P0"),
]

# A database/source pointer describes where to retrieve a live value; it is not
# itself that value.  Do not hide a concrete assertion merely because its source
# tag names the DB, so the exemption also requires the absence of value cues.
FAST_VAR_DB_POINTER_RE = re.compile(
    r"(?:re_core|listings)\.db|\bproperty_facts\b", re.IGNORECASE,
)
FAST_VAR_VALUE_CUE_RE = re.compile(
    r"\$\s*\d|\b\d+(?:\.\d+)?\s*%|\b\d+\s*(?:weeks?|months?)\s*free\b|"
    r"免\s*[一二三四五六七八九十0-9]+\s*(?:周|星期|个?月)|"
    r"无中介费|免中介费|房东(?:付|承担|不付)|租客(?:付|承担|自付)|"
    r"(?:not\s+)?accept|allow|拒绝|不接|接受|允许|禁止|"
    r"included|not\s+included|包(?:含)?|不包|自付|另付|"
    r"available\s+now|当前.{0,4}可租|当前空置",
    re.IGNORECASE,
)
FAST_VAR_SOURCE_ONLY_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:(?:\[?source\]?|来源)\s*:|(?:→\s*)?(?:grep|search)\b)",
    re.IGNORECASE,
)
FAST_VAR_EXAMPLE_ONLY_RE = re.compile(r"^\s*(?:[-*|]\s*)?(?:例(?:如)?|示例|假设)[：:]?", re.IGNORECASE)
FAST_VAR_INSTRUCTION_ONLY_RE = re.compile(
    r"数据\s*/\s*报告类|笔记正文.{0,16}(?:写|记录)|直接写出.{0,16}(?:数量|租金|价格)|"
    r"^\s*(?:[-*]\s*)?\*{0,2}Showing context\*{0,2}\s*[：:]",
    re.IGNORECASE,
)

# Retraction markers (skip false positives)
RETRACTION_MARKERS = [
    "已纠正", "原 ingest", "原ingest", "修正 2026-", "已删除", "已清理",
    "STALE WARNING", "STATUS:", "[observed corrected]",
    "（快变量", "（快变量）", "→ 见 `re_core.db", "→ 见 re_core.db",
    "原 [UNVERIFIED", "禁止写", "禁止入 wiki",
    "已 expire", "原页内容", "误归", "硬规则",
    "对客口径", "对客户而言", "口径要点",
    "举例", "折算", "(行政:", "（行政", "行政区",  # 2026-06-09: 教学示例行 + 行政区澄清行豁免
]

# Meta files (不当楼盘)
META_FILES = {"index.md", "index-work.md", "index-life.md", "log.md",
              "log-202604.md", "log-202604-early.md", "资料库.md", "_IDEAS.md"}
# Page type prefixes (非楼盘)
NON_BUILDING_PREFIXES = (
    "A-", "T-", "FAQ-", "W-", "TEAM-", "P-", "G-", "R-", "C-",
    "GEAR-", "J-", "_", "log", "干货详解-",
)

# Dead link noise
DEAD_LINK_NOISE_SOURCES = ("log", "_index_", "_graph", "_archive")
# Qualified vault paths are now resolved directly; only legacy synthetic/private
# basename patterns remain noise-suppressed.
DEAD_LINK_NOISE_TARGETS = ("案例-", "客户-", "候选人-")

# 个人叙事页（journal 主题档案桥接 / 时间流索引）— 不要求 evidence/source（宪法：日记层无需 evidence）
# Narrative-only page types are excluded from factual-claim checks.
PERSONAL_NARRATIVE_TYPES = {"wiki-bridge", "wiki-journal-index"}


# ===================== Helpers =====================

def parse_frontmatter(content: str) -> dict:
    """Parse YAML frontmatter (simplified, no PyYAML)."""
    m = FRONTMATTER_RE.match(content)
    if not m:
        return {}
    fm = {}
    lines = m.group(1).split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if re.match(r"^(tags|sources|aliases):\s*$", line):
            key = line.split(":")[0]
            i += 1
            items = []
            while i < len(lines) and re.match(r"^\s*-\s+", lines[i]):
                items.append(lines[i].strip()[2:].strip().strip('"\''))
                i += 1
            fm[key] = items
            continue
        m_kv = re.match(r"^(\w[\w-]*)\s*:\s*(.*)$", line)
        if m_kv:
            fm[m_kv.group(1)] = m_kv.group(2).strip().strip('"\'')
        i += 1
    return fm


def parse_frontmatter_yaml(content: str) -> dict:
    """Parse frontmatter with a real YAML parser for type/schema validation.

    The legacy lightweight parser remains the runtime representation used by existing
    detectors so this check does not silently change their string/list semantics.
    """
    if yaml is None:
        raise RuntimeError("PyYAML is required for true-YAML frontmatter schema checks")
    m = FRONTMATTER_RE.match(content)
    if not m:
        return {}
    parsed = yaml.safe_load(m.group(1))
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise ValueError(f"frontmatter root must be a mapping, got {type(parsed).__name__}")
    return parsed


def _frontmatter_key_line(content: str, key: str) -> int:
    """Return the 1-based source line for a top-level frontmatter key, or 1."""
    m = FRONTMATTER_RE.match(content)
    if not m:
        return 1
    for idx, line in enumerate(m.group(1).splitlines(), start=2):
        if re.match(rf"^{re.escape(key)}\s*:", line):
            return idx
    return 1


def is_building_page(filename: str, fm: dict) -> bool:
    if filename in META_FILES:
        return False
    if filename.startswith(NON_BUILDING_PREFIXES):
        return False
    page_type = fm.get("type", "")
    # 2026-06-09 校准：白名单制 — 有 type 字段时必须是 wiki-building 才算楼盘
    # （旧黑名单制漏 wiki-platform/entity/place 等 → 小红书.md 被当楼盘用 30d stale 阈值）
    if page_type:
        return page_type == "wiki-building"
    return True


def is_callout_or_retraction_line(lines: list[str], idx: int) -> bool:
    """Check if line is in `>` callout block or has retraction marker (and same for prev 1 line)."""
    if idx >= len(lines):
        return False
    for check_idx in (idx, idx - 1):
        if check_idx < 0:
            continue
        line = lines[check_idx]
        if line.lstrip().startswith(">"):
            return True
        if any(marker in line for marker in RETRACTION_MARKERS):
            return True
    return False


def get_page_type(filename: str) -> tuple[int, str]:
    """Get (stale_threshold_days, page_type_label) for a page."""
    if filename.startswith("_index_"):
        return PAGE_TYPE_RULES["_index_"]
    if filename.startswith("log"):
        return PAGE_TYPE_RULES["log"]
    name_no_ext = filename.replace(".md", "")
    if name_no_ext in FAST_TOPIC_30D:
        return (30, "fast-topic")
    for prefix, (days, label) in PAGE_TYPE_RULES.items():
        if filename.startswith(prefix):
            return (days, label)
    return (DEFAULT_BUILDING_STALE_DAYS, "building")


def get_stale_rule(filename: str, fm: dict, content: str = "", position: int | None = None) -> tuple[int, str]:
    """Return the constitutional stale rule for a page/claim.

    Building pages mix 30d fast facts, 60d commute/reputation, and 90d slow facts. When a
    position is supplied, classify from the claim's own line plus its nearest heading. Using
    the whole section lets a later DB price pointer taint an earlier slow fact such as sqft.
    """
    threshold, ptype = get_page_type(filename)
    if ptype != "building":
        return threshold, ptype
    if not is_building_page(filename, fm):
        return 90, "topic-by-fm"
    context = content
    if position is not None and content:
        line_start = content.rfind("\n", 0, position) + 1
        line_end = content.find("\n", position)
        line_end = len(content) if line_end < 0 else line_end
        claim_line = content[line_start:line_end]
        heading = ""
        for match in re.finditer(r"(?m)^#{2,6}\s+.*$", content[:position + 1]):
            heading = match.group(0)
        context = f"{heading}\n{claim_line}"
    for pattern, days, label in BUILDING_CLAIM_STALE_RULES:
        if pattern.search(context):
            return days, label
    return DEFAULT_BUILDING_STALE_DAYS, "building-slow"


def stable_finding_id(detector: str, file: str, line: int, target: str = "") -> str:
    """Stable hash for cross-week finding tracking."""
    key = f"{detector}|{file}|{line}|{target}"
    return hashlib.md5(key.encode("utf-8")).hexdigest()[:8]


# lint 自产物精确名单（脚本生成的报告，不参与 lint，避免 self-linting 噪音）。
# Codex review 2026-06-10 #4：曾按 `_index_` 前缀全排 → 误伤 7 个真 backlog 工作页
# （_index_楼盘待补 / _index_UNVERIFIED可升级清单 等）+ 杀死 detect_backlog_expiry 输入。
SELF_GENERATED_PREFIXES = ("_index_lint_", "_index_eval_report_", "_index_entity_registry")


def load_all_files() -> dict[str, tuple[str, dict]]:
    files = {}
    for path in WIKI.glob("*.md"):
        if path.name.startswith(SELF_GENERATED_PREFIXES):
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except Exception as e:
            print(f"[warn] {path.name}: {e}", file=sys.stderr)
            continue
        fm = parse_frontmatter(content)
        files[path.name] = (content, fm)
    return files


def load_re_core_buildings() -> list[dict]:
    """Load buildings from re_core.db (canonical address truth source)."""
    if RE_CORE_DB is None or not RE_CORE_DB.exists():
        return []
    conn = sqlite3.connect(RE_CORE_DB.resolve().as_uri() + "?mode=ro", uri=True)
    cursor = conn.cursor()
    cursor.execute("""
        SELECT building_ref, building_name, address_line, city, neighborhood, management_company
        FROM buildings
        WHERE city IS NOT NULL
    """)
    rows = []
    for r in cursor.fetchall():
        rows.append({
            "building_ref": r[0], "building_name": r[1], "address_line": r[2],
            "city": r[3], "neighborhood": r[4], "management_company": r[5],
        })
    conn.close()
    return rows


def match_wiki_to_db_building(wiki_name: str, db_buildings: list[dict]) -> dict | None:
    """Match wiki page name to re_core.db building by name."""
    name_lower = wiki_name.lower().replace(".md", "").strip()
    for b in db_buildings:
        db_name = b["building_name"].lower()
        if db_name == name_lower:
            return b
        # 容错：wiki "Building 89" vs db "BLDG 89"
        if name_lower.replace("building", "bldg").replace(" ", "") == db_name.replace(" ", ""):
            return b
        if name_lower.replace("bldg", "building").replace(" ", "") == db_name.replace(" ", ""):
            return b
    return None


# ===================== Detector 1: Area cross-check (DB-backed) =====================

def detect_area_cross_check_db(files: dict, db_buildings: list[dict]) -> list[dict]:
    """区域页 [[X]] 引用的楼盘是否 truly 在该区域（按 re_core.db buildings.city/neighborhood）。
    2026-06-09 校准：行内已带行政区澄清（"行政:"/"行政区"/"Everett 上"等）或对比/推荐语境标注的不 flag —
    实测 7 处 P0 全是页面自带澄清的误报。"""
    issues = []
    for filename, (content, fm) in files.items():
        if not filename.startswith("A-"):
            continue
        area_name = filename[2:].replace(".md", "").strip()
        expected = AREA_FILENAME_TO_DB.get(area_name)
        if not expected:
            continue  # 未配置的区域（如 A-Misc / A-Assembly 等）跳过
        expected_cities = set(c.lower() for c in expected["city"])
        expected_nb = set(n.lower() for n in expected["neighborhood"])

        lines = content.split("\n")
        # 2026-06-09 页级行政声明豁免：页内任一处 "[[X]] (行政: ..." 声明过 → 该页对 X 全部提及豁免
        # （实战惯例同页只标注一处，其余提及注明"行政区一致"——A-Allston Radius ×4 实例）
        declared = set(re.findall(r"\[\[([^\]|#]+?)\]\]\s*[（(]\s*行政", content))
        for m in WIKILINK_RE.finditer(content):
            target = m.group(1).strip()
            if not target or target.startswith(NON_BUILDING_PREFIXES):
                continue
            if target in declared:
                continue
            # 找该 [[X]] 所在行
            char_pos = m.start()
            line_no = content[:char_pos].count("\n") + 1
            # Skip callout / retraction
            if is_callout_or_retraction_line(lines, line_no - 1):
                continue
            # Match wiki page to db building
            db_b = match_wiki_to_db_building(target, db_buildings)
            if not db_b:
                continue  # 不在 DB 里（可能是新楼盘 / sublet），跳过
            actual_city = (db_b["city"] or "").lower()
            actual_nb = (db_b["neighborhood"] or "").lower()
            # 判定优先级：neighborhood 有明确信号就以它为准（city 可能是泛称 'Boston'），
            # 无 nb 信号才退回 city；city 也无信息量（泛称/空）时保守不报。
            nb_hit = bool(actual_nb) and any(n in actual_nb for n in expected_nb)
            nb_other = (
                bool(actual_nb)
                and not nb_hit
                and any(n in actual_nb for n in ALL_NB_TOKENS - expected_nb)
            )
            city_informative = bool(actual_city) and actual_city not in GENERIC_CITIES
            if nb_hit:
                mismatch = False
            elif nb_other:
                mismatch = True
            elif city_informative:
                mismatch = actual_city not in expected_cities
            else:
                mismatch = False
            if mismatch:
                issues.append({
                    "id": stable_finding_id("area_db", filename, line_no, target),
                    "severity": "P0",
                    "detector": "area_cross_check_db",
                    "file": filename,
                    "line": line_no,
                    "type": "area_mismatch_db",
                    "target": target,
                    "msg": f"L{line_no}: [[{target}]] 实际在 city='{db_b['city']}' nb='{db_b['neighborhood']}', 不在 {area_name}（DB-backed）",
                })
    return issues


# ===================== Detector 2: Fast variable violations =====================

# ── T3（AT-2 2026-07-06 批次3）教学语境 / 结构性政策豁免 ──
# 目标：把 fast_var / currency 三桶里 🟢 误报（计算示例 / 话术教学 / 已改正币种）压掉，
# 保 🔴 真阳性（楼盘页真快变量、对客 FAQ E4）全留。保守可解释：只按显式行内标记豁免。
#
# 教学 / 计算示例行标记（命中任一 = 该行是"讲怎么算 / 举个数"而非"某楼当前报价"）。
# `× 12` / `÷ 12` / 独立 `倍` 是收入倍数计算专用信号；`→` 是推导链；`如`/`例`/`假设`/`示例`
# 是明示举例词；`案例` 是案例讲解。
FAST_VAR_TEACHING_MARKERS = ("如 ", "如$", "如 $", "例：", "例如", "假设", "示例", "案例",
                             "→", "×​12", "× 12", "×12", "÷ 12", "÷12", " 倍", "倍年",
                             "倍月", "倍 ×", "需证明", "可承担", "年收入", "收入证明")
# 结构性政策 / 已改正币种 / 话术教学 行标记（currency + fast_var 共用）。
STRUCTURAL_POLICY_MARKERS = ("人民币", "已改正", "已更正", "原误标", "原标 $", "美国岗位",
                             "话术", "正确：", "统一说", "原话", "无源 = 不写",
                             "必须能追溯", "不应带公司名")
# 明确否定命中词本身的句子不是快变量事实，例如“不是当前可租清单”。只豁免带显式
# 否定范围的行，避免把“当前无可租”这种真实 availability 陈述也放过。
NEGATED_FAST_CONTEXT_RE = re.compile(
    r"(?:不是|并非|不属于|不代表).{0,18}(?:当前.{0,3}可租|当前空置|Available\s+Now)",
    re.IGNORECASE,
)
# training / 教学类页前缀（这些页记录的是"怎么讲 / 怎么算"，不是活房源数据）。
# 注意：**楼盘页（is_building）永不走这条**——楼盘页的快变量是真违规，见下方硬 guard。
TRAINING_PAGE_PREFIXES = ("TEAM-", "T-租房审核", "T-签证与租房", "T-客户跟进",
                          "T-短租策略", "T-小红书运营", "G-小红书", "W-带看流程",
                          "P-聚光", "T-Inspection")
# 教学 section 标题关键词（section 标题含这些 → 该 section 内快变量视为示例/话术教学）。
TEACHING_SECTION_KW = ("示例", "话术", "口径", "教学", "案例", "计算", "举例", "怎么算", "收入要求")
# 非租金的内部月度成本也会长得像 `$1,000/月`。只在非楼盘页且标题明确属于组织预算/招聘
# 时豁免，楼盘页仍由下方 hard guard 全量检查。
INTERNAL_COST_SECTION_KW = ("预算", "成本", "招聘", "薪资", "工资", "marketing", "投放")


def _line_has_teaching_context(line: str) -> bool:
    """行内是否带教学 / 计算示例 / 结构性政策 / 已改正币种 标记。"""
    return (any(mk in line for mk in FAST_VAR_TEACHING_MARKERS)
            or any(mk in line for mk in STRUCTURAL_POLICY_MARKERS)
            or bool(NEGATED_FAST_CONTEXT_RE.search(line)))


def _section_title_for_line(lines: list[str], idx: int) -> str:
    """向上找该行所属最近的 markdown section 标题（## / ###）。idx 为 0-based。"""
    for j in range(idx, -1, -1):
        s = lines[j].lstrip()
        if s.startswith("#"):
            return s
    return ""


def _is_teaching_exempt(filename: str, is_building: bool, lines: list[str],
                        line_no: int, line: str) -> bool:
    """T3 教学语境豁免判定（保守）。楼盘页 = 硬不豁免（真快变量在那里就是违规）。
    非楼盘页：行内有教学/计算/政策标记，或（training 类页 且 所在 section 是示例/话术/教学）→ 豁免。"""
    if is_building:
        return False  # 楼盘页快变量永不豁免（HARD RULE 2026-05-06 保护）
    if _line_has_teaching_context(line):
        return True
    if filename.startswith(TRAINING_PAGE_PREFIXES):
        sect = _section_title_for_line(lines, line_no - 1)
        if any(kw in sect for kw in TEACHING_SECTION_KW):
            return True
    sect = _section_title_for_line(lines, line_no - 1)
    if filename.startswith(("TEAM-", "P-", "G-", "W-", "T-")):
        if any(kw.casefold() in sect.casefold() for kw in INTERNAL_COST_SECTION_KW):
            return True
    return False


def _fast_var_scan_line(line: str) -> str:
    """Return active assertion text, excluding source-only/pointer/retracted text."""
    if (FAST_VAR_SOURCE_ONLY_RE.match(line)
            or FAST_VAR_EXAMPLE_ONLY_RE.match(line)
            or FAST_VAR_INSTRUCTION_ONLY_RE.search(line)):
        return ""
    # Struck-through text is audit history, not the active assertion.  Any
    # replacement after it remains visible to the detector.
    active = re.sub(r"~~.*?~~", "", line)
    if FAST_VAR_DB_POINTER_RE.search(active) and not FAST_VAR_VALUE_CUE_RE.search(active):
        return ""
    return active


def detect_fast_variable(files: dict) -> list[dict]:
    """HARD RULE 2026-05-06 楼盘快变量。全 wiki 扫，按 page type 降噪。
    T3（2026-07-06 批次3）：非楼盘页的计算示例/话术教学行豁免（楼盘页不豁免）。"""
    issues = []
    for filename, (content, fm) in files.items():
        # Skip meta / log / 干货详解 (lecture archive)
        if filename in META_FILES or filename.startswith(("log", "_index_", "_graph", "干货详解-")):
            continue
        # 2026-06-09 校准：persona/硬规则页记录的是话术引语和口径规则，不是房源数据 — 整页豁免
        if filename.startswith("Owner-"):
            continue
        # 2026-06-21: 归档页（成交 listing 等 historical_archive）豁免快变量，与 detect_stale 一致
        if fm.get("historical_archive"):
            continue
        # 判定 page type 用于 severity
        page_type = fm.get("type", "")
        is_building = is_building_page(filename, fm)
        is_faq = filename.startswith("FAQ-") or page_type == "wiki-faq"
        is_area = filename.startswith("A-") or page_type == "wiki-area"

        lines = content.split("\n")
        fm_match = FRONTMATTER_RE.match(content)
        frontmatter_end_line = content[:fm_match.end()].count("\n") if fm_match else 0
        for line_no, line in enumerate(lines, 1):
            if line_no <= frontmatter_end_line:
                continue
            if is_callout_or_retraction_line(lines, line_no - 1):
                continue
            stripped = line.lstrip()
            if stripped.startswith(("|---", "---", "##")):
                continue
            # T3 教学语境/结构性政策豁免（楼盘页硬不豁免，见 _is_teaching_exempt）
            if _is_teaching_exempt(filename, is_building, lines, line_no, line):
                continue
            scan_line = _fast_var_scan_line(line)
            if not scan_line:
                continue
            patterns = FAST_VAR_PATTERNS
            if is_building:
                # Building-specific fee/policy classifiers run first so a parking
                # or pet amount is P1 governance debt, not mislabeled as P0 rent.
                patterns = BUILDING_FAST_VAR_PATTERNS + FAST_VAR_PATTERNS
            for pattern, kind, base_sev in patterns:
                if pattern.search(scan_line):
                    # 楼盘页 = base severity; FAQ/Area = 客户面 P1; 其他 = P2
                    if is_building:
                        sev = base_sev
                    elif is_faq or is_area:
                        sev = "P1"  # 客户面引用快变量是中等 risk
                    else:
                        sev = "P2"
                    issues.append({
                        "id": stable_finding_id("fast_var", filename, line_no, kind),
                        "severity": sev,
                        "detector": "fast_variable",
                        "file": filename,
                        "line": line_no,
                        "type": f"fast_var_{kind}",
                        "msg": f"L{line_no}: {line.strip()[:120]}",
                    })
                    break
    return issues


# ===================== Detector 3: Stale data =====================

def detect_stale(files: dict) -> list[dict]:
    """(as of YYYY-MM-DD) 按 page-type-aware 阈值。historical_archive: true 豁免。"""
    issues = []
    for filename, (content, fm) in files.items():
        threshold, ptype = get_stale_rule(filename, fm, content)
        if threshold >= 9999:
            continue
        # 历史归档页（设计上保留旧 as-of）豁免
        if str(fm.get("historical_archive", "")).lower() == "true":
            continue
        for m in AS_OF_RE.finditer(content):
            threshold, ptype = get_stale_rule(filename, fm, content, m.start())
            try:
                d = datetime.strptime(m.group(1), "%Y-%m-%d").date()
            except ValueError:
                continue
            line_no = content[:m.start()].count("\n") + 1
            age = (TODAY - d).days
            if age > threshold:
                # severity: 价格 / fast-topic + 超 2x threshold → P0; 其他 P1; 略超 P2
                if (ptype == "fast-topic" or ptype.startswith("building")) and age > threshold * 2:
                    sev = "P0"
                elif age > threshold * 2:
                    sev = "P1"
                else:
                    sev = "P2"
                issues.append({
                    "id": stable_finding_id("stale", filename, line_no, m.group(1)),
                    "severity": sev,
                    "detector": "stale_data",
                    "file": filename,
                    "line": line_no,
                    "type": f"stale_{ptype}",
                    # P1-7 2026-06-10 owner 刷新路由：过期了谁来刷新（frontmatter owner: 字段，
                    # 枚举 transcribe-pipeline/email-scan/scraper:re_core/auto-ingest/manual:Owner）。
                    # 周报按 owner 分组——管道型给"建议重跑 X"，manual 进 Owner review 队列。
                    "owner": fm.get("owner", "manual:Owner"),
                    "msg": f"L{line_no}: (as of {m.group(1)}) 已过 {age} 天（{ptype} 阈值 {threshold}d）"
                           f" [owner: {fm.get('owner', 'manual:Owner')}]",
                })
    return issues


# ===================== Detector 4: Dead links =====================

HEADING_RE = re.compile(r"(?m)^#{1,6}\s+(.+?)\s*$")


def _normalize_heading_anchor(value: str) -> str:
    """Normalize visible Markdown heading text for Obsidian `#Heading` comparison."""
    text = unquote(value).strip().replace(r"\#", "#")
    text = re.sub(r"\[\[([^\]|#]+?)(?:#[^|\]]*?)?(?:\|([^\]]+))?\]\]",
                  lambda m: (m.group(2) or m.group(1)), text)
    text = re.sub(r"!?\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.strip().rstrip("#").strip()
    text = re.sub(r"[`*_~=]", "", text)
    return re.sub(r"\s+", " ", text).casefold()


def _content_has_anchor(content: str, anchor: str) -> bool:
    anchor = unquote(anchor).strip()
    if anchor.startswith("^"):
        block_id = anchor[1:].strip()
        return bool(block_id and re.search(
            rf"(?m)(?:^|[ \t])\^{re.escape(block_id)}\s*$", content
        ))
    expected = _normalize_heading_anchor(anchor)
    if not expected:
        return True
    return any(_normalize_heading_anchor(m.group(1)) == expected
               for m in HEADING_RE.finditer(content))


def detect_dead_links(files: dict) -> list[dict]:
    issues = []
    page_names = {f[:-3] for f in files.keys()}
    page_contents: dict[str, list[str]] = defaultdict(list)
    page_paths: dict[str, list[Path]] = defaultdict(list)
    qualified_contents: dict[str, list[str]] = defaultdict(list)
    qualified_paths: dict[str, list[Path]] = defaultdict(list)
    for filename, (content, _fm) in files.items():
        page_contents[filename[:-3]].append(content)
        qualified_contents[f"wiki/{filename[:-3]}"].append(content)
    # 2026-06-09 校准：Obsidian 全 vault 解析 wikilink — personal/business/projects 的页也是合法目标
    # （旧视野只含 wiki/ → [[Winchester邻居社交-20250821]] 等 4 个活链被误报死链）
    vault = WIKI.parent
    for sub in ("personal", "business", "projects", "voice-notes", "raw"):
        d = vault / sub
        if d.exists():
            for path in d.rglob("*.md"):
                page_names.add(path.stem)
                page_paths[path.stem].append(path)
                qualified = path.relative_to(vault).with_suffix("").as_posix()
                qualified_paths[qualified].append(path)
    # 2026-10-21 校准：vault 根目录的 .md（HOME / AGENTS / POLICY-sync-safety 等）同样是 Obsidian 合法链接目标
    # （旧视野不含根目录 → W-录音转知识库 的 [[HOME]] 被误报死链）。只取根一层，不递归。
    if vault.exists():
        for path in vault.glob("*.md"):
            if not path.is_file():
                continue
            page_names.add(path.stem)
            page_paths[path.stem].append(path)
            qualified_paths[path.stem].append(path)
    # Frontmatter aliases are display/insertion metadata, not raw link targets.
    # Resolve [[Canonical|Alias]]; bare [[Alias]] needs a real note basename/path.
    for filename, (content, fm) in files.items():
        if any(filename.startswith(n) for n in DEAD_LINK_NOISE_SOURCES):
            continue
        for m in WIKILINK_RE.finditer(content):
            target = m.group(1).strip()
            anchor = (m.group(2) or "").strip()
            if not target and not anchor:
                continue
            if any(target.startswith(n) for n in DEAD_LINK_NOISE_TARGETS):
                continue
            line_no = content[:m.start()].count("\n") + 1
            qualified_target = target.replace("\\", "/").removesuffix(".md").lstrip("/")
            if "/" in qualified_target:
                candidate_contents = list(qualified_contents.get(qualified_target, []))
                for path in qualified_paths.get(qualified_target, []):
                    try:
                        candidate_contents.append(path.read_text(encoding="utf-8"))
                    except (OSError, UnicodeError):
                        pass
                if not candidate_contents:
                    issues.append({
                        "id": stable_finding_id("dead_link", filename, line_no, qualified_target),
                        "severity": "P1",
                        "detector": "dead_links",
                        "file": filename,
                        "line": line_no,
                        "type": "dead_link",
                        "target": target,
                        "msg": f"L{line_no}: [[{target}]] not found",
                    })
                    continue
                if anchor and not any(_content_has_anchor(doc, anchor) for doc in candidate_contents):
                    link_target = f"{qualified_target}#{anchor}"
                    anchor_type = "dead_block_anchor" if anchor.startswith("^") else "dead_heading_anchor"
                    issues.append({
                        "id": stable_finding_id("dead_anchor", filename, line_no, link_target),
                        "severity": "P1",
                        "detector": "dead_links",
                        "file": filename,
                        "line": line_no,
                        "type": anchor_type,
                        "target": link_target,
                        "msg": f"L{line_no}: [[{link_target}]] anchor not found",
                    })
                continue
            if target and target not in page_names:
                issues.append({
                    "id": stable_finding_id("dead_link", filename, line_no, target),
                    "severity": "P1",
                    "detector": "dead_links",
                    "file": filename,
                    "line": line_no,
                    "type": "dead_link",
                    "target": target,
                    "msg": f"L{line_no}: [[{target}]] not found",
                })
                continue
            if not anchor:
                continue

            resolved_target = target or filename[:-3]
            candidate_contents = list(page_contents.get(resolved_target, []))
            for path in page_paths.get(resolved_target, []):
                try:
                    candidate_contents.append(path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError):
                    pass
            # Existing page but unreadable external source: do not manufacture a dead-anchor finding.
            if not candidate_contents:
                continue
            if not any(_content_has_anchor(doc, anchor) for doc in candidate_contents):
                link_target = f"{resolved_target}#{anchor}"
                anchor_type = "dead_block_anchor" if anchor.startswith("^") else "dead_heading_anchor"
                issues.append({
                    "id": stable_finding_id("dead_anchor", filename, line_no, link_target),
                    "severity": "P1",
                    "detector": "dead_links",
                    "file": filename,
                    "line": line_no,
                    "type": anchor_type,
                    "target": link_target,
                    "msg": f"L{line_no}: [[{link_target}]] anchor not found",
                })
    return issues


# ===================== Detector 4b: Deprecated links (P1-1 2026-06-10) =====================

def detect_deprecated_links(files: dict) -> list[dict]:
    """正文链接指向 status: deprecated/archived 页 → 提示改链到 superseded_by。
    Why: AI 检索到 deprecated 页会直接引用过期事实（人会自我怀疑旧文档，AI 不会）。
    准入记录: 2026-06-10 dry-run 0 findings（存量无 deprecated 页），P2 上线。
    """
    issues = []
    retired = {}  # stem -> superseded_by
    for filename, (content, fm) in files.items():
        if fm.get("status") in ("deprecated", "archived"):
            retired[filename[:-3]] = fm.get("superseded_by", "")
    if not retired:
        return issues
    for filename, (content, fm) in files.items():
        if fm.get("status") in ("deprecated", "archived"):
            continue  # 退役页之间互链不报
        if filename in META_FILES or filename.startswith("index"):
            continue  # index 行尾标注（已退役 →）是规范动作，不报
        for m in WIKILINK_RE.finditer(content):
            target = m.group(1).strip()
            if target in retired:
                line_no = content[:m.start()].count("\n") + 1
                sup = retired[target] or "（无 superseded_by）"
                issues.append({
                    "id": stable_finding_id("deprecated_link", filename, line_no, target),
                    "severity": "P2",
                    "detector": "deprecated_links",
                    "file": filename,
                    "line": line_no,
                    "type": "deprecated_link",
                    "target": target,
                    "msg": f"L{line_no}: [[{target}]] 已退役，改链 {sup}",
                })
    return issues


# ===================== Detector 5: Backlog expiry =====================

def detect_backlog_expiry(files: dict) -> list[dict]:
    issues = []
    for filename, (content, fm) in files.items():
        if not filename.startswith("_index_"):
            continue
        status = fm.get("status", "")
        expiry = fm.get("expiry", "")
        priority = fm.get("priority", "normal")  # 'p0' = SLA 72h

        if not status:
            issues.append({
                "id": stable_finding_id("backlog_lifecycle", filename, 0, ""),
                "severity": "P2",
                "detector": "backlog_expiry",
                "file": filename,
                "line": 0,
                "type": "backlog_missing_lifecycle",
                "msg": f"{filename}: 缺 frontmatter status + expiry",
            })
            continue
        if status == "done":
            continue
        if expiry:
            try:
                exp_date = datetime.strptime(expiry, "%Y-%m-%d").date()
                if exp_date < TODAY:
                    days_over = (TODAY - exp_date).days
                    if priority == "p0":
                        sev = "P0" if days_over >= 3 else "P1"
                    else:
                        sev = "P0" if days_over > 14 else "P1"
                    issues.append({
                        "id": stable_finding_id("backlog_expired", filename, 0, ""),
                        "severity": sev,
                        "detector": "backlog_expiry",
                        "file": filename,
                        "line": 0,
                        "type": "backlog_expired",
                        "msg": f"{filename}: status={status}, expiry={expiry}, 已 expire {days_over} 天（priority={priority}）",
                    })
            except ValueError:
                pass
    return issues


# ===================== Detector 6: Missing source / evidence (吸收 wiki-lint.py) =====================

def detect_missing_evidence(files: dict) -> list[dict]:
    """整页无任何 evidence tag。"""
    issues = []
    for filename, (content, fm) in files.items():
        if filename in META_FILES or filename.startswith(("_", "log", "干货详解-")):
            continue
        if fm.get("type") in PERSONAL_NARRATIVE_TYPES:  # 2026-06-21: 个人叙事桥接/时间流页豁免
            continue
        if EVIDENCE_RE.search(content):
            continue
        issues.append({
            "id": stable_finding_id("no_evidence", filename, 0, ""),
            "severity": "P2",
            "detector": "missing_evidence",
            "file": filename,
            "line": 0,
            "type": "no_evidence_tag",
            "msg": f"{filename}: 整页无 [verified]/[observed]/[synthesis]/[unverified] 标注",
        })
    return issues


def detect_missing_source(files: dict) -> list[dict]:
    issues = []
    for filename, (content, fm) in files.items():
        if filename in META_FILES or filename.startswith(("_", "log", "干货详解-")):
            continue
        if fm.get("type") in PERSONAL_NARRATIVE_TYPES:  # 2026-06-21: 个人叙事桥接/时间流页豁免
            continue
        if "[source:" not in content and "sources:" not in content:
            issues.append({
                "id": stable_finding_id("no_source", filename, 0, ""),
                "severity": "P2",
                "detector": "missing_source",
                "file": filename,
                "line": 0,
                "type": "no_source_tag",
                "msg": f"{filename}: 整页无 [source:] / sources: 字段",
            })
    return issues


# ===================== Detector 7: Subdir / duplicate index =====================

def detect_subdir_violations(files: dict) -> list[dict]:
    issues = []
    allowed = {"_graph"}
    for d in WIKI.iterdir():
        if d.is_dir() and d.name not in allowed:
            issues.append({
                "id": stable_finding_id("subdir", d.name, 0, ""),
                "severity": "P1",
                "detector": "subdir_violation",
                "file": d.name,
                "line": 0,
                "type": "subdir_not_allowed",
                "msg": f"wiki/{d.name}/ 子目录违反 vault CLAUDE.md L42 扁平规则",
            })
    return issues


# ===================== Detector: Ingest 入门门槛 (transcribe Pinned Veto D2 机制化 2026-06-09 P1-7) =====================

# Codex review fix: 裸 "Anonymous"（文件名 Anonymous.md / 标题 # Anonymous）也要抓；说话人后可带空格；mixed_speaker 不分大小写
INGEST_GATE_ANON_RE = re.compile(r"Anonymous(\s\S{0,40})?", re.I)
INGEST_GATE_SPEAKER_RE = re.compile(r"(说话人\s?\d+|mixed_speaker_?\d*)", re.I)


def detect_ingest_gate(files: dict) -> list[dict]:
    """transcribe veto D2: Anonymous 询盘客户 / 声纹占位说话人 作为客户记录**主体**（文件名或标题）→ flag。
    正文引用（如 narrative 里提到说话人207 说了什么）不 flag——只查记录主体身份。
    数据源：business/clients/*.md（load_all_files 只扫 wiki/，本 detector 自带加载）。
    """
    issues = []
    clients_dir = WIKI.parent / "business" / "clients"
    if not clients_dir.exists():
        return issues
    for path in clients_dir.glob("*.md"):
        try:
            content = path.read_text(encoding="utf-8")
        except Exception:
            continue
        rel = f"business/clients/{path.name}"
        # 1. 文件名作为主体
        if INGEST_GATE_ANON_RE.search(path.stem) or INGEST_GATE_SPEAKER_RE.search(path.stem):
            issues.append({
                "id": stable_finding_id("ingest_gate", rel, 0, path.stem),
                "severity": "P1",
                "detector": "ingest_gate",
                "file": rel,
                "line": 0,
                "type": "placeholder_identity_as_client_record",
                "msg": f"客户记录文件名以 Anonymous/声纹占位为主体（veto D2: 无邮箱/姓名/真递/真排 showing 不建档）: {path.stem}",
            })
            continue
        # 2. H1-H3 标题作为主体（前 30 行内的标题——记录主体通常在头部）
        for i, line in enumerate(content.splitlines()[:30], 1):
            if line.startswith("#") and (INGEST_GATE_ANON_RE.search(line) or INGEST_GATE_SPEAKER_RE.search(line)):
                issues.append({
                    "id": stable_finding_id("ingest_gate", rel, i, line.strip()[:50]),
                    "severity": "P2",
                    "detector": "ingest_gate",
                    "file": rel,
                    "line": i,
                    "type": "placeholder_identity_in_record_heading",
                    "msg": f"客户记录标题含 Anonymous/声纹占位主体（veto D2 候审）: {line.strip()[:60]}",
                })
    return issues


# P1-4 frontmatter schema enforce (Codex review P1)
FRONTMATTER_SCHEMAS = {
    "wiki-building": {"required": ["type", "created"], "optional": ["aliases", "sources", "tags", "updated"]},
    "wiki-area": {"required": ["type", "created"], "optional": ["tags", "sources", "updated", "confidence"]},
    "wiki-topic": {"required": ["type", "created"], "optional": ["sources", "tags", "updated"]},
    "wiki-faq": {"required": ["type", "created"], "optional": ["sources", "tags", "updated"]},
    "wiki-bridge": {"required": ["type", "private"], "optional": ["tags", "created", "updated"]},
    "wiki-backlog": {"required": ["type", "status", "priority", "created", "expiry", "scope"], "optional": []},
    "wiki-proposal": {"required": ["type", "status", "created", "scope"], "optional": ["priority", "generator"]},
    "wiki-ganhuo": {"required": ["type", "created"], "optional": ["version", "source", "讲师", "confidence", "related"]},
}


def _load_canonical_types() -> set:
    """type canonical 词表（P0-1 2026-06-10）。JSON 是唯一真源，不在此硬编码补项。
    加载失败返回空集 = 跳过值校验。"""
    vocab_file = Path(__file__).parent / "config" / "type_vocabulary.json"
    try:
        data = json.loads(vocab_file.read_text(encoding="utf-8"))
        return set(data["canonical"].keys())
    except Exception:
        return set()


def detect_frontmatter_schema(files: dict) -> list[dict]:
    """Frontmatter schema: true-YAML type checks plus canonical page-type requirements."""
    if yaml is None:
        raise RuntimeError("PyYAML unavailable; cannot perform trustworthy frontmatter schema checks")
    issues = []
    canonical = _load_canonical_types()
    for filename, (content, fm) in files.items():
        if filename.startswith(("log", "_graph")):
            continue
        try:
            yaml_fm = parse_frontmatter_yaml(content)
        except (ValueError, yaml.YAMLError) as exc:
            issues.append({
                "id": stable_finding_id("schema_invalid_yaml", filename, 1, ""),
                "severity": "P2",
                "detector": "frontmatter_yaml",
                "file": filename,
                "line": 1,
                "type": "schema_invalid_yaml",
                "msg": f"{filename}: frontmatter 不是有效 YAML mapping（{str(exc).splitlines()[0][:120]}）",
            })
            continue
        if "sources" in yaml_fm and not isinstance(yaml_fm["sources"], list):
            source_line = _frontmatter_key_line(content, "sources")
            actual_type = type(yaml_fm["sources"]).__name__
            issues.append({
                "id": stable_finding_id("schema_sources_type", filename, source_line, actual_type),
                "severity": "P2",
                "detector": "frontmatter_yaml",
                "file": filename,
                "line": source_line,
                "type": "schema_sources_not_list",
                "msg": f"L{source_line}: {filename} 的 `sources` 必须是 YAML list，当前为 {actual_type}",
            })
        elif "sources" in yaml_fm:
            non_scalar = [item for item in yaml_fm["sources"] if not isinstance(item, str)]
            if non_scalar:
                source_line = _frontmatter_key_line(content, "sources")
                item_types = sorted({type(item).__name__ for item in non_scalar})
                issues.append({
                    "id": stable_finding_id("schema_sources_items", filename, source_line,
                                             ",".join(item_types)),
                    "severity": "P2",
                    "detector": "frontmatter_yaml",
                    "file": filename,
                    "line": source_line,
                    "type": "schema_sources_not_string_list",
                    "msg": (f"L{source_line}: {filename} 的 `sources` 必须是 YAML string list；"
                            f"当前有 {len(non_scalar)} 项被解析为 {item_types}（含冒号的来源需加引号）"),
                })
        # Meta/index pages are exempt from canonical page-type requirements, but their YAML
        # still has to be structurally valid so Obsidian Properties does not receive mappings.
        if filename in META_FILES:
            continue
        page_type = fm.get("type", "")
        if not page_type:
            # 没 type — P2 issue（建议加）
            issues.append({
                "id": stable_finding_id("schema_no_type", filename, 0, ""),
                "severity": "P2",
                "detector": "frontmatter_schema",
                "file": filename,
                "line": 0,
                "type": "schema_no_type",
                "msg": f"{filename}: frontmatter 缺 `type:` 字段（canonical 词表: scripts/config/type_vocabulary.json）",
            })
            continue
        # P0-1: type 值不在 canonical 词表 → P2（防新碎片漂移；gate 端同规则 REJECT）
        if canonical and page_type not in canonical:
            issues.append({
                "id": stable_finding_id("schema_invalid_type", filename, 0, page_type),
                "severity": "P2",
                "detector": "frontmatter_schema",
                "file": filename,
                "line": 0,
                "type": "schema_invalid_type",
                "msg": f"{filename}: type `{page_type}` 不在 canonical 词表（scripts/config/type_vocabulary.json，新增需 Owner 同意）",
            })
        schema = FRONTMATTER_SCHEMAS.get(page_type)
        if not schema:
            continue  # canonical 但无专属 schema：只校验值合法性，不强制字段
        missing = [k for k in schema["required"] if k not in fm]
        if missing:
            issues.append({
                "id": stable_finding_id("schema_missing", filename, 0, page_type),
                "severity": "P1",
                "detector": "frontmatter_schema",
                "file": filename,
                "line": 0,
                "type": f"schema_missing_{page_type}",
                "msg": f"{filename} (type={page_type}): 缺 required 字段 {missing}",
            })
    return issues


# P1-3 Per-page provenance summary (detector-only, 不自动改 wiki 页)
def detect_provenance(files: dict) -> list[dict]:
    """P1-3 统计每页 evidence 等级分布，生成 provenance summary surface 到 lint。
    不自动改 wiki 页（按 no-full-auto-ai-wiki-write decision）。
    Owner 自己批量加 callout（或独立 script）。"""
    issues = []
    # 只针对客户面 page 统计 provenance
    customer_facing_types = ("wiki-building", "wiki-area", "wiki-faq", "wiki-topic")
    for filename, (content, fm) in files.items():
        page_type = fm.get("type", "")
        if page_type not in customer_facing_types:
            continue

        verified = len(re.findall(r"\[verified\]", content))
        observed = len(re.findall(r"\[observed\]", content))
        synthesis = len(re.findall(r"\[synthesis\]", content))
        unverified = len(re.findall(r"\[unverified\]", content))
        total = verified + observed + synthesis + unverified

        if total == 0:
            continue  # 该页无 evidence 标，detect_missing_evidence 会报

        # T3（AT-2 2026-07-06 批次3）豁免：已在 `> [!warning]`/callout 块内的 [unverified] 不计入
        # （复用现有 is_callout_or_retraction_line 判断）。语义：provenance 报的是"客户面段落裸露
        #   未核实断言"；已进 warning callout 的 [unverified] = 作者已隔离标注，闭环了，不该再刷屏。
        #   裸在正文的 [unverified]（如 FAQ-退房与押金 L35-37 法律断言）= 真信号，必须仍报。
        _fm_lines = content.split("\n")
        unverified_bare = 0
        for _m in re.finditer(r"\[unverified\]", content):
            _ln = content[:_m.start()].count("\n") + 1
            if is_callout_or_retraction_line(_fm_lines, _ln - 1):
                continue  # callout / retraction 块内 → 豁免
            unverified_bare += 1

        # 客户面 page 裸露 unverified > 0 → P2 surface（建议补 callout）
        if unverified_bare > 0 and page_type in ("wiki-faq", "wiki-building"):
            issues.append({
                "id": stable_finding_id("provenance_unverified_in_customer_face", filename, 0, page_type),
                "severity": "P2",
                "detector": "provenance",
                "file": filename,
                "line": 0,
                "type": "provenance_unverified",
                "msg": f"{filename} ({page_type}): {unverified_bare} 裸露 [unverified] claims（另 {unverified - unverified_bare} 条已在 callout 内豁免；verified={verified}, observed={observed}, synthesis={synthesis}). 建议页顶加 provenance callout + 客户面段落避免 [unverified]",
            })

    return issues


def _oc(filename, line_no, subtype, snippet):
    return {
        "id": stable_finding_id(f"overclaim_{subtype}", filename, line_no),
        "severity": "P2",
        "detector": "overclaim",
        "file": filename,
        "line": line_no,
        "type": subtype,
        "msg": f"[{subtype}] {filename}:{line_no} — {snippet}",
    }


def detect_overclaim(files: dict) -> list[dict]:
    """5 大 over-claim 红线（2026-05-28 全量溯源审计固化）— 机械/启发式候选 flagger。
    不是 judge，只 surface candidate 给 LLM/Owner review。skip 已 caveat 行。
    红线定义见 ~/.claude/rules/transcribe.md §Ingest 5 大 over-claim 红线。
    ① speaker 归属虚高 ② 背景音→主动消费 ③ 钱币种($应¥) ④ 单次→SOP过度确定 ⑤ 法条/年份补确定性。"""
    issues = []
    CAVEAT = ("⚠️", "审计", "已更正", "已纠正", "[unverified", "[UNVERIFIED",
              "[低置信", "synthesis", "[verified", "Owner 确认", "待回源",
              "需回源", "原写", "原列", "原标", "speaker UNVERIFIED")
    MIXED_SPK = re.compile(r"mixed_SPEAKER|说话人\s?\d{2,}|UNVERIFIED-混合声纹|UNVERIFIED=speaker|UNVERIFIED.{0,3}speaker")
    ATTR = re.compile(r"Owner\s?(原话|说[\"“:]|跟.{0,8}讲|教助手|\d+/\d+\s?(晚|早|周))")
    BG_CONSUME = re.compile(r"Owner 在听|Owner 持续追踪|持续追踪|Owner 一直在?关注")
    BG_SRC = re.compile(r"说话人\s?\d{3,}|mixed_SPEAKER|背景视频|背景音|Whisper")
    MONEY_USD = re.compile(r"[\$＄]\s?\d")
    # ③ 只在同行出现聚光平台成本词时才报 $（波士顿租金本来就是 USD，token/API 成本也是 USD，不报）
    COST_KW = re.compile(r"聚光|客资|私信|企业号|KOS|CPC|CPM|投放预算|开口成本|账号费|保证金|日预算|出价|充值|某天消费|聚光消费")
    WAN_K = re.compile(r"万[^\n]*[\$＄][^\n]*[Kk]|[\$＄]\s?\d+\s?[Kk][^\n]*万")
    # ⑤ 只认法条 shape §15B / §15B(1)（数字后紧跟字母或括号）；wiki 自己的 §3 / §14 Heat / § 4.0 section 引用不报
    LEGAL_SEC = re.compile(r"§\s?\d+\s?[A-Za-z(（]")
    YEAR_LAW = re.compile(r"20\d\d\s*年?\s*新\s*(规|法|规定)|今年.{0,6}新\s*(法|规|规定)")
    SOP_CERTAIN = re.compile(r"完整定案|固定制度|通用\s?SOP|generic SOP")
    MARKETING_KW = ("小红书", "聚光", "投放", "客资", "种草", "私信开口", "CPC", "CPM")

    for filename, (content, fm) in files.items():
        if filename.startswith("log") or filename.startswith("_index_") or filename.startswith("干货详解-"):
            continue  # 维护日志 / backlog meta / 讲座存档 不扫
        lines = content.split("\n")
        is_marketing = any(k in filename for k in ("小红书", "聚光", "投放", "KOS")) or \
                       sum(content.count(k) for k in MARKETING_KW) >= 3
        for i, line in enumerate(lines):
            if is_callout_or_retraction_line(lines, i):
                continue
            if any(c in line for c in CAVEAT):
                continue
            window = "\n".join(lines[max(0, i - 2):i + 3])
            snip = line.strip()[:80]
            # ③ 币种 $（同行有聚光成本词才报；租金/token 成本本来就是 USD，不报；skip 换算 ≈ $X）
            # T3（AT-2 2026-07-06 批次3）豁免：行内已含"人民币/已改正/美国岗位/教学"等结构性/纠正标记，
            #   或页面是 TEAM- 培训页 → 该 $ 是教学示例 / 已标注纠正，非真误标 USD → 不报。
            #   （C1 分级表：currency 全部误报——教学计算示例 / 已改正的人民币标注）
            _currency_exempt = (
                filename.startswith("TEAM-")
                or any(mk in line for mk in STRUCTURAL_POLICY_MARKERS)
                or "教学" in line
            )
            if (MONEY_USD.search(line) and COST_KW.search(line)
                    and "≈" not in line and "约 $" not in line and "刀" not in line
                    and not _currency_exempt):
                issues.append(_oc(filename, i + 1, "currency_usd_in_marketing", snip))
            # ② 万/K 单位混
            if WAN_K.search(line):
                issues.append(_oc(filename, i + 1, "wan_vs_k_unit", snip))
            # ① speaker 归属虚高（attribution 句附近 source 含 mixed-speaker）
            if ATTR.search(line) and MIXED_SPK.search(window):
                issues.append(_oc(filename, i + 1, "speaker_overattribution", snip))
            # ② 背景音/视频解说→主动消费
            if BG_CONSUME.search(line) and BG_SRC.search(window):
                issues.append(_oc(filename, i + 1, "background_as_active_consume", snip))
            # ⑤ 法条号：grep 无法区分"合法引用"vs"wiki 自加"（房产 wiki 合法引 MA 法条本就多）→ 交 LLM 层查转录，lint 不报
            # ⑤ 年份绑定新规（确认是否讲座当年推断）
            if YEAR_LAW.search(line):
                issues.append(_oc(filename, i + 1, "year_bound_new_law", snip))
            # ④ 单次→SOP 过度确定词
            if SOP_CERTAIN.search(line):
                issues.append(_oc(filename, i + 1, "single_to_sop_overcertain", snip))
    return issues


def detect_entity_drift(files: dict, db_buildings: list[dict]) -> list[dict]:
    """Entity drift: re_core.db canonical name vs wiki page name 不匹配。
    源自 P0-B build_entity_registry.py 同一逻辑。"""
    issues = []
    for db_b in db_buildings:
        canonical = db_b["building_name"]
        # variants
        variants = {canonical.lower().strip()}
        if "building" in canonical.lower():
            variants.add(canonical.lower().replace("building", "bldg").strip())
        if "bldg" in canonical.lower():
            variants.add(canonical.lower().replace("bldg", "building").strip())
        # strip Apartments / The
        import re as _re
        variants.add(_re.sub(r"\s*Apartments?\s*$", "", canonical, flags=_re.IGNORECASE).lower().strip())
        if canonical.lower().startswith("the "):
            variants.add(canonical[4:].lower().strip())

        canonical_file = f"{canonical}.md"
        canonical_exists = canonical_file in files

        # 找 alias 重复页（同一楼盘多个 wiki 页）
        alias_pages = []
        for filename in files.keys():
            if filename == canonical_file:
                continue
            page_norm = filename.replace(".md", "").lower().strip()
            if page_norm in variants and page_norm != canonical.lower().strip():
                alias_pages.append(filename)

        if alias_pages:
            issues.append({
                "id": stable_finding_id("entity_drift", canonical_file, 0, canonical),
                "severity": "P0",
                "detector": "entity_drift",
                "file": canonical_file if canonical_exists else alias_pages[0],
                "line": 0,
                "type": "alias_drift",
                "msg": f"re_core.db canonical=`{canonical}` 但 wiki 有 alias 页: {alias_pages}（同一楼盘多页）",
            })
    return issues


def detect_orphans(files: dict) -> list[dict]:
    """Orphan: 不在任何 index 引用。吸收原 wiki-lint.py 的 check_orphans。"""
    INDEX_WORK = files.get("index-work.md", ("", {}))[0]
    INDEX_LIFE = files.get("index-life.md", ("", {}))[0]
    indexed = set()
    for txt in (INDEX_WORK, INDEX_LIFE):
        for line in txt.split("\n"):
            if line.lstrip().startswith("- [["):
                for m in re.finditer(r"\[\[([^\]|#]+?)(?:\|[^\]]+)?\]\]", line):
                    indexed.add(m.group(1).strip())
    issues = []
    for filename in files.keys():
        if filename in META_FILES or filename.startswith(("_", "log", "干货详解-")):
            continue
        name = filename[:-3]
        if name not in indexed:
            # 2026-06-09 分级：created < 30d 的新页 orphan = ingest 漏挂 index（防复发信号）→
            # P0 自动进 daily 报告（这就是"新页必挂 index"的机器 gate）；老页 P2
            sev = "P2"
            try:
                created = str(files[filename][1].get("created", ""))[:10]
                if created and (TODAY - datetime.strptime(created, "%Y-%m-%d").date()).days < 30:
                    sev = "P0"
            except Exception:
                pass
            issues.append({
                "id": stable_finding_id("orphan", filename, 0, ""),
                "severity": sev,
                "detector": "orphan_pages",
                "file": filename,
                "line": 0,
                "type": "orphan",
                "msg": f"{filename}: 未在 index-work / index-life 引用",
            })
    return issues


# ===================== Detector: raw 归档一致性 (2026-07-05 P1) =====================

# ingest 记录里指向 raw 的 source 行：`- source: raw/xxx.md · ...`
# 只认 raw/ 顶层文件名（不含 raw/ingested/ 前缀）——顶层文件 = 尚未归档。
# 文件名允许含空格（如 `raw/拆透 GitHub 上 ... .md`）：非贪婪吃到首个 .md，
# 后须接分隔符（·/|）或行尾（Codex review 2026-07-05 #4 修）
RAW_SOURCE_RE = re.compile(r"source:\s*raw/(?!ingested/)(.+?\.md)(?=\s*(?:[·|]|$))", re.MULTILINE)


def detect_raw_archive_consistency(files: dict) -> list[dict]:
    """log.md 的 ingest 记录引用的 raw/ 源文件，ingest 后应移入 raw/ingested/。
    若 source 指向的文件仍在 raw/ 顶层（非 raw/ingested/）→ P1『已 ingest 但源文件未归档』。

    保守零假阳性：
      - 只扫 log.md（ingest 记录的规范位置），不扫全库正文顺带提到 raw/ 的行。
      - 只在 (a) 有 ingest source 记录 且 (b) 该文件确实还在 raw/ 顶层存在 时才报；
        文件已不在顶层（已归档 / 被移走 / 从未存在）= 不报，避免噪音。
      - 跳过 callout/retraction 行（沿用现有豁免机制）。
    真实例：raw/research_20260702_140421.md（log.md 有 7/2 ingest 记录但文件还在 raw/ 顶层）。
    """
    issues = []
    entry = files.get("log.md")
    if not entry:
        return issues
    content = entry[0]
    lines = content.split("\n")
    seen = set()  # 同一 raw 文件多条 ingest 记录只报一次（以首次出现行为准）
    for line_no, line in enumerate(lines, 1):
        if is_callout_or_retraction_line(lines, line_no - 1):
            continue
        m = RAW_SOURCE_RE.search(line)
        if not m:
            continue
        raw_name = m.group(1).strip()
        if raw_name in seen:
            continue
        # (b) 该文件确实还在 raw/ 顶层？只有存在才报（不存在 = 已归档或从未有，保守不报）
        if not (RAW_DIR / raw_name).exists():
            continue
        seen.add(raw_name)
        issues.append({
            # line 传 0：log.md 是 prepend 型，行号随新 entry 漂移会把同一问题变新 ID
            # （Codex review 2026-07-05 #3 修）；raw_name 本身即逻辑 key
            "id": stable_finding_id("raw_archive", "log.md", 0, raw_name),
            "severity": "P1",
            "detector": "raw_archive_consistency",
            "file": "log.md",
            "line": line_no,
            "type": "raw_source_not_archived",
            "target": raw_name,
            "msg": f"L{line_no}: ingest source `raw/{raw_name}` 已 ingest 但源文件仍在 raw/ 顶层"
                   f"（应移入 raw/ingested/）",
        })
    return issues


# ===================== Detector: log/journal 月切逾期 (2026-07-05 P1) =====================

# 两种 entry 日期格式：`## [YYYY-MM-DD]` 和 `## YYYY-MM-DD B-xxx`
ROLLOVER_HEADER_RE = re.compile(r"^##\s+\[?(\d{4})-(\d{2})-(\d{2})\]?")
# 活跃日志页 → 期望的月度卷文件名前缀（用于提示卷去哪）
ROLLOVER_TARGETS = {
    "log.md": "wiki/log-YYYYMM.md",
    "personal/journal/J-个人日记.md": "personal/journal/J-个人日记-YYYYMM.md",
}


def _month_ordinal(year: int, month: int) -> int:
    """把 (year, month) 压成可比较的单调序号。"""
    return year * 12 + month


def _read_active_log(rel_path: str) -> str | None:
    """读活跃日志页正文（log.md 在 wiki/；journal 在 vault 子目录）。"""
    p = VAULT / rel_path if "/" in rel_path else WIKI / rel_path
    if not p.exists():
        return None
    try:
        return p.read_text(encoding="utf-8")
    except Exception:
        return None


def detect_log_rollover(files: dict) -> list[dict]:
    """活跃日志（log.md / J-个人日记.md）应按月切卷。若含『应已滚动的过期月』entry → P1。

    规则（保守零假阳性）：
      - cutoff_month = 当前月。entry_month < cutoff_month 即『逾期』（上月或更早未切走）→ P1。
      - 锚点校准（2026-07-05）：今天 7/5，log.md 含 6 月整月 entry = 逾期必报；J-个人日记.md
        已切至 202606 卷、仅剩 7 月 entry = 合规不报。判定按此锚点：上月刚过就该切走，
        不因"月初宽限"豁免上月。ROLLOVER_GRACE_DAYS 常量保留供将来收窄（当前不改变判定）。
      - 只报一次/页（取最早逾期 entry 行），不逐条刷屏。
      - 日期解析不出 = 跳过该行，不臆测。
    """
    issues = []
    cutoff = _month_ordinal(TODAY.year, TODAY.month)

    for rel_path, target_hint in ROLLOVER_TARGETS.items():
        # log.md 走 files 缓存；journal 自带加载（不在 wiki/*.md glob 里）
        if rel_path == "log.md":
            entry = files.get("log.md")
            content = entry[0] if entry else None
        else:
            content = _read_active_log(rel_path)
        if not content:
            continue

        stale_min_ord = None
        stale_line_no = 0
        stale_label = ""
        for line_no, line in enumerate(content.split("\n"), 1):
            m = ROLLOVER_HEADER_RE.match(line)
            if not m:
                continue
            y, mo = int(m.group(1)), int(m.group(2))
            ent_ord = _month_ordinal(y, mo)
            if ent_ord >= cutoff:
                continue  # 当月及以后 = 正常
            # 逾期 = 早于当月（上月或更早未切走）。宽限期不豁免上月：锚点校准要求上月刚过即报
            # （见 docstring）。ROLLOVER_GRACE_DAYS 常量保留供将来收窄，当前不改变判定。
            if stale_min_ord is None or ent_ord < stale_min_ord:
                stale_min_ord = ent_ord
                stale_line_no = line_no
                stale_label = f"{y:04d}-{mo:02d}"
        if stale_min_ord is None:
            continue

        months_over = cutoff - stale_min_ord
        file_key = rel_path if rel_path != "log.md" else "log.md"
        issues.append({
            # line 传 0（同 raw_archive：prepend 型文件行号不稳定），stale_label=YYYY-MM 即逻辑 key
            "id": stable_finding_id("log_rollover", file_key, 0, stale_label),
            "severity": "P1",
            "detector": "log_rollover",
            "file": file_key,
            "line": stale_line_no,
            "type": "log_rollover_overdue",
            "target": stale_label,
            "msg": f"L{stale_line_no}: 活跃日志含 {stale_label} entry（早于当月 "
                   f"{TODAY.year:04d}-{TODAY.month:02d} 至少 {months_over} 个月）"
                   f" — 应月切到 {target_hint}",
        })
    return issues


# ===================== Report-only 段: suppression aging + dual-CLI drift (2026-07-05) =====================

SUP_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


def compute_suppression_aging(days_threshold: int = 90) -> dict:
    """report-only：解析 _lint_suppressions.json，统计总数 + >N 天的旧条目 + 无日期条目。
    绝不修改 suppression 的匹配/生效逻辑，纯报告（value 文本多以 YYYY-MM-DD 开头）。"""
    out = {"total": 0, "aged": [], "undated": 0, "threshold": days_threshold}
    if not SUPPRESSIONS_FILE.exists():
        return out
    try:
        data = json.loads(SUPPRESSIONS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return out
    out["total"] = len(data)
    for fid, text in data.items():
        text_s = str(text)
        m = SUP_DATE_RE.search(text_s)
        if not m:
            out["undated"] += 1
            continue
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            out["undated"] += 1
            continue
        age = (TODAY - d).days
        if age > days_threshold:
            out["aged"].append({
                "id": fid,
                "date": d.isoformat(),
                "age": age,
                "text": text_s[:60],
            })
    out["aged"].sort(key=lambda x: -x["age"])
    return out


def compute_dual_cli_drift() -> dict | None:
    """report-only P2 info：对比治理文件 mtime。vault CLAUDE.md 或 Claude 侧 SKILL.md
    任一比 Codex 侧 SKILL.md 新 >DUAL_CLI_DRIFT_DAYS 天 → 返回提示信息（纯报告不阻塞）。"""
    if not DUAL_CLI_CODEX_SKILL.exists():
        return None  # Codex 侧缺失 = 无法比对，静默跳过（保守）
    try:
        codex_mtime = DUAL_CLI_CODEX_SKILL.stat().st_mtime
    except Exception:
        return None
    codex_dt = datetime.fromtimestamp(codex_mtime).date()
    newer = []
    for label, p in (("vault CLAUDE.md", DUAL_CLI_VAULT_CLAUDEMD),
                     ("Claude 侧 obsidian-wiki SKILL.md", DUAL_CLI_CLAUDE_SKILL)):
        if not p.exists():
            continue
        try:
            side_mtime = p.stat().st_mtime
        except Exception:
            continue
        delta_days = (side_mtime - codex_mtime) / 86400.0
        # 双向监视（Codex review 2026-07-05 #5 修）：该侧比 Codex 新 >阈值，
        # 或 Codex 反过来比该侧新 >阈值，都报——漂移是绝对差不是单向
        if abs(delta_days) > DUAL_CLI_DRIFT_DAYS:
            newer.append({
                "label": label if delta_days > 0 else f"Codex 侧 SKILL.md（比 {label} 新）",
                "date": datetime.fromtimestamp(side_mtime).date().isoformat(),
                "days_ahead": int(abs(delta_days)),
            })
    if not newer:
        return None
    return {"codex_date": codex_dt.isoformat(), "newer": newer}


# ===================== Report =====================

# 2026-07-06 批次3 T1（A-5 fix）：findings.jsonl 覆盖丢失 bug。
#   旧行为：save 每次 open("w") 整个重写 → daily（P0-only，通常 1 条）跑完就把
#   weekly 的 83 条全量明细覆盖成 1 条，跨周 diff + carryover 依赖受损（主审亲验只剩 1 行）。
#   新行为：append-only + 每条记录带 `mode` + UUID `batch_id` + `run_ts`。
#     - daily run append mode="daily" 批次，weekly run append mode="weekly" 批次，互不覆盖。
#     - load 时按 mode 过滤 → 取文件中最后一个同 mode batch header 绑定的记录做 carryover 对比
#       （weekly 只跟上一次 weekly 比、daily 只跟上一次 daily 比，各自 diff 正确）。
#   兼容旧结构：旧行（无 mode/run_ts 字段）视为一个 legacy 批次，仅在目标 mode 无任何
#     新格式批次时作为该 mode 的 fallback 历史（首次滚动到新结构时不丢 carryover）。
LEGACY_RUN_TS = "0000-00-00T00:00:00+00:00"  # 旧格式记录的合成批次戳（永远最旧）


def load_findings_history(mode: str = "weekly") -> dict[str, dict]:
    """Load previous findings for the given run mode, keyed by ID → new vs carryover diff.

    只取该 mode 在文件中**最后一个 batch header** 绑定的记录（append-only 结构下同一 mode 会有多批，
    carryover 应只跟上一次同 mode run 比，不跟本次 run 自己或其他 mode 混比）。
    旧格式行（无 mode 字段）归入 legacy 批次，仅当该 mode 无任何新格式批次时兜底。
    """
    if not FINDINGS_LOG.exists():
        return {}
    # New batches have an independent UUID.  File order, not wall-clock
    # uniqueness, determines which same-mode batch is latest.  The run_ts
    # fallback keeps pre-batch_id history readable.
    batches: dict[str, list[dict]] = defaultdict(list)
    latest_header_key: str | None = None
    latest_unheadered_key: str | None = None
    legacy: list[dict] = []
    try:
        for line in FINDINGS_LOG.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            rec_mode = obj.get("mode")
            if rec_mode is None:
                # 旧格式：无 mode/run_ts —— 归 legacy，对所有 mode 兜底
                legacy.append(obj)
                continue
            if rec_mode != mode:
                continue
            run_ts = obj.get("run_ts", LEGACY_RUN_TS)
            batch_id = obj.get("batch_id")
            batch_key = (
                f"batch:{batch_id}"
                if isinstance(batch_id, str) and batch_id
                else f"run_ts:{run_ts}"
            )
            if obj.get("record_type") == "batch":
                # An explicit empty batch is meaningful: it resolves every finding
                # from the prior run. The last same-mode header in append order wins,
                # even when several runs share an identical wall-clock timestamp.
                batches[batch_key]
                latest_header_key = batch_key
                continue
            batches[batch_key].append(obj)
            latest_unheadered_key = batch_key
    except Exception as e:
        print(f"[warn] load findings: {e}", file=sys.stderr)
        return {}
    if latest_header_key is not None:
        chosen = batches[latest_header_key]
    elif latest_unheadered_key is not None:
        # Compatibility with the first append-only format, which stamped
        # findings with mode/run_ts but did not emit an explicit batch header.
        chosen = batches[latest_unheadered_key]
    elif legacy:
        chosen = legacy  # 首次滚动到新结构：拿旧全量做该 mode 的历史基线
    else:
        return {}
    out = {}
    for obj in chosen:
        out[obj["id"]] = obj
    return out


def save_findings_history(
    all_issues: list[dict],
    mode: str = "weekly",
    *,
    run_ts: str | None = None,
):
    """Append current findings as a UUID-bound batch. Never overwrite.

    每次 run append 一批，批内每条带同一 batch_id + run_ts + mode。旧的整体 open("w") 重写已废弃
    （那是 A-5 覆盖丢失 bug 的根因）。跨周 diff 通过 load_findings_history(mode) 取最新同 mode 批。
    """
    GRAPH_DIR.mkdir(exist_ok=True)
    run_ts = run_ts or datetime.now(timezone.utc).isoformat()
    batch_id = uuid4().hex
    with FINDINGS_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "record_type": "batch",
            "mode": mode,
            "run_ts": run_ts,
            "batch_id": batch_id,
            "count": len(all_issues),
        }, ensure_ascii=False) + "\n")
        for issue in all_issues:
            obj = {"id": issue["id"], "detector": issue["detector"],
                   "file": issue["file"], "line": issue.get("line", 0),
                   "type": issue["type"], "severity": issue["severity"],
                   "first_seen": issue.get("first_seen", TODAY.isoformat()),
                   "record_type": "finding", "mode": mode, "run_ts": run_ts,
                   "batch_id": batch_id}
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def diff_findings(current: list[dict], history: dict[str, dict]) -> dict:
    """Compute new / carryover / resolved findings."""
    current_ids = {i["id"]: i for i in current}
    new_ids = set(current_ids.keys()) - set(history.keys())
    carryover_ids = set(current_ids.keys()) & set(history.keys())
    resolved_ids = set(history.keys()) - set(current_ids.keys())
    # 把 first_seen 加到 carryover
    for cid in carryover_ids:
        current_ids[cid]["first_seen"] = history[cid].get("first_seen", TODAY.isoformat())
    for cid in new_ids:
        current_ids[cid]["first_seen"] = TODAY.isoformat()
    return {
        "new": [current_ids[i] for i in new_ids],
        "carryover": [current_ids[i] for i in carryover_ids],
        "resolved": list(resolved_ids),
    }


def write_report(all_issues: list[dict], files: dict, diff: dict,
                  output_path: Path, mode: str = "weekly", persist: bool = True) -> str:
    by_sev = defaultdict(list)
    for issue in all_issues:
        by_sev[issue["severity"]].append(issue)

    new_by_sev = defaultdict(list)
    for issue in diff["new"]:
        new_by_sev[issue["severity"]].append(issue)

    by_det = defaultdict(int)
    for issue in all_issues:
        by_det[issue["detector"]] += 1

    md = []
    md.append("---")
    md.append(f"generated: {TODAY.isoformat()}")
    md.append(f"generator: wiki_lint.py v0.3")
    md.append(f"mode: {mode}")
    md.append(f"last_run: {datetime.now(timezone.utc).isoformat()}")
    md.append(f"total_issues: {len(all_issues)}")
    md.append(f"new_issues: {len(diff['new'])}")
    md.append(f"carryover_issues: {len(diff['carryover'])}")
    md.append(f"resolved_since_last_run: {len(diff['resolved'])}")
    md.append(f"wiki_pages_scanned: {len(files)}")
    md.append("---")
    md.append("")
    title = "📋 Wiki Lint — Weekly Trend Report" if mode == "weekly" else "🚨 Wiki Lint — Daily P0 Watch"
    md.append(f"# {title}")
    md.append("")
    md.append(f"_自动生成 {TODAY.isoformat()}（Windows Task Scheduler）_")
    md.append("")
    md.append(f"扫 {len(files)} 页 → 发现 **{len(all_issues)}** issues "
              f"= {len(diff['new'])} **新** + {len(diff['carryover'])} carryover "
              f"+ {len(diff['resolved'])} resolved since last run")
    md.append("")

    md.append("## 📊 按 detector")
    md.append("")
    md.append("| Detector | Count |")
    md.append("|---|---:|")
    for det, c in sorted(by_det.items(), key=lambda x: -x[1]):
        md.append(f"| `{det}` | {c} |")
    md.append("")

    # 新增 issues 单独高亮（Codex 反馈：必须区分新 vs carryover）
    if diff["new"]:
        md.append(f"## ⭐ 本次新增（{len(diff['new'])} 项 — 优先处理）")
        md.append("")
        md.append("| ID | Sev | 文件 | 类型 | 详情 |")
        md.append("|---|---|---|---|---|")
        for i in sorted(diff["new"], key=lambda x: x["severity"]):
            file_link = f"[{i['file']}]({i['file']})"
            md.append(f"| `{i['id']}` | {i['severity']} | {file_link} | `{i['type']}` | {i['msg']} |")
        md.append("")

    for sev in ("P0", "P1", "P2"):
        items = by_sev.get(sev, [])
        if not items:
            continue
        icon = {"P0": "🔴", "P1": "🟡", "P2": "🟢"}[sev]
        md.append(f"## {icon} {sev}（{len(items)} 项）")
        md.append("")
        md.append("| ID | 文件 | 类型 | 首见 | 详情 |")
        md.append("|---|---|---|---|---|")
        for i in items[:50]:
            file_link = f"[{i['file']}]({i['file']})"
            first_seen = i.get("first_seen", TODAY.isoformat())
            age = "" if first_seen == TODAY.isoformat() else f"_({first_seen})_"
            md.append(f"| `{i['id']}` | {file_link} | `{i['type']}` | {age} | {i['msg']} |")
        if len(items) > 50:
            md.append(f"| ... | _省略 {len(items) - 50} 项_ | | | |")
        md.append("")

    # Resolved
    if diff["resolved"]:
        md.append(f"## ✅ 自上次跑后已 resolved（{len(diff['resolved'])} 项）")
        md.append("")
        md.append("_无需操作，仅作进度参考_")
        md.append("")

    # 历史趋势
    md.append("## 📈 历史趋势")
    md.append("")
    history = load_run_history(mode)
    if history:
        md.append("| 运行日期 | total | P0 | P1 | P2 |")
        md.append("|---|---:|---:|---:|---:|")
        for h in history[-8:]:
            md.append(f"| {h['date']} | {h['total']} | {h['p0']} | {h['p1']} | {h['p2']} |")
    else:
        md.append("_首次跑，无历史数据_")
    md.append("")

    # Report-only 段（仅 weekly；纯报告不产 finding、不改匹配语义）
    if mode == "weekly":
        # (c) Suppression 台账 aging
        sa = compute_suppression_aging()
        md.append("## 🗂️ Suppression 台账")
        md.append("")
        md.append(f"总数 **{sa['total']}** 条 · 无日期 {sa['undated']} 条 · "
                  f">{sa['threshold']} 天旧条目 **{len(sa['aged'])}** 条")
        md.append("")
        if sa["aged"]:
            md.append(f"| ID | 日期 | 天数 | 文本（前 60 字符） |")
            md.append("|---|---|---:|---|")
            for a in sa["aged"]:
                md.append(f"| `{a['id']}` | {a['date']} | {a['age']} | {a['text']} |")
        else:
            md.append(f"_无 >{sa['threshold']} 天旧条目_")
        md.append("")
        md.append("_report-only：不改 suppression 匹配/生效逻辑，仅提示可复审的老 suppression。_")
        md.append("")

        # (d) Dual-CLI 治理文件漂移
        drift = compute_dual_cli_drift()
        if drift:
            md.append("## 🔀 Dual-CLI 治理文件漂移（P2 info）")
            md.append("")
            for n in drift["newer"]:
                md.append(f"- 治理文件可能未同步（{n['label']} {n['days_ahead']} 天前改过 "
                          f"[{n['date']}]，Codex 侧停在 {drift['codex_date']}）"
                          f" — 按 vault CLAUDE.md Dual-CLI Sync Gate 核对")
            md.append("")
            md.append("_report-only：纯提示不阻塞。_")
            md.append("")

    md.append("## 💡 处理建议")
    md.append("")
    md.append("- **P0**：当周处理（楼盘归属错 DB-backed / fast-var 严重 / backlog 严重过期）")
    md.append("- **P1**：两周处理（dead link / 客户面快变量引用 / stale）")
    md.append("- **P2**：背景任务（orphan / missing evidence / frontmatter 补全）")
    md.append("- **ID 稳定**：跨周 carryover 项保留同 ID，可用 `_lint_findings.jsonl` 历史 diff")
    md.append("")
    md.append("修复后跑 `python .wiki-kit/scripts/wiki_lint.py` 验证。")
    md.append("")
    md.append("---")
    md.append(f"_generator: `.wiki-kit/scripts/wiki_lint.py` v0.3_")

    output = "\n".join(md)
    if persist:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(output, encoding="utf-8")
    return output


class DetectorExecutionError(RuntimeError):
    pass


def execute_detectors(detectors: dict, run: list[str], files: dict) -> list[dict]:
    """Run detectors as one trustworthy batch; any detector failure invalidates the batch."""
    all_issues = []
    failures = []
    for name in run:
        try:
            issues = detectors[name](files)
            print(f"[lint] {name}: {len(issues)}", file=sys.stderr)
            all_issues.extend(issues)
        except Exception as exc:
            import traceback
            detail = traceback.format_exc()
            print(f"[lint] {name} FAILED: {exc}\n{detail}", file=sys.stderr)
            failures.append(f"{name}: {exc}")
    if failures:
        raise DetectorExecutionError("detector batch incomplete: " + "; ".join(failures))
    return all_issues


def load_run_history(mode: str | None = None) -> list[dict]:
    """Load aggregate run history, optionally restricted to one explicit run mode.

    Legacy rows lack `mode` and cannot be separated reliably, so mode-scoped reports omit
    them instead of rendering the old daily/weekly sawtooth as a trend. Calling without a
    mode preserves the historical all-row behavior for compatibility.
    """
    if not HISTORY_LOG.exists():
        return []
    out = []
    for line in HISTORY_LOG.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                entry = json.loads(line)
                if mode is None or entry.get("mode") == mode:
                    out.append(entry)
            except json.JSONDecodeError:
                pass
    return out


def record_run_history(all_issues: list[dict], mode: str = "weekly",
                       run_ts: str | None = None):
    GRAPH_DIR.mkdir(exist_ok=True)
    by_sev = defaultdict(int)
    for i in all_issues:
        by_sev[i["severity"]] += 1
    entry = {"date": TODAY.isoformat(),
             "mode": mode,
             "run_ts": run_ts or datetime.now(timezone.utc).isoformat(),
             "total": len(all_issues),
             "p0": by_sev["P0"], "p1": by_sev["P1"], "p2": by_sev["P2"]}
    with HISTORY_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


# ===================== Main =====================

def main():
    parser = argparse.ArgumentParser(description="Obsidian Wiki Lint v0.3")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--daily", action="store_true", help="daily P0 mode")
    parser.add_argument("--weekly", action="store_true", help="weekly trend mode (默认行为；显式 flag 让现有 cron WikiLintWeekly 的 --weekly 参数合法，2026-05-28 修)")
    parser.add_argument("--detector", choices=["area", "entity", "schema", "provenance", "overclaim", "fast",
                                                "stale", "dead", "deprecated", "backlog", "evidence", "source",
                                                "subdir", "orphan", "ingest_gate", "raw_archive", "log_rollover",
                                                "all"],
                        default="all")
    args = parser.parse_args()

    print(f"[lint] loading wiki", file=sys.stderr)
    files = load_all_files()
    print(f"[lint] {len(files)} pages loaded", file=sys.stderr)

    print(f"[lint] loading re_core.db buildings", file=sys.stderr)
    db_buildings = load_re_core_buildings()
    print(f"[lint] {len(db_buildings)} buildings loaded", file=sys.stderr)
    if (RE_CORE_DB is not None or args.detector in {"area", "entity"}) and not db_buildings:
        print("[lint] FATAL: re_core.db buildings unavailable/empty; DB-backed detectors cannot run", file=sys.stderr)
        sys.exit(4)

    detectors = {
        "area": lambda f: detect_area_cross_check_db(f, db_buildings),
        "entity": lambda f: detect_entity_drift(f, db_buildings),  # P0-B 2026-05-16
        "schema": detect_frontmatter_schema,                       # P1-4 2026-05-16
        "provenance": detect_provenance,                            # P1-3 2026-05-16
        "overclaim": detect_overclaim,                              # 2026-05-28 全量审计 5 红线
        "fast": detect_fast_variable,
        "stale": detect_stale,
        "dead": detect_dead_links,
        "deprecated": detect_deprecated_links,  # P1-1 2026-06-10 退役三态
        "backlog": detect_backlog_expiry,
        "evidence": detect_missing_evidence,
        "source": detect_missing_source,
        "subdir": lambda f: detect_subdir_violations(f),
        "orphan": detect_orphans,
        "ingest_gate": detect_ingest_gate,  # transcribe veto D2 机制化 2026-06-09 P1-7
        "raw_archive": detect_raw_archive_consistency,  # raw 归档一致性 2026-07-05 P1
        "log_rollover": detect_log_rollover,            # log/journal 月切逾期 2026-07-05 P1
    }

    if args.detector == "all":
        if RE_CORE_DB is None:
            detectors.pop("area")
            detectors.pop("entity")
            print("[lint] EXCLUDED: optional building-database cross-check (not configured)", file=sys.stderr)
        run = list(detectors.keys())
    else:
        run = [args.detector]

    try:
        all_issues = execute_detectors(detectors, run, files)
    except DetectorExecutionError as exc:
        print(f"[lint] FATAL: {exc}; no report/history persisted", file=sys.stderr)
        sys.exit(4)

    # 2026-06-09 Suppressions: 已人工/双引擎仲裁为 FALSE_POSITIVE 的 finding（stable ID）不再每周重报
    # 维护：wiki/_graph/_lint_suppressions.json {finding_id: 仲裁理由}；新仲裁结论 append 即可
    sup_file = GRAPH_DIR / "_lint_suppressions.json"
    if sup_file.exists():
        try:
            suppressed = set(json.loads(sup_file.read_text(encoding="utf-8")).keys())
            before = len(all_issues)
            all_issues = [i for i in all_issues if i.get("id") not in suppressed]
            print(f"[lint] suppressions: {before - len(all_issues)} filtered", file=sys.stderr)
        except Exception as e:
            print(f"[lint] suppressions load failed: {e}", file=sys.stderr)
            sys.exit(4)

    # Daily mode: only P0
    if args.daily:
        all_issues = [i for i in all_issues if i["severity"] == "P0"]
        output_path = DAILY_OUTPUT
        mode = "daily"
    else:
        output_path = WEEKLY_OUTPUT
        mode = "weekly"

    # T1（2026-07-06 批次3）：按 mode 取历史 —— weekly 只跟上次 weekly 比、daily 跟上次 daily 比，
    # 不再互相覆盖 / 混比（旧 open("w") 覆盖 bug 已修，见 save_findings_history）。
    history = load_findings_history(mode)
    diff = diff_findings(all_issues, history)

    print(f"[lint] total={len(all_issues)}, new={len(diff['new'])}, "
          f"carryover={len(diff['carryover'])}, resolved={len(diff['resolved'])}",
          file=sys.stderr)

    if args.dry_run:
        report = write_report(all_issues, files, diff, output_path, mode=mode, persist=False)
        print(report[:3000])
        print("\n[dry-run] not persisted")
        return

    # 单 detector 跑不应触发 history bulk resolved（避免上次 all 的 issue 被当 resolved）
    is_partial_run = args.detector != "all"
    report = write_report(all_issues, files, diff, output_path, mode=mode)
    if not is_partial_run:
        save_findings_history(all_issues, mode)  # T1: append 批次带 mode，不覆盖另一 mode 的明细
        record_run_history(all_issues, mode)
    else:
        print(f"[lint] partial run (--detector {args.detector}), history NOT updated", file=sys.stderr)

    print(f"[lint] report → {output_path}", file=sys.stderr)
    print(f"[lint] findings → {FINDINGS_LOG}", file=sys.stderr)


if __name__ == "__main__":
    main()

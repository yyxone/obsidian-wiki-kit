#!/usr/bin/env python3
r"""
wiki_client_verify.py — Obsidian Wiki 对客输出预检 (read-only, 2026-07-05)

在把 wiki 页内容用于**对客输出**（广告 / 客户邮件 / 小红书 / FAQ 引用 / 报价口径）之前调，
对被引用的 wiki 页做一次机械校验，堵住"读侧零校验"缺口——LLM 引用 wiki 写对外内容前
没有任何脚本兜底 stale / [unverified] / 快变量 检查。

Why: wiki_lint.py 是**写侧 / 存量**周扫（reactive），wiki_write_gate.py 是**写前**拦
（proactive prevention on ingest）。二者都不管**读侧**——LLM 从一个早已入库、当时合规
的 wiki 页里拿一句话去写广告 / 邮件时，没有任何机械门确认这句话现在还能不能对客用
（as-of 是否过期、是否 [unverified] 断言、是否命中不该进对客口径的快变量）。本脚本补这条读侧门。

调用方（引用 wiki 页做对客输出前跑一次）:
  - apartment-ad     (公众号广告)
  - xhs-post         (小红书广告)
  - client-email     (客户邮件)
  - email-reply      (询盘回复引用楼盘政策)
  - apartment-client-info / apartment-wechat-info (对客素材)
  - FAQ 引用 / 任何把 wiki 页事实写进对外材料的场景

用法:
  python wiki_client_verify.py "BLDG 89"                 # 页名自动解析到 wiki/BLDG 89.md
  python wiki_client_verify.py "BLDG 89" "Harper"        # 多页一起过
  python wiki_client_verify.py wiki/BLDG\ 89.md          # 也接受路径
  python wiki_client_verify.py "BLDG 89" --json          # 机器可读

退出码（多页取最严）:
  0 = 干净可用（无 blocker / 无 warning）
  1 = 有 blocker（[unverified] 正文断言 / 高风险 stale：价格·政策·快变量类 / 快变量命中）
      → 引用前必须先重验事实再用，别直接抄进对客材料
  2 = 仅 warning（如整页无 evidence tag）→ 可用但留意
  4 = IO 错误 / 页不存在

设计原则:
  - 纯只读：除 --json stdout 打印外无任何副作用（不写文件 / 不改 wiki / 不碰 DB）
  - 阈值表 + 页类型判断 + 快变量 pattern **全部 import 自 wiki_lint.py**（单一事实源，
    不复制阈值表；wiki_write_gate.py 也是这样做的）
  - 静默成功（干净页 stderr 0 行）/ 噪音失败（stderr 逐条列 blocker + 人话修复建议）
  - 不依赖 LLM
"""
from __future__ import annotations
import argparse
import json
import re
import sys
from datetime import date, datetime
from pathlib import Path

# ── 复用 wiki_lint.py 的阈值表 / 页类型判断 / 快变量 pattern（单一事实源）──
# wiki_write_gate.py 同款 import 做法。若下列符号缺失 = wiki_lint.py 接口漂移，
# 报出缺的符号名，绝不在此复制一份阈值表。
SCRIPTS_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPTS_DIR))
try:
    from wiki_lint import (
        parse_frontmatter,               # frontmatter 解析
        is_building_page,                # 楼盘页识别（白名单：type==wiki-building）
        get_stale_rule,                  # constitutional page/claim-specific stale rule
        FAST_VAR_PATTERNS,               # 快变量违规 pattern 表
        AS_OF_RE,                        # (as of YYYY-MM-DD) 正则
        EVIDENCE_RE,                     # [verified|observed|synthesis|unverified] 标
    )
except ImportError as e:
    print(
        "[verify] ERROR: 无法从 wiki_lint.py 导入所需符号: "
        f"{e}\n"
        "  需要的符号: parse_frontmatter, is_building_page, get_stale_rule, "
        "FAST_VAR_PATTERNS, AS_OF_RE, EVIDENCE_RE\n"
        "  另一 worker 若改了 wiki_lint.py 接口，请对齐符号名——**不要**在本脚本复制阈值表",
        file=sys.stderr,
    )
    sys.exit(4)

from runtime_paths import vault_root, buildings_db
WIKI = vault_root() / "wiki"
VAULT = WIKI.parent
TODAY = date.today()

# 退出码语义
EXIT_CLEAN = 0
EXIT_BLOCKER = 1
EXIT_WARNING = 2
EXIT_IO = 4

# [unverified] 及其变体（[UNVERIFIED 单源] / [unverified — 客户转述] 等）——
# 对客门宁严勿松：bracket 内以 unverified 开头一律算 E4（Codex review 2026-07-05 #1 修）
UNVERIFIED_TAG_RE = re.compile(r"\[unverified\b[^\]]*\]", re.IGNORECASE)


# ── 页名 / 路径解析 ──

def resolve_page(arg: str) -> tuple[Path | None, str | None]:
    """把 CLI 参数解析成 wiki 页绝对路径。
    返回 (path, warning)：path=None 表示无法解析（IO 错误）；
    warning 非空表示解析成功但页面不在 wiki/ 扁平层（边界情况，仍校验但标注）。"""
    raw = arg.strip().strip('"')
    p = Path(raw)

    # 情况 1：显式路径（含 / 或 \ 或 .md 后缀 或 绝对路径）
    looks_like_path = p.is_absolute() or "/" in raw or "\\" in raw or raw.endswith(".md")
    if looks_like_path:
        cand = p if p.is_absolute() else (VAULT / p)
        if not cand.exists():
            # 也试 wiki/<name>（有人传 "BLDG 89.md" 不带 wiki/ 前缀）
            alt = WIKI / p.name
            if alt.exists():
                cand = alt
            else:
                return None, None
        cand = cand.resolve()
        # 边界：非 wiki/ 扁平层（personal/journal 等）→ 明确警告
        try:
            rel = cand.relative_to(VAULT)
        except ValueError:
            return cand, f"页面在 vault 外: {cand}"
        if rel.parts[0] != "wiki" or len(rel.parts) != 2:
            return cand, (
                f"非 wiki 层页面: {rel.as_posix()} —— 本脚本为对客 wiki 页设计，"
                f"personal/journal/business 等非 wiki 层页面不适用对客预检"
            )
        return cand, None

    # 情况 2：裸页名 → wiki/<name>.md
    name = raw if raw.endswith(".md") else f"{raw}.md"
    cand = WIKI / name
    if cand.exists():
        return cand.resolve(), None
    return None, None


# ── callout 块判断（E4 专用：仅排 `>` callout 块，不排全套 retraction marker）──
# 注意：E4 语义 = "[unverified] 出现在正文主体（不在 `> [!warning]` callout 块内）"。
# 这里比 wiki_lint.is_callout_or_retraction_line 窄——后者还会因 retraction marker
# 或"上一行是 re_core.db 指针"把普通正文行也豁免，会漏放真 [unverified] 断言。
# 对客读侧要更保守，只认真正的 callout 块（行首 `>`）为豁免。

def _in_callout_block(lines: list[str], idx: int) -> bool:
    """idx（0-based）行是否落在 `>` callout / blockquote 块内。"""
    if idx < 0 or idx >= len(lines):
        return False
    return lines[idx].lstrip().startswith(">")


# ── 三查 ──

def check_e4_unverified(content: str, lines: list[str]) -> list[dict]:
    """E4: [unverified] 出现在正文主体（不在 callout 块内）→ blocker，逐行列。"""
    issues = []
    for m in UNVERIFIED_TAG_RE.finditer(content):
        line_no = content[:m.start()].count("\n") + 1
        if _in_callout_block(lines, line_no - 1):
            continue
        issues.append({
            "check": "e4_unverified",
            "severity": "blocker",
            "line": line_no,
            "msg": f"L{line_no}: [unverified] 正文断言 — {lines[line_no - 1].strip()[:100]}",
        })
    return issues


def check_stale(filename: str, content: str) -> list[dict]:
    """stale: (as of YYYY-MM-DD) 按 wiki_lint constitutional claim threshold 判过期。
    Vault constitution says stale information cannot feed client-facing output, so every stale
    claim is a blocker; there is no low-risk fail-open lane on the read side."""
    issues = []
    fm = parse_frontmatter(content)
    threshold, ptype = get_stale_rule(filename, fm, content)
    if threshold >= 9999:
        return issues  # log / backlog-meta 归档页豁免
    # 历史归档页豁免（设计上保留旧 as-of）
    if str(fm.get("historical_archive", "")).lower() == "true":
        return issues

    for m in AS_OF_RE.finditer(content):
        threshold, ptype = get_stale_rule(filename, fm, content, m.start())
        try:
            d = datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue
        age = (TODAY - d).days
        if age <= threshold:
            continue
        line_no = content[:m.start()].count("\n") + 1
        issues.append({
            "check": "stale",
            "severity": "blocker",
            "line": line_no,
            "page_type": ptype,
            "as_of": m.group(1),
            "age_days": age,
            "threshold_days": threshold,
            "msg": (
                f"L{line_no}: (as of {m.group(1)}) 已过 {age} 天 "
                f"（{ptype} 阈值 {threshold}d；stale 禁止对客）"
            ),
        })
    return issues


def check_fast_var(filename: str, content: str, lines: list[str]) -> list[dict]:
    """fast-var: 楼盘页命中快变量 pattern（复用 wiki_lint.FAST_VAR_PATTERNS）→ blocker。
    仅对楼盘页生效——快变量 HARD RULE 2026-05-06 是"楼盘页不放快变量"。
    callout / retraction 行（re_core.db 指针段）豁免，与写侧 gate 一致。"""
    issues = []
    fm = parse_frontmatter(content)
    if not is_building_page(filename, fm):
        return issues
    if str(fm.get("historical_archive", "")).lower() == "true":
        return issues

    for line_no, line in enumerate(lines, 1):
        stripped = line.lstrip()
        # 表格分隔 / 标题 / callout 行跳过（同 wiki_write_gate.check_fast_variables）
        if stripped.startswith(("|---", "---", "##", ">")):
            continue
        # retraction marker 行（→ 见 re_core.db 指针 / 已纠正 等）豁免
        if _is_retraction_line(line):
            continue
        for pattern, kind, _base_sev in FAST_VAR_PATTERNS:
            if pattern.search(line):
                issues.append({
                    "check": "fast_var",
                    "severity": "blocker",
                    "line": line_no,
                    "kind": kind,
                    "msg": f"L{line_no}: 快变量 `{kind}` — {line.strip()[:100]}",
                })
                break  # 每行只报一次
    return issues


# retraction marker 子集（快变量豁免用）— 与 wiki_lint RETRACTION_MARKERS 精神一致，
# 只取"指针化/已撤回"这类明确不是活数据的标记。保守：宁可少豁免多报，读侧更安全。
_RETRACTION_MARKERS = (
    "→ 见 `re_core.db", "→ 见 re_core.db", "→ 见 `listings.db", "见 `re_core.db",
    "已纠正", "已撤", "已删除", "已清理", "禁止写", "禁止入 wiki",
    "STALE WARNING", "STATUS:", "（快变量", "(快变量", "原写", "原列", "原标",
)


def _is_retraction_line(line: str) -> bool:
    return any(marker in line for marker in _RETRACTION_MARKERS)


def check_no_evidence(content: str) -> list[dict]:
    """整页无任何 evidence tag（[verified]/[observed]/[synthesis]/[unverified]）→ warning。
    对客引用无标注的页要留意：分不清哪条是核实过的事实、哪条是随手记录。"""
    if EVIDENCE_RE.search(content):
        return []
    return [{
        "check": "no_evidence",
        "severity": "warning",
        "line": 0,
        "msg": "整页无 [verified]/[observed]/[synthesis]/[unverified] 标注 — "
               "对客引用前留意区分核实事实 vs 随手记录",
    }]


# ── 内部页拦截（AT-1 2026-07-06 批次3）──
# 语义边界：**只在本脚本（对客预检）这一层拦**——`private: true` / `audience: internal`
# 的页（分成机制 / 内部成本 / TEAM 会议纪要等）本就不该进任何对客输出（广告/邮件/小红书）。
# wiki_lint.py / wiki_write_gate.py 不受影响（那是写侧 / 存量扫，内部页合法存在，不拦）。
# 正文密集 [audience:internal] 标注 = 页作者已明示"这段内部"，即使 frontmatter 漏标也拦。
# 匹配 [audience:internal] 及变体 [audience:internal-team] / [audience: internal 团队] 等——
# 只要 audience 值以 internal 打头即算内部标注（对客门宁严勿松）。
_INTERNAL_BODY_MARKER_RE = re.compile(r"\[audience:\s*internal[^\]]*\]", re.IGNORECASE)
# 正文标注"密集"阈值：≥2 处 [audience:internal] 才凭正文拦（单处可能只标某一段，
# 不足以判定整页内部 → 留给 frontmatter 判定，避免误拦引用了一句内部备注的普通页）。
_INTERNAL_BODY_DENSE_MIN = 2


def check_internal_page(content: str, fm: dict) -> list[dict]:
    """内部页 → blocker（对客预检专用）。命中任一：
      (a) frontmatter private: true
      (b) frontmatter audience: internal
      (c) 正文 [audience:internal] 标注 ≥ _INTERNAL_BODY_DENSE_MIN 处（密集出现）
    命中即 blocker（check="internal_page"），不跑其余对客判断也无妨——内部页压根不该对客。"""
    reasons = []
    private_val = str(fm.get("private", "")).strip().lower()
    if private_val in ("true", "yes", "1"):
        reasons.append("frontmatter `private: true`")
    audience_val = str(fm.get("audience", "")).strip().lower()
    # 值以 internal 打头（internal / internal-team 等）都算内部
    if audience_val.startswith("internal"):
        reasons.append(f"frontmatter `audience: {audience_val}`")
    body_hits = len(_INTERNAL_BODY_MARKER_RE.findall(content))
    if body_hits >= _INTERNAL_BODY_DENSE_MIN:
        reasons.append(f"正文 [audience:internal] 密集出现（{body_hits} 处）")
    if not reasons:
        return []
    return [{
        "check": "internal_page",
        "severity": "blocker",
        "line": 0,
        "msg": "内部页不得进对客输出（广告/邮件/小红书/FAQ 引用）—— 命中: "
               + "；".join(reasons),
    }]


# ── 单页校验 ──

def verify_page(path: Path, boundary_warning: str | None) -> dict:
    """校验单页，返回结构化结果。"""
    filename = path.name
    try:
        content = path.read_text(encoding="utf-8")
    except Exception as e:
        return {
            "page": filename,
            "path": str(path),
            "verdict": "io_error",
            "error": str(e),
            "blockers": [],
            "warnings": [],
        }

    # 边界：非 wiki 扁平层页面（personal/journal/business/raw/voice-notes）——
    # 宪法 Client-facing constraints 只允许 wiki E1/E2 进对客输出，非 wiki 层内容
    # 本身就不得作为对客来源 → 直接 blocker（exit 1），不跑内容三查。
    # （Codex review 2026-07-05 #2 修：原 not_applicable+exit 0 会让调用方误判"已通过"）
    if boundary_warning:
        return {
            "page": filename,
            "path": str(path),
            "verdict": "blocker",
            "blockers": [{
                "check": "non_wiki_layer",
                "severity": "blocker",
                "line": 0,
                "msg": f"非 wiki 层页面不得作为对客输出来源：{boundary_warning}",
            }],
            "warnings": [],
            "boundary_warning": boundary_warning,
        }

    lines = content.split("\n")
    fm = parse_frontmatter(content)
    issues = []
    issues += check_internal_page(content, fm)  # AT-1 2026-07-06: 内部页对客拦截（blocker）
    issues += check_e4_unverified(content, lines)
    issues += check_stale(filename, content)
    issues += check_fast_var(filename, content, lines)
    issues += check_no_evidence(content)

    blockers = [i for i in issues if i["severity"] == "blocker"]
    warnings = [i for i in issues if i["severity"] == "warning"]

    if blockers:
        verdict = "blocker"
    elif warnings:
        verdict = "warning"
    else:
        verdict = "clean"

    return {
        "page": filename,
        "path": str(path),
        "verdict": verdict,
        "blockers": blockers,
        "warnings": warnings,
    }


# ── stderr 人话输出（学 wiki_write_gate 风格：静默成功、噪音失败）──

def _print_page_human(res: dict):
    page = res["page"]
    if res["verdict"] == "io_error":
        print(f"[verify] 🔴 {page}: 读取失败 — {res['error']}", file=sys.stderr)
        return
    if res.get("boundary_warning"):
        print(f"[verify] ⚠️  {page}: {res['boundary_warning']}", file=sys.stderr)

    if res["verdict"] == "clean":
        # 静默成功——什么都不打（除非有 boundary_warning，已在上面打过）
        return

    if res["blockers"]:
        print(f"[verify] 🔴 BLOCKER — {page}（对客引用前必须先重验事实再用）", file=sys.stderr)
        for b in res["blockers"]:
            print(f"    {b['msg']}", file=sys.stderr)
        # 分类修复建议
        kinds = {b["check"] for b in res["blockers"]}
        print("", file=sys.stderr)
        if "internal_page" in kinds:
            print("    ↳ 内部页：private/audience:internal 页（分成机制/内部成本/团队会议）"
                  "绝不进对客材料 → 换用对应对客页，或先由 Owner 决定哪些内容可脱敏对外",
                  file=sys.stderr)
        if "fast_var" in kinds:
            print("    ↳ 快变量：价格 / 优惠 / availability 不该从 wiki 拿对客口径 →"
                  " 查 `re_core.db` buildings 表 + listings.db 取当前值", file=sys.stderr)
        if "stale" in kinds:
            print("    ↳ 过期数据：涉及价格/通勤/邻近 → 跑 maps.py 重验；涉及政策/费用 →"
                  " 查 re_core.db buildings + 楼盘最新邮件确认后再对客", file=sys.stderr)
        if "e4_unverified" in kinds:
            print("    ↳ [unverified] 断言：对客前必须独立核实来源，或降级不用；"
                  "严禁把 [unverified] 事实直接写进广告/邮件", file=sys.stderr)
        print("", file=sys.stderr)

    if res["warnings"]:
        print(f"[verify] 🟡 WARN — {page}（可用但留意）", file=sys.stderr)
        for w in res["warnings"]:
            print(f"    {w['msg']}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(
        description="Obsidian Wiki 对客输出预检（read-only）"
    )
    parser.add_argument("pages", nargs="+", help="页名（如 \"BLDG 89\"）或 wiki 路径")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args()

    results = []
    io_error = False
    for arg in args.pages:
        path, boundary_warning = resolve_page(arg)
        if path is None:
            io_error = True
            results.append({
                "page": arg,
                "path": None,
                "verdict": "not_found",
                "error": f"页不存在: 解析 '{arg}' → 找不到 wiki 页",
                "blockers": [],
                "warnings": [],
            })
            continue
        results.append(verify_page(path, boundary_warning))

    # 退出码：多页取最严
    has_blocker = any(r["verdict"] == "blocker" for r in results)
    has_warning = any(r["verdict"] == "warning" for r in results)

    if args.json:
        exit_code = (
            EXIT_IO if io_error else
            EXIT_BLOCKER if has_blocker else
            EXIT_WARNING if has_warning else
            EXIT_CLEAN
        )
        print(json.dumps({
            "generated": datetime.now().isoformat(),
            "today": TODAY.isoformat(),
            "exit_code": exit_code,
            "pages": results,
        }, ensure_ascii=False, indent=2))
        sys.exit(exit_code)

    # 人话输出
    for r in results:
        if r["verdict"] == "not_found":
            print(f"[verify] 🔴 {r['error']}", file=sys.stderr)
        else:
            _print_page_human(r)

    if io_error:
        sys.exit(EXIT_IO)
    if has_blocker:
        sys.exit(EXIT_BLOCKER)
    if has_warning:
        sys.exit(EXIT_WARNING)
    # 全干净：静默 exit 0（学 wiki_write_gate，成功不打噪音）
    sys.exit(EXIT_CLEAN)


if __name__ == "__main__":
    main()

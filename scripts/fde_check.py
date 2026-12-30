#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FDE 一致性巡检（T-1379）：只读校验 Discovery 文档 ↔ 卡片 ↔ series 关联。

检查项（ERROR 阻断 / WARN 提示）：
  1. discovery_ref（去 #锚点）指向的 discovery/*.md 存在            → 缺失 ERROR
  2. 卡片 discovery_status 与文档机读行「当前状态」映射一致        → 不一致 ERROR
  3. 文档「关联任务组」与卡 series 一致                            → 缺失/不一致 ERROR
  4. FDE 卡缺 business_outcome                                     → ERROR
  5. discovery_status == signed 但 discovery_ref 为空              → ERROR
  6. 有 FDE 卡关联的组缺 plans/<组>-plan.md，或计划缺变更记录表    → WARN
  7. 非 FDE 卡不参与；discovery/_template.md、plans/_template.md 不参与；
     扫描跳过 tasks/archive/。

退出码：有 ERROR → 1；只有 WARN 或全绿 → 0；--strict 时 WARN 也返回 1。
只用标准库 + 复用 hive_fde.py；纯只读，不写、不改任何卡/文档。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_fde  # noqa: E402

try:
    import hive_contract  # noqa: E402
except ImportError:  # pragma: no cover - 残缺部署（只拷了 fde_check.py）时降级
    hive_contract = None  # type: ignore[assignment]
try:
    import hive_tenant  # noqa: E402
except ImportError:  # pragma: no cover - 残缺部署时降级
    hive_tenant = None  # type: ignore[assignment]


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #
def parse_frontmatter(text: str) -> dict:
    """轻量 frontmatter 解析（只需标量字段；不依赖第三方库）。"""
    lines = str(text or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out: dict = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" not in line or line.lstrip().startswith("#"):
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def read_card(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    card = parse_frontmatter(text)
    card.setdefault("id", path.stem)
    return card


def iter_card_files(hive_dir: Path) -> list[Path]:
    """tasks/*.md 与 tasks/<project>/*.md；跳过 tasks/archive/。"""
    tasks_dir = hive_dir / "tasks"
    if not tasks_dir.is_dir():
        return []
    out: list[Path] = []
    for p in sorted(tasks_dir.rglob("T-*.md")):
        if not p.is_file():
            continue
        try:
            rel = p.relative_to(tasks_dir)
        except ValueError:
            continue
        if "archive" in rel.parts:
            continue
        out.append(p)
    return out


# --------------------------------------------------------------------------- #
# 检查
# --------------------------------------------------------------------------- #
def _issue(level: str, code: str, message: str, task: str = "") -> dict:
    return {"level": level, "code": code, "task": task, "message": message}


_CHANGE_HEADER_RE = re.compile(
    r"^\s*\|\s*日期\s*\|\s*变化\s*\|\s*原因\s*\|\s*影响\s*\|\s*$", re.MULTILINE)


def plan_has_change_table(text: str) -> bool:
    """计划含 `## 变更记录` 二级标题，且该节内有固定表头（日期/变化/原因/影响）。"""
    m = re.search(r"^##\s*变更记录\s*$", text, re.MULTILINE)
    if not m:
        return False
    tail = text[m.end():]
    nxt = re.search(r"^##\s+\S", tail, re.MULTILINE)
    section = tail[:nxt.start()] if nxt else tail
    return bool(_CHANGE_HEADER_RE.search(section))


DOC_FIELDS = (
    "客户原始诉求", "真实问题假设", "伪需求 / 排除项", "最小验证实验",
    "成功标准", "业务负责人签字", "当前状态", "关联任务组",
)


def _field_key(name: str) -> str:
    s = str(name or "").strip().strip("*").strip()
    s = s.replace("·", "/").replace("／", "/")
    if "排除项" in s:
        return "伪需求 / 排除项"
    return s


def parse_doc_fields(text: str) -> dict:
    """兼容表格行 `| 字段 | 内容 | ...` 与 `- 字段：内容` 两种写法。"""
    out: dict = {}
    for line in str(text or "").splitlines():
        s = line.strip()
        if s.startswith("|") and s.endswith("|") and len(s) > 2:
            cells = [c.strip() for c in s.strip("|").split("|")]
            if len(cells) >= 2:
                key = _field_key(cells[0])
                if key in DOC_FIELDS and key not in out:
                    out[key] = cells[1]
        else:
            m = re.match(r"^\s*[-*]\s*(.+?)\s*[：:]\s*(.*)$", line)
            if m:
                key = _field_key(m.group(1))
                if key in DOC_FIELDS and key not in out:
                    out[key] = m.group(2).strip()
    return out


def _is_placeholder(value: str) -> bool:
    s = str(value or "").strip()
    if not s:
        return True
    if "<" in s or ">" in s:
        return True
    return False


def _exclusion_count(value: str) -> int:
    raw = str(value or "").strip()
    if not raw:
        return 0
    parts = re.split(r"[;；\n]+", raw)
    count = 0
    for part in parts:
        s = part.strip()
        s = re.sub(r"^(?:\d+\s*[.、)）]|[-*•])\s*", "", s).strip()
        if s and not _is_placeholder(s) and s not in ("无", "暂无", "N/A", "n/a"):
            count += 1
    return count


def doc_content_issues(hive_dir: Path, rel_doc: str) -> list[dict]:
    """对被 FDE 卡引用的 Discovery 文档做 8 字段完整性检查（T-1391）。"""
    p = hive_dir / rel_doc
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    fields = parse_doc_fields(text)
    machine = hive_fde.parse_discovery_doc(text)
    has_block = ("## 字段说明" in text) or bool(fields)
    if not has_block:
        # 兼容仅含机读行的最小夹具文档；有字段块时才做内容完整性判定
        return []
    missing: list[str] = []
    for name in DOC_FIELDS:
        val = fields.get(name, "")
        if name in ("当前状态", "关联任务组", "业务负责人签字"):
            mval = (machine.get("status_raw") if name == "当前状态" else
                    machine.get("series") if name == "关联任务组" else
                    machine.get("signer")) or ""
            if not str(mval).strip() or _is_placeholder(str(mval)):
                missing.append(name)
                continue
        if _is_placeholder(val):
            missing.append(name)
            continue
        if name == "伪需求 / 排除项" and _exclusion_count(val) < 1:
            missing.append(name)
    if missing:
        return [_issue(
            "ERROR", "incomplete_discovery_doc",
            f"Discovery 文档 {rel_doc} 内容不完整（缺/占位/空排除项）："
            + "、".join(missing))]
    return []


def _parse_event_time(value) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


ATTEST_SCHEMA = "fde.attest/v1"


def _safe_join(root: Path, rel) -> Path | None:
    """校验协调仓内相对路径（拒绝绝对路径/盘符/../越界）；非法返回 None。"""
    raw = str(rel or "").strip()
    if not raw:
        return None
    norm = raw.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        return None
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    root_res = root.resolve()
    cand = (root_res / Path(*parts)).resolve()
    try:
        cand.relative_to(root_res)
    except ValueError:
        return None
    return cand


def _valid_sign_doc_sha(hive_dir: Path, group: str) -> str:
    """最新有效签字事件（sign/renew，非 expire）的 doc_sha256；无则空串。"""
    sign_path = hive_dir / "discovery" / f"{group}.sign.json"
    if not sign_path.is_file():
        return ""
    try:
        rec = json.loads(sign_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    vr = hive_fde.verify_sign_chain(rec)
    if not vr.get("ok"):
        return ""
    latest = vr.get("latest") or {}
    if str(latest.get("action") or "") not in ("sign", "renew"):
        return ""
    return str(latest.get("doc_sha256") or "")


def attest_issues(hive_dir: Path) -> tuple[list[dict], set[str]]:
    """校验已存在的 discovery/*.attest.json（T-1417）。返回 (issues, valid_groups)。"""
    issues: list[dict] = []
    valid_groups: set[str] = set()
    disc_dir = hive_dir / "discovery"
    if not disc_dir.is_dir():
        return issues, valid_groups
    for ap in sorted(disc_dir.glob("*.attest.json")):
        group = ap.name[:-len(".attest.json")]
        try:
            data = json.loads(ap.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            issues.append(_issue(
                "ERROR", "attest_invalid",
                f"组 {group} 的外部签署凭证不是合法 JSON：{exc}"))
            continue
        if not isinstance(data, dict):
            issues.append(_issue(
                "ERROR", "attest_invalid",
                f"组 {group} 的外部签署凭证不是 JSON 对象"))
            continue
        schema = str(data.get("schema") or "")
        series = str(data.get("series") or "")
        doc = str(data.get("doc") or "")
        attests = data.get("attests")
        schema_ok = True
        if schema != ATTEST_SCHEMA:
            schema_ok = False
            issues.append(_issue(
                "ERROR", "attest_invalid",
                f"组 {group} 外部签署凭证 schema={schema!r} 应为 {ATTEST_SCHEMA}"))
        if series != group:
            schema_ok = False
            issues.append(_issue(
                "ERROR", "attest_invalid",
                f"组 {group} 外部签署凭证 series={series!r} 与文件名不一致"))
        if doc and doc != f"discovery/{group}.md":
            schema_ok = False
            issues.append(_issue(
                "ERROR", "attest_invalid",
                f"组 {group} 外部签署凭证 doc={doc!r} 应为 discovery/{group}.md"))
        if not isinstance(attests, list):
            schema_ok = False
            issues.append(_issue(
                "ERROR", "attest_invalid",
                f"组 {group} 外部签署凭证缺 attests 数组"))
            attests = []

        latest_sha = _valid_sign_doc_sha(hive_dir, group)
        proofs_ok = True
        for idx, item in enumerate(attests, 1):
            if not isinstance(item, dict):
                issues.append(_issue(
                    "ERROR", "attest_invalid",
                    f"组 {group} 第 {idx} 条凭证不是对象"))
                proofs_ok = False
                continue
            proof = str(item.get("proof") or "")
            proof_path = _safe_join(hive_dir, proof)
            if proof_path is None or not proof_path.is_file():
                issues.append(_issue(
                    "ERROR", "attest_proof_missing",
                    f"组 {group} 第 {idx} 条凭证文件缺失或路径非法：{proof or '（空）'}"))
                proofs_ok = False
            else:
                try:
                    actual = hashlib.sha256(proof_path.read_bytes()).hexdigest()
                except OSError:
                    actual = ""
                expect = str(item.get("proof_sha256") or "")
                if actual != expect:
                    issues.append(_issue(
                        "ERROR", "attest_proof_mismatch",
                        f"组 {group} 第 {idx} 条凭证文件哈希不符（proof={proof}"
                        f"，期望={expect[:12]}…，实际={actual[:12]}…）"))
                    proofs_ok = False
            if item.get("revoked") is True:
                issues.append(_issue(
                    "ERROR", "attest_revoked",
                    f"组 {group} 第 {idx} 条外部签署凭证已吊销"
                    f"（revoked_at={item.get('revoked_at') or '—'}"
                    f"，reason={item.get('revoked_reason') or '—'}）"))
                proofs_ok = False
            doc_sha = str(item.get("doc_sha256") or "")
            if not latest_sha or doc_sha != latest_sha:
                issues.append(_issue(
                    "ERROR", "attest_doc_mismatch",
                    f"组 {group} 第 {idx} 条凭证 doc_sha256 与最新有效签字事件不一致"))
                proofs_ok = False
        if schema_ok and attests and proofs_ok and latest_sha:
            valid_groups.add(group)
    return issues, valid_groups


def check_hive(hive_dir: Path, stale_days: int = 30,
               max_sign_age_days: int = 0,
               require_cosign: bool = False,
               require_attest: bool = False,
               require_contract: bool = False,
               require_demo: bool = False,
               require_tenant: bool = False) -> dict:
    """对协调仓做只读巡检，返回结构化结果。"""
    issues: list[dict] = []
    card_files = iter_card_files(hive_dir)
    fde_cards = 0
    groups: dict[str, dict] = {}
    referenced_docs: dict[str, set] = {}

    for path in card_files:
        card = read_card(path)
        tid = str(card.get("id") or path.stem)
        if not hive_fde.is_fde_card(card):
            continue
        fde_cards += 1
        ref = str(card.get("discovery_ref") or "").strip()
        status = str(card.get("discovery_status") or "").strip().lower()
        outcome = str(card.get("business_outcome") or "").strip()
        series = str(card.get("series") or "").strip()

        # 4. FDE 卡缺 business_outcome → ERROR
        if not outcome:
            issues.append(_issue("ERROR", "missing_business_outcome",
                                 f"{tid} 是 FDE 卡但缺少 business_outcome", tid))

        # 5. signed 但 discovery_ref 为空 → ERROR
        if status == "signed" and not ref:
            issues.append(_issue("ERROR", "signed_without_ref",
                                 f"{tid} discovery_status=signed 但 discovery_ref 为空", tid))

        if not ref:
            continue

        # 1. discovery_ref 形状与文件存在
        try:
            norm = hive_fde.validate_discovery_ref(ref)
        except hive_fde.FdeError as exc:
            issues.append(_issue("ERROR", "invalid_discovery_ref",
                                 f"{tid} 的 discovery_ref 非法：{exc}", tid))
            continue
        rel_doc = norm.split("#", 1)[0]
        referenced_docs.setdefault(rel_doc, set()).add(tid)
        doc_path = hive_dir / rel_doc
        if not doc_path.is_file():
            issues.append(_issue("ERROR", "missing_discovery_doc",
                                 f"{tid} 引用的 Discovery 文档不存在：{rel_doc}", tid))
            continue

        try:
            doc_text = doc_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            issues.append(_issue("ERROR", "missing_discovery_doc",
                                 f"{tid} 的 Discovery 文档读不到：{rel_doc}（{exc}）", tid))
            continue
        doc = hive_fde.parse_discovery_doc(doc_text)

        # 2. 卡片 discovery_status 与文档机读行「当前状态」映射一致
        doc_status = doc.get("status") or ""
        if not doc_status:
            issues.append(_issue(
                "ERROR", "missing_doc_status",
                f"{tid} 引用的文档 {rel_doc} 缺少可识别的「> 当前状态：…」机读行", tid))
        elif status != doc_status:
            issues.append(_issue(
                "ERROR", "status_mismatch",
                f"{tid} discovery_status={status or '（空）'} 与文档当前状态 "
                f"{doc.get('status_raw') or '（空）'}→{doc_status} 不一致", tid))

        # 3. 文档「关联任务组」与卡 series 一致
        doc_series = str(doc.get("series") or "").strip()
        if not doc_series:
            issues.append(_issue(
                "ERROR", "missing_doc_series",
                f"{tid} 引用的文档 {rel_doc} 缺少「> 关联任务组：…」机读行", tid))
        elif not series:
            issues.append(_issue(
                "ERROR", "series_mismatch",
                f"{tid} 缺少 series，但文档关联任务组={doc_series}", tid))
        elif doc_series != series:
            issues.append(_issue(
                "ERROR", "series_mismatch",
                f"{tid} series={series} 与文档关联任务组={doc_series} 不一致", tid))

        # 记录有 FDE 卡关联的组，供第 6 项 WARN 用
        group = series or doc_series
        if group:
            groups.setdefault(group, {"tasks": []})["tasks"].append(tid)

    # 6. 有 FDE 卡关联的组缺计划 / 计划缺变更记录表 → WARN（按组去重）
    for group in sorted(groups):
        plan_path = hive_dir / "plans" / f"{group}-plan.md"
        tids = ",".join(groups[group]["tasks"])
        if not plan_path.is_file():
            issues.append(_issue(
                "WARN", "missing_plan",
                f"组 {group}（FDE 卡 {tids}）缺轻量计划 plans/{group}-plan.md"))
            continue
        try:
            plan_text = plan_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            plan_text = ""
        if not plan_has_change_table(plan_text):
            issues.append(_issue(
                "WARN", "plan_missing_change_log",
                f"组 {group} 的 plans/{group}-plan.md 缺「## 变更记录」表"
                f"（表头：| 日期 | 变化 | 原因 | 影响 |）"))

    # ---- T-1391：被引用 Discovery 文档 8 字段完整性 + 签字过期 WARN ----
    for rel_doc in sorted(referenced_docs):
        issues.extend(doc_content_issues(hive_dir, rel_doc))

    if stale_days and int(stale_days) > 0:
        now_dt = datetime.now(timezone.utc)
        disc_dir_early = hive_dir / "discovery"
        if disc_dir_early.is_dir():
            for dp in sorted(disc_dir_early.glob("*.md")):
                if dp.name.startswith("_"):
                    continue
                try:
                    dtext = dp.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                d = hive_fde.parse_discovery_doc(dtext)
                if d.get("status") != "signed":
                    continue
                group = dp.name[:-3]
                sign_path = disc_dir_early / f"{group}.sign.json"
                sig_dt = None
                if sign_path.is_file():
                    try:
                        rec = json.loads(sign_path.read_text(encoding="utf-8"))
                        vr = hive_fde.verify_sign_chain(rec)
                        if vr.get("ok"):
                            latest = vr.get("latest") or {}
                            sig_dt = _parse_event_time(latest.get("at"))
                    except (OSError, ValueError):
                        sig_dt = None
                else:
                    try:
                        sig_dt = datetime.fromtimestamp(dp.stat().st_mtime, timezone.utc)
                    except OSError:
                        sig_dt = None
                if sig_dt is None:
                    continue
                age_days = (now_dt - sig_dt).total_seconds() / 86400.0
                if age_days > float(stale_days):
                    issues.append(_issue(
                        "WARN", "discovery_signed_stale",
                        f"Discovery 文档 discovery/{group}.md 签字已 "
                        f"{int(age_days)} 天（> {int(stale_days)} 天），建议复核续签"))

    # ---- T-1491：签字新鲜度门禁 --max-sign-age-days（默认关闭） ----
    if max_sign_age_days and int(max_sign_age_days) > 0:
        now_age = datetime.now(timezone.utc)
        disc_dir_age = hive_dir / "discovery"
        if disc_dir_age.is_dir():
            for dp in sorted(disc_dir_age.glob("*.md")):
                if dp.name.startswith("_"):
                    continue
                try:
                    dtext_age = dp.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                d_age = hive_fde.parse_discovery_doc(dtext_age)
                if d_age.get("status") != "signed":
                    continue
                group = dp.name[:-3]
                sign_path_age = disc_dir_age / f"{group}.sign.json"
                if not sign_path_age.is_file():
                    # 未签字/无 sign.json 不因本开关报错，仍走既有缺签字规则
                    continue
                try:
                    rec_age = json.loads(sign_path_age.read_text(encoding="utf-8"))
                    vr_age = hive_fde.verify_sign_chain(rec_age)
                except (OSError, ValueError):
                    continue
                if not vr_age.get("ok"):
                    continue
                latest_age = vr_age.get("latest") or {}
                if str(latest_age.get("action") or "") not in ("sign", "renew"):
                    continue
                sig_dt = _parse_event_time(latest_age.get("at"))
                if sig_dt is None:
                    continue
                age_days = (now_age - sig_dt).total_seconds() / 86400.0
                if age_days > float(max_sign_age_days):
                    issues.append({
                        "level": "WARN",
                        "code": "stale_discovery",
                        "task": "",
                        "message": (
                            f"Discovery 文档 discovery/{group}.md 签字已 "
                            f"{age_days:.1f} 天（> {int(max_sign_age_days)} 天），"
                            f"签字过期风险，请复核续签（--max-sign-age-days）"),
                        "details": {
                            "series": group,
                            "age_days": round(age_days, 2),
                            "max_days": int(max_sign_age_days),
                        },
                    })

    # ---- T-1388：签字记录 / 哈希链 / 文档篡改 / 过期一致性 ----
    signed_groups: dict[str, list[str]] = {}
    for path in card_files:
        card = read_card(path)
        tid = str(card.get("id") or path.stem)
        if not hive_fde.is_fde_card(card):
            continue
        status = str(card.get("discovery_status") or "").strip().lower()
        if status != "signed":
            continue
        group = str(card.get("series") or "").strip()
        ref = str(card.get("discovery_ref") or "").strip()
        if ref:
            try:
                rel = hive_fde.validate_discovery_ref(ref).split("#", 1)[0]
                dp = hive_dir / rel
                if dp.is_file():
                    dtext = dp.read_text(encoding="utf-8", errors="replace")
                    doc = hive_fde.parse_discovery_doc(dtext)
                    group = str(doc.get("series") or "").strip() or group
            except (hive_fde.FdeError, OSError):
                pass
        if group:
            signed_groups.setdefault(group, []).append(tid)

    # 所有存在 sign.json 的组：链校验 + 文档 sha 一致性 + expire 一致性
    sign_groups: set[str] = set(signed_groups)
    disc_dir = hive_dir / "discovery"
    if disc_dir.is_dir():
        for sp in sorted(disc_dir.glob("*.sign.json")):
            sign_groups.add(sp.name[:-len(".sign.json")])

    for group in sorted(sign_groups):
        sign_path = disc_dir / f"{group}.sign.json"
        doc_path = disc_dir / f"{group}.md"
        if not sign_path.is_file():
            tids = ",".join(signed_groups.get(group, []))
            issues.append(_issue(
                "ERROR", "missing_sign_record",
                f"组 {group} 被 signed FDE 卡（{tids}）引用，但缺签字记录 "
                f"discovery/{group}.sign.json"))
            continue
        try:
            record = json.loads(sign_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            issues.append(_issue(
                "ERROR", "sign_chain_broken",
                f"组 {group} 的签字记录不是合法 JSON：{exc}"))
            continue
        vr = hive_fde.verify_sign_chain(record)
        if not vr.get("ok"):
            first = (vr.get("errors") or ["未知错误"])[0]
            issues.append(_issue(
                "ERROR", "sign_chain_broken",
                f"组 {group} 签字链校验失败：{first}"))
            continue
        latest = vr.get("latest") or {}
        if require_cosign and str(latest.get("action") or "") in ("sign", "renew"):
            cs = latest.get("cosigners")
            if not isinstance(cs, list) or not cs:
                issues.append(_issue(
                    "WARN", "missing_cosigner",
                    f"组 {group} 最新有效签字事件缺少会签人"
                    f"（cosigners 为空，--require-cosign）"))
        if doc_path.is_file():
            doc_bytes = doc_path.read_bytes()
            import hashlib as _hashlib
            cur_sha = _hashlib.sha256(doc_bytes).hexdigest()
            ev_sha = str(latest.get("doc_sha256") or "")
            if ev_sha != cur_sha:
                issues.append(_issue(
                    "ERROR", "signed_doc_tampered",
                    f"组 {group} 签字后文档被改动（最新事件 doc_sha256="
                    f"{ev_sha[:12]}…，当前={cur_sha[:12]}…），需重新签字"))
        if str(latest.get("action") or "") == "expire":
            doc_status = ""
            if doc_path.is_file():
                try:
                    doc_status = hive_fde.parse_discovery_doc(
                        doc_path.read_text(encoding="utf-8", errors="replace")
                    ).get("status") or ""
                except OSError:
                    doc_status = ""
            if doc_status == "signed":
                issues.append(_issue(
                    "ERROR", "status_mismatch",
                    f"组 {group} 最新签字事件为 expire（已过期），"
                    f"但 Discovery 文档机读行仍为已签字"))
            tids = ",".join(signed_groups.get(group, []))
            if tids:
                issues.append(_issue(
                    "ERROR", "sign_not_active",
                    f"组 {group} 签字已过期，但 FDE 卡 {tids} 仍为 "
                    f"discovery_status=signed"))

    # ---- T-1417：外部签署凭证校验 + --require-attest WARN ----
    att_issues, valid_attest_groups = attest_issues(hive_dir)
    issues.extend(att_issues)
    if require_attest:
        for group in sorted(signed_groups):
            if group not in valid_attest_groups:
                tids = ",".join(signed_groups.get(group, []))
                issues.append(_issue(
                    "WARN", "missing_attest",
                    f"组 {group} 被 signed FDE 卡（{tids}）引用，但缺有效外部签署凭证 "
                    f"discovery/{group}.attest.json（--require-attest）"))

    # ---- T-1421：签约台账 / 多租户校验 + --require-contract / --require-demo ----
    if hive_contract is not None:
        for item in hive_contract.contract_issues(hive_dir):
            issues.append(_issue(str(item.get("level") or "ERROR"),
                                 str(item.get("code") or "contract_invalid"),
                                 str(item.get("message") or ""),
                                 str(item.get("task") or "")))
    if hive_tenant is not None:
        for item in hive_tenant.tenancy_issues(hive_dir):
            issues.append(_issue(str(item.get("level") or "ERROR"),
                                 str(item.get("code") or "tenant_invalid"),
                                 str(item.get("message") or ""),
                                 str(item.get("task") or "")))
    if require_contract:
        for group in sorted(signed_groups):
            if not (hive_dir / "contracts" / f"{group}.json").is_file():
                tids = ",".join(signed_groups.get(group, []))
                issues.append(_issue(
                    "WARN", "missing_contract",
                    f"组 {group} 被 signed FDE 卡（{tids}）引用，但缺签约台账 "
                    f"contracts/{group}.json（--require-contract）"))
    if require_demo:
        for path in card_files:
            card = read_card(path)
            tid = str(card.get("id") or path.stem)
            if not hive_fde.is_fde_card(card):
                continue
            if str(card.get("state") or "").strip().lower() != "done":
                continue
            if not str(card.get("demo_ref") or "").strip():
                issues.append(_issue(
                    "WARN", "missing_demo_ref",
                    f"{tid} 状态为 done 但缺 demo_ref（--require-demo）", tid))

    # ---- T-1552：--require-tenant 无租户认领的 FDE 组 → WARN missing_tenant ----
    if require_tenant and hive_tenant is not None:
        tenant_owners: dict[str, list] = {}
        for tdata in hive_tenant.load_tenants(hive_dir):
            tname = str(tdata.get("tenant") or "?")
            raw_series = tdata.get("series")
            if isinstance(raw_series, list):
                for s in raw_series:
                    tenant_owners.setdefault(str(s), []).append(tname)
        for group in sorted(groups):
            if not tenant_owners.get(group):
                tids = ",".join(groups[group]["tasks"])
                issues.append(_issue(
                    "WARN", "missing_tenant",
                    f"组 {group} 被 FDE 卡（{tids}）引用，但没有租户认领该组"
                    f"（tenants/*.json 无 series={group}，--require-tenant）"))

    errors = sum(1 for i in issues if i["level"] == "ERROR")
    warnings = sum(1 for i in issues if i["level"] == "WARN")
    return {
        "dir": str(hive_dir),
        "cards_scanned": len(card_files),
        "fde_cards": fde_cards,
        "groups": sorted(groups),
        "errors": errors,
        "warnings": warnings,
        "issues": issues,
    }


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #
def format_text(result: dict, strict: bool) -> str:
    lines = [
        f"FDE 一致性巡检：{result['dir']}",
        f"卡片扫描 {result['cards_scanned']} 张（FDE 卡 {result['fde_cards']} 张）",
    ]
    for issue in result["issues"]:
        lines.append(f"{issue['level']} [{issue['code']}] {issue['message']}")
    verdict = "全部通过" if result["errors"] == 0 and not (
        strict and result["warnings"] > 0) else "未通过"
    lines.append(
        f"结果：{verdict}（{result['errors']} error，{result['warnings']} warn"
        + ("，strict" if strict else "") + "）")
    return "\n".join(lines)


def format_md(result: dict, strict: bool) -> str:
    lines = [
        "# FDE 一致性巡检",
        "",
        f"- 协调仓：`{result['dir']}`",
        f"- 扫描卡片：{result['cards_scanned']} 张（FDE 卡 {result['fde_cards']} 张）",
        f"- 结果：{result['errors']} error，{result['warnings']} warn"
        + ("（strict）" if strict else ""),
        "",
    ]
    if result["issues"]:
        lines += ["| 级别 | 代码 | 卡 | 说明 |", "|---|---|---|---|"]
        for issue in result["issues"]:
            lines.append(
                f"| {issue['level']} | {issue['code']} | "
                f"{issue['task'] or '-'} | {issue['message']} |")
    else:
        lines.append("全部通过（0 error，0 warn）。")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="FDE 一致性巡检（只读）")
    ap.add_argument("--dir", default=".", help="协调仓路径（缺省 .）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--md", action="store_true", help="输出 Markdown")
    ap.add_argument("--strict", action="store_true", help="WARN 也算失败")
    ap.add_argument("--stale-days", dest="stale_days", type=int, default=30,
                    help="signed Discovery 签字超过 N 天给 WARN（默认 30；0 关闭）")
    ap.add_argument("--max-sign-age-days", dest="max_sign_age_days", type=int,
                    default=0,
                    help="已签字 Discovery 最新有效签字超过 N 天报 WARN stale_discovery（默认关闭）")
    ap.add_argument("--require-cosign", dest="require_cosign", action="store_true",
                    help="最新有效签字事件 cosigners 为空 → WARN missing_cosigner")
    ap.add_argument("--require-attest", dest="require_attest", action="store_true",
                    help="被 signed 卡引用的组无有效外部签署凭证 → WARN missing_attest")
    ap.add_argument("--require-contract", dest="require_contract", action="store_true",
                    help="被 signed 卡引用的组无签约台账 → WARN missing_contract")
    ap.add_argument("--require-demo", dest="require_demo", action="store_true",
                    help="state=done 的 FDE 卡缺 demo_ref → WARN missing_demo_ref")
    ap.add_argument("--require-tenant", dest="require_tenant", action="store_true",
                    help="被 FDE 卡引用但无租户认领的组 → WARN missing_tenant")
    ap.add_argument("--profile", default=None, choices=["pilot", "release"],
                    help="体检档位：pilot = --strict --require-demo；"
                         "release = --strict --require-demo --require-cosign "
                         "--require-attest --require-contract --max-sign-age-days 30；"
                         "与显式开关取并集")
    args = ap.parse_args(argv)

    hive_dir = Path(args.dir).expanduser().resolve()
    if not hive_dir.is_dir():
        print(f"错误：协调仓目录不存在：{hive_dir}", file=sys.stderr)
        return 2

    try:
        eff = hive_fde.resolve_check_profile({
            "strict": args.strict,
            "require_demo": args.require_demo,
            "require_cosign": args.require_cosign,
            "require_attest": args.require_attest,
            "require_contract": args.require_contract,
            "require_tenant": args.require_tenant,
            "max_sign_age_days": args.max_sign_age_days,
        }, profile=args.profile)
    except hive_fde.FdeError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    strict = bool(eff["strict"])

    result = check_hive(hive_dir, stale_days=args.stale_days,
                        max_sign_age_days=eff["max_sign_age_days"],
                        require_cosign=eff["require_cosign"],
                        require_attest=eff["require_attest"],
                        require_contract=eff["require_contract"],
                        require_demo=eff["require_demo"],
                        require_tenant=eff["require_tenant"])
    failed = result["errors"] > 0 or (strict and result["warnings"] > 0)
    result["strict"] = bool(strict)
    if eff.get("profile"):
        result["profile"] = eff["profile"]
    result["ok"] = not failed

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.md:
        print(format_md(result, strict))
    else:
        print(format_text(result, strict))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

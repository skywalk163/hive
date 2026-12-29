#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨组 FDE 风险清单（T-1495，fde.risk/v1）。

只读聚合每组风险项：
  no_signature / contract_expiring / attest_invalid /
  missing_demo_ref / blocked_cards / stale_signature
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

RISK_SCHEMA = "fde.risk/v1"
HIGH_CODES = {"blocked_cards", "attest_invalid"}


def _card_files(root: Path) -> list:
    tdir = root / "tasks"
    if not tdir.is_dir():
        return []
    out = []
    for p in sorted(tdir.rglob("T-*.md")):
        if not p.is_file():
            continue
        try:
            rel = p.relative_to(tdir)
        except ValueError:
            continue
        if "archive" in rel.parts:
            continue
        out.append(p)
    return out


def _parse_frontmatter(text: str) -> dict:
    lines = str(text or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" not in line or line.lstrip().startswith("#"):
            continue
        k, v = line.split(":", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            out[k] = v
    return out


def _list_groups(root: Path) -> list:
    ddir = root / "discovery"
    if not ddir.is_dir():
        return []
    return sorted(p.stem for p in ddir.glob("*.md")
                  if p.is_file() and not p.name.startswith("_"))


def _parse_dt(value):
    s = str(value or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _sign_info(root: Path, group: str) -> dict:
    """返回 {status, latest_at, chain_ok, latest_action}。"""
    ddir = root / "discovery"
    doc_status = ""
    dp = ddir / f"{group}.md"
    if dp.is_file():
        try:
            import hive_fde
            doc = hive_fde.parse_discovery_doc(
                dp.read_text(encoding="utf-8", errors="replace"))
            doc_status = str(doc.get("status") or "")
        except Exception:
            doc_status = ""
    sp = ddir / f"{group}.sign.json"
    if not sp.is_file():
        return {"status": doc_status, "latest_at": None, "chain_ok": False,
                "has_sign": False, "latest_action": ""}
    try:
        import hive_fde
        rec = json.loads(sp.read_text(encoding="utf-8"))
        vr = hive_fde.verify_sign_chain(rec)
    except Exception:
        return {"status": doc_status, "latest_at": None, "chain_ok": False,
                "has_sign": True, "latest_action": ""}
    latest = vr.get("latest") or {}
    return {
        "status": doc_status,
        "latest_at": _parse_dt(latest.get("at")),
        "chain_ok": bool(vr.get("ok")),
        "has_sign": True,
        "latest_action": str(latest.get("action") or ""),
    }


def _attest_invalid(root: Path, group: str):
    """若存在 attest 记录且校验失败/无 proof/已吊销，返回 detail 字符串；否则 None。"""
    ap = root / "discovery" / f"{group}.attest.json"
    if not ap.is_file():
        return None
    try:
        raw = json.loads(ap.read_text(encoding="utf-8"))
        attests = raw.get("attests") if isinstance(raw, dict) else None
        if isinstance(attests, list) and any(
                isinstance(a, dict) and a.get("revoked") is True for a in attests):
            return "attest 凭证已吊销"
    except (OSError, ValueError) as exc:
        return f"attest 记录校验失败：{exc}"
    try:
        import hive_discovery
        r = hive_discovery.attest_verify(root, group)
    except Exception as exc:  # 记录损坏等
        return f"attest 记录校验失败：{exc}"
    if r.get("revoked"):
        return "attest 凭证已吊销"
    if not r.get("proof_ok"):
        return "attest 缺 proof 或 proof 哈希不符"
    if not r.get("doc_sha_ok"):
        return "attest doc_sha256 与最新有效签字不一致"
    if not r.get("ok"):
        return "attest 校验未通过"
    return None


def build_risk_report(root, only_group=None, today=None) -> dict:
    root_p = Path(root).expanduser().resolve()
    groups = _list_groups(root_p)
    if only_group:
        groups = [only_group] if only_group in groups else []
    cards = []
    for p in _card_files(root_p):
        try:
            card = _parse_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        card.setdefault("id", p.stem)
        cards.append(card)
    today_d = today if isinstance(today, date) else date.today()
    now_dt = datetime.now(timezone.utc)
    out_groups = []
    for group in groups:
        items = []
        # 1) no_signature
        si = _sign_info(root_p, group)
        if (not si["has_sign"]) or si["status"] != "signed" or (
                si["has_sign"] and not si["chain_ok"]):
            reason = "无 sign.json" if not si["has_sign"] else (
                f"文档状态={si['status'] or '未签字'}")
            items.append({"code": "no_signature",
                          "detail": f"Discovery 组 {group} 未有效签字（{reason}）"})
        # 2) stale_signature（最新签字 >30 天）
        if si["latest_at"] is not None and si["latest_action"] in ("sign", "renew"):
            age_days = (now_dt - si["latest_at"]).total_seconds() / 86400.0
            if age_days > 30:
                items.append({"code": "stale_signature",
                              "detail": f"最新签字已 {age_days:.1f} 天（>30 天）"})
        # 3) attest_invalid
        bad = _attest_invalid(root_p, group)
        if bad:
            items.append({"code": "attest_invalid", "detail": bad})
        # 4) contract_expiring
        cp = root_p / "contracts" / f"{group}.json"
        if cp.is_file():
            try:
                c = json.loads(cp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                c = {}
            if isinstance(c, dict) and str(c.get("status") or "") == "active":
                end_s = str(c.get("end") or "").strip()
                try:
                    end_d = datetime.strptime(end_s, "%Y-%m-%d").date()
                    days_left = (end_d - today_d).days
                    if days_left <= 30:
                        items.append({
                            "code": "contract_expiring",
                            "detail": (f"合同 active 将于 {end_s} 到期"
                                       f"（剩余 {days_left} 天）")})
                except ValueError:
                    pass
        # 5) missing_demo_ref / 6) blocked_cards
        group_cards = [c for c in cards
                       if str(c.get("series") or "").strip() == group]
        done_missing = [str(c.get("id")) for c in group_cards
                        if str(c.get("state") or "").strip().lower() == "done"
                        and not str(c.get("demo_ref") or "").strip()]
        if done_missing:
            items.append({"code": "missing_demo_ref",
                          "detail": f"done 卡缺 demo_ref：{','.join(done_missing)}"})
        blocked = [str(c.get("id")) for c in group_cards
                   if str(c.get("state") or "").strip().lower() == "blocked"]
        if blocked:
            items.append({"code": "blocked_cards",
                          "detail": f"blocked 卡 {len(blocked)} 张：{','.join(blocked)}"})

        level = "ok"
        if any(i["code"] in HIGH_CODES for i in items):
            level = "high"
        elif items:
            level = "warn"
        out_groups.append({"series": group, "level": level, "items": items})

    return {
        "schema": RISK_SCHEMA,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "groups": out_groups,
    }


def has_high_risk(report: dict) -> bool:
    return any(g.get("level") == "high" for g in (report or {}).get("groups") or [])


def format_risk(report: dict) -> str:
    groups = (report or {}).get("groups") or []
    lines = [
        f"FDE 跨组风险清单（{report.get('schema') or RISK_SCHEMA}，"
        f"生成于 {report.get('generated_at') or '—'}）",
    ]
    if not groups:
        lines.append("（无正式 Discovery 文档组）")
        return "\n".join(lines)
    for g in groups:
        lines.append(f"[{g.get('level')}] {g.get('series')}")
        for i in g.get("items") or []:
            lines.append(f"  - {i.get('code')}：{i.get('detail')}")
    return "\n".join(lines)
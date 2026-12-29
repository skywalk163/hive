#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交付前检查清单（T-1496，fde.checklist/v1）。

把 Discovery 签字 / 轻量计划 / 合同台账 / 租户归属 / 外部凭证 /
demo 覆盖 / verify 收尾卡 / 签字新鲜度 串成一份人类可读的交付前清单。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

CHECKLIST_SCHEMA = "fde.checklist/v1"
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


class ChecklistError(ValueError):
    """清单输入不合法（如组名非法）。"""


def _item(key, label, level, detail=""):
    return {"key": key, "label": label, "pass": level == "pass",
            "level": level, "detail": detail}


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


def _check_discovery_signed(root_p: Path, group: str):
    import hive_fde
    doc_path = root_p / "discovery" / f"{group}.md"
    if not doc_path.is_file():
        return _item("discovery_signed", "Discovery 已签字", "fail",
                     f"缺少 discovery/{group}.md")
    try:
        doc = hive_fde.parse_discovery_doc(
            doc_path.read_text(encoding="utf-8", errors="replace"))
        status = str(doc.get("status") or "")
    except Exception as exc:
        return _item("discovery_signed", "Discovery 已签字", "fail",
                     f"Discovery 文档解析失败：{exc}")
    sign_path = root_p / "discovery" / f"{group}.sign.json"
    if status != "signed":
        return _item("discovery_signed", "Discovery 已签字", "fail",
                     f"文档状态={status or '未填写'}（需 signed）")
    if not sign_path.is_file():
        return _item("discovery_signed", "Discovery 已签字", "fail",
                     "文档已签字但缺 sign.json")
    try:
        rec = json.loads(sign_path.read_text(encoding="utf-8"))
        vr = hive_fde.verify_sign_chain(rec)
    except Exception as exc:
        return _item("discovery_signed", "Discovery 已签字", "fail",
                     f"签字记录不可读：{exc}")
    if not vr.get("ok"):
        return _item("discovery_signed", "Discovery 已签字", "fail",
                     "签字链校验失败")
    return _item("discovery_signed", "Discovery 已签字", "pass",
                 "签字链有效，状态 signed")


def _check_plan(root_p: Path, group: str):
    plan, _rows = hive_fde_brief()._parse_plan(root_p, group)
    if not plan.get("exists"):
        return _item("plan_exists", "轻量计划存在且含变更记录", "fail",
                     f"缺少 plans/{group}-plan.md")
    if int(plan.get("change_count") or 0) <= 0:
        return _item("plan_exists", "轻量计划存在且含变更记录", "fail",
                     f"plans/{group}-plan.md 缺「变更记录」表")
    return _item("plan_exists", "轻量计划存在且含变更记录", "pass",
                 f"plans/{group}-plan.md（变更记录 {plan.get('change_count')} 条）")


def _check_contract(root_p: Path, group: str):
    import hive_contract
    path = root_p / "contracts" / f"{group}.json"
    if not path.is_file():
        return _item("contract_exists", "合同台账存在且合法", "fail",
                     f"缺少 contracts/{group}.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _item("contract_exists", "合同台账存在且合法", "fail",
                     f"合同台账不可读：{exc}")
    errs = hive_contract.validate_contract_data(data, group)
    if errs:
        return _item("contract_exists", "合同台账存在且合法", "fail",
                     "合同台账非法：" + "；".join(errs))
    return _item("contract_exists", "合同台账存在且合法", "pass",
                 f"contracts/{group}.json（status={data.get('status')}）")


def _check_tenant(root_p: Path, group: str):
    import hive_tenant
    owners = []
    for data in hive_tenant.load_tenants(root_p):
        series = data.get("series")
        if isinstance(series, list) and group in [str(x) for x in series]:
            owners.append(str(data.get("tenant") or "?"))
    if not owners:
        return _item("tenant_assigned", "租户已认领该组", "fail",
                     f"没有租户声明 series={group}")
    if len(set(owners)) > 1:
        return _item("tenant_assigned", "租户已认领该组", "fail",
                     f"series {group} 被多个租户声明：{'、'.join(sorted(set(owners)))}")
    return _item("tenant_assigned", "租户已认领该组", "pass",
                 f"租户 {owners[0]} 认领")


def _check_attest(root_p: Path, group: str):
    import hive_discovery
    ap = root_p / "discovery" / f"{group}.attest.json"
    if not ap.is_file():
        return _item("attest_valid", "外部签署凭证有效", "warn",
                     f"无 discovery/{group}.attest.json 记录")
    try:
        raw = json.loads(ap.read_text(encoding="utf-8"))
        attests = raw.get("attests") if isinstance(raw, dict) else None
        if isinstance(attests, list) and any(
                isinstance(a, dict) and a.get("revoked") is True for a in attests):
            return _item("attest_valid", "外部签署凭证有效", "fail",
                         "attest 凭证已吊销")
    except (OSError, ValueError) as exc:
        return _item("attest_valid", "外部签署凭证有效", "fail",
                     f"attest 记录损坏：{exc}")
    try:
        r = hive_discovery.attest_verify(root_p, group)
    except Exception as exc:
        return _item("attest_valid", "外部签署凭证有效", "fail",
                     f"attest 校验异常：{exc}")
    if not r.get("ok"):
        reasons = []
        if not r.get("proof_ok"):
            reasons.append("proof 缺失或不符")
        if not r.get("doc_sha_ok"):
            reasons.append("doc_sha256 不一致")
        if r.get("revoked"):
            reasons.append("已吊销")
        return _item("attest_valid", "外部签署凭证有效", "fail",
                     "attest 校验未通过：" + ("、".join(reasons) or "原因未知"))
    return _item("attest_valid", "外部签署凭证有效", "pass",
                 f"attest 有效（{r.get('attest_count', 0)} 条）")


def _check_demo_coverage(cards: list):
    done_cards = [c for c in cards
                  if str(c.get("state") or "").strip().lower() == "done"]
    if not done_cards:
        return _item("demo_coverage", "done 卡均有 demo_ref", "warn",
                     "该组没有 done 卡，无法评估 demo 覆盖")
    missing = [str(c.get("id")) for c in done_cards
               if not str(c.get("demo_ref") or "").strip()]
    if missing:
        return _item("demo_coverage", "done 卡均有 demo_ref", "fail",
                     f"done 卡缺 demo_ref：{','.join(missing)}")
    return _item("demo_coverage", "done 卡均有 demo_ref", "pass",
                 f"{len(done_cards)} 张 done 卡均有 demo_ref")


def _check_verify_cards(cards: list):
    vcards = [c for c in cards
              if str(c.get("series_role") or "").strip().lower() == "verify"]
    if not vcards:
        return _item("verify_cards_done", "verify 收尾卡全部 done", "warn",
                     "该组没有 series_role=verify 的收尾卡")
    pending = [str(c.get("id")) for c in vcards
               if str(c.get("state") or "").strip().lower() != "done"]
    if pending:
        return _item("verify_cards_done", "verify 收尾卡全部 done", "fail",
                     f"verify 卡未完成：{','.join(pending)}")
    return _item("verify_cards_done", "verify 收尾卡全部 done", "pass",
                 f"{len(vcards)} 张 verify 卡全部 done")


def _check_sign_fresh(root_p: Path, group: str):
    sign_path = root_p / "discovery" / f"{group}.sign.json"
    if not sign_path.is_file():
        return _item("sign_fresh", "最新签字 ≤30 天", "fail", "缺 sign.json")
    try:
        import hive_fde
        rec = json.loads(sign_path.read_text(encoding="utf-8"))
        vr = hive_fde.verify_sign_chain(rec)
        latest = vr.get("latest") or {}
        at = _parse_dt(latest.get("at"))
    except Exception:
        at = None
    if at is None:
        return _item("sign_fresh", "最新签字 ≤30 天", "fail",
                     "最新签字事件时间不可读")
    age = (datetime.now(timezone.utc) - at).total_seconds() / 86400.0
    if age > 30:
        return _item("sign_fresh", "最新签字 ≤30 天", "warn",
                     f"最新签字已 {age:.1f} 天（>30 天），建议复核续签")
    return _item("sign_fresh", "最新签字 ≤30 天", "pass",
                 f"最新签字 {age:.1f} 天")


def hive_fde_brief():
    import hive_fde_brief as mod
    return mod


def build_checklist(root, group) -> dict:
    group_s = str(group or "").strip()
    if not _SLUG_RE.match(group_s):
        raise ChecklistError(
            f"非法组名 {group_s!r}（须为 1~32 位小写字母/数字/连字符）")
    root_p = Path(root).expanduser().resolve()
    brief_mod = hive_fde_brief()
    cards = brief_mod._cards_for_group(root_p, group_s)
    items = [
        _check_discovery_signed(root_p, group_s),
        _check_plan(root_p, group_s),
        _check_contract(root_p, group_s),
        _check_tenant(root_p, group_s),
        _check_attest(root_p, group_s),
        _check_demo_coverage(cards),
        _check_verify_cards(cards),
        _check_sign_fresh(root_p, group_s),
    ]
    ok = all(it["pass"] for it in items)
    return {"schema": CHECKLIST_SCHEMA, "series": group_s, "ok": ok,
            "items": items}


def format_checklist(data: dict) -> str:
    lines = [
        f"交付前检查清单：组 {data.get('series')}（{data.get('schema')}）",
        f"结论：{'全部通过' if data.get('ok') else '未通过'}",
    ]
    marks = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}
    for it in data.get("items") or []:
        lines.append(
            f"[{marks.get(it.get('level'), '?')}] {it.get('key')} "
            f"{it.get('label')}：{it.get('detail')}")
    return "\n".join(lines)
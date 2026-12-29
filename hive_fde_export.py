#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线门户导出（T-1497，fde.export/v1）。

`hive fde export [<组>|--all] --format html|json [--out FILE]`
汇总各组 brief 摘要、治理状态（合同/租户/凭证）、风险清单（T-1495）、
交付检查清单（T-1496）与演示索引入口。HTML 为单文件、内联 CSS、
无外链、无外部脚本、全量转义。
"""

from __future__ import annotations

import html
import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

EXPORT_SCHEMA = "fde.export/v1"
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


class ExportError(ValueError):
    """导出输入不合法（组名非法 / 组不存在）。"""


def _brief_mod():
    import hive_fde_brief
    return hive_fde_brief


def _list_groups(root: Path) -> list:
    return _brief_mod().list_brief_groups(root)


def _fallback_risk_items(root: Path, group: str, brief: dict, today_d) -> list:
    """无 hive_fde_risk 时的轻量兜底（结构与 T-1495 items 一致）。"""
    items = []
    doc_status = str(brief.get("status") or "")
    ev = brief.get("latest_event") or None
    if doc_status != "signed" or not ev:
        items.append({"code": "no_signature",
                      "detail": f"Discovery 组 {group} 未有效签字（状态={doc_status or '未签字'}）"})
    attest = brief.get("attest") or {}
    if gate_attest := _fallback_attest_invalid(root, group, attest):
        items.append({"code": "attest_invalid", "detail": gate_attest})
    contract = brief.get("contract")
    if isinstance(contract, dict) and str(contract.get("status") or "") == "active":
        try:
            end_d = datetime.strptime(str(contract.get("end") or ""), "%Y-%m-%d").date()
            if (end_d - today_d).days <= 30:
                items.append({"code": "contract_expiring",
                              "detail": f"合同 active 将于 {contract.get('end')} 到期"})
        except ValueError:
            pass
    if ev and str(ev.get("action") or "") in ("sign", "renew"):
        try:
            s = str(ev.get("at") or "").replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() / 86400.0
            if age > 30:
                items.append({"code": "stale_signature",
                              "detail": f"最新签字已 {age:.1f} 天（>30 天）"})
        except ValueError:
            pass
    pending = brief.get("pending_demo") or []
    if pending:
        items.append({"code": "missing_demo_ref",
                      "detail": f"done 卡缺 demo_ref：{','.join(str(x) for x in pending)}"})
    blocked = brief.get("blocked_cards") or []
    if blocked:
        items.append({"code": "blocked_cards",
                      "detail": f"blocked 卡 {len(blocked)} 张：{','.join(str(x) for x in blocked)}"})
    return items


def _fallback_attest_invalid(root: Path, group: str, attest: dict):
    if not attest or not attest.get("exists"):
        return None
    ap = root / "discovery" / f"{group}.attest.json"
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
    except Exception as exc:
        return f"attest 记录校验失败：{exc}"
    if not r.get("ok"):
        return "attest 校验未通过（proof 缺失/不符或 doc_sha256 不一致）"
    return None


def _fallback_checklist(root: Path, group: str, brief: dict, today_d, risk_items) -> list:
    """无 hive_fde_checklist 时的轻量兜底（结构同 fde.checklist/v1 items）。"""
    def item(key, label, level, detail=""):
        return {"key": key, "label": label, "pass": level == "pass",
                "level": level, "detail": detail}

    items = []
    status = str(brief.get("status") or "")
    ev = brief.get("latest_event")
    items.append(item("discovery_signed", "Discovery 已签字",
                      "pass" if status == "signed" and ev else "fail",
                      f"状态={status or '未填写'}"))
    plan = brief.get("plan") or {}
    items.append(item("plan_exists", "轻量计划存在且含变更记录",
                      "pass" if plan.get("exists") and int(plan.get("change_count") or 0) > 0 else "fail",
                      f"变更记录 {plan.get('change_count', 0)} 条"))
    contract = brief.get("contract")
    ok_c = isinstance(contract, dict) and bool(contract.get("contract_no"))
    items.append(item("contract_exists", "合同台账存在且合法",
                      "pass" if ok_c else "fail",
                      f"status={contract.get('status')}" if isinstance(contract, dict) else "缺合同台账"))
    tenants = brief.get("tenant") or []
    items.append(item("tenant_assigned", "租户已认领该组",
                      "pass" if len(tenants) == 1 else "fail",
                      f"{len(tenants)} 个租户认领"))
    attest = brief.get("attest") or {}
    if not attest.get("exists"):
        items.append(item("attest_valid", "外部签署凭证有效", "warn", "无 attest 记录"))
    elif any(i["code"] == "attest_invalid" for i in risk_items):
        items.append(item("attest_valid", "外部签署凭证有效", "fail", "attest 校验未通过"))
    else:
        items.append(item("attest_valid", "外部签署凭证有效", "pass", "attest 有效"))
    cards = brief.get("cards") or {}
    pending = brief.get("pending_demo") or []
    if int(cards.get("done") or 0) <= 0:
        items.append(item("demo_coverage", "done 卡均有 demo_ref", "warn", "没有 done 卡"))
    elif pending:
        items.append(item("demo_coverage", "done 卡均有 demo_ref", "fail",
                          f"缺 demo_ref：{','.join(map(str, pending))}"))
    else:
        items.append(item("demo_coverage", "done 卡均有 demo_ref", "pass", "全覆盖"))
    items.append(item("verify_cards_done", "verify 收尾卡全部 done", "warn",
                      "兜底模式未检查 verify 收尾卡"))
    if any(i["code"] == "stale_signature" for i in risk_items):
        items.append(item("sign_fresh", "最新签字 ≤30 天", "warn", "最新签字 >30 天"))
    else:
        items.append(item("sign_fresh", "最新签字 ≤30 天",
                          "pass" if ev else "fail", "签字在 30 天窗口内" if ev else "无签字"))
    return items


def _doc_request(root: Path, group: str) -> str:
    dp = root / "discovery" / f"{group}.md"
    try:
        for line in dp.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip().startswith("|"):
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) >= 2 and cells[0] == "客户原始诉求":
                return cells[1]
    except OSError:
        pass
    return ""


def _gov(brief: dict) -> dict:
    contract = brief.get("contract")
    contract_summary = None
    if isinstance(contract, dict):
        contract_summary = {
            "status": contract.get("status"),
            "customer": contract.get("customer"),
            "contract_no": contract.get("contract_no"),
            "start": contract.get("start"),
            "end": contract.get("end"),
        }
    tenants = []
    for t in brief.get("tenant") or []:
        if isinstance(t, dict):
            tenants.append({"tenant": t.get("tenant"), "name": t.get("name"),
                            "status": t.get("status")})
    attest = brief.get("attest") or {}
    return {
        "contract": contract_summary,
        "tenants": tenants,
        "attest": {"exists": bool(attest.get("exists")),
                   "count": int(attest.get("count") or 0)},
    }


def build_export(root, only_group=None, today=None) -> dict:
    root_p = Path(root).expanduser().resolve()
    groups_all = _list_groups(root_p)
    if only_group is not None and str(only_group).strip():
        group_s = str(only_group).strip()
        if not _SLUG_RE.match(group_s):
            raise ExportError(f"非法组名 {group_s!r}")
        if group_s not in groups_all:
            raise ExportError(f"没有 Discovery 文档：discovery/{group_s}.md")
        chosen = [group_s]
    else:
        chosen = list(groups_all)
    today_d = today if isinstance(today, date) else date.today()
    risk_mod = None
    checklist_mod = None
    try:
        import hive_fde_risk as risk_mod  # type: ignore
    except ImportError:
        risk_mod = None
    try:
        import hive_fde_checklist as checklist_mod  # type: ignore
    except ImportError:
        checklist_mod = None

    out_groups = []
    for g in chosen:
        brief = _brief_mod().build_brief(root_p, g)
        risks = None
        if risk_mod is not None:
            try:
                rep = risk_mod.build_risk_report(root_p, only_group=g, today=today_d)
                gs = rep.get("groups") or []
                risks = gs[0]["items"] if gs else []
            except Exception:
                risks = None
        if risks is None:
            risks = _fallback_risk_items(root_p, g, brief, today_d)
        checklist = None
        if checklist_mod is not None:
            try:
                checklist = checklist_mod.build_checklist(root_p, g)["items"]
            except Exception:
                checklist = None
        if checklist is None:
            checklist = _fallback_checklist(root_p, g, brief, today_d, risks)
        demo = {
            "available_cards": list(brief.get("available_cards") or []),
            "pending_demo": list(brief.get("pending_demo") or []),
        }
        out_groups.append({
            "series": g,
            "status": brief.get("status") or "",
            "signer": brief.get("signer") or "",
            "brief": {
                "request": _doc_request(root_p, g),
                "cards": brief.get("cards") or {},
                "plan_change_count": int((brief.get("plan") or {}).get("change_count") or 0),
                "available_cards": demo["available_cards"],
            },
            "governance": _gov(brief),
            "risk": risks,
            "checklist": checklist,
            "demo": demo,
        })
    return {
        "schema": EXPORT_SCHEMA,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "groups": out_groups,
    }


def format_export_json(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _e(v) -> str:
    return html.escape(str(v if v is not None else ""), quote=True)


def render_export_html(data: dict) -> str:
    groups = data.get("groups") or []
    parts = []
    for g in groups:
        gov = g.get("governance") or {}
        contract = gov.get("contract") or {}
        contract_txt = (
            f"合同 {contract.get('contract_no') or '—'}（客户 "
            f"{contract.get('customer') or '—'}，{contract.get('status') or '—'}，"
            f"至 {contract.get('end') or '—'}）" if contract else "无合同台账")
        tenants = gov.get("tenants") or []
        tenant_txt = ", ".join(
            f"{t.get('tenant') or '?'}（{t.get('name') or '—'}）" for t in tenants
        ) or "未分配租户"
        attest = gov.get("attest") or {}
        attest_txt = (f"凭证 {attest.get('count', 0)} 条" if attest.get("exists")
                      else "无凭证记录")
        risk_rows = "".join(
            f"<li>{_e(i.get('code'))}：{_e(i.get('detail'))}</li>"
            for i in (g.get("risk") or []))
        if not risk_rows:
            risk_rows = "<li>无风险项</li>"
        check_rows = "".join(
            f"<li class=\"{_e(i.get('level'))}\">[{_e(i.get('level'))}] "
            f"{_e(i.get('key'))}：{_e(i.get('label'))}（{_e(i.get('detail'))}）</li>"
            for i in (g.get("checklist") or []))
        demo = g.get("demo") or {}
        demo_cards = ", ".join(str(x) for x in (demo.get("available_cards") or [])) or "无"
        pending = ", ".join(str(x) for x in (demo.get("pending_demo") or [])) or "无"
        cards = (g.get("brief") or {}).get("cards") or {}
        parts.append(f"""
  <section class="group">
    <h2>FDE 组：{_e(g.get('series'))}</h2>
    <p class="meta">状态：{_e(g.get('status') or '—')} ｜ 签字人：{_e(g.get('signer') or '—')}</p>
    <p>客户原始诉求：{_e((g.get('brief') or {}).get('request') or '—')}</p>
    <table>
      <tr><th>卡统计</th><td>总 {_e(cards.get('total', 0))} / done {_e(cards.get('done', 0))} / running {_e(cards.get('running', 0))} / blocked {_e(cards.get('blocked', 0))}</td></tr>
      <tr><th>合同</th><td>{_e(contract_txt)}</td></tr>
      <tr><th>租户</th><td>{_e(tenant_txt)}</td></tr>
      <tr><th>外部凭证</th><td>{_e(attest_txt)}</td></tr>
    </table>
    <h3>风险清单</h3>
    <ul>{risk_rows}</ul>
    <h3>交付前检查清单</h3>
    <ul>{check_rows}</ul>
    <h3>演示索引入口</h3>
    <p>可用 demo 卡：{_e(demo_cards)} ｜ 待补 demo_ref：{_e(pending)}</p>
  </section>""")
    if not parts:
        parts.append('<p class="empty">（无正式 Discovery 文档组）</p>')
    body = "".join(parts)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FDE 离线交付门户</title>
<style>
body {{ font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
       margin: 24px auto; max-width: 960px; color: #1f2328; line-height: 1.6; }}
h1 {{ font-size: 24px; }} h2 {{ font-size: 20px; border-bottom: 1px solid #d0d7de; }}
.meta {{ color: #57606a; }}
.group {{ margin-bottom: 32px; }}
table {{ border-collapse: collapse; width: 100%; margin: 8px 0; }}
th, td {{ border: 1px solid #d0d7de; padding: 6px 10px; text-align: left; vertical-align: top; }}
th {{ background: #f6f8fa; width: 120px; }}
li.fail {{ color: #cf222e; }} li.warn {{ color: #9a6700; }} li.pass {{ color: #1a7f37; }}
.empty {{ color: #57606a; }}
</style>
</head>
<body>
<h1>FDE 离线交付门户</h1>
<p class="meta">生成时间：{_e(data.get('generated_at'))} ｜ 格式：{_e(data.get('schema'))}</p>
{body}
</body>
</html>
"""


def format_export_text(data: dict) -> str:
    groups = data.get("groups") or []
    if not groups:
        return "FDE 离线门户（fde.export/v1）：无正式 Discovery 文档组\n"
    lines = [f"FDE 离线门户（{data.get('schema')}，生成于 {data.get('generated_at')}）"]
    for g in groups:
        lines.append(f"- {g.get('series')}：状态={g.get('status') or '—'}，"
                     f"风险 {len(g.get('risk') or [])} 项，"
                     f"检查 {len(g.get('checklist') or [])} 项")
    return "\n".join(lines) + "\n"
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多租户模型 tenants/<tenant>.json（T-1419，fde.tenant/v1）。

纯标准库。对外入口：
    TenantError
    TENANT_SCHEMA / TENANT_STATUSES
    load_tenants(root) -> list[dict]
    load_tenant(root, tenant) -> dict
    validate_tenant_data(data, tenant=None) -> list[str]
    validate_tenant_file(path) -> list[dict]
    tenancy_issues(root) -> list[dict]   # {level, code, message}
    new_tenant(root, tenant, name, series) -> str
    format_list(rows) / format_show(detail) / format_check(issues)
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

TENANT_SCHEMA = "fde.tenant/v1"
TENANT_STATUSES = ("active", "disabled")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class TenantError(ValueError):
    """多租户档案不合法、已存在或读不到。"""


def check_slug(value, label="tenant") -> str:
    s = str(value or "").strip()
    if not _SLUG_RE.match(s):
        raise TenantError(
            f"非法 {label} slug {s!r}：须为 1~32 位小写字母/数字/连字符")
    return s


def load_tenants(root) -> list:
    """读取 tenants/*.json 中所有可解析为 JSON 对象的档案（按文件名排序）。"""
    tdir = Path(root) / "tenants"
    if not tdir.is_dir():
        return []
    out = []
    for p in sorted(tdir.glob("*.json")):
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def load_tenant(root, tenant) -> dict:
    name = check_slug(tenant)
    p = Path(root) / "tenants" / f"{name}.json"
    if not p.is_file():
        raise TenantError(f"没有租户档案：tenants/{name}.json")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TenantError(
            f"租户档案 tenants/{name}.json 读不到或不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise TenantError(f"租户档案 tenants/{name}.json 不是 JSON 对象")
    return data


def validate_tenant_data(data, tenant=None) -> list:
    """校验租户档案对象，返回错误消息列表（空列表=合法）。"""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["租户档案不是 JSON 对象"]
    schema = str(data.get("schema") or "")
    if schema != TENANT_SCHEMA:
        errors.append(f"schema={schema!r} 应为 {TENANT_SCHEMA}")
    tname = str(data.get("tenant") or "")
    if not _SLUG_RE.match(tname):
        errors.append(f"tenant={tname!r} 非法 slug")
    if tenant is not None and tname != tenant:
        errors.append(f"tenant={tname!r} 与文件名 {tenant!r} 不一致")
    name = str(data.get("name") or "").strip()
    if not name:
        errors.append("name 不能为空")
    series = data.get("series")
    if not isinstance(series, list) or not series:
        errors.append("series 不能为空列表")
    else:
        seen = set()
        for item in series:
            s = str(item or "")
            if not _SLUG_RE.match(s):
                errors.append(f"series={item!r} 非法 slug")
            if s in seen:
                errors.append(f"series 重复：{s!r}")
            seen.add(s)
    status = str(data.get("status") or "")
    if status not in TENANT_STATUSES:
        errors.append(
            f"status={status!r} 非法：只能是 " + " / ".join(TENANT_STATUSES))
    return errors


def validate_tenant_file(path) -> list:
    p = Path(path)
    tenant = p.stem
    if not _SLUG_RE.match(tenant):
        return [{"level": "ERROR", "code": "tenant_invalid",
                 "message": f"租户档案文件名非法（租户须为 slug）：{p.name}"}]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [{"level": "ERROR", "code": "tenant_invalid",
                 "message": f"租户档案 {p.name} 读不到或不是合法 JSON：{exc}"}]
    errs = validate_tenant_data(data, tenant)
    return [{"level": "ERROR", "code": "tenant_invalid",
             "message": f"租户档案 {p.name} 非法：{err}"} for err in errs]


def tenancy_issues(root) -> list:
    """扫描 tenants/*.json：tenant_invalid + 同一 series 多租户声明 tenant_conflict。"""
    tdir = Path(root) / "tenants"
    if not tdir.is_dir():
        return []
    issues: list[dict] = []
    series_owners: dict[str, list] = {}
    for p in sorted(tdir.glob("*.json")):
        if not p.is_file():
            continue
        tenant = p.stem
        issues.extend(validate_tenant_file(p))
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        owner = str(data.get("tenant") or tenant)
        series = data.get("series")
        if isinstance(series, list):
            for s in sorted({str(x or "") for x in series if str(x or "")}):
                series_owners.setdefault(s, []).append(owner)
    for s in sorted(series_owners):
        owners = series_owners[s]
        if len(owners) > 1:
            issues.append({
                "level": "ERROR", "code": "tenant_conflict",
                "message": f"series {s} 被多个租户声明：{'、'.join(owners)}",
            })
    return issues


# --------------------------------------------------------------------------- #
# 租户一致性体检（T-1494，fde.tenant.audit/v1）
# --------------------------------------------------------------------------- #
TENANT_AUDIT_SCHEMA = "fde.tenant.audit/v1"


def audit_tenants(root) -> dict:
    """扫描 tenants/*.json 与 discovery/*.md，检出四类一致性问题（只读）。"""
    root_p = Path(root)
    issues: list[dict] = []

    disc_dir = root_p / "discovery"
    groups: set = set()
    if disc_dir.is_dir():
        for dp in sorted(disc_dir.glob("*.md")):
            if dp.name.startswith("_"):
                continue
            groups.add(dp.name[:-3])

    tdir = root_p / "tenants"
    tenants: list = []
    if tdir.is_dir():
        for tp in sorted(tdir.glob("*.json")):
            if not tp.is_file():
                continue
            try:
                data = json.loads(tp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                tenants.append((tp.stem, data))

    if not tenants:
        return {"schema": TENANT_AUDIT_SCHEMA, "ok": True, "issues": []}

    owners: dict = {}
    for tname, data in tenants:
        tenant = str(data.get("tenant") or tname)
        raw_series = data.get("series")
        series_list = raw_series if isinstance(raw_series, list) else []
        cleaned = [str(x).strip() for x in series_list if str(x or "").strip()]
        if not cleaned:
            issues.append({
                "type": "empty_tenant", "tenant": tenant, "series": "",
                "detail": f"租户 {tenant} 没有任何 series 声明"})
            continue
        for s in sorted(set(cleaned)):
            owners.setdefault(s, []).append(tenant)
            if s not in groups:
                issues.append({
                    "type": "unknown_series", "tenant": tenant, "series": s,
                    "detail": f"租户 {tenant} 引用了不存在的 Discovery 组 {s}"})

    for s in sorted(owners):
        ts = sorted(set(owners[s]))
        if len(ts) > 1:
            issues.append({
                "type": "multi_tenant_conflict", "tenant": ",".join(ts),
                "series": s,
                "detail": f"series {s} 同时出现在多个租户：{'、'.join(ts)}"})

    claimed = set(owners)
    for g in sorted(groups):
        if g not in claimed:
            issues.append({
                "type": "orphan_series", "tenant": "", "series": g,
                "detail": f"Discovery 组 {g} 未被任何租户认领"})

    return {"schema": TENANT_AUDIT_SCHEMA, "ok": not issues, "issues": issues}


def format_audit(result: dict) -> str:
    issues = result.get("issues") or []
    if not issues:
        return "租户一致性体检通过（0 问题）"
    lines = [f"租户一致性体检未通过（{len(issues)} 个问题）："]
    for i in issues:
        lines.append(
            f"- [{i.get('type')}] tenant={i.get('tenant') or '—'} "
            f"series={i.get('series') or '—'}：{i.get('detail')}")
    return "\n".join(lines)


def _write_tenant(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def new_tenant(root, tenant, name, series, status="active") -> str:
    """新建租户档案（已存在报错不覆盖）；series 去重保序。返回相对协调仓路径。"""
    tname = check_slug(tenant)
    root_p = Path(root)
    path = root_p / "tenants" / f"{tname}.json"
    if path.exists():
        raise TenantError(f"租户档案已存在：tenants/{tname}.json（不覆盖）")
    raw_series = series if isinstance(series, (list, tuple)) else [series]
    deduped = []
    for item in raw_series:
        s = str(item or "").strip()
        if s and s not in deduped:
            deduped.append(s)
    data = {
        "schema": TENANT_SCHEMA,
        "tenant": tname,
        "name": str(name or "").strip(),
        "series": deduped,
        "status": str(status or "active").strip(),
        "history": [
            {"at": _now_iso(), "action": "create", "series": list(deduped)},
        ],
    }
    errs = validate_tenant_data(data, tname)
    if errs:
        raise TenantError("租户档案字段非法：" + "；".join(errs))
    _write_tenant(path, data)
    return f"tenants/{tname}.json"


# --------------------------------------------------------------------------- #
# 租户维护（T-1453）：assign / remove + 按租户卡数概要
# --------------------------------------------------------------------------- #
def _clean_series_args(series_list) -> list:
    if isinstance(series_list, str):
        series_list = [series_list]
    raw = [str(x or "").strip() for x in (series_list or [])]
    raw = [x for x in raw if x]
    if not raw:
        raise TenantError("至少给出一个 series")
    out = []
    for item in raw:
        s = check_slug(item, "series")
        if s not in out:
            out.append(s)
    return out


def _other_series_owners(root_p: Path, tname: str) -> dict:
    """其它租户档案声明的 series → 所属租户列表（跳过坏文件与自身）。"""
    owners: dict = {}
    tdir = root_p / "tenants"
    if not tdir.is_dir():
        return owners
    for p in sorted(tdir.glob("*.json")):
        if not p.is_file() or p.stem == tname:
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        owner = str(data.get("tenant") or p.stem)
        if owner == tname:
            continue
        series = data.get("series")
        if not isinstance(series, list):
            continue
        for x in series:
            sx = str(x or "").strip()
            if not sx:
                continue
            owners.setdefault(sx, [])
            if owner not in owners[sx]:
                owners[sx].append(owner)
    return owners


def _load_valid_tenant(root_p: Path, tname: str) -> tuple:
    path = root_p / "tenants" / f"{tname}.json"
    data = load_tenant(root_p, tname)
    errs = validate_tenant_data(data, tname)
    if errs:
        raise TenantError("租户档案字段非法：" + "；".join(errs))
    return path, data


def assign_series(root, tenant, series_list) -> dict:
    """给租户增补 series（T-1453）。

    任一所给 series 已归属其它租户 → 整体报 tenant_conflict 且不改文件；
    已在本租户的跳过（幂等）；有变化才写盘。
    """
    tname = check_slug(tenant)
    root_p = Path(root)
    path, data = _load_valid_tenant(root_p, tname)
    wanted = _clean_series_args(series_list)
    owners = _other_series_owners(root_p, tname)
    conflicts = [s for s in wanted if s in owners]
    if conflicts:
        detail = "；".join(
            f"series {s} 已归属租户 {'、'.join(owners[s])}" for s in conflicts)
        raise TenantError(f"tenant_conflict：{detail}")
    existing = [str(x) for x in (data.get("series") or [])]
    added = [s for s in wanted if s not in existing]
    skipped = [s for s in wanted if s in existing]
    if added:
        updated = dict(data)
        updated["series"] = existing + added
        hist = list(data.get("history")) if isinstance(data.get("history"), list) else []
        hist.append({"at": _now_iso(), "action": "assign", "series": list(added)})
        updated["history"] = hist
        errs = validate_tenant_data(updated, tname)
        if errs:
            raise TenantError("更新后租户档案字段非法：" + "；".join(errs))
        _write_tenant(path, updated)
    return {
        "tenant": tname, "added": added, "skipped": skipped,
        "changed": bool(added),
        "series": existing + added,
        "path": f"tenants/{tname}.json",
    }


def remove_series(root, tenant, series_list) -> dict:
    """从租户移除 series（T-1453）。

    不在该租户的 series 跳过并回显；若移除会把 series 删空则整体报错拒绝
    （保持 fde.tenant/v1 的非空约束），不改文件。
    """
    tname = check_slug(tenant)
    root_p = Path(root)
    path, data = _load_valid_tenant(root_p, tname)
    wanted = _clean_series_args(series_list)
    existing = [str(x) for x in (data.get("series") or [])]
    removed = [s for s in wanted if s in existing]
    skipped = [s for s in wanted if s not in existing]
    remaining = [s for s in existing if s not in set(removed)]
    if removed and not remaining:
        raise TenantError(
            f"不能移除租户 {tname} 的全部 series（删除后 series 为空，"
            "保持非空约束）；请保留至少一个 series，或改用其它归属方案")
    if removed:
        updated = dict(data)
        updated["series"] = remaining
        hist = list(data.get("history")) if isinstance(data.get("history"), list) else []
        hist.append({"at": _now_iso(), "action": "remove", "series": list(removed)})
        updated["history"] = hist
        errs = validate_tenant_data(updated, tname)
        if errs:
            raise TenantError("更新后租户档案字段非法：" + "；".join(errs))
        _write_tenant(path, updated)
    return {
        "tenant": tname, "removed": removed, "skipped": skipped,
        "changed": bool(removed),
        "series": remaining,
        "path": f"tenants/{tname}.json",
    }


def _iter_task_files(root_p: Path) -> list:
    tasks_dir = root_p / "tasks"
    if not tasks_dir.is_dir():
        return []
    out = []
    for p in sorted(tasks_dir.rglob("*.md")):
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


def _card_series(card_text: str) -> str:
    """从任务卡 frontmatter 取 series（缺省空串）。"""
    lines = str(card_text or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" not in line or line.lstrip().startswith("#"):
            continue
        key, val = line.split(":", 1)
        if key.strip() != "series":
            continue
        v = val.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        return v.strip()
    return ""


def tenant_card_counts(root, tenant_detail) -> dict:
    """该租户各 series 的卡数概要（只读；tasks/**/*.md 跳过 archive）。"""
    root_p = Path(root)
    series_list = [str(x) for x in ((tenant_detail or {}).get("series") or [])]
    counts: dict = {s: 0 for s in series_list}
    for p in _iter_task_files(root_p):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        s = _card_series(text)
        if s in counts:
            counts[s] += 1
    rows = [{"series": s, "cards": counts.get(s, 0)} for s in series_list]
    return {"series": rows, "total": sum(counts.values())}


def format_tenant_counts(counts: dict) -> str:
    rows = (counts or {}).get("series") or []
    if not rows:
        return "各 series 卡数：无"
    parts = [f"{r['series']}={r['cards']}" for r in rows]
    return f"各 series 卡数：{'、'.join(parts)}（合计 {(counts or {}).get('total', 0)} 张）"


def format_list(rows: list) -> str:
    if not rows:
        return "（tenants/ 下没有租户档案）"
    lines = ["租户\t显示名\t状态\tseries"]
    for r in rows:
        lines.append("\t".join([
            str(r.get("tenant") or "—"),
            str(r.get("name") or "—"),
            str(r.get("status") or "—"),
            ",".join(str(x) for x in (r.get("series") or [])),
        ]))
    return "\n".join(lines)


def format_show(detail: dict) -> str:
    lines = [
        f"租户：{detail.get('tenant') or '—'}（{detail.get('schema') or '—'}）",
        f"显示名：{detail.get('name') or '—'}",
        f"状态：{detail.get('status') or '—'}",
        f"series：{','.join(str(x) for x in (detail.get('series') or [])) or '—'}",
    ]
    return "\n".join(lines)


def format_check(issues: list) -> str:
    if not issues:
        return "多租户检查通过（0 问题）"
    lines = [f"多租户检查未通过（{len(issues)} 个问题）："]
    for i in issues:
        lines.append(f"{i.get('level')} [{i.get('code')}] {i.get('message')}")
    return "\n".join(lines)
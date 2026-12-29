#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FDE（Forward Deployed Engineer）字段与 Discovery 文档解析（T-1377）。

唯一真源：卡面 FDE 字段的判定、Discovery 签字门禁口径、Discovery 机读行解析。
只用标准库，与 ``hive_series.py`` 同风格；不新增卡片类型，只在现有任务卡上
增加可选字段，老卡（没有任何 FDE 字段）零迁移。

对外入口：

    FDE_FIELDS / DISCOVERY_STATUSES / STATUS_CN_TO_ENUM / STATUS_ENUM_CN_LABEL
    is_fde_card(card) -> bool
    discovery_ok(card) -> bool
    fde_block_reason(card) -> str
    fde_row_fields(card) -> dict          # status / task list 行附加字段
    parse_discovery_doc(text) -> dict
    validate_discovery_ref(value) -> str
    build_new_card_fde_fields(...) -> dict
"""

from __future__ import annotations

import hashlib
import json
import re

# 卡面可选的 4 个 FDE 字段（字段名 / 枚举 / 文案是跨仓契约，不许改）。
FDE_FIELDS = ("discovery_ref", "discovery_status", "business_outcome", "demo_ref")

DISCOVERY_STATUSES = ("unreferenced", "pending", "signed", "expired")

# 中文标签（卡面/看板展示用）。
STATUS_ENUM_CN_LABEL = {
    "unreferenced": "未引用",
    "pending": "待验证",
    "signed": "已签字",
    "expired": "已过期",
}

# Discovery 文档机读行「当前状态」中文 → 英文枚举。
STATUS_CN_TO_ENUM = {
    "待访谈": "pending",
    "假设待验证": "pending",
    "已签字": "signed",
    "已转 Build": "signed",
    "已转Build": "signed",
    "未引用": "unreferenced",
    "已过期": "expired",
}

# FDE 卡未签字时的固定阻塞原因（跨仓契约，不许改文案）。
BLOCK_REASON = "等待 Discovery 签字"

# discovery_ref 只允许相对路径形状 discovery/<名>.md，可带 #锚点。
_DISCOVERY_REF_RE = re.compile(
    r"^discovery/[^/\\:*?\"<>|\s]+\.md(?:#[^\s/#]+)?$")


class FdeError(ValueError):
    """FDE 字段 / 路径 / 枚举不合法。"""


def status_to_enum(value) -> str:
    """把中文状态或英文枚举归一成枚举；不认识返回空串（不抛异常）。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low in DISCOVERY_STATUSES:
        return low
    compact = raw.replace(" ", "")
    for cn, enum in STATUS_CN_TO_ENUM.items():
        if raw == cn or compact == cn.replace(" ", ""):
            return enum
    return ""


def is_fde_card(card) -> bool:
    """FDE 卡：卡面任一 FDE 字段非空。老卡（一个都没有）返回 False。"""
    card = card or {}
    return any(str(card.get(k) or "").strip() for k in FDE_FIELDS)


def discovery_ok(card) -> bool:
    """放行条件：discovery_ref 非空 且 discovery_status == signed。"""
    card = card or {}
    ref = str(card.get("discovery_ref") or "").strip()
    status = str(card.get("discovery_status") or "").strip().lower()
    return bool(ref) and status == "signed"


def fde_block_reason(card) -> str:
    """FDE 卡未放行时的固定阻塞原因；非 FDE 卡或已签字返回空串。"""
    if not is_fde_card(card):
        return ""
    return "" if discovery_ok(card) else BLOCK_REASON


def fde_row_fields(card) -> dict:
    """status / task list 状态行附加字段。

    非 FDE 卡**一个键都不加**（保持老输出形状）。FDE 卡只写有值的 4 字段，
    并附带计算字段 discovery_ok / blocked_reason。
    """
    card = card or {}
    if not is_fde_card(card):
        return {}
    out: dict = {}
    for key in FDE_FIELDS:
        val = str(card.get(key) or "").strip()
        if val:
            out[key] = val
    out["discovery_ok"] = discovery_ok(card)
    out["blocked_reason"] = fde_block_reason(card)
    return out


_MACHINE_LINE_RE = re.compile(
    r"^\s*>\s*(当前状态|关联任务组|业务负责人签字)\s*[：:]\s*(.*?)\s*$")


def parse_discovery_doc(text) -> dict:
    """解析 Discovery 文档的三行机读行。

    返回 ``{"status_raw", "status", "series", "signer"}``；
    缺行如实为空串，不抛异常。中文状态映射到枚举（不认识的原样留在
    status_raw，status 为空串）。
    """
    out = {"status_raw": "", "status": "", "series": "", "signer": ""}
    raw = str(text or "")
    for line in raw.splitlines():
        m = _MACHINE_LINE_RE.match(line)
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        if key == "当前状态" and not out["status_raw"]:
            out["status_raw"] = value
            out["status"] = status_to_enum(value)
        elif key == "关联任务组" and not out["series"]:
            out["series"] = value
        elif key == "业务负责人签字" and not out["signer"]:
            out["signer"] = value
    return out


def validate_discovery_ref(value) -> str:
    """校验并归一化 discovery_ref：只允许 ``discovery/<名>.md[#锚点]``。"""
    s = str(value or "").strip()
    if not s:
        raise FdeError("discovery_ref 不能为空")
    if "\\" in s:
        raise FdeError(
            f"非法 discovery_ref {s!r}：必须是相对路径 discovery/<名>.md（可带 #锚点），"
            "不允许反斜杠/绝对路径/盘符/..")
    if s.startswith("/") or re.match(r"^[A-Za-z]:", s):
        raise FdeError(
            f"非法 discovery_ref {s!r}：必须是相对路径 discovery/<名>.md（可带 #锚点），"
            "不允许绝对路径或盘符")
    path_part = s.split("#", 1)[0]
    if "\\" in s:
        raise FdeError(
            f"非法 discovery_ref {s!r}：必须是相对路径 discovery/<名>.md（可带 #锚点），"
            "不允许 ..")
    if not _DISCOVERY_REF_RE.match(s):
        raise FdeError(
            f"非法 discovery_ref {s!r}：只允许相对路径形状 discovery/<名>.md"
            "（可带 #锚点），如 discovery/internal-light.md#signed")
    return s


_DEMO_SERIES_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def validate_demo_ref(value) -> str:
    """校验 --demo-ref 形状：http(s) URL 或仓库内相对路径（不查存在性）。"""
    s = str(value or "").strip()
    if not s:
        raise FdeError("demo_ref 不能为空")
    if any(ch.isspace() for ch in s):
        raise FdeError(f"非法 demo_ref {s!r}：不能包含空白")
    if "\\" in s:
        raise FdeError(f"非法 demo_ref {s!r}：不允许反斜杠")
    if ".." in s:
        raise FdeError(f"非法 demo_ref {s!r}：不允许 ..")
    low = s.lower()
    if low.startswith("javascript:"):
        raise FdeError(f"非法 demo_ref {s!r}：不允许 javascript:")
    if re.match(r"^[A-Za-z]:", s):
        raise FdeError(f"非法 demo_ref {s!r}：不允许盘符")
    if re.match(r"^https?://", s, re.I):
        if not re.match(r"^https?://[^/\s]+", s, re.I):
            raise FdeError(f"非法 demo_ref {s!r}：URL 缺少主机")
        return s
    if s.startswith("/") or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", s):
        raise FdeError(
            f"非法 demo_ref {s!r}：只允许 http(s):// URL 或仓库内相对路径")
    return s


def build_card_fde_from_discovery(hive_dir, group, business_outcome=None,
                                  discovery_ref=None, discovery_status=None,
                                  demo_ref=None, series=None) -> dict:
    """按已存在的 Discovery 文档推导 task new 的 FDE 字段（T-1390）。"""
    from pathlib import Path as _Path
    g = str(group or "").strip()
    if not _DEMO_SERIES_SLUG_RE.match(g):
        raise FdeError(f"非法 --from-discovery 组名 {group!r}")
    explicit_series = str(series or "").strip()
    if explicit_series and explicit_series != g:
        raise FdeError(
            f"--series={explicit_series} 与 --from-discovery={g} 冲突")
    doc_path = _Path(hive_dir) / "discovery" / f"{g}.md"
    if not doc_path.is_file():
        raise FdeError(f"没有 Discovery 文档：discovery/{g}.md，无法 --from-discovery")
    try:
        text = doc_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise FdeError(f"Discovery 文档读不到：discovery/{g}.md（{exc}）") from exc
    doc = parse_discovery_doc(text)
    if not doc.get("status"):
        raise FdeError(
            f"Discovery 文档 discovery/{g}.md 缺少可识别的「当前状态」机读行")
    doc_series = str(doc.get("series") or "").strip()
    if not doc_series:
        raise FdeError(
            f"Discovery 文档 discovery/{g}.md 缺少「关联任务组」机读行")
    if doc_series != g:
        raise FdeError(
            f"Discovery 文档 discovery/{g}.md 的关联任务组={doc_series}，"
            f"与 --from-discovery={g} 不一致")
    signed = doc.get("status") == "signed"
    derived_ref = f"discovery/{g}.md#signed" if signed else f"discovery/{g}.md"
    derived_status = "signed" if signed else "pending"
    if str(discovery_ref or "").strip():
        given_ref = validate_discovery_ref(discovery_ref)
        if given_ref != derived_ref:
            raise FdeError(
                f"--discovery-ref={given_ref} 与 --from-discovery 推导值 "
                f"{derived_ref} 冲突")
    if str(discovery_status or "").strip():
        given_status = str(discovery_status).strip().lower()
        if given_status not in DISCOVERY_STATUSES:
            raise FdeError(
                f"非法 --discovery-status {discovery_status!r}：合法值只能是 "
                + " / ".join(DISCOVERY_STATUSES))
        if given_status != derived_status:
            raise FdeError(
                f"--discovery-status={given_status} 与 --from-discovery 推导值 "
                f"{derived_status} 冲突")
    outcome = str(business_outcome or "").strip()
    if not outcome:
        raise FdeError(
            "--from-discovery 模式必须提供 --business-outcome（业务视图要求）")
    out = {
        "series": g,
        "discovery_ref": derived_ref,
        "discovery_status": derived_status,
        "business_outcome": outcome,
    }
    demo = str(demo_ref or "").strip()
    if demo:
        out["demo_ref"] = validate_demo_ref(demo)
    return out


def build_new_card_fde_fields(discovery_ref=None, discovery_status=None,
                              business_outcome=None, demo_ref=None) -> dict:
    """``hive task new`` 的 FDE 字段构造（集中校验规则）。

    - 只返回显式提供且非空的字段；全空返回 ``{}``（老卡形态）。
    - 只给 discovery_ref 未给状态 → 自动写 ``discovery_status: pending``。
    - ``--discovery-status signed`` 但无 discovery_ref → 报错拒绝。
    - 枚举非法 → 报错并列出合法值。
    - discovery_ref 非法路径 → 报错拒绝。
    """
    ref = str(discovery_ref or "").strip()
    status = str(discovery_status or "").strip().lower()
    outcome = str(business_outcome or "").strip()
    demo = str(demo_ref or "").strip()

    if status and status not in DISCOVERY_STATUSES:
        raise FdeError(
            f"非法 --discovery-status {discovery_status!r}：合法值只能是 "
            + " / ".join(DISCOVERY_STATUSES))
    if ref:
        ref = validate_discovery_ref(ref)
    if status == "signed" and not ref:
        raise FdeError(
            "--discovery-status signed 必须同时提供 --discovery-ref（已签字必须指向 "
            "discovery/<名>.md）")
    if ref and not status:
        status = "pending"

    out: dict = {}
    if ref:
        out["discovery_ref"] = ref
    if status:
        out["discovery_status"] = status
    if outcome:
        out["business_outcome"] = outcome
    if demo:
        out["demo_ref"] = validate_demo_ref(demo)
    return out

# --------------------------------------------------------------------------- #
# 签字哈希链（T-1387，fde.sign/v1）
# --------------------------------------------------------------------------- #
def doc_sha256(path) -> str:
    """Discovery 文档文件字节的 sha256 hex（LF 行尾口径由调用方保证）。"""
    from pathlib import Path as _Path
    return hashlib.sha256(_Path(path).read_bytes()).hexdigest()


def sign_event_hash(event) -> str:
    """按 fde.sign/v1 公式算事件哈希（忽略 hash 键）。"""
    clean = {k: v for k, v in (event or {}).items() if k != "hash"}
    payload = json.dumps(clean, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def verify_sign_chain(record) -> dict:
    """校验 fde.sign/v1 签字记录：events 非空 / hash 重算一致 / prev_hash 连续。"""
    errors: list[str] = []
    if not isinstance(record, dict):
        return {"ok": False, "errors": ["签字记录不是 JSON 对象"],
                "latest": {}, "count": 0}
    events = record.get("events")
    if not isinstance(events, list) or not events:
        return {"ok": False, "errors": ["签字记录 events 为空"],
                "latest": {}, "count": len(events) if isinstance(events, list) else 0}
    prev_hash = ""
    latest: dict = {}
    for idx, ev in enumerate(events, 1):
        if not isinstance(ev, dict):
            errors.append(f"第 {idx} 条事件不是对象")
            prev_hash = ""
            continue
        action = str(ev.get("action") or "")
        if action not in ("sign", "expire", "renew"):
            errors.append(f"第 {idx} 条 action 非法：{action!r}")
        if "seq" in ev:
            try:
                seq = int(ev.get("seq"))
                if seq != idx:
                    errors.append(f"第 {idx} 条 seq={ev.get('seq')!r} 应为 {idx}")
            except (TypeError, ValueError):
                errors.append(f"第 {idx} 条 seq 非整数：{ev.get('seq')!r}")
        stored = str(ev.get("hash") or "")
        calc = sign_event_hash(ev)
        if stored != calc:
            errors.append(f"第 {idx} 条 hash 重算不一致")
        got_prev = str(ev.get("prev_hash") or "")
        if idx == 1:
            if got_prev != "":
                errors.append("第 1 条 prev_hash 应为空")
        elif got_prev != prev_hash:
            errors.append(f"第 {idx} 条 prev_hash 与上一条 hash 不连续")
        prev_hash = stored
        latest = dict(ev)
    return {"ok": not errors, "errors": errors, "latest": latest,
            "count": len(events)}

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
import hmac
import json
import re
from datetime import datetime
from pathlib import Path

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
# 交付包旁路签名（T-1549，fde.bundle.sig/v1，HMAC-SHA256）
# --------------------------------------------------------------------------- #
BUNDLE_SIG_SCHEMA = "fde.bundle.sig/v1"
BUNDLE_SIG_ALGORITHM = "HMAC-SHA256"


class BundleSigError(FdeError):
    """交付包签名/验签输入不合法（压缩包 / 签名 / key 文件缺失或非法）。"""


def bundle_sig_path(zip_path) -> Path:
    """旁路签名文件路径：<zip>.sig.json（与 zip 同目录）。"""
    zp = Path(str(zip_path))
    return zp.with_name(zp.name + ".sig.json")


def _bundle_read_key(key_file, root=None) -> bytes:
    """读 HMAC key 字节（相对路径按 root 解析）；报错不回显任何 key 内容。"""
    raw = str(key_file or "").strip()
    if not raw:
        raise BundleSigError("--key-file 不能为空：请给出 HMAC key 文件路径")
    p = Path(raw).expanduser()
    if not p.is_absolute():
        base = Path(root).expanduser() if root else Path(".")
        p = base / p
    if not p.is_file():
        raise BundleSigError(f"key 文件不存在：{raw}")
    try:
        data = p.read_bytes()
    except OSError as exc:
        raise BundleSigError(f"key 文件读不到：{raw}（{exc}）") from exc
    if not data or not data.strip():
        raise BundleSigError(f"key 文件为空：{raw}")
    return data


def bundle_sig_canonical(zip_sha256, at) -> bytes:
    """fde.bundle.sig/v1 的规范化待签字节：schema + zip_sha256 + at。"""
    payload = {
        "schema": BUNDLE_SIG_SCHEMA,
        "zip_sha256": str(zip_sha256 or ""),
        "at": str(at or ""),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def bundle_sig_mac(key_bytes, zip_sha256, at) -> str:
    """HMAC-SHA256(key, canonical) 的小写 hex。"""
    return hmac.new(bytes(key_bytes), bundle_sig_canonical(zip_sha256, at),
                    hashlib.sha256).hexdigest()


def sign_bundle(zip_path, key_file, root=None, at=None) -> dict:
    """给交付包写旁路签名 <zip>.sig.json（T-1549）。

    签名内容：fde.bundle.sig/v1 {zip, zip_sha256, algorithm, at, mac}；
    mac = HMAC-SHA256(key, canonical(schema, zip_sha256, at))。
    只写旁路签名文件；密钥内容不落盘、不回显。
    """
    raw = str(zip_path or "").strip()
    if not raw:
        raise BundleSigError("缺少交付包路径 <zip>")
    zp = Path(raw).expanduser()
    if not zp.is_file():
        raise BundleSigError(f"压缩包不存在：{zp}")
    key_bytes = _bundle_read_key(key_file, root=root)
    try:
        zip_sha = hashlib.sha256(zp.read_bytes()).hexdigest()
    except OSError as exc:
        raise BundleSigError(f"读取压缩包失败：{exc}") from exc
    at_s = str(at or "").strip() or datetime.now().astimezone().isoformat(
        timespec="seconds")
    mac = bundle_sig_mac(key_bytes, zip_sha, at_s)
    sig = {
        "schema": BUNDLE_SIG_SCHEMA,
        "zip": zp.name,
        "zip_sha256": zip_sha,
        "algorithm": BUNDLE_SIG_ALGORITHM,
        "at": at_s,
        "mac": mac,
    }
    sig_path = bundle_sig_path(zp)
    try:
        sig_path.write_bytes(
            (json.dumps(sig, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except OSError as exc:
        raise BundleSigError(f"写入签名文件失败：{exc}") from exc
    return {
        "schema": BUNDLE_SIG_SCHEMA,
        "ok": True,
        "zip": str(zp),
        "sig": str(sig_path),
        "zip_sha256": zip_sha,
        "algorithm": BUNDLE_SIG_ALGORITHM,
        "at": at_s,
        "mac": mac,
    }


def format_bundle_sign(result: dict) -> str:
    return "\n".join([
        f"已签名交付包：{result.get('zip')}（{result.get('schema')}，"
        f"{result.get('algorithm')}）",
        f"签名文件：{result.get('sig')}",
        f"zip_sha256={result.get('zip_sha256')} at={result.get('at')} "
        f"mac={result.get('mac')}",
    ])


def verify_bundle_with_sig(zip_path, key_file=None, root=None) -> dict:
    """交付包校验（T-1549）：既有 manifest 校验 + 可选旁路签名校验。

    - 始终复用 hive_fde_bundle.verify_bundle 做 manifest 完整性校验（旧包兼容）；
    - 给了 --key-file 且存在 <zip>.sig.json 时校验签名（zip sha256 + HMAC mac），
      压缩包被替换或签名/mac 被篡改 → ok=False；
    - 无 --key-file 或缺 .sig.json（旧交付包）：只按 manifest 校验，不因签名失败。
    """
    import hive_fde_bundle
    raw = str(zip_path or "").strip()
    if not raw:
        raise BundleSigError("缺少交付包路径 <zip>")
    zp = Path(raw).expanduser()
    try:
        base = hive_fde_bundle.verify_bundle(zp)
    except hive_fde_bundle.BundleError as exc:
        raise BundleSigError(str(exc)) from exc
    result = dict(base)
    sig_path = bundle_sig_path(zp)
    key_given = key_file is not None and str(key_file).strip() != ""
    result["sig_present"] = sig_path.is_file()
    result["sig_checked"] = False
    result["sig_ok"] = None
    result["sig_reason"] = ""
    if key_given and sig_path.is_file():
        result["sig_checked"] = True
        key_bytes = _bundle_read_key(key_file, root=root)
        sig = None
        ok_sig = False
        reason = ""
        try:
            sig = json.loads(sig_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            reason = f"签名文件不可读或不是合法 JSON：{exc}"
        if reason:
            pass
        elif not isinstance(sig, dict):
            reason = "签名文件不是 JSON 对象"
        elif str(sig.get("schema") or "") != BUNDLE_SIG_SCHEMA:
            reason = f"签名文件 schema={sig.get('schema')!r} 应为 {BUNDLE_SIG_SCHEMA}"
        elif str(sig.get("algorithm") or BUNDLE_SIG_ALGORITHM) != BUNDLE_SIG_ALGORITHM:
            reason = f"签名算法 {sig.get('algorithm')!r} 不受支持"
        else:
            try:
                actual_sha = hashlib.sha256(zp.read_bytes()).hexdigest()
            except OSError as exc:
                actual_sha = ""
                reason = f"读取压缩包失败：{exc}"
            if not reason and str(sig.get("zip_sha256") or "") != actual_sha:
                reason = "zip sha256 与签名不一致（压缩包被替换或篡改）"
            elif not reason:
                try:
                    expected = bundle_sig_mac(key_bytes, actual_sha, sig.get("at"))
                    if hmac.compare_digest(expected, str(sig.get("mac") or "")):
                        ok_sig = True
                    else:
                        reason = "HMAC mac 校验未通过（签名被篡改或 key 不匹配）"
                except (TypeError, ValueError):
                    reason = "签名文件字段非法（at/mac 不可用）"
        result["sig_ok"] = bool(ok_sig)
        result["sig_reason"] = reason
        if isinstance(sig, dict):
            result["sig_at"] = str(sig.get("at") or "")
            result["sig_zip_sha256"] = str(sig.get("zip_sha256") or "")
        if not ok_sig:
            result["ok"] = False
    return result


def format_bundle_verify(result: dict) -> str:
    lines = [
        f"交付包校验：{'通过' if result.get('ok') else '未通过'}"
        f"（检查 {result.get('files', 0)} 个文件）",
    ]
    if result.get("missing"):
        lines.append("缺失：" + "、".join(result["missing"]))
    if result.get("mismatch"):
        lines.append("哈希/字节不符：" + "、".join(result["mismatch"]))
    if result.get("sig_checked"):
        sig_txt = "通过" if result.get("sig_ok") else "未通过"
        if not result.get("sig_ok") and result.get("sig_reason"):
            sig_txt += f"（{result.get('sig_reason')}）"
        lines.append(f"交付包签名校验：{sig_txt}")
    elif result.get("sig_present"):
        lines.append("交付包签名：存在（未指定 --key-file，未校验）")
    else:
        lines.append("交付包签名：无（按既有 manifest 校验）")
    return "\n".join(lines)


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

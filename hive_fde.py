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
import os
import re
import zipfile
from datetime import datetime, timezone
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
# fde_check 体检档位（T-1552）：--profile pilot|release 与显式开关取并集
# --------------------------------------------------------------------------- #
CHECK_PROFILES = {
    "pilot": {
        "strict": True,
        "require_demo": True,
    },
    "release": {
        "strict": True,
        "require_demo": True,
        "require_cosign": True,
        "require_attest": True,
        "require_contract": True,
        "max_sign_age_days": 30,
    },
}
_CHECK_PROFILE_FLAGS = ("strict", "require_demo", "require_cosign",
                        "require_attest", "require_contract", "require_tenant")


def resolve_check_profile(flags, profile=None) -> dict:
    """把 --profile 与显式开关合并成最终体检口径（并集；显式开关只增不减）。

    - pilot   ≡ --strict --require-demo；
    - release ≡ --strict --require-demo --require-cosign --require-attest
                --require-contract --max-sign-age-days 30；
    - 显式 --max-sign-age-days N 与 profile 的 30 取更严（min，且 >0）。
    非法 profile 抛 FdeError。
    """
    flags = flags or {}
    out = {k: bool(flags.get(k, False)) for k in _CHECK_PROFILE_FLAGS}
    max_age = int(flags.get("max_sign_age_days") or 0)
    p = str(profile or "").strip().lower()
    if p:
        if p not in CHECK_PROFILES:
            raise FdeError(
                f"非法 --profile {profile!r}：只能是 pilot / release")
        for k, v in CHECK_PROFILES[p].items():
            if k == "max_sign_age_days":
                v_i = int(v)
                max_age = v_i if max_age <= 0 else min(max_age, v_i)
            else:
                out[k] = bool(out.get(k) or v)
    out["max_sign_age_days"] = max_age
    out["profile"] = p or ""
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
# artifact 指针集成（T-1638）：bundle/backup 带上 hive.artifact/v1 指针
# --------------------------------------------------------------------------- #
ARTIFACT_SCHEMA = "hive.artifact/v1"
ARTIFACT_DIRNAME = "artifacts"
BUNDLE_MANIFEST_NAME = "manifest.json"

_ARTIFACT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,95}$")
_ARTIFACT_TASK_RE = re.compile(r"^T-\d{4,}$")
_ARTIFACT_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_ARTIFACT_KINDS = ("dataset", "model", "bundle")
_ARTIFACT_BACKENDS = ("local", "openi")
_ARTIFACT_STATES = ("local", "uploaded", "expired")


def _iso_parseable(value) -> bool:
    s = str(value or "").strip()
    if not s:
        return False
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        datetime.fromisoformat(s)
    except ValueError:
        return False
    return True


def artifact_pointer_errors(data) -> list:
    """校验 `hive.artifact/v1` 指针关键字段与 sha256 形状（空列表 = 合法）。"""
    if not isinstance(data, dict):
        return ["不是 JSON 对象"]
    errs = []
    if str(data.get("schema") or "") != ARTIFACT_SCHEMA:
        errs.append(f"schema={data.get('schema')!r}（应为 {ARTIFACT_SCHEMA}）")
    aid = data.get("id")
    if not isinstance(aid, str) or not _ARTIFACT_ID_RE.match(aid):
        errs.append(f"id={aid!r} 非法（小写 ASCII、不含空格/路径）")
    task = data.get("task")
    if not isinstance(task, str) or not _ARTIFACT_TASK_RE.match(task):
        errs.append(f"task={task!r} 非法（应形如 T-1631）")
    if data.get("kind") not in _ARTIFACT_KINDS:
        errs.append(f"kind={data.get('kind')!r} 非法（应为 {'/'.join(_ARTIFACT_KINDS)}）")
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        errs.append("name 缺失或为空")
    sha = data.get("sha256")
    if not isinstance(sha, str) or not _ARTIFACT_SHA_RE.match(sha):
        errs.append(f"sha256={sha!r} 不是 64 位小写十六进制")
    size = data.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        errs.append(f"size={size!r} 应为非负整数")
    if data.get("backend") not in _ARTIFACT_BACKENDS:
        errs.append(f"backend={data.get('backend')!r} 非法（应为 {'/'.join(_ARTIFACT_BACKENDS)}）")
    if data.get("state") not in _ARTIFACT_STATES:
        errs.append(f"state={data.get('state')!r} 非法（应为 {'/'.join(_ARTIFACT_STATES)}）")
    lp = data.get("local_path")
    if not isinstance(lp, str) or not lp.strip():
        errs.append("local_path 缺失或为空")
    if not _iso_parseable(data.get("created_at")):
        errs.append(f"created_at={data.get('created_at')!r} 不是合法 ISO 时间")
    return errs


def collect_artifact_pointers(root):
    """收集 artifacts/*.json 里的合法 `hive.artifact/v1` 指针。

    返回 (pointers, skipped)：pointers = {相对路径: bytes}（只收顶层 *.json 且通过
    schema 校验的指针；不读取 local_path 指向的二进制本体，也不打包二进制/远端数据）；
    skipped = 无法解析或 schema 非法的文件名列表。
    """
    root_p = Path(root).expanduser().resolve()
    d = root_p / ARTIFACT_DIRNAME
    pointers: dict = {}
    skipped: list = []
    if not d.is_dir():
        return pointers, skipped
    for p in sorted(d.glob("*.json")):
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            skipped.append(p.name)
            continue
        if artifact_pointer_errors(data):
            skipped.append(p.name)
            continue
        pointers[f"{ARTIFACT_DIRNAME}/{p.name}"] = p.read_bytes()
    return pointers, skipped


def augment_bundle_with_artifacts(zip_path, root) -> dict:
    """给已有交付包补打 artifacts/*.json 指针并更新 manifest 的 sha256/bytes。

    明确不打包二进制 / 远端数据；没有合法指针时不改写压缩包（向后兼容）。
    返回 {out, added:[...], artifacts:N, skipped:[...]}。
    """
    pointers, skipped = collect_artifact_pointers(root)
    zp = Path(str(zip_path or "")).expanduser()
    if not zp.is_file():
        raise FdeError(f"交付包不存在：{zp}")
    if not pointers:
        return {"out": str(zp), "added": [], "artifacts": 0, "skipped": skipped}
    try:
        with zipfile.ZipFile(zp, "r") as zf:
            items = {n: zf.read(n) for n in zf.namelist()}
    except (zipfile.BadZipFile, OSError) as exc:
        raise FdeError(f"读取交付包失败：{exc}") from exc
    if BUNDLE_MANIFEST_NAME not in items:
        raise FdeError(f"交付包缺 {BUNDLE_MANIFEST_NAME}，不是合法交付包")
    try:
        manifest = json.loads(items[BUNDLE_MANIFEST_NAME].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FdeError(f"{BUNDLE_MANIFEST_NAME} 不是合法 JSON：{exc}") from exc
    entries = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(entries, list):
        raise FdeError(f"{BUNDLE_MANIFEST_NAME} 缺 files 列表")
    by_path = {str(e.get("path") or ""): e for e in entries
               if isinstance(e, dict)}
    added = []
    for rel, data in sorted(pointers.items()):
        items[rel] = data
        by_path[rel] = {
            "path": rel,
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data),
        }
        added.append(rel)
    manifest["files"] = [by_path[k] for k in sorted(by_path)]
    manifest["artifact_pointers"] = sorted(pointers.keys())
    items[BUNDLE_MANIFEST_NAME] = (
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp = zp.with_name(zp.name + f".tmp.{os.getpid()}")
    try:
        with zipfile.ZipFile(tmp, "w",
                             compression=zipfile.ZIP_DEFLATED) as zf:
            for n in sorted(items):
                zf.writestr(n, items[n])
        os.replace(tmp, zp)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise FdeError(f"写入交付包失败：{exc}") from exc
    return {"out": str(zp), "added": added, "artifacts": len(added),
            "skipped": skipped}


def build_bundle_with_artifacts(root, group, out_zip) -> dict:
    """交付包（含 artifacts/*.json 指针）构建：build_bundle + 补打指针更新 manifest。

    说明：`_patch_bundle_module_for_artifacts()` 已让 `hive_fde_bundle.build_bundle`
    自带指针补打（`hive fde bundle` CLI 走同一入口），因此这里直接调用即可；
    若钩子不可用（缺 hive_fde_bundle 等）则回退到显式补打。
    """
    import hive_fde_bundle
    _patch_bundle_module_for_artifacts()
    r = hive_fde_bundle.build_bundle(root, group, out_zip)
    out = dict(r)
    if "artifacts" not in out:
        aug = augment_bundle_with_artifacts(out_zip, root)
        out["artifacts"] = aug["artifacts"]
        out["artifact_pointers"] = aug["added"]
        out["artifact_skipped"] = aug["skipped"]
    return out


# --------------------------------------------------------------------------- #
# 治理目录备份与恢复（T-1550，fde.backup/v1 / fde.restore/v1；T-1638 含 artifacts 指针）
# --------------------------------------------------------------------------- #
BACKUP_SCHEMA = "fde.backup/v1"
RESTORE_SCHEMA = "fde.restore/v1"
BACKUP_MANIFEST_NAME = "manifest.json"
BACKUP_DIRS = ("discovery", "plans", "contracts", "tenants", "proofs")
BACKUP_ARTIFACT_DIR = ARTIFACT_DIRNAME
# _safe_backup_rel 允许的顶层目录：治理目录 + artifacts（仅指针 JSON 会被真正打包）
_SAFE_BACKUP_ROOTS = tuple(BACKUP_DIRS) + (BACKUP_ARTIFACT_DIR,)
_SECRET_SUFFIXES = (".key", ".pem", ".p12", ".pfx", ".secret")
_SECRET_NAMES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")


def _is_secret_file(name: str) -> bool:
    """密钥类文件：*.key/*.pem/*.p12/*.pfx/*.secret、.env*、id_rsa 等（不进备份）。"""
    low = str(name or "").lower()
    if low.endswith(_SECRET_SUFFIXES):
        return True
    if low == ".env" or low.startswith(".env."):
        return True
    return low in _SECRET_NAMES


def _safe_backup_rel(value):
    """校验备份条目相对路径：仅允许治理目录或 artifacts 下的 posix 相对路径。

    拒绝绝对路径/盘符/.. 越界/反斜杠规范化后不一致/密钥文件；非法返回 None。
    """
    raw = str(value or "")
    norm = raw.replace("\\", "/")
    if not norm.strip() or norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return None
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    if parts[0] not in _SAFE_BACKUP_ROOTS:
        return None
    if _is_secret_file(parts[-1]):
        return None
    return "/".join(parts)


def backup_governance(root, out_zip) -> dict:
    """打包治理目录 discovery/plans/contracts/tenants/proofs（跳过 *.key 等密钥文件）。

    T-1638：存在 artifacts/*.json 时一并打包合法 `hive.artifact/v1` 指针 JSON
    （只收指针，不打包二进制本体/远端数据）；非指针文件/坏指针跳过并计数。
    写 manifest.json（schema=fde.backup/v1，逐文件 sha256/bytes）；只读协调仓。
    """
    root_p = Path(root).expanduser().resolve()
    out_raw = str(out_zip or "").strip()
    if not out_raw:
        raise FdeError("缺少 --out <zip>")
    out_path = Path(out_raw).expanduser()
    files: dict = {}
    excluded = 0
    for dname in BACKUP_DIRS:
        d = root_p / dname
        if not d.is_dir():
            continue
        for p in sorted(d.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root_p).as_posix()
            if _is_secret_file(p.name):
                excluded += 1
                continue
            safe = _safe_backup_rel(rel)
            if not safe:
                continue
            try:
                files[safe] = p.read_bytes()
            except OSError as exc:
                raise FdeError(f"读取 {rel} 失败：{exc}") from exc
    pointers, pointer_skipped = collect_artifact_pointers(root_p)
    files.update(pointers)
    generated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    entries = [
        {"path": rel, "sha256": hashlib.sha256(data).hexdigest(),
         "bytes": len(data)}
        for rel, data in sorted(files.items())
    ]
    manifest = {
        "schema": BACKUP_SCHEMA,
        "generated_at": generated_at,
        "dirs": list(BACKUP_DIRS),
        "artifact_pointers": sorted(pointers.keys()),
        "files": entries,
    }
    try:
        if out_path.parent and not out_path.parent.exists():
            out_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out_path, "w",
                             compression=zipfile.ZIP_DEFLATED) as zf:
            for rel, data in sorted(files.items()):
                zf.writestr(rel, data)
            zf.writestr(BACKUP_MANIFEST_NAME,
                        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    except OSError as exc:
        raise FdeError(f"写入备份失败：{exc}") from exc
    return {
        "schema": BACKUP_SCHEMA,
        "ok": True,
        "out": str(out_path),
        "files": len(entries),
        "artifacts": len(pointers),
        "excluded_secrets": excluded,
        "excluded_pointers": len(pointer_skipped),
        "generated_at": generated_at,
    }


def format_backup_result(result: dict) -> str:
    return (f"已备份治理目录：{result.get('out')}（{result.get('files')} 个文件，"
            f"跳过密钥类文件 {result.get('excluded_secrets', 0)} 个，"
            f"生成于 {result.get('generated_at')}）")


def restore_governance(root, zip_path, apply=False, force=False) -> dict:
    """从治理备份 zip 恢复（默认 dry-run 只列将写文件；apply 覆盖不同内容需 force）。

    - 拒绝缺 manifest / 坏 manifest / 路径穿越或越界 / 条目与清单哈希不符；
    - 恢复按原始字节写回（不重写、不重新签字），discovery 签字链保持原 sha；
    - apply 且存在内容不同的既有文件而未给 force：ok=False 且一个文件都不写。
    """
    root_p = Path(root).expanduser().resolve()
    raw = str(zip_path or "").strip()
    if not raw:
        raise FdeError("缺少备份包路径 <zip>")
    zp = Path(raw).expanduser()
    if not zp.is_file():
        raise FdeError(f"备份包不存在：{zp}")
    try:
        with zipfile.ZipFile(zp, "r") as zf:
            names = zf.namelist()
            if BACKUP_MANIFEST_NAME not in names:
                raise FdeError(
                    f"备份包缺 {BACKUP_MANIFEST_NAME}，不是合法治理备份")
            for n in names:
                if n == BACKUP_MANIFEST_NAME:
                    continue
                if _safe_backup_rel(n) is None:
                    raise FdeError(
                        f"备份包含非法路径条目（拒绝路径穿越/越界/密钥）：{n!r}")
            try:
                manifest = json.loads(
                    zf.read(BACKUP_MANIFEST_NAME).decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise FdeError(f"{BACKUP_MANIFEST_NAME} 不是合法 JSON：{exc}") from exc
            if not isinstance(manifest, dict) or str(
                    manifest.get("schema") or "") != BACKUP_SCHEMA:
                raise FdeError(f"{BACKUP_MANIFEST_NAME} schema 非 {BACKUP_SCHEMA}")
            entries = manifest.get("files")
            if not isinstance(entries, list):
                raise FdeError(f"{BACKUP_MANIFEST_NAME} 缺 files 列表")
            contents: dict = {}
            for ent in entries:
                if not isinstance(ent, dict):
                    raise FdeError(f"{BACKUP_MANIFEST_NAME} 存在非法条目")
                rel = str(ent.get("path") or "")
                safe = _safe_backup_rel(rel)
                if safe is None or safe != rel:
                    raise FdeError(f"备份清单条目路径非法（拒绝路径穿越/越界）：{rel!r}")
                if rel not in names:
                    raise FdeError(f"备份清单条目缺失于压缩包：{rel}")
                try:
                    data = zf.read(rel)
                except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
                    raise FdeError(f"读取备份条目失败：{exc}") from exc
                want_sha = str(ent.get("sha256") or "")
                want_bytes = ent.get("bytes")
                if hashlib.sha256(data).hexdigest() != want_sha or (
                        want_bytes is not None and len(data) != int(want_bytes)):
                    raise FdeError(f"备份条目与清单哈希/大小不符：{rel}")
                contents[rel] = data
    except zipfile.BadZipFile as exc:
        raise FdeError(f"备份包损坏：{exc}") from exc
    except OSError as exc:
        raise FdeError(f"读取备份包失败：{exc}") from exc

    rows = []
    conflicts = []
    for rel in sorted(contents):
        target = root_p / Path(*rel.split("/"))
        data = contents[rel]
        if not target.exists():
            action = "create"
        else:
            try:
                old = target.read_bytes()
            except OSError:
                old = None
            if old == data:
                action = "unchanged"
            else:
                action = "conflict"
                conflicts.append(rel)
        rows.append({"path": rel, "action": action, "bytes": len(data)})

    mode = "apply" if apply else "dry-run"
    blocked = bool(apply and conflicts and not force)
    written = 0
    if apply and not blocked:
        for rel in sorted(contents):
            target = root_p / Path(*rel.split("/"))
            data = contents[rel]
            if target.exists():
                try:
                    if target.read_bytes() == data:
                        continue
                except OSError:
                    pass
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            except OSError as exc:
                raise FdeError(f"写入 {rel} 失败：{exc}") from exc
            written += 1
    return {
        "schema": RESTORE_SCHEMA,
        "mode": mode,
        "ok": not blocked,
        "apply": bool(apply),
        "force": bool(force),
        "needs_force": bool(conflicts),
        "conflicts": conflicts,
        "files": rows,
        "written": written,
    }


def format_restore_result(result: dict) -> str:
    mode = result.get("mode")
    if result.get("ok"):
        head = f"治理恢复（{mode}）：可执行"
    else:
        head = (f"治理恢复（{mode}）：被拒绝（{len(result.get('conflicts') or [])} "
                f"个既有文件内容不同，需 --force）")
    lines = [head]
    if result.get("apply"):
        lines.append(f"已写入 {result.get('written', 0)} 个文件")
    for row in result.get("files") or []:
        lines.append(f"[{row.get('action')}] {row.get('path')}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 治理事件流（T-1551，fde.events/v1，纯只读聚合）
# --------------------------------------------------------------------------- #
EVENTS_SCHEMA = "fde.events/v1"
_EVENT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def _ev_parse_ts(value):
    """ISO8601 → epoch 秒；空/非法返回 None。"""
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
    return dt.timestamp()


def _ev_file_mtime_iso(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(
            timespec="seconds")
    except OSError:
        return ""


def _ev_discovery(root_p: Path, group: str) -> list:
    """Discovery sign/renew/expire 事件 + attest 登记/吊销事件。"""
    out = []
    sp = root_p / "discovery" / f"{group}.sign.json"
    if sp.is_file():
        rec = None
        try:
            rec = json.loads(sp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rec = None
        events = rec.get("events") if isinstance(rec, dict) else None
        if isinstance(events, list):
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                action = str(ev.get("action") or "")
                if action not in ("sign", "renew", "expire"):
                    continue
                detail = (str(ev.get("note") or "").strip()
                          or str(ev.get("role") or "").strip())
                out.append({
                    "at": str(ev.get("at") or ""),
                    "group": group,
                    "kind": "discovery",
                    "action": action,
                    "actor": str(ev.get("signer") or ""),
                    "detail": detail,
                })
    ap = root_p / "discovery" / f"{group}.attest.json"
    if ap.is_file():
        rec = None
        try:
            rec = json.loads(ap.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rec = None
        attests = rec.get("attests") if isinstance(rec, dict) else None
        if isinstance(attests, list):
            for a in attests:
                if not isinstance(a, dict):
                    continue
                provider = str(a.get("provider") or "")
                detail = f"provider={provider}" if provider else ""
                note = str(a.get("note") or "").strip()
                if note:
                    detail = (detail + "；" if detail else "") + note
                out.append({
                    "at": str(a.get("at") or ""),
                    "group": group,
                    "kind": "attest",
                    "action": "add",
                    "actor": str(a.get("signer") or ""),
                    "detail": detail,
                })
                if a.get("revoked") is True:
                    rdetail = (str(a.get("revoked_reason") or "").strip()
                               or (f"provider={provider}" if provider else ""))
                    out.append({
                        "at": str(a.get("revoked_at") or ""),
                        "group": group,
                        "kind": "attest",
                        "action": "revoke",
                        "actor": str(a.get("revoked_by") or ""),
                        "detail": rdetail,
                    })
    return out


def _ev_contract(root_p: Path, group: str) -> list:
    """合同状态 / 续签 history / 里程碑事件。"""
    out = []
    cp = root_p / "contracts" / f"{group}.json"
    if not cp.is_file():
        return out
    try:
        c = json.loads(cp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    if not isinstance(c, dict):
        return out
    status = str(c.get("status") or "")
    if status:
        at = ""
        if status == "ended" and str(c.get("ended_at") or "").strip():
            at = str(c.get("ended_at"))
        elif str(c.get("status_at") or "").strip():
            at = str(c.get("status_at"))
        elif str(c.get("created_at") or "").strip():
            at = str(c.get("created_at"))
        else:
            at = _ev_file_mtime_iso(cp)
        out.append({"at": at, "group": group, "kind": "contract",
                    "action": "status", "actor": "",
                    "detail": f"status={status}"})
    history = c.get("history")
    if isinstance(history, list):
        for h in history:
            if not isinstance(h, dict):
                continue
            act = str(h.get("action") or "renew")
            detail = ""
            if act == "renew":
                detail = (f"end {h.get('old_end') or '—'} -> "
                          f"{h.get('new_end') or '—'}")
            out.append({"at": str(h.get("at") or ""), "group": group,
                        "kind": "contract", "action": act, "actor": "",
                        "detail": detail})
    milestones = c.get("milestones")
    if isinstance(milestones, list):
        recorded_add_at = {}
        recorded = c.get("events")
        if isinstance(recorded, list):
            for h in recorded:
                if not isinstance(h, dict):
                    continue
                if (str(h.get("action") or "") == "milestone_add"
                        and str(h.get("name") or "").strip()):
                    recorded_add_at[str(h.get("name")).strip()] = str(h.get("at") or "")
        for m in milestones:
            if not isinstance(m, dict):
                continue
            mname = str(m.get("name") or "").strip()
            if not mname:
                continue
            add_at = (recorded_add_at.get(mname)
                      or str(m.get("created_at") or m.get("at") or "").strip()
                      or _ev_file_mtime_iso(cp))
            out.append({"at": add_at, "group": group, "kind": "contract",
                        "action": "milestone_add", "actor": "",
                        "detail": f"{mname} due={m.get('due') or '—'}"})
            if m.get("done") is True:
                out.append({"at": str(m.get("done_at") or ""), "group": group,
                            "kind": "contract", "action": "milestone_done",
                            "actor": "", "detail": mname})
    return out


def _ev_tenant(root_p: Path, group: str) -> list:
    """租户变更事件（tenants/*.json 的 history；旧档案无 history 按 mtime 兜底）。"""
    out = []
    tdir = root_p / "tenants"
    if not tdir.is_dir():
        return out
    for tp in sorted(tdir.glob("*.json")):
        if not tp.is_file():
            continue
        try:
            t = json.loads(tp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(t, dict):
            continue
        series_raw = t.get("series") if isinstance(t.get("series"), list) else []
        series_s = [str(x) for x in series_raw]
        tname = str(t.get("tenant") or tp.stem)
        hist_events = []
        history = t.get("history")
        if isinstance(history, list):
            for h in history:
                if not isinstance(h, dict):
                    continue
                action = str(h.get("action") or "update")
                hs_raw = h.get("series")
                hs = [str(x) for x in hs_raw] if isinstance(hs_raw, list) else []
                if action in ("create", "assign", "remove") and hs and group not in hs:
                    continue
                detail = f"tenant={tname}"
                if hs:
                    detail += "；series=" + ",".join(hs)
                hist_events.append({
                    "at": str(h.get("at") or ""), "group": group,
                    "kind": "tenant", "action": action,
                    "actor": str(h.get("actor") or ""), "detail": detail,
                })
        if group in series_s and (not hist_events or not isinstance(history, list)):
            # 旧租户档案（无 history）或缺该组事件：按档案当前状态兜底一条
            hist_events.append({
                "at": _ev_file_mtime_iso(tp), "group": group, "kind": "tenant",
                "action": "assign", "actor": "",
                "detail": f"tenant={tname}；series={','.join(series_s)}",
            })
        out.extend(hist_events)
    return out


def _event_groups(root_p: Path) -> list:
    """所有治理数据里出现过的组（discovery 文档/签字/凭证 + contracts）。"""
    groups = set()
    ddir = root_p / "discovery"
    if ddir.is_dir():
        for p in ddir.glob("*.md"):
            if p.is_file() and not p.name.startswith("_"):
                groups.add(p.stem)
        for p in ddir.glob("*.sign.json"):
            if p.is_file():
                groups.add(p.name[:-len(".sign.json")])
        for p in ddir.glob("*.attest.json"):
            if p.is_file():
                groups.add(p.name[:-len(".attest.json")])
    cdir = root_p / "contracts"
    if cdir.is_dir():
        for p in cdir.glob("*.json"):
            if p.is_file():
                groups.add(p.stem)
    return sorted(groups)


def build_events(root, group=None, all_groups=False) -> dict:
    """聚合治理事件流（T-1551，纯只读）。

    数据源：Discovery sign/renew/expire（sign.json）、attest 登记/吊销
    （attest.json）、contract 状态/续签/里程碑（contracts/*.json）、
    tenant 变更（tenants/*.json history，旧档案按 mtime 兜底）。
    输出 fde.events/v1：{schema, group, events:[{at,group,kind,action,actor,
    detail}]}，按 at 倒序；--all 时 group 为 null；无事件返回空列表不报错。
    """
    root_p = Path(root).expanduser().resolve()
    g = str(group or "").strip()
    if all_groups:
        groups = _event_groups(root_p)
        scope = None
    elif g:
        if not _EVENT_SLUG_RE.match(g):
            raise FdeError(f"非法组名 {g!r}（须为 1~32 位小写字母/数字/连字符）")
        groups = [g]
        scope = g
    else:
        groups = _event_groups(root_p)
        scope = None
    events = []
    for grp in groups:
        events.extend(_ev_discovery(root_p, grp))
        events.extend(_ev_contract(root_p, grp))
        events.extend(_ev_tenant(root_p, grp))
    events.sort(
        key=lambda e: (_ev_parse_ts(e.get("at")) if _ev_parse_ts(e.get("at")) is not None else -1e18,
                       str(e.get("group") or ""), str(e.get("kind") or "")),
        reverse=True)
    return {"schema": EVENTS_SCHEMA, "group": scope, "events": events}


def format_events(data: dict) -> str:
    scope = data.get("group")
    lines = [
        f"FDE 治理事件流（{data.get('schema') or EVENTS_SCHEMA}）："
        + (f"组 {scope}" if scope else "全部组")
    ]
    events = data.get("events") or []
    if not events:
        lines.append("（无事件）")
        return "\n".join(lines)
    for e in events:
        lines.append(
            f"{e.get('at') or '—'} [{e.get('kind')}/{e.get('action')}] "
            f"组={e.get('group')} actor={e.get('actor') or '—'}：{e.get('detail') or ''}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Markdown 离线门户（T-1553）：hive fde export --format md
# --------------------------------------------------------------------------- #
def _md_cell(value) -> str:
    """Markdown 表格单元格转义：折叠换行，转义 | < >，防破坏表格/注入原始 HTML。"""
    s = str(value if value is not None else "")
    s = s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = s.replace("|", "\\|")
    s = s.replace("<", "&lt;").replace(">", "&gt;")
    return s


def render_export_md(data: dict) -> str:
    """把 fde.export/v1 数据结构渲染为单文件 Markdown（无外链、全量转义）。

    复用 build_export 的结果：组摘要 / 风险清单 / 交付前检查清单 / 演示入口表格。
    """
    groups = data.get("groups") or []
    lines = [
        "# FDE 离线交付门户",
        "",
        f"- 生成时间：{_md_cell(data.get('generated_at'))}",
        f"- 格式：{_md_cell(data.get('schema'))}（Markdown）",
        "",
    ]
    if not groups:
        lines.append("（无正式 Discovery 文档组）")
        return "\n".join(lines) + "\n"
    for g in groups:
        gov = g.get("governance") or {}
        contract = gov.get("contract") or {}
        if contract:
            contract_txt = (
                f"合同 {contract.get('contract_no') or '—'}（客户 "
                f"{contract.get('customer') or '—'}，{contract.get('status') or '—'}，"
                f"至 {contract.get('end') or '—'}）")
        else:
            contract_txt = "无合同台账"
        tenants = gov.get("tenants") or []
        tenant_txt = ", ".join(
            f"{t.get('tenant') or '?'}（{t.get('name') or '—'}）"
            for t in tenants if isinstance(t, dict)
        ) or "未分配租户"
        attest = gov.get("attest") or {}
        attest_txt = (f"凭证 {attest.get('count', 0)} 条" if attest.get("exists")
                      else "无凭证记录")
        brief = g.get("brief") or {}
        cards = brief.get("cards") or {}
        demo = g.get("demo") or {}

        lines += [
            f"## 组：{_md_cell(g.get('series'))}",
            "",
            "### 摘要",
            "",
            "| 项 | 值 |",
            "|---|---|",
            f"| 状态 | {_md_cell(g.get('status') or '—')} |",
            f"| 签字人 | {_md_cell(g.get('signer') or '—')} |",
            f"| 客户原始诉求 | {_md_cell(brief.get('request') or '—')} |",
            f"| 卡统计 | 总 {_md_cell(cards.get('total', 0))} / done "
            f"{_md_cell(cards.get('done', 0))} / running "
            f"{_md_cell(cards.get('running', 0))} / blocked "
            f"{_md_cell(cards.get('blocked', 0))} |",
            f"| 计划变更记录 | {_md_cell(brief.get('plan_change_count', 0))} 条 |",
            f"| 合同 | {_md_cell(contract_txt)} |",
            f"| 租户 | {_md_cell(tenant_txt)} |",
            f"| 外部凭证 | {_md_cell(attest_txt)} |",
            "",
            "### 风险清单",
            "",
            "| 代码 | 说明 |",
            "|---|---|",
        ]
        risks = g.get("risk") or []
        if risks:
            for it in risks:
                lines.append(
                    f"| {_md_cell(it.get('code'))} | {_md_cell(it.get('detail'))} |")
        else:
            lines.append("| — | 无风险项 |")
        lines += [
            "",
            "### 交付前检查清单",
            "",
            "| 级别 | 检查项 | 标签 | 说明 |",
            "|---|---|---|---|",
        ]
        checklist = g.get("checklist") or []
        if checklist:
            for it in checklist:
                lines.append(
                    f"| {_md_cell(it.get('level'))} | {_md_cell(it.get('key'))} | "
                    f"{_md_cell(it.get('label'))} | {_md_cell(it.get('detail'))} |")
        else:
            lines.append("| — | — | 无检查项 | — |")
        avail = ", ".join(str(x) for x in (demo.get("available_cards") or [])) or "无"
        pending = ", ".join(str(x) for x in (demo.get("pending_demo") or [])) or "无"
        lines += [
            "",
            "### 演示入口",
            "",
            "| 项 | 卡 |",
            "|---|---|",
            f"| 可用 demo 卡 | {_md_cell(avail)} |",
            f"| 待补 demo_ref | {_md_cell(pending)} |",
            "",
        ]
    return "\n".join(lines).rstrip("\n") + "\n"


# --------------------------------------------------------------------------- #
# 发布说明（T-1555，fde.release_notes/v1，只读）
# --------------------------------------------------------------------------- #
RELEASE_NOTES_SCHEMA = "fde.release_notes/v1"
_REL_NOTES_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def _rn_sort_key(cid: str):
    m = re.match(r"^T-(\d+)$", str(cid or ""))
    return (0, int(m.group(1)), str(cid)) if m else (1, 0, str(cid or ""))


def build_release_notes(root, group) -> dict:
    """读取组内 done 卡，按 repo/series_role 分组生成发布说明（T-1555，只读）。

    输出 fde.release_notes/v1：{schema, group, generated_at, total,
    groups:[{repo, series_role, count, cards:[{id,title,business_outcome,
    demo_ref,repo,series_role}]}]}；组不存在（无文档且无 done 卡）报错；
    组存在但无 done 卡返回空 groups（如实空态）；不改任何卡面。
    """
    group_s = str(group or "").strip()
    if not _REL_NOTES_SLUG_RE.match(group_s):
        raise FdeError(f"非法组名 {group_s!r}（须为 1~32 位小写字母/数字/连字符）")
    root_p = Path(root).expanduser().resolve()
    import hive_fde_brief
    all_cards = hive_fde_brief._cards_for_group(root_p, group_s)
    done = [c for c in all_cards
            if str(c.get("state") or "").strip().lower() == "done"]
    if not done and not (root_p / "discovery" / f"{group_s}.md").is_file():
        raise FdeError(
            f"没有 Discovery 文档 discovery/{group_s}.md，也没有该组的 done 卡")
    buckets: dict = {}
    for c in done:
        repo = str(c.get("repo") or "").strip() or "(未标 repo)"
        role = str(c.get("series_role") or "").strip() or "(未标 series_role)"
        item = {
            "id": str(c.get("id") or ""),
            "title": str(c.get("title") or ""),
            "business_outcome": str(c.get("business_outcome") or ""),
            "demo_ref": str(c.get("demo_ref") or ""),
            "repo": repo,
            "series_role": role,
        }
        buckets.setdefault((repo, role), []).append(item)
    groups_out = []
    for repo, role in sorted(buckets):
        cards = sorted(buckets[(repo, role)], key=lambda x: _rn_sort_key(x["id"]))
        groups_out.append({
            "repo": repo, "series_role": role, "count": len(cards),
            "cards": cards,
        })
    return {
        "schema": RELEASE_NOTES_SCHEMA,
        "group": group_s,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "total": len(done),
        "groups": groups_out,
    }


def format_release_notes(data: dict) -> str:
    """发布说明 Markdown：按 repo/series_role 分组的卡表格（单元格转义）。"""
    lines = [
        f"# FDE 发布说明：{data.get('group')}",
        "",
        f"- 生成时间：{data.get('generated_at') or '—'}",
        f"- done 卡：{data.get('total', 0)} 张",
        "",
    ]
    groups = data.get("groups") or []
    if not groups:
        lines.append("（该组暂无 done 卡）")
        return "\n".join(lines) + "\n"
    for g in groups:
        lines += [
            f"## 仓库：{_md_cell(g.get('repo'))} / 角色："
            f"{_md_cell(g.get('series_role'))}（{g.get('count', 0)} 张）",
            "",
            "| 卡号 | 标题 | business_outcome | demo_ref |",
            "|---|---|---|---|",
        ]
        for c in g.get("cards") or []:
            lines.append(
                f"| {_md_cell(c.get('id'))} | {_md_cell(c.get('title'))} | "
                f"{_md_cell(c.get('business_outcome'))} | "
                f"{_md_cell(c.get('demo_ref'))} |")
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


# --------------------------------------------------------------------------- #
# 组合总览（T-1556，fde.portfolio/v1，纯只读）
# --------------------------------------------------------------------------- #
PORTFOLIO_SCHEMA = "fde.portfolio/v1"
_PORTFOLIO_GROUP_RE = re.compile(r"^fde-v[0-9][a-z0-9-]*$")


def build_portfolio(root) -> dict:
    """汇总所有 fde-v* 组：卡统计 / demo 覆盖率 / 风险等级 / checklist 结论。

    输出 fde.portfolio/v1：{schema, generated_at, summary, groups:[...]}；
    无 fde-v* 组返回空 groups 空态；单组风险/清单生成失败如实记 null+error，
    不拖垮整份总览；纯只读，不修改任何治理文件。
    """
    root_p = Path(root).expanduser().resolve()
    try:
        import hive_fde_brief
        brief_groups = hive_fde_brief.list_brief_groups(root_p)
    except Exception as exc:  # noqa: BLE001
        raise FdeError(f"读取组列表失败：{exc}") from exc
    target = sorted(g for g in brief_groups if _PORTFOLIO_GROUP_RE.match(g))
    try:
        risk_mod = __import__("hive_fde_risk")
    except Exception:  # noqa: BLE001
        risk_mod = None
    try:
        checklist_mod = __import__("hive_fde_checklist")
    except Exception:  # noqa: BLE001
        checklist_mod = None
    groups_out = []
    for g in target:
        try:
            brief = hive_fde_brief.build_brief(root_p, g)
        except Exception as exc:  # noqa: BLE001 - 坏组如实空态
            groups_out.append({
                "series": g, "status": "", "cards": {"total": 0, "done": 0,
                                                     "running": 0, "blocked": 0},
                "demo_coverage": None, "demo_covered_done": 0,
                "pending_demo": [], "risk_level": None, "risk_items": 0,
                "checklist_ok": None, "checklist": None,
                "error": str(exc),
            })
            continue
        cards = brief.get("cards") or {}
        total = int(cards.get("total") or 0)
        done = int(cards.get("done") or 0)
        running = int(cards.get("running") or 0)
        blocked = int(cards.get("blocked") or 0)
        available = list(brief.get("available_cards") or [])
        pending = list(brief.get("pending_demo") or [])
        demo_cov = (round(len(available) / float(done), 4) if done > 0 else None)

        risk_level = None
        risk_items = 0
        risk_error = ""
        if risk_mod is not None:
            try:
                rep = risk_mod.build_risk_report(root_p, only_group=g)
                gl = (rep.get("groups") or []) if isinstance(rep, dict) else []
                if gl:
                    risk_level = str(gl[0].get("level") or "") or None
                    risk_items = len(gl[0].get("items") or [])
                else:
                    risk_level = "ok"
            except Exception as exc:  # noqa: BLE001
                risk_error = str(exc)
        else:
            risk_error = "hive_fde_risk 不可用"

        checklist_ok = None
        checklist_counts = None
        checklist_error = ""
        if checklist_mod is not None:
            try:
                ck = checklist_mod.build_checklist(root_p, g)
                items = [it for it in (ck.get("items") or []) if isinstance(it, dict)]
                levels = [str(it.get("level") or "") for it in items]
                checklist_ok = bool(ck.get("ok"))
                checklist_counts = {"pass": levels.count("pass"),
                                    "warn": levels.count("warn"),
                                    "fail": levels.count("fail")}
            except Exception as exc:  # noqa: BLE001
                checklist_error = str(exc)
        else:
            checklist_error = "hive_fde_checklist 不可用"

        entry = {
            "series": g,
            "status": str(brief.get("status") or ""),
            "cards": {"total": total, "done": done, "running": running,
                      "blocked": blocked},
            "demo_coverage": demo_cov,
            "demo_covered_done": len(available),
            "pending_demo": pending,
            "risk_level": risk_level,
            "risk_items": risk_items,
            "checklist_ok": checklist_ok,
            "checklist": checklist_counts,
        }
        if risk_error:
            entry["risk_error"] = risk_error
        if checklist_error:
            entry["checklist_error"] = checklist_error
        groups_out.append(entry)
    summary = {
        "groups": len(groups_out),
        "cards_total": sum(int(g["cards"]["total"]) for g in groups_out),
        "done": sum(int(g["cards"]["done"]) for g in groups_out),
        "blocked": sum(int(g["cards"]["blocked"]) for g in groups_out),
        "high_risk": sum(1 for g in groups_out if g.get("risk_level") == "high"),
        "checklist_failed": sum(1 for g in groups_out
                                if g.get("checklist_ok") is False),
    }
    return {
        "schema": PORTFOLIO_SCHEMA,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "summary": summary,
        "groups": groups_out,
    }


def format_portfolio(data: dict) -> str:
    """组合总览 Markdown：一行汇总 + 每组一行表格（缺失数据用 — 表示）。"""
    s = data.get("summary") or {}
    lines = [
        f"# FDE 组合总览（{data.get('schema') or PORTFOLIO_SCHEMA}）",
        "",
        f"- 生成时间：{data.get('generated_at') or '—'}",
        f"- 组数：{s.get('groups', 0)} · 卡总数：{s.get('cards_total', 0)} · "
        f"done：{s.get('done', 0)} · 阻塞：{s.get('blocked', 0)} · "
        f"高风险：{s.get('high_risk', 0)} · checklist 未通过：{s.get('checklist_failed', 0)}",
        "",
    ]
    groups = data.get("groups") or []
    if not groups:
        lines.append("（暂无 fde-v* 组）")
        return "\n".join(lines) + "\n"
    lines += [
        "| 组 | 卡总数 | 完成 | 阻塞 | demo 覆盖率 | 风险等级 | checklist |",
        "|---|---|---|---|---|---|---|",
    ]
    for g in groups:
        cards = g.get("cards") or {}
        cov = g.get("demo_coverage")
        cov_txt = "—" if cov is None else f"{float(cov) * 100:.1f}%"
        rl = g.get("risk_level")
        ck = g.get("checklist_ok")
        ck_txt = "—" if ck is None else ("通过" if ck else "未通过")
        lines.append(
            f"| {_md_cell(g.get('series'))} | {_md_cell(cards.get('total', 0))} | "
            f"{_md_cell(cards.get('done', 0))} | {_md_cell(cards.get('blocked', 0))} | "
            f"{_md_cell(cov_txt)} | {_md_cell(rl if rl is not None else '—')} | "
            f"{_md_cell(ck_txt)} |")
    return "\n".join(lines).rstrip("\n") + "\n"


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


# --------------------------------------------------------------------------- #
# 交付包 CLI 挂钩（T-1638）：让 `hive fde bundle` 也自动带上 artifact 指针
# --------------------------------------------------------------------------- #
def _patch_bundle_module_for_artifacts() -> bool:
    """包装 hive_fde_bundle.build_bundle：先原样打包，再补打 artifacts/*.json 指针。

    - hive_fde_bundle 只在函数内惰性 import hive_fde_brief，模块级无循环依赖，
      可在 hive_fde 导入期安全加载（残缺部署缺该模块时静默跳过）；
    - 幂等（已挂钩直接返回 True）；没有合法指针时不改写压缩包（旧行为/旧测试不变）；
    - `hive fde bundle verify` 走 hive_fde_bundle.verify_bundle，按更新后的 manifest
      校验，天然兼容。
    """
    try:
        import hive_fde_bundle
    except Exception:  # noqa: BLE001 - 残缺部署降级
        return False
    if getattr(hive_fde_bundle, "_hive_artifacts_hooked", False):
        return True
    orig_build = getattr(hive_fde_bundle, "build_bundle", None)
    if not callable(orig_build):
        return False

    def build_bundle(root, group, out_zip):
        r = orig_build(root, group, out_zip)
        aug = augment_bundle_with_artifacts(out_zip, root)
        out = dict(r)
        out["artifacts"] = aug["artifacts"]
        out["artifact_pointers"] = aug["added"]
        out["artifact_skipped"] = aug["skipped"]
        return out

    hive_fde_bundle.build_bundle = build_bundle
    hive_fde_bundle._hive_artifacts_hooked = True
    return True


_patch_bundle_module_for_artifacts()
